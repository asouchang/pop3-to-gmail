# Design Specification: POP3-to-Gmail Fetcher (`pop3-to-gmail`)

- **Status**: Approved
- **Date**: 2026-12-03
- **Related ADRs**:
  - [ADR-0001: Dual Execution Modes](../adr/0001-execution-model-cli-and-daemon.md)
  - [ADR-0002: Stateless POP3 Synchronization via Delete-After-Import](../adr/0002-stateless-pop3-delete-after-import.md)
  - [ADR-0003: Auto-Persisted OAuth 2.0 `refresh_token` and `messages.import` Delivery](../adr/0003-gmail-oauth2-and-messages-import-api.md)
  - [ADR-0004: Single TOML Configuration with Inline or Environment Credentials](../adr/0004-toml-configuration-and-secret-resolution.md)
  - [ADR-0005: Raise `poplib._MAXLINE` to 1 MiB for Real-World Email Lines](../adr/0005-poplib-maxline-limit.md)

---

## 1. Objective & Scope

### 1.1 Objective
Provide a clean, minimal replacement for Gmail's deprecated POP3 mail fetcher requiring **only one config file and one writable folder**. `pop3-to-gmail` fetches raw RFC 5322 emails from one or more POP3 servers, imports them into a Gmail account via `users.messages.import` (preserving original headers and dates, and subject to Gmail's standard delivery scanning; user filters are not reliably applied to imported mail), and deletes each message from the POP3 server strictly after Gmail confirms import.

### 1.2 In Scope
- **POP3 Retrieval**: Implicit TLS (`ssl`, default port 995), explicit `STARTTLS` (`starttls`, default port 110), and opt-in plaintext (`none`, default port 110) using `LIST`, `RETR`, `DELE`, and `QUIT`, with `poplib._MAXLINE` raised to 1 MiB (`1 << 20`, matching `getmail6`) so real-world unwrapped HTML/MIME lines do not fail retrieval.
- **Gmail `users.messages.import` Delivery**: Streaming raw `message/rfc822` uploads with `labelIds=["INBOX", "UNREAD"]` and `internalDateSource="dateHeader"` (falling back to `"receivedTime"` on HTTP 400 malformed/missing `Date` headers).
- **Automatic `refresh_token` Persistence (XDG on Host, `/data` in Containers)**:
  - `refresh_token` is **not** in `config.toml`; on first authorization, `pop3-to-gmail` automatically saves it to `<state_dir>/refresh_token` (`0600` permissions) and loads it automatically on all subsequent runs.
  - `state_dir` is configurable and defaults to `$XDG_STATE_HOME/pop3-to-gmail` (`~/.local/state/pop3-to-gmail`) outside containers and `/data` (`VOLUME ["/data"]`) inside Podman/Docker containers.
- **Single Config File + Env Support**: Parsed with Python's built-in `tomllib`; `client_id`, `client_secret`, and POP3 `password`s live either directly in `config.toml` or in environment variables.
- **Stateless POP3 Sync**: Messages are marked `DELE` only after confirmed Gmail import and expunged via `QUIT` in batched sessions (`batch_size`) and `finally` blocks, requiring no `UIDL` database.
- **3-Command CLI**:
  - `pop3-to-gmail auth`: Runs the one-time OAuth 2.0 consent flow and saves `<state_dir>/refresh_token`.
  - `pop3-to-gmail sync`: One-shot sync across enabled POP3 accounts (`--account`, `--dry-run`; also auto-runs first-time OAuth if `<state_dir>/refresh_token` is missing and run interactively in a TTY).
  - `pop3-to-gmail daemon`: Foreground polling loop with per-account intervals and clean `SIGINT`/`SIGTERM` shutdown (also auto-runs first-time OAuth if interactive and `<state_dir>/refresh_token` is missing).

### 1.3 Out of Scope
- Leaving fetched messages on source POP3 servers or maintaining a local `UIDL` database.
- Custom Gmail label creation, multi-Gmail-destination routing per config, Service Accounts, or IMAP/SMTP modes.

---

## 2. Architecture & Flows

### 2.1 High-Level Component Architecture

