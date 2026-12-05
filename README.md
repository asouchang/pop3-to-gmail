# pop3-to-gmail

A lightweight, stateless replacement for Gmail's deprecated **Check mail from other accounts (POP3 fetcher)** feature.

`pop3-to-gmail` retrieves raw RFC 5322 messages from one or more POP3 servers, imports them into a Gmail account via the Gmail API (`users.messages.import`—preserving original headers and `Date:`, and subject to Gmail's standard delivery scanning and classification), and deletes each message from the POP3 server strictly after Gmail confirms import.

### Project Notes
- **Built for Personal Use**: Created to solve a personal need after Gmail retired its built-in POP3 fetcher, and shared as-is.
- **Agent-Built with Human Review**: Heavily developed using AI coding agents (following ADRs, design specs, and TDD), with human review only.
- **POP3 Only**: Strictly focused on fetching mail over POP3 (`SSL`, `STARTTLS`, or plaintext) into Gmail—there are no plans to support IMAP or other protocols. Features are intentionally minimal; if you need more features or another protocol, other projects will likely suit you better.
- **Gmail Filters & Spam Classification on Imported Mail**: Gmail does not reliably apply user filters to imported messages (some criteria, such as `From:`, may be ignored), and its spam classifier may treat imported mail differently from mail received over SMTP. Rely on your POP3 provider's spam filtering where possible.

---

## Architecture Overview

```mermaid
flowchart LR
    POP3["External POP3 / POP3S Servers"] -->|LIST + RETR| App["pop3-to-gmail (sync / daemon)"]
    App -->|messages.import| Gmail["Gmail API (INBOX + UNREAD)"]
    App -->|DELE + QUIT after import| POP3
    App <-->|Auto-saved refresh_token| State["Writable state_dir (XDG or /data)"]
```

### Key Properties
- **Stateless by Design (Except `refresh_token`)**: Designed to stay as simple as possible with no `UIDL` database or local message state to manage—only `<state_dir>/refresh_token` (`0600`) is persisted on disk, while short-lived 1-hour `access_token`s are fetched and renewed purely in RAM.
- **One Config File + Native XDG & Container Paths** (`--config` and `state_dir` both have sensible defaults):
  - **Outside container**: Config defaults to `$XDG_CONFIG_HOME/pop3-to-gmail/config.toml` (`~/.config/pop3-to-gmail/config.toml`); state defaults to `$XDG_STATE_HOME/pop3-to-gmail` (`~/.local/state/pop3-to-gmail`).
  - **Inside container**: Config defaults to `/config.toml`; state defaults to `/data` (`VOLUME ["/data"]`).
  - **Custom**: Override via `--config <path>` / `POP3_TO_GMAIL_CONFIG` and `state_dir = "..."` / `POP3_TO_GMAIL_STATE_DIR`.
- **Zero-Data-Loss POP3 Semantics**: `DELE` is issued only after Gmail confirms import; `QUIT` runs in batched sessions and `finally` blocks so already-imported messages are expunged while failed/oversized messages stay untouched on the POP3 server.
- **Least-Privilege OAuth Scope**: Uses only `https://www.googleapis.com/auth/gmail.insert` (cannot read or delete existing Gmail messages).

---

## 1. One-Time Google Cloud OAuth Setup (Avoiding 7-Day Token Expiry)

1. Open the [Google Cloud Console](https://console.cloud.google.com/), create or select a project, and enable the **Gmail API**.
2. Go to **Google Auth Platform / OAuth consent screen**:
   - **Personal `@gmail.com` accounts**: Choose **External** and click **Publish App** so status is **"In production"**. *(Leaving an app in "Testing" expires refresh tokens every 7 days. You do **not** need to submit for Google verification for personal use—just click **Advanced -> Go to \<App\> (unsafe)** once during initial login.)*
   - **Google Workspace accounts**: Choose **Internal**.
3. Go to **Credentials -> Create Credentials -> OAuth client ID**, select **Desktop app**, and copy your **Client ID** and **Client secret**.

---

## 2. Configuration

Copy [config.example.toml](config.example.toml) to `config.toml` and fill in your Gmail client credentials and POP3 server(s) (`chmod 600 config.toml` recommended when storing secrets inline):

```toml
log_level = "INFO"
poll_interval_seconds = 300

[gmail]
client_id = "123456789-example.apps.googleusercontent.com"
client_secret = "GOCSPX-your-client-secret"   # Alternative: client_secret_env = "GMAIL_CLIENT_SECRET"

[[pop3_accounts]]
name = "isp"
host = "pop.isp.example.com"
tls_mode = "ssl"                              # "ssl" (995) | "starttls" (110) | "none" (110)
username = "alice@isp.example.com"
password = "your-pop3-password"               # Alternative: password_env = "ISP_POP3_PASSWORD"
```

---

## 3. Running with Podman

### Using `podman compose`
```bash
cp config.example.toml config.toml   # edit Gmail & POP3 settings
podman compose run --rm pop3-to-gmail auth
podman compose up -d
```

### Using standalone `podman run`
```bash
mkdir -p data
# 1. One-time auth (saves ./data/refresh_token automatically):
podman run --rm -it --userns=keep-id \
  -v ./config.toml:/config.toml:ro,Z \
  -v ./data:/data:Z \
  ghcr.io/asouchang/pop3-to-gmail:latest auth

# 2. Run the background daemon (default CMD is `daemon`):
podman run -d --name pop3-to-gmail --restart=always --userns=keep-id \
  -v ./config.toml:/config.toml:ro,Z \
  -v ./data:/data:Z \
  ghcr.io/asouchang/pop3-to-gmail:latest
```

*(For external cron / systemd timer triggers, replace `daemon` with `sync`.)*

---

## 4. Running Directly on Host (Outside Container)

```bash
pip install .
mkdir -p ~/.config/pop3-to-gmail
cp config.example.toml ~/.config/pop3-to-gmail/config.toml

# 1. One-time OAuth setup (saves ~/.local/state/pop3-to-gmail/refresh_token):
pop3-to-gmail auth

# 2. Dry-run connectivity check:
pop3-to-gmail sync --dry-run

# 3. One-shot sync (e.g. via cron/systemd timer) or continuous daemon:
pop3-to-gmail sync
pop3-to-gmail daemon
```

---

## 5. Development & Testing

All tests, linting, and type checks run inside Podman via [docker/Dockerfile.dev](docker/Dockerfile.dev):

```bash
podman build -t pop3-to-gmail-dev -f docker/Dockerfile.dev .
scripts/podman-run-dev.sh pop3-to-gmail-dev pytest
scripts/podman-run-dev.sh pop3-to-gmail-dev ruff check src tests
scripts/podman-run-dev.sh pop3-to-gmail-dev mypy src tests
```

Design documentation and Architecture Decision Records live in [docs/design/pop3-to-gmail.md](docs/design/pop3-to-gmail.md) and [docs/adr/](docs/adr/).
