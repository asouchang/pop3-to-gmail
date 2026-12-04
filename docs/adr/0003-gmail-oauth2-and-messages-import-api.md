# ADR-0003: Auto-Persisted OAuth 2.0 `refresh_token` and `messages.import` Delivery

- **Status**: Accepted
- **Date**: 2026-12-03
- **Deciders**: User & Agent

## Context
Users should not have to manually copy, paste, or manage `refresh_token` strings inside configuration files. At the same time, deployment both outside containers (standard Linux CLI/systemd) and inside containers (Podman/Docker) should work out of the box with just a config file and a writable state directory, while keeping short-lived 1-hour `access_token` renewals automatic in RAM.

## Decision
1. **Automatic `refresh_token` Persistence in Configurable Writable State Directory**:
   - Remove `refresh_token` from `config.toml` completely.
   - Store and load the `refresh_token` automatically at `<state_dir>/refresh_token` (created with `0700` directory / `0600` file permissions).
   - Resolve `state_dir` using standard platform conventions when not explicitly overridden:
     1. Explicit `state_dir` in `config.toml` or `POP3_TO_GMAIL_STATE_DIR` environment variable.
     2. **Container default**: `/data` (declared via `VOLUME ["/data"]` and `ENV POP3_TO_GMAIL_STATE_DIR=/data` in the container image, plus `/run/.containerenv` / `/.dockerenv` auto-detection).
     3. **Host default (outside container)**: Standard XDG State Directory `$XDG_STATE_HOME/pop3-to-gmail` (defaulting to `~/.local/state/pop3-to-gmail`).
   - On initial setup (`pop3-to-gmail auth`, or automatically at startup of `sync`/`daemon` if `<state_dir>/refresh_token` is missing and an interactive TTY is attached), run the OAuth 2.0 consent flow (`https://www.googleapis.com/auth/gmail.insert` scope) and automatically save the `refresh_token` to `<state_dir>/refresh_token`.
   - At runtime, load `refresh_token` from `<state_dir>/refresh_token` once and renew short-lived 1-hour `access_token`s **automatically in RAM** (persisting back to `<state_dir>/refresh_token` only if Google ever rotates the `refresh_token` itself).
2. **Gmail `users.messages.import` Delivery**:
   - Upload raw RFC 5322 bytes via `users.messages.import` (`import_` in `google-api-python-client`) using `MediaIoBaseUpload` (`mimetype="message/rfc822"`) with `body={"labelIds": ["INBOX", "UNREAD"]}` and `internalDateSource="dateHeader"` (falling back to `"receivedTime"` on HTTP 400 malformed/missing `Date` headers).

## Alternatives Considered
- **Option A: Auto-saved `<state_dir>/refresh_token` with XDG + `/data` container defaults (Chosen)**: Zero manual token copying; requires only a config file and a writable folder; idiomatic on both Linux hosts (XDG) and Podman/Docker (`/data` volume).
- **Option B: Manual `refresh_token` in config / `podman secret`**: Forces operator to copy/paste tokens from stdout into secret stores during setup.
- **Option C: Gmail IMAP `APPEND` with App Password**: Avoids OAuth, but skips Gmail spam scanning and user filter evaluation.

## Consequences
- **Positive**: Simplest possible user workflow—configure `config.toml`, authorize once, and `refresh_token` is saved and reused automatically forever; works naturally on bare-metal Linux (XDG) and Podman (`-v ./data:/data:Z`).
- **Negative / Trade-offs**: Requires a writable `state_dir` (`~/.local/state/pop3-to-gmail` on host or mounted `/data` volume in containers) to persist the `refresh_token`.