```mermaid
flowchart TD
    Operator["Host CLI / Cron / Podman"] --> CLI["CLI & Logger (cli.py)"]
    CLI --> Config["TOML & Env Loader (config.py)"]
    Config --> Env["config.toml + Env Vars"]

    CLI --> Auth["OAuth Bootstrap (gmail_client.py)"]
    CLI --> Sync["SyncEngine & Daemon Loop (sync.py)"]

    Auth --> StateDir["Writable state_dir (XDG or /data)"]
    Sync --> Gmail["GmailClient (gmail_client.py)"]
    Gmail --> StateDir
    Sync --> POP3["Pop3Client (pop3_client.py)"]

    POP3 --> Pop3Servers["External POP3 / POP3S Servers"]
    Gmail --> GmailAPI["Gmail API (users.messages.import)"]
```

### 2.2 Gmail OAuth 2.0 Authentication Lifecycle

#### 2.2.1 What Each OAuth Value Is & Where It Lives

| Value | What It Is | Lifetime & Rotation | Who Creates / Updates It | Where It Is Stored |
| :--- | :--- | :--- | :--- | :--- |
| `client_id` | Public ID of your Google Cloud OAuth Desktop app | Permanent (static) | **Human once** in Google Cloud Console | `config.toml` or env (`GMAIL_CLIENT_ID` / `client_id_env`) |
| `client_secret` | Secret paired with `client_id` | Permanent (static) | **Human once** in Google Cloud Console | `config.toml` or env (`GMAIL_CLIENT_SECRET` / `client_secret_env`) |
| `refresh_token` | Long-lived grant proving the Gmail user authorized `gmail.insert` | **Permanent** (when consent screen is `"In production"` or `"Internal"`) | **Human consents once** -> **Program saves automatically** | **Saved on disk automatically** at `<state_dir>/refresh_token` (`0600`) |
| `access_token` | Short-lived bearer token (`ya29...`) sent on Gmail API HTTP calls | **~1 hour** (expires every 3,600s) | **100% Automatic** (`GmailClient` fetches & renews in RAM) | **Process RAM only — NEVER on disk** |

#### 2.2.2 Writable `state_dir` Resolution (Host vs. Container)

`pop3-to-gmail` resolves `state_dir` (and stores `<state_dir>/refresh_token`) in the following priority order:

1. **Explicit config**: `state_dir = "/custom/path"` in `config.toml`.
2. **Explicit environment variable**: `POP3_TO_GMAIL_STATE_DIR` (the production `Dockerfile` sets `ENV POP3_TO_GMAIL_STATE_DIR=/data` and `VOLUME ["/data"]` following standard container conventions).
3. **Container auto-detection**: `/data` when running inside Podman (`/run/.containerenv` present) or Docker (`/.dockerenv` present).
4. **Outside container (XDG standard)**: `$XDG_STATE_HOME/pop3-to-gmail` (defaulting to `~/.local/state/pop3-to-gmail` when `XDG_STATE_HOME` is unset).

#### 2.2.3 End-to-End Auth & Token Renewal Sequence

```mermaid
sequenceDiagram
    actor Human as Human Operator
    participant App as pop3-to-gmail
    participant Disk as Writable state_dir
    participant GoogleAuth as Google OAuth Server
    participant GmailAPI as Gmail API

    Note over Human,GoogleAuth: Phase 1: Initial Setup (Human Action Done Once)
    Human->>GoogleAuth: 1. Create GCP OAuth Desktop App ("In production" / "Internal") -> put client_id & client_secret in config.toml / env
    Human->>App: 2. Run `pop3-to-gmail auth` (or first interactive `sync`/`daemon` when refresh_token file is missing)
    App-->>Human: Print Google consent URL (or open local browser)
    Human->>GoogleAuth: 3. Sign in & click "Allow" (gmail.insert scope)
    GoogleAuth-->>App: Return authorization `code` (local port or pasted URL)
    App->>GoogleAuth: POST /token (exchange `code` + client_id + client_secret)
    GoogleAuth-->>App: Return permanent `refresh_token` (+ initial access_token)
    App->>Disk: Automatically write `<state_dir>/refresh_token` (chmod 0600)

    Note over App,GmailAPI: Phase 2: Unattended Runtime (100% Automatic Forever)
    App->>Disk: Read `<state_dir>/refresh_token` once on startup
    App->>GoogleAuth: POST /token (grant_type=refresh_token)
    GoogleAuth-->>App: 1-hour `access_token` (kept in RAM only)
    App->>GmailAPI: POST messages.import (Authorization: Bearer access_token)
    GmailAPI-->>App: 200 OK

    loop Every ~55 minutes while daemon runs
        App->>GoogleAuth: Automatic POST /token (using refresh_token)
        GoogleAuth-->>App: Fresh 1-hour `access_token` in RAM (if Google ever rotates refresh_token, atomically update state_dir)
    end
```

