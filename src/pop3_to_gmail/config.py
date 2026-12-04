"""Stdlib TOML configuration loader, env credential resolver, and XDG/container state_dir logic."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pop3_to_gmail.models import AppConfig, GmailConfig, Pop3AccountConfig, TlsMode

CONTAINER_MARKER_PATHS: tuple[Path, ...] = (
    Path("/run/.containerenv"),
    Path("/.dockerenv"),
)

_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_TOP_LEVEL_KEYS = frozenset(
    {"log_level", "poll_interval_seconds", "state_dir", "gmail", "pop3_accounts"}
)
_GMAIL_KEYS = frozenset(
    {
        "user_id",
        "client_id",
        "client_id_env",
        "client_secret",
        "client_secret_env",
        "max_message_size_bytes",
        "request_timeout_seconds",
        "max_retries",
    }
)
_POP3_KEYS = frozenset(
    {
        "name",
        "enabled",
        "host",
        "port",
        "tls_mode",
        "verify_tls",
        "username",
        "password",
        "password_env",
        "timeout_seconds",
        "poll_interval_seconds",
        "batch_size",
    }
)


class ConfigError(Exception):
    """Raised when configuration or secret resolution is invalid."""


def _require_int(value: Any, field_name: str, *, minimum: int, maximum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{field_name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{field_name} must be {bound}, got {value}")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a boolean")
    return value


def _require_non_empty_str(value: Any, field_name: str, *, strip: bool = True) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{field_name} must be a string")
    result = value.strip() if strip else value
    if not result:
        raise ConfigError(f"{field_name} must not be empty")
    return result


def _expand_path(raw: str, env_map: Mapping[str, str]) -> Path:
    if raw == "~" or raw.startswith("~/"):
        home = env_map.get("HOME", "").strip()
        if home:
            suffix = raw[2:] if raw.startswith("~/") else ""
            return Path(home) / suffix if suffix else Path(home)
    return Path(raw).expanduser()


def resolve_config_path(
    cli_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    container_markers: Sequence[Path] | None = None,
) -> Path:
    """Resolves config.toml path: --config -> POP3_TO_GMAIL_CONFIG -> /config.toml -> XDG."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    markers: Sequence[Path] = (
        CONTAINER_MARKER_PATHS if container_markers is None else container_markers
    )

    if cli_path is not None:
        raw_cli = str(cli_path).strip()
        if not raw_cli:
            raise ConfigError("--config path must not be empty")
        return _expand_path(raw_cli, env_map)

    env_cfg = env_map.get("POP3_TO_GMAIL_CONFIG", "").strip()
    if env_cfg:
        return _expand_path(env_cfg, env_map)

    if any(marker.exists() for marker in markers):
        return Path("/config.toml")

    xdg_cfg = env_map.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        return _expand_path(xdg_cfg, env_map) / "pop3-to-gmail" / "config.toml"

    return _expand_path("~/.config/pop3-to-gmail/config.toml", env_map)


def _resolve_state_dir(
    raw_toml: Mapping[str, Any],
    env_map: Mapping[str, str],
    markers: Sequence[Path],
) -> Path:
    if "state_dir" in raw_toml:
        explicit = _require_non_empty_str(raw_toml["state_dir"], "state_dir")
        return _expand_path(explicit, env_map)

    env_state_dir = env_map.get("POP3_TO_GMAIL_STATE_DIR", "").strip()
    if env_state_dir:
        return _expand_path(env_state_dir, env_map)

    if any(marker.exists() for marker in markers):
        return Path("/data")

    xdg_state = env_map.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return _expand_path(xdg_state, env_map) / "pop3-to-gmail"

    return _expand_path("~/.local/state/pop3-to-gmail", env_map)


def _resolve_value_or_env(
    table: Mapping[str, Any],
    field_name: str,
    env_map: Mapping[str, str],
    *,
    section: str,
    fallback_env: str | None = None,
    preserve_whitespace: bool = False,
) -> str:
    env_key_field = f"{field_name}_env"
    has_inline = field_name in table
    has_env_ref = env_key_field in table

    if has_inline and has_env_ref:
        raise ConfigError(
            f"{section}: specify either '{field_name}' or '{env_key_field}', not both"
        )

    if has_inline:
        return _require_non_empty_str(
            table[field_name],
            f"{section}.{field_name}",
            strip=not preserve_whitespace,
        )

    if has_env_ref:
        env_var_name = _require_non_empty_str(table[env_key_field], f"{section}.{env_key_field}")
        if env_var_name not in env_map or not env_map[env_var_name]:
            raise ConfigError(
                f"{section}.{env_key_field} references missing or empty environment variable "
                f"{env_var_name!r}"
            )
        val = env_map[env_var_name]
        return val if preserve_whitespace else val.strip()

    if fallback_env is not None:
        fallback_val = env_map.get(fallback_env, "")
        cleaned = fallback_val if preserve_whitespace else fallback_val.strip()
        if cleaned:
            return cleaned

    raise ConfigError(f"{section}: missing required '{field_name}' (or '{env_key_field}')")


