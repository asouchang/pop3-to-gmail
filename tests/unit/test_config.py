"""Unit tests for TOML configuration loading, env secret resolution, and state_dir defaults."""

from __future__ import annotations

from pathlib import Path

import pytest

from pop3_to_gmail.config import ConfigError, load_config, resolve_config_path
from pop3_to_gmail.models import TlsMode


def _write_toml(tmp_path: Path, content: str) -> Path:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def test_load_minimal_inline_config_host_xdg_default(tmp_path: Path) -> None:
    cfg_path = _write_toml(
        tmp_path,
        """
[gmail]
client_id = "cid-123"
client_secret = "csecret-xyz"

[[pop3_accounts]]
name = "isp"
host = "pop.isp.test"
username = "alice"
password = "pop-secret-password"
""",
    )
    fake_home = tmp_path / "home"
    env = {"HOME": str(fake_home)}

    cfg = load_config(cfg_path, env=env, container_markers=())

    assert cfg.gmail.client_id == "cid-123"
    assert cfg.gmail.client_secret == "csecret-xyz"
    assert cfg.gmail.user_id == "me"
    assert cfg.gmail.max_message_size_bytes == 50 * 1024 * 1024
    assert cfg.poll_interval_seconds == 300
    assert cfg.log_level == "INFO"
    assert cfg.state_dir == fake_home / ".local" / "state" / "pop3-to-gmail"
    assert (
        cfg.refresh_token_path == fake_home / ".local" / "state" / "pop3-to-gmail" / "refresh_token"
    )

    assert len(cfg.pop3_accounts) == 1
    acct = cfg.pop3_accounts[0]
    assert acct.name == "isp"
    assert acct.port == 995
    assert acct.tls_mode is TlsMode.SSL
    assert acct.verify_tls is True
    assert acct.enabled is True
    assert acct.batch_size == 100
    assert acct.password == "pop-secret-password"

    # Secrets must never leak in repr()
    assert "csecret-xyz" not in repr(cfg)
    assert "pop-secret-password" not in repr(cfg)


def test_state_dir_precedence_tiers(tmp_path: Path) -> None:
    base_toml = """
[gmail]
client_id = "cid"
client_secret = "sec"

[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password = "p"
"""
    cfg_path = _write_toml(tmp_path, base_toml)
    container_marker = tmp_path / ".containerenv"
    container_marker.write_text("", encoding="utf-8")

    # Tier 4: XDG_STATE_HOME when outside container
    cfg_xdg = load_config(
        cfg_path,
        env={"XDG_STATE_HOME": str(tmp_path / "xdg-state")},
        container_markers=(tmp_path / "nonexistent",),
    )
    assert cfg_xdg.state_dir == tmp_path / "xdg-state" / "pop3-to-gmail"

    # Tier 3: Container marker file exists -> /data
    cfg_container = load_config(
        cfg_path,
        env={"XDG_STATE_HOME": str(tmp_path / "xdg-state")},
        container_markers=(container_marker,),
    )
    assert cfg_container.state_dir == Path("/data")

    # Tier 2: POP3_TO_GMAIL_STATE_DIR env overrides container marker & XDG
    cfg_env = load_config(
        cfg_path,
        env={
            "POP3_TO_GMAIL_STATE_DIR": str(tmp_path / "env-state"),
            "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        },
        container_markers=(container_marker,),
    )
    assert cfg_env.state_dir == tmp_path / "env-state"

    # Tier 1: Explicit state_dir in config.toml overrides everything
    explicit_cfg_path = _write_toml(
        tmp_path,
        f'state_dir = "{tmp_path / "toml-state"}"\n' + base_toml,
    )
    cfg_explicit = load_config(
        explicit_cfg_path,
        env={"POP3_TO_GMAIL_STATE_DIR": str(tmp_path / "env-state")},
        container_markers=(container_marker,),
    )
    assert cfg_explicit.state_dir == tmp_path / "toml-state"


def test_env_credential_resolution_and_default_ports(tmp_path: Path) -> None:
    cfg_path = _write_toml(
        tmp_path,
        """
log_level = "debug"
poll_interval_seconds = 120

[gmail]
client_id_env = "CUSTOM_CID"
client_secret_env = "CUSTOM_CSECRET"
user_id = "user@example.com"
max_message_size_bytes = 1048576
request_timeout_seconds = 45
max_retries = 5

[[pop3_accounts]]
name = "starttls-acct"
host = "mail.example.org"
tls_mode = "starttls"
username = "bob"
password_env = "BOB_PASS"
poll_interval_seconds = 60
batch_size = 25

[[pop3_accounts]]
name = "plain-acct"
enabled = false
host = "127.0.0.1"
tls_mode = "none"
verify_tls = false
username = "local"
password = "inline-local-pass"
""",
    )
    env = {
        "HOME": str(tmp_path),
        "CUSTOM_CID": "env-cid-999",
        "CUSTOM_CSECRET": "env-csecret-999",
        "BOB_PASS": " secret-with-spaces ",
    }
    cfg = load_config(cfg_path, env=env, container_markers=())

    assert cfg.log_level == "DEBUG"
    assert cfg.poll_interval_seconds == 120
    assert cfg.gmail.client_id == "env-cid-999"
    assert cfg.gmail.client_secret == "env-csecret-999"
    assert cfg.gmail.user_id == "user@example.com"
    assert cfg.gmail.max_retries == 5

    acct1, acct2 = cfg.pop3_accounts
    assert acct1.tls_mode is TlsMode.STARTTLS
    assert acct1.port == 110
    assert acct1.password == " secret-with-spaces "
    assert acct1.poll_interval_seconds == 60
    assert acct1.batch_size == 25

    assert acct2.tls_mode is TlsMode.NONE
    assert acct2.port == 110
    assert acct2.enabled is False


def test_gmail_standard_env_fallback_when_omitted_in_toml(tmp_path: Path) -> None:
    cfg_path = _write_toml(
        tmp_path,
        """
[gmail]

[[pop3_accounts]]
name = "isp"
host = "pop.isp.test"
username = "alice"
password = "pw"
""",
    )
    cfg = load_config(
        cfg_path,
        env={
            "HOME": str(tmp_path),
            "GMAIL_CLIENT_ID": "std-cid",
            "GMAIL_CLIENT_SECRET": "std-sec",
        },
        container_markers=(),
    )
    assert cfg.gmail.client_id == "std-cid"
    assert cfg.gmail.client_secret == "std-sec"


@pytest.mark.parametrize(
    ("toml_body", "env", "expected_match"),
    [
        # Both inline and _env specified for POP3 password
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password = "p1"
password_env = "P_ENV"
""",
            {"P_ENV": "p2"},
            "password",
        ),
        # Neither password nor password_env specified
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
""",
            {},
            "password",
        ),
        # Missing referenced env variable
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password_env = "MISSING_ENV"
""",
            {},
            "MISSING_ENV",
        ),
        # Both client_secret and client_secret_env set
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
client_secret_env = "SEC_ENV"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password = "p"
""",
            {"SEC_ENV": "s2"},
            "client_secret",
        ),
        # Forbidden refresh_token in [gmail] config
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
refresh_token = "should-not-be-in-config"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password = "p"
""",
            {},
            "refresh_token",
        ),
        # Duplicate POP3 account names
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "dup"
host = "h1"
username = "u1"
password = "p1"
[[pop3_accounts]]
name = "dup"
host = "h2"
username = "u2"
password = "p2"
""",
            {},
            "dup",
        ),
        # Invalid poll_interval_seconds (< 10)
        (
            """
poll_interval_seconds = 5
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
username = "u"
password = "p"
""",
            {},
            "poll_interval_seconds",
        ),
        # Invalid port
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
port = 70000
username = "u"
password = "p"
""",
            {},
            "port",
        ),
        # Invalid batch_size
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
[[pop3_accounts]]
name = "a"
host = "h"
batch_size = 0
username = "u"
password = "p"
""",
            {},
            "batch_size",
        ),
        # Empty pop3_accounts
        (
            """
[gmail]
client_id = "cid"
client_secret = "sec"
""",
            {},
            "pop3_accounts",
        ),
    ],
)
def test_config_validation_errors(
    tmp_path: Path,
    toml_body: str,
    env: dict[str, str],
    expected_match: str,
) -> None:
    cfg_path = _write_toml(tmp_path, toml_body)
    merged_env = {"HOME": str(tmp_path), **env}
    with pytest.raises(ConfigError, match=expected_match):
        load_config(cfg_path, env=merged_env, container_markers=())