#### 2.2.4 Summary: Manual vs. Automatic & Host vs. Podman Usage

- **Human manual actions (Done ONCE at the very beginning)**:
  1. In Google Cloud Console, enable Gmail API, set OAuth Consent Screen to **"In production"** (for `@gmail.com`, avoiding the 7-day `"Testing"` expiry without needing Google verification) or **"Internal"** (for Workspace), and create a **Desktop app** Client ID.
  2. Put `client_id`, `client_secret`, and POP3 server credentials in `config.toml` (or env vars) and authorize once:
     - **Outside container**: `pop3-to-gmail auth --config config.toml` -> automatically saves `~/.local/state/pop3-to-gmail/refresh_token`.
     - **Inside Podman**:
       ```bash
       # 1. One-time auth (saves ./data/refresh_token automatically):
       podman run --rm -it -v ./config.toml:/config/config.toml:ro,Z -v ./data:/data:Z \
         pop3-to-gmail auth --config /config/config.toml --no-browser

       # 2. Run daemon unattended forever:
       podman run -d --name pop3-to-gmail --restart=always \
         -v ./config.toml:/config/config.toml:ro,Z -v ./data:/data:Z \
         pop3-to-gmail daemon --config /config/config.toml
       ```
- **Automatic actions (Zero human intervention)**:
  - Creating `state_dir` (`0700`) and saving `<state_dir>/refresh_token` (`0600`) atomically on first auth (and updating it atomically if Google ever rotates `refresh_token`).
  - Loading `<state_dir>/refresh_token` on startup and renewing 1-hour `access_token`s in RAM every ~55 minutes.
- **What is saved on disk?**:
  - **Only** `<state_dir>/refresh_token` (plus your own `config.toml`). No emails, no temporary attachments, and no `UIDL` databases are ever written to disk.
- **When is human action ever needed again?**:
  - Only if the `refresh_token` is externally invalidated (Google password change, manual revocation in Google Account Security, consent screen left in `"Testing"` mode, or > 6 months of complete inactivity), in which case `pop3-to-gmail` logs a clear error and exits `2` prompting a re-run of `pop3-to-gmail auth`.

### 2.3 Per-Batch POP3-to-Gmail Synchronization Sequence

```mermaid
sequenceDiagram
    participant Engine as SyncEngine
    participant POP3 as Pop3Client
    participant Server as POP3 Server
    participant Gmail as GmailClient
    participant API as Gmail API

    Engine->>POP3: connect()
    POP3->>Server: TLS / STARTTLS + USER + PASS
    Server-->>POP3: +OK

    Engine->>POP3: list_messages()
    POP3->>Server: LIST
    Server-->>POP3: (msg_num, size_bytes) list

    loop Up to batch_size messages
        alt size_bytes > max_message_size_bytes
            Engine->>Engine: Log error & skip (leave on server)
        else Within size limit
            Engine->>POP3: retrieve_message(msg_num)
            POP3->>Server: RETR msg_num
            Server-->>POP3: Raw RFC 5322 bytes
            Engine->>Gmail: import_message(raw_bytes)
            Gmail->>API: POST messages.import (dateHeader)
            alt HTTP 400 Invalid Date Header
                Gmail->>API: Retry POST messages.import (receivedTime)
            end
            alt 200 OK
                API-->>Gmail: gmail_message_id
                Engine->>POP3: delete_message(msg_num)
                POP3->>Server: DELE msg_num
                Server-->>POP3: +OK
            else Permanent 4xx message error
                API-->>Gmail: 4xx Error
                Engine->>Engine: Log error, leave message undeleted
            end
        end
    end

    Engine->>POP3: commit_and_close() (always in finally)
    POP3->>Server: QUIT
    Server-->>POP3: +OK Expunged
```

### 2.4 Package & Container Layout

```text
docker/
├── Dockerfile               # Production image (non-root user, VOLUME ["/data"], ENV POP3_TO_GMAIL_STATE_DIR=/data)
└── Dockerfile.dev           # Development & pytest container
src/pop3_to_gmail/
├── __init__.py
├── models.py                # Frozen dataclasses for config and sync summaries
├── config.py                # Stdlib tomllib loader, env resolver, and XDG/container state_dir resolution
├── pop3_client.py           # POP3 / POP3S / STARTTLS client (LIST, RETR, DELE, QUIT)
├── gmail_client.py          # Refresh-token store (<state_dir>/refresh_token), in-RAM access_token, messages.import
├── sync.py                  # Stateless SyncEngine and monotonic daemon scheduler
└── cli.py                   # Entrypoint (`auth`, `sync`, `daemon`) & secret-redacting logger
```

