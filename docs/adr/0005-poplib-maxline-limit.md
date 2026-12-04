# ADR-0005: Raise `poplib._MAXLINE` to 1 MiB for Real-World Email Lines

- **Status**: Accepted
- **Date**: 2026-12-04
- **Deciders**: User & Agent

## Context
Python's standard library `poplib` enforces a module-level line-length cap of `poplib._MAXLINE = 2048` bytes (introduced for CVE-2013-1752) inside `POP3._getline()`. While RFC 5322 Section 2.1.1 specifies a 998-octet line limit, real-world emails routinely contain unwrapped HTML bodies, inline CSS/JSON payloads, long tracking URLs, or unsplit base64 chunks exceeding 2,048 bytes on a single line.

When `Pop3Client.retrieve_message()` encounters such a message, `poplib` raises `poplib.error_proto('line too long')`, which aborts the active POP3 session without deleting the message. Because `pop3-to-gmail` is stateless and leaves failed messages on the POP3 server to prevent mail loss, a single >2,048-byte line at the front of a mailbox permanently blocks subsequent messages in that account on every poll cycle.

## Decision
Following the battle-tested approach used by `getmail6` (`getmailcore/_retrieverbases.py`), we will set `poplib._MAXLINE = 1 << 20` (`1_048_576` bytes / 1 MiB) at module import time in `pop3_to_gmail.pop3_client` (exposed via a named constant `POP3_MAXLINE = 1 << 20`).

## Alternatives Considered
- **Option A: Set `poplib._MAXLINE = 1 << 20` globally at module import (Chosen, same as `getmail6`)**: One-line configuration covering `POP3`, `POP3_SSL`, and `STARTTLS` uniformly with zero stdlib method duplication, while still bounding per-line socket buffer reads to 1 MiB.
- **Option B: Subclass `poplib.POP3` and `poplib.POP3_SSL` to override `_getline()`**: Avoids mutating a module-level private attribute, but duplicates private stdlib CRLF/CR/LF framing logic across two classes (`POP3` and `POP3_SSL`), creating higher maintenance risk across Python versions.
- **Option C: Leave `poplib._MAXLINE` at 2,048 bytes and skip `line too long` messages**: Prevents head-of-line blocking for later emails, but fails to import legitimate real-world HTML newsletters and transactional emails that Gmail accepts without issue.

## Consequences
- **Positive**: Real-world emails with long lines (up to 1 MiB per line) retrieve and import cleanly without head-of-line mailbox stalls; per-line `readline(_MAXLINE + 1)` memory allocation remains bounded at ~1 MiB against pathological/malicious POP3 servers.
- **Negative / Trade-offs**: Relies on CPython's private `poplib._MAXLINE` attribute (mitigated by unit and real-socket integration tests that will immediately catch any upstream `poplib` behavior change across Python upgrades).
