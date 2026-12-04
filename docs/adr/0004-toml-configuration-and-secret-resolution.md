# ADR-0004: Single TOML Configuration with Inline or Environment Credentials

- **Status**: Accepted
- **Date**: 2026-12-03
- **Deciders**: User & Agent

## Context
With `refresh_token` managed automatically inside `state_dir`, the remaining configuration consists only of static application settings, Gmail OAuth client credentials (`client_id`, `client_secret`), and POP3 server accounts (`host`, `username`, `password`). Supporting multiple external secret-file indirections (`*_file`) adds unnecessary configuration clutter when users only need a single config file with optional environment variable overrides.

## Decision
We will use a single **TOML** configuration file (parsed via Python's stdlib `tomllib`) with standard platform path defaults when `--config` is omitted (`POP3_TO_GMAIL_CONFIG` env -> `/config.toml` inside containers -> `$XDG_CONFIG_HOME/pop3-to-gmail/config.toml` / `~/.config/pop3-to-gmail/config.toml` on host), where static credentials (`gmail.client_id`, `gmail.client_secret`, and `pop3_accounts[].password`) can be provided either:
1. **Directly in `config.toml`** (`client_id = "..."`, `client_secret = "..."`, `password = "..."`), OR
2. **From environment variables** (`client_id_env = "..."`, `client_secret_env = "..."`, `password_env = "..."`, with `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET` also checked automatically when `[gmail]` omits inline values).

Inline and `*_env` keys for the same field remain mutually exclusive so there is never ambiguity about which value is active.

## Alternatives Considered
- **Option A: Single TOML config with inline or env values (Chosen)**: Zero third-party parser dependencies; everything needed to run is just `config.toml` (+ optional env vars) and the writable `state_dir`.
- **Option B: Separate `*_file` secret-file indirections and YAML support**: More knobs to configure and validate without meaningfully simplifying deployment.

## Consequences
- **Positive**: Clean, minimal schema; works identically for local host execution and `podman run -e ... -v ./config.toml:/config/config.toml:ro,Z -v ./data:/data:Z`.
- **Negative / Trade-offs**: Operators putting plaintext passwords directly inside `config.toml` should restrict file permissions (`0600`) or use `*_env` variables instead.