---

## 3. Data Structures & Interfaces

### 3.1 Configuration Schema (`config.toml`)

```toml
# Optional top-level settings:
log_level = "INFO"              # DEBUG | INFO | WARNING | ERROR (default: "INFO")
poll_interval_seconds = 300     # Default daemon interval (default: 300, min: 10)
# state_dir = "/custom/state"   # Optional: defaults to /data in containers, ~/.local/state/pop3-to-gmail on host

[gmail]
user_id = "me"                                            # Default: "me"
client_id = "123456789-abc.apps.googleusercontent.com"    # Or client_id_env = "GMAIL_CLIENT_ID" (or GMAIL_CLIENT_ID env when omitted)
client_secret_env = "GMAIL_CLIENT_SECRET"                 # Or inline client_secret = "..." (or GMAIL_CLIENT_SECRET env when omitted)
max_message_size_bytes = 52428800                         # Default: 50 MiB
request_timeout_seconds = 60                              # Default: 60
max_retries = 3                                           # Default: 3

[[pop3_accounts]]
name = "personal-isp"
enabled = true                        # Default: true
host = "pop.isp.example.com"
port = 995                            # Default: 995 for "ssl", 110 for "starttls" / "none"
tls_mode = "ssl"                      # "ssl" | "starttls" | "none" (default: "ssl")
verify_tls = true                     # Default: true
username = "alice@isp.example.com"
password_env = "ISP_POP3_PASSWORD"    # Exactly one of: password = "..." | password_env = "..."
timeout_seconds = 30                  # Default: 30
poll_interval_seconds = 300           # Optional per-account override
batch_size = 100                      # Default: 100; commits QUIT after each batch
```

#### Credential & `state_dir` Resolution Rules
- **Inline vs. Env**:
  - `pop3_accounts[].password`: Specify either `password = "..."` OR `password_env = "..."` (mutually exclusive; specifying both or neither raises `ConfigError`).
  - `gmail.client_id` / `gmail.client_secret`: Specify inline (`client_id` / `client_secret`), via explicit env key (`client_id_env` / `client_secret_env`), or omit in `[gmail]` and set standard `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` environment variables (inline + `*_env` together raises `ConfigError`).
- **`config.toml` Path (`--config` optional)**: Resolved via explicit `--config <path>` -> `POP3_TO_GMAIL_CONFIG` env -> `/config.toml` (if `/run/.containerenv` or `/.dockerenv` exists) -> `$XDG_CONFIG_HOME/pop3-to-gmail/config.toml` (`~/.config/pop3-to-gmail/config.toml`).
- **`state_dir`**: Resolved via `config.toml state_dir` -> `POP3_TO_GMAIL_STATE_DIR` env -> `/data` (if `/run/.containerenv` or `/.dockerenv` exists) -> `$XDG_STATE_HOME/pop3-to-gmail` (`~/.local/state/pop3-to-gmail`). Refresh token path is `state_dir / "refresh_token"`.

### 3.2 Domain Models (`models.py`)

```python
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class TlsMode(StrEnum):
    SSL = "ssl"
    STARTTLS = "starttls"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class GmailConfig:
    client_id: str
    client_secret: str = field(repr=False)
    user_id: str = "me"
    max_message_size_bytes: int = 50 * 1024 * 1024
    request_timeout_seconds: int = 60
    max_retries: int = 3


@dataclass(frozen=True, slots=True)
class Pop3AccountConfig:
    name: str
    host: str
    username: str
    password: str = field(repr=False)
    port: int = 995
    tls_mode: TlsMode = TlsMode.SSL
    verify_tls: bool = True
    enabled: bool = True
    timeout_seconds: int = 30
    poll_interval_seconds: int | None = None
    batch_size: int = 100


@dataclass(frozen=True, slots=True)
class AppConfig:
    gmail: GmailConfig
    pop3_accounts: tuple[Pop3AccountConfig, ...]
    state_dir: Path
    poll_interval_seconds: int = 300
    log_level: str = "INFO"

    @property
    def refresh_token_path(self) -> Path:
        return self.state_dir / "refresh_token"


@dataclass(frozen=True, slots=True)
class Pop3MessageInfo:
    msg_num: int
    size_bytes: int


@dataclass(frozen=True, slots=True)
class AccountSyncSummary:
    account_name: str
    discovered: int = 0
    imported: int = 0
    deleted: int = 0
    skipped_oversize: int = 0
    failed: int = 0
    aborted: bool = False
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return not self.aborted and self.failed == 0 and self.skipped_oversize == 0


@dataclass(frozen=True, slots=True)
class SyncResult:
    summaries: tuple[AccountSyncSummary, ...]

    @property
    def ok(self) -> bool:
        return all(summary.ok for summary in self.summaries)
```