def load_config(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    container_markers: Sequence[Path] | None = None,
) -> AppConfig:
    env_map: Mapping[str, str] = os.environ if env is None else env
    markers: Sequence[Path] = (
        CONTAINER_MARKER_PATHS if container_markers is None else container_markers
    )
    cfg_path = resolve_config_path(path, env=env_map, container_markers=markers)

    try:
        with cfg_path.open("rb") as fp:
            raw = tomllib.load(fp)
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {cfg_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {cfg_path}: {exc}") from exc

    unknown_top = set(raw) - _TOP_LEVEL_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown top-level config keys: {sorted(unknown_top)}")

    log_level = _require_non_empty_str(raw.get("log_level", "INFO"), "log_level").upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise ConfigError(
            f"Invalid log_level {log_level!r}; expected one of {sorted(_VALID_LOG_LEVELS)}"
        )

    poll_interval_seconds = _require_int(
        raw.get("poll_interval_seconds", 300),
        "poll_interval_seconds",
        minimum=10,
    )
    state_dir = _resolve_state_dir(raw, env_map, markers)

    gmail_raw = raw.get("gmail")
    if not isinstance(gmail_raw, dict):
        raise ConfigError("Missing required [gmail] table")

    if any(k.startswith("refresh_token") for k in gmail_raw):
        raise ConfigError(
            "[gmail]: refresh_token must not be placed in config; "
            "it is saved automatically inside state_dir"
        )

    unknown_gmail = set(gmail_raw) - _GMAIL_KEYS
    if unknown_gmail:
        raise ConfigError(f"Unknown [gmail] config keys: {sorted(unknown_gmail)}")

    client_id = _resolve_value_or_env(
        gmail_raw,
        "client_id",
        env_map,
        section="gmail",
        fallback_env="GMAIL_CLIENT_ID",
    )
    client_secret = _resolve_value_or_env(
        gmail_raw,
        "client_secret",
        env_map,
        section="gmail",
        fallback_env="GMAIL_CLIENT_SECRET",
    )
    user_id = _require_non_empty_str(gmail_raw.get("user_id", "me"), "gmail.user_id")
    max_message_size_bytes = _require_int(
        gmail_raw.get("max_message_size_bytes", 50 * 1024 * 1024),
        "gmail.max_message_size_bytes",
        minimum=1,
    )
    request_timeout_seconds = _require_int(
        gmail_raw.get("request_timeout_seconds", 60),
        "gmail.request_timeout_seconds",
        minimum=1,
    )
    max_retries = _require_int(
        gmail_raw.get("max_retries", 3),
        "gmail.max_retries",
        minimum=0,
    )

    gmail_cfg = GmailConfig(
        client_id=client_id,
        client_secret=client_secret,
        user_id=user_id,
        max_message_size_bytes=max_message_size_bytes,
        request_timeout_seconds=request_timeout_seconds,
        max_retries=max_retries,
    )

    accounts_raw = raw.get("pop3_accounts")
    if not isinstance(accounts_raw, list) or not accounts_raw:
        raise ConfigError("At least one [[pop3_accounts]] entry is required")

    seen_names: set[str] = set()
    accounts: list[Pop3AccountConfig] = []

    for idx, acct_raw in enumerate(accounts_raw):
        if not isinstance(acct_raw, dict):
            raise ConfigError(f"pop3_accounts[{idx}] must be a TOML table")

        unknown_acct = set(acct_raw) - _POP3_KEYS
        if unknown_acct:
            raise ConfigError(f"Unknown keys in pop3_accounts[{idx}]: {sorted(unknown_acct)}")

        name = _require_non_empty_str(acct_raw.get("name"), f"pop3_accounts[{idx}].name")
        if name in seen_names:
            raise ConfigError(f"Duplicate POP3 account name: {name!r}")
        seen_names.add(name)

        section = f"pop3_accounts[{name!r}]"
        host = _require_non_empty_str(acct_raw.get("host"), f"{section}.host")
        username = _require_non_empty_str(acct_raw.get("username"), f"{section}.username")
        password = _resolve_value_or_env(
            acct_raw,
            "password",
            env_map,
            section=section,
            preserve_whitespace=True,
        )

        raw_tls = _require_non_empty_str(
            acct_raw.get("tls_mode", "ssl"), f"{section}.tls_mode"
        ).lower()
        try:
            tls_mode = TlsMode(raw_tls)
        except ValueError as exc:
            raise ConfigError(
                f"{section}.tls_mode must be 'ssl', 'starttls', or 'none', got {raw_tls!r}"
            ) from exc

        default_port = 995 if tls_mode is TlsMode.SSL else 110
        port = _require_int(
            acct_raw.get("port", default_port),
            f"{section}.port",
            minimum=1,
            maximum=65535,
        )
        verify_tls = _require_bool(acct_raw.get("verify_tls", True), f"{section}.verify_tls")
        enabled = _require_bool(acct_raw.get("enabled", True), f"{section}.enabled")
        timeout_seconds = _require_int(
            acct_raw.get("timeout_seconds", 30),
            f"{section}.timeout_seconds",
            minimum=1,
        )
        acct_poll: int | None = None
        if "poll_interval_seconds" in acct_raw:
            acct_poll = _require_int(
                acct_raw["poll_interval_seconds"],
                f"{section}.poll_interval_seconds",
                minimum=10,
            )
        batch_size = _require_int(
            acct_raw.get("batch_size", 100),
            f"{section}.batch_size",
            minimum=1,
        )

        accounts.append(
            Pop3AccountConfig(
                name=name,
                host=host,
                username=username,
                password=password,
                port=port,
                tls_mode=tls_mode,
                verify_tls=verify_tls,
                enabled=enabled,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=acct_poll,
                batch_size=batch_size,
            )
        )

    return AppConfig(
        gmail=gmail_cfg,
        pop3_accounts=tuple(accounts),
        state_dir=state_dir,
        poll_interval_seconds=poll_interval_seconds,
        log_level=log_level,
    )
