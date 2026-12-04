# Design Specification: POP3 Long-Line Handling (`poplib._MAXLINE` Override)

- **Status**: Approved
- **Date**: 2026-12-04
- **Related ADRs**:
  - [ADR-0002: Stateless POP3 Synchronization via Delete-After-Import](../adr/0002-stateless-pop3-delete-after-import.md)
  - [ADR-0005: Raise `poplib._MAXLINE` to 1 MiB for Real-World Email Lines](../adr/0005-poplib-maxline-limit.md)

---

## 1. Objective & Scope

### 1.1 Objective
Prevent `poplib.error_proto: line too long` failures and head-of-line POP3 sync stalls when retrieving real-world emails whose raw lines exceed Python's default 2,048-byte `poplib._MAXLINE` limit, adopting the same 1 MiB (`1 << 20`) module-level limit used by `getmail6`.

### 1.2 In Scope
- Defining `POP3_MAXLINE: Final[int] = 1 << 20` (1,048,576 bytes) in `src/pop3_to_gmail/pop3_client.py`.
- Applying `poplib._MAXLINE = POP3_MAXLINE` upon importing `pop3_to_gmail.pop3_client` so all `POP3`, `POP3_SSL`, and `STARTTLS` sessions accept lines up to 1 MiB.
- Preserving `Pop3Error` wrapping if a pathological server response or corrupt stream still exceeds `POP3_MAXLINE`.
- Updating architecture documentation in [docs/design/pop3-to-gmail.md](pop3-to-gmail.md) once implemented.

### 1.3 Out of Scope
- Custom user-facing `config.toml` knobs for line length (1 MiB is sufficient for RFC 5322 and real-world HTML/MIME mail without adding configuration surface).
- Replacing stdlib `poplib` with a custom socket parser.
- Stateful tracking/skipping of permanently malformed POP3 messages.

---

## 2. Architecture & Component Diagram

### 2.1 Module Initialization & `RETR` Line Framing Flow

```mermaid
sequenceDiagram
    participant App as pop3-to-gmail Startup
    participant Client as pop3_client.py
    participant Stdlib as stdlib poplib
    participant Server as POP3 Server

    App->>Client: import pop3_to_gmail.pop3_client
    Client->>Stdlib: Set poplib._MAXLINE = 1048576 (1 MiB)

    Note over Client,Server: During SyncEngine.sync_account()
    Client->>Stdlib: conn.retr(msg_num)
    loop Each line until "." terminator
        Server-->>Stdlib: Raw line + CRLF (up to 1 MiB)
        Stdlib->>Stdlib: _getline() reads readline(_MAXLINE + 1)
        alt len(line) <= 1 MiB
            Stdlib-->>Client: Strip CRLF & dot-unstuff line
        else len(line) > 1 MiB
            Stdlib-->>Client: Raise poplib.error_proto("line too long")
            Client-->>App: Raise Pop3Error (session aborts safely, prior DELEs QUIT-committed)
        end
    end
    Client-->>App: Reconstructed raw RFC 5322 bytes
```

---

## 3. Data Structures & Interfaces

### 3.1 Constants & Module-Level Configuration (`src/pop3_to_gmail/pop3_client.py`)

```python
from typing import Final, Protocol

# Python's stdlib poplib defaults _MAXLINE to 2048 bytes (CVE-2013-1752), which
# rejects real-world HTML/MIME emails with long unwrapped lines. Match getmail6
# by raising the per-line cap to 1 MiB while keeping readline() bounded.
POP3_MAXLINE: Final[int] = 1 << 20  # 1,048,576 bytes (1 MiB)
poplib._MAXLINE = POP3_MAXLINE  # type: ignore[attr-defined]
```

### 3.2 Interface Impact
- **Public CLI / `config.toml` / `models.py`**: No changes.
- **`Pop3Client` & `Pop3ClientProtocol`**: Method signatures (`connect`, `list_messages`, `retrieve_message`, `delete_message`, `commit_and_close`) remain unchanged.
- **Type Checking (`mypy`)**: Typeshed's `poplib` stub does not declare private `_MAXLINE`; `# type: ignore[attr-defined]` is scoped strictly to the single assignment line so `mypy src tests` remains clean without loosening project-wide mypy settings.

---

## 4. Error Handling & Edge Cases

1. **Unwrapped HTML / Long Base64 / Long Header Lines (2 KiB – 1 MiB)**:
   - `poplib.POP3._getline()` calls `self.file.readline(_MAXLINE + 1)` and checks `len(line) > _MAXLINE`. Note that `len(line)` includes the wire `\r\n` delimiter (up to 2 bytes) and any leading RFC 1939 byte-stuffed dot (1 byte), so payload lines up to `1_048_573` bytes (`~1 MiB`) succeed across plaintext `POP3`, `STARTTLS`, and `POP3_SSL`.
2. **Dot-Stuffed Long Lines**:
   - RFC 1939 byte-stuffing prepends an extra `.` on lines starting with `.`. `poplib.POP3._getlongresp()` runs `_getline()` first and then strips the leading `.`. With `_MAXLINE = 1 << 20`, a dot-stuffed long line (e.g., 16 KiB starting with `.`) is read intact and dot-unstuffed without truncation or corruption.
3. **Pathological / Malicious Server Sending > 1 MiB Without Line Break (CVE-2013-1752 Bound)**:
   - `self.file.readline(POP3_MAXLINE + 1)` reads at most `1,048,577` bytes from the buffered socket before `len(line) > _MAXLINE` triggers `poplib.error_proto('line too long')`.
   - `Pop3Client.retrieve_message()` (and `connect()` / `list_messages()`) already catches `poplib.error_proto` and raises `Pop3Error`.
   - `SyncEngine.sync_account()` catches `Pop3Error`, marks `aborted=True`, and executes `client.commit_and_close()` in its `finally` block (with `in_flight_exc` suppression if the broken POP3 stream also fails `QUIT`), preserving zero-data-loss semantics.
4. **Process-Wide Mutation**:
   - `poplib._MAXLINE` is process-global within `pop3-to-gmail`. Because `pop3-to-gmail` is a dedicated CLI/daemon application and all POP3 connections share the same security boundary, a process-wide 1 MiB line cap has no adverse side effects on other components.

---

## 5. Testing Strategy

In Stage 3 (TDD), the following tests will be written **before** modifying `src/pop3_to_gmail/pop3_client.py`:

1. **Unit Tests (`tests/unit/test_pop3_client.py`)**:
   - `test_poplib_maxline_configured_to_one_mib`: Verifies `POP3_MAXLINE == 1 << 20` and `poplib._MAXLINE == 1 << 20`.
   - `test_retrieve_message_wraps_line_too_long_proto_error`: Verifies that if `poplib` still raises `poplib.error_proto("line too long")` (e.g., >1 MiB line), `Pop3Client.retrieve_message()` raises `Pop3Error` with message context.
2. **End-to-End Integration Tests (`tests/integration/test_end_to_end.py`)**:
   - `test_end_to_end_long_unwrapped_html_and_dot_stuffed_lines`: Uses the real loopback `LocalPop3Server` (over TLS) to serve a message containing a ~64 KiB single unwrapped HTML line and a ~10 KiB dot-stuffed line (`b"." + b"x" * 10_000`), verifying that `SyncEngine` retrieves the exact byte-for-byte RFC 5322 payload through real `poplib` sockets, imports it into Gmail, and expunges it from POP3 (failing with `line too long` prior to the fix, passing after).