### 3.3 Core Component Interfaces

#### `Pop3Client` (`pop3_client.py`)
```python
class Pop3Error(Exception):
    """POP3 connection, TLS, authentication, or command error."""


class Pop3Client:
    def __init__(self, config: Pop3AccountConfig) -> None: ...
    def connect(self) -> None: ...
    def list_messages(self) -> list[Pop3MessageInfo]: ...
    def retrieve_message(self, msg_num: int) -> bytes: ...
    def delete_message(self, msg_num: int) -> None: ...
    def commit_and_close(self) -> None: ...
```

#### `GmailClient` & Token Store (`gmail_client.py`)
```python
GMAIL_INSERT_SCOPE = "https://www.googleapis.com/auth/gmail.insert"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"


class GmailAuthError(Exception): ...
class GmailPermanentImportError(Exception): ...
class GmailTransientError(Exception): ...


def save_refresh_token(path: Path, refresh_token: str) -> None:
    """Creates parent state_dir (0700) and atomically writes refresh_token (0600)."""


def load_refresh_token(path: Path) -> str | None:
    """Returns stored refresh_token stripped of whitespace, or None if file does not exist."""


def run_oauth_flow(
    client_id: str,
    client_secret: str,
    *,
    open_browser: bool = True,
    port: int = 0,
    input_fn: Callable[[str], str] = input,
) -> str:
    """Runs human consent flow and returns the obtained `refresh_token`."""


class GmailClient:
    def __init__(
        self,
        config: GmailConfig,
        refresh_token_path: Path,
        service: Any | None = None,
    ) -> None: ...

    def import_message(self, raw_rfc822: bytes) -> str: ...
```

#### `SyncEngine` & `run_daemon` (`sync.py`)
```python
class SyncEngine:
    def __init__(
        self,
        config: AppConfig,
        gmail_client: GmailClient,
        pop3_client_factory: Callable[[Pop3AccountConfig], Pop3Client] = Pop3Client,
    ) -> None: ...

    def sync_all(
        self,
        *,
        account_filter: str | None = None,
        dry_run: bool = False,
        stop_event: threading.Event | None = None,
    ) -> SyncResult: ...

    def sync_account(
        self,
        account: Pop3AccountConfig,
        *,
        dry_run: bool = False,
        stop_event: threading.Event | None = None,
    ) -> AccountSyncSummary: ...


def run_daemon(
    engine: SyncEngine,
    config: AppConfig,
    stop_event: threading.Event,
) -> None: ...
```

### 3.4 CLI Contract (`cli.py`)

| Command | Flags | Behavior & Exit Codes |
| :--- | :--- | :--- |
| `pop3-to-gmail auth` | `--config <path>` (opt), `--no-browser`, `--port <int>` | Runs OAuth flow and saves `<state_dir>/refresh_token` (`0600`). Exit `0` ok, `2` error. |
| `pop3-to-gmail sync` | `--config <path>` (opt), `--account <name>`, `--dry-run` | Auto-bootstraps OAuth if `<state_dir>/refresh_token` missing & interactive TTY; syncs once. Exit `0` clean, `1` sync errors, `2` config/auth error. |
| `pop3-to-gmail daemon` | `--config <path>` (opt) | Auto-bootstraps OAuth if `<state_dir>/refresh_token` missing & interactive TTY; polls until `SIGINT`/`SIGTERM` (exit `0`) or `2` on config/auth error. |

---

## 4. Error Handling & Edge Cases

1. **First-Run Missing `refresh_token` & Unwritable `state_dir`**:
   - Before starting OAuth or syncing, `pop3-to-gmail` verifies `state_dir` can be created (`0700`) and written to; permission errors fail immediately with exit code `2` and a clear path diagnostic.
   - When `<state_dir>/refresh_token` does not exist yet: `auth` always runs the OAuth flow; `sync` and `daemon` automatically trigger the OAuth flow at startup if `sys.stdin.isatty()` is true (using `--no-browser` URL-paste mode automatically inside containers or headless sessions without `$DISPLAY`/`$WAYLAND_DISPLAY`), and otherwise fail fast with exit code `2` instructing the user to run `pop3-to-gmail auth`.