def test_missing_or_malformed_config_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(
            tmp_path / "does_not_exist.toml", env={"HOME": str(tmp_path)}, container_markers=()
        )

    bad_toml = _write_toml(tmp_path, "this is = [not valid toml")
    with pytest.raises(ConfigError):
        load_config(bad_toml, env={"HOME": str(tmp_path)}, container_markers=())


def test_resolve_config_path_precedence_tiers(tmp_path: Path) -> None:
    marker = tmp_path / ".containerenv"
    marker.write_text("", encoding="utf-8")
    fake_home = tmp_path / "home"

    # Tier 4a: Default ~/.config/pop3-to-gmail/config.toml outside container
    assert (
        resolve_config_path(None, env={"HOME": str(fake_home)}, container_markers=())
        == fake_home / ".config" / "pop3-to-gmail" / "config.toml"
    )

    # Tier 4b: XDG_CONFIG_HOME outside container
    assert (
        resolve_config_path(
            None,
            env={"HOME": str(fake_home), "XDG_CONFIG_HOME": str(tmp_path / "xdg-cfg")},
            container_markers=(),
        )
        == tmp_path / "xdg-cfg" / "pop3-to-gmail" / "config.toml"
    )

    # Tier 3: Container marker -> /config.toml
    assert resolve_config_path(
        None,
        env={"XDG_CONFIG_HOME": str(tmp_path / "xdg-cfg")},
        container_markers=(marker,),
    ) == Path("/config.toml")

    # Tier 2: POP3_TO_GMAIL_CONFIG env overrides container & XDG
    assert (
        resolve_config_path(
            None,
            env={"POP3_TO_GMAIL_CONFIG": str(tmp_path / "env.toml")},
            container_markers=(marker,),
        )
        == tmp_path / "env.toml"
    )

    # Tier 1: Explicit --config path wins over everything
    assert (
        resolve_config_path(
            str(tmp_path / "cli.toml"),
            env={"POP3_TO_GMAIL_CONFIG": str(tmp_path / "env.toml")},
            container_markers=(marker,),
        )
        == tmp_path / "cli.toml"
    )