2. **In-RAM `access_token` Renewal & Rotation Safety**:
   - `GmailClient` loads `refresh_token` once from `<state_dir>/refresh_token` and keeps/renews 1-hour `access_token`s strictly in RAM. If Google ever issues a replacement `refresh_token` during refresh, `save_refresh_token` atomically updates `<state_dir>/refresh_token`.
   - Revoked/expired `refresh_token` (`RefreshError` / HTTP `401` / `403`) raises `GmailAuthError` (exit code `2`) with instructions to re-run `pop3-to-gmail auth`.
3. **POP3 `QUIT` Commit Guarantee & Batching**:
   - Each batch (up to `batch_size`, default `100`) runs inside `try ... finally: client.commit_and_close()`. If message `k` fails transiently after messages `1..k-1` succeeded, `QUIT` still runs so `1..k-1` are expunged on POP3. Multi-batch backlogs repeat until drained or no further messages can be deleted.
4. **Malformed `Date:` Header Fallback**:
   - If `messages.import(internalDateSource="dateHeader")` fails with HTTP `400`, `GmailClient` retries once with `internalDateSource="receivedTime"`.
5. **Oversized & Permanently Rejected Messages**:
   - Messages with `size_bytes > max_message_size_bytes` skip `RETR` and `DELE`; messages permanently rejected with `4xx` skip `DELE`, ensuring zero mail loss while continuing to process subsequent messages.
6. **Transient Retries, Account Isolation & Clean Shutdown**:
   - HTTP `429`/`5xx` and socket timeouts retry with exponential backoff up to `max_retries`.
   - Failure on one POP3 server never blocks other configured POP3 accounts.
   - `SIGINT`/`SIGTERM` wakes idle sleeps immediately or finishes the single in-flight message (`import` + `DELE` + `QUIT`) before exiting `0`.
7. **Secret Redaction**:
   - `repr=False` on secret dataclass fields and a log filter in `cli.py` redact `client_secret`, `refresh_token`, and POP3 `password`s from all log output.

---

## 5. Testing Strategy

All test suites will be written first in Stage 3 (TDD) and executed in Podman via `scripts/podman-run-dev.sh pop3-to-gmail-dev pytest`:

1. **Unit Tests**:
   - `tests/unit/test_config.py`: TOML parsing, inline vs `*_env` credential resolution, and all 4 `state_dir` resolution tiers (explicit `state_dir` -> `POP3_TO_GMAIL_STATE_DIR` -> container marker `/run/.containerenv` / `/.dockerenv` -> `$XDG_STATE_HOME` / `~/.local/state/pop3-to-gmail`).
   - `tests/unit/test_pop3_client.py`: `ssl`, `starttls` (`stls()` before login), and `none` modes; `LIST`, `RETR` (`\r\n` reconstruction), `DELE`, and `commit_and_close` (`QUIT`).
   - `tests/unit/test_gmail_client.py`: Atomic `save_refresh_token` (`0700`/`0600`) & `load_refresh_token`, in-RAM `access_token` renewal without unnecessary disk writes, persistence when `refresh_token` rotates, `import_` media upload with `["INBOX", "UNREAD"]`, `dateHeader` -> `receivedTime` fallback on HTTP 400, `429`/`503` retries, `401`/`403`/`RefreshError` -> `GmailAuthError`, and `run_oauth_flow` (local server & `--no-browser`).
   - `tests/unit/test_sync_and_cli.py`: Batching (`batch_size`), partial-batch `QUIT` guarantee, oversize/4xx non-deletion, `--dry-run`, `--account`, daemon scheduling & `stop_event` shutdown, first-run interactive auto-auth vs non-interactive exit `2`, CLI exit codes (`0`, `1`, `2`), and log secret redaction.
2. **Integration & Edge Case Tests**:
   - `tests/integration/test_end_to_end.py`: Real local loopback POP3 / POP3S / STARTTLS TCP server (RFC 1939 dot-stuffing, transactional `DELE` rollback on drop vs expunge on `QUIT`) paired with mocked Gmail HTTP transport + temporary `state_dir` verifying initial `auth` saving `<state_dir>/refresh_token`, subsequent unattended `sync` runs, malformed-`Date` fallback, unwritable `state_dir` error handling, and TLS verification errors.
