"""Unit tests for SyncEngine, daemon scheduler, CLI contract, and log secret redaction."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from pop3_to_gmail.cli import SecretRedactionFilter, main
from pop3_to_gmail.gmail_client import (
    GmailAuthError,
    GmailPermanentImportError,
    GmailTransientError,
    load_refresh_token,
    save_refresh_token,
)
from pop3_to_gmail.models import (
    AppConfig,
    GmailConfig,
    Pop3AccountConfig,
    Pop3MessageInfo,
)
from pop3_to_gmail.pop3_client import Pop3Error
from pop3_to_gmail.sync import SyncEngine, run_daemon


def _acct(
    name: str = "isp", *, enabled: bool = True, batch_size: int = 100, poll: int | None = None
) -> Pop3AccountConfig:
    return Pop3AccountConfig(
        name=name,
        host=f"{name}.example.com",
        username="alice",
        password=f"pw-{name}",
        enabled=enabled,
        batch_size=batch_size,
        poll_interval_seconds=poll,
    )


def _app_cfg(
    tmp_path: Path, accounts: list[Pop3AccountConfig], max_size: int = 10_000
) -> AppConfig:
    return AppConfig(
        gmail=GmailConfig(
            client_id="cid",
            client_secret="super-secret-client",
            max_message_size_bytes=max_size,
        ),
        pop3_accounts=tuple(accounts),
        state_dir=tmp_path / "state",
        poll_interval_seconds=300,
    )


class InMemoryMailboxPop3:
    """Stateful fake Pop3Client modeling RFC 1939 transactional DELE + QUIT expunge."""

    def __init__(self, messages: list[bytes], *, fail_connect: bool = False) -> None:
        self.messages = messages  # persistent across sessions
        self.fail_connect = fail_connect
        self.sessions = 0
        self.quit_calls = 0
        self._pending_deletes: set[int] = set()

    def connect(self) -> None:
        if self.fail_connect:
            raise Pop3Error("Connection refused")
        self.sessions += 1
        self._pending_deletes = set()

    def list_messages(self) -> list[Pop3MessageInfo]:
        return [Pop3MessageInfo(i + 1, len(raw)) for i, raw in enumerate(self.messages)]

    def retrieve_message(self, msg_num: int) -> bytes:
        return self.messages[msg_num - 1]

    def delete_message(self, msg_num: int) -> None:
        self._pending_deletes.add(msg_num)

    def commit_and_close(self) -> None:
        self.quit_calls += 1
        for idx in sorted(self._pending_deletes, reverse=True):
            del self.messages[idx - 1]
        self._pending_deletes.clear()


def test_multi_batch_draining_with_oversize_and_permanent_failure_no_infinite_loop(
    tmp_path: Path,
) -> None:
    oversize_msg = b"X" * 500
    bad_mime_msg = b"BAD_MIME"
    good_1 = b"Subject: 1\r\n\r\nOne\r\n"
    good_2 = b"Subject: 2\r\n\r\nTwo\r\n"
    good_3 = b"Subject: 3\r\n\r\nThree\r\n"

    mailbox = InMemoryMailboxPop3([oversize_msg, good_1, bad_mime_msg, good_2, good_3])
    imported_payloads: list[bytes] = []

    fake_gmail = MagicMock()

    def import_side_effect(raw: bytes) -> str:
        if raw == bad_mime_msg:
            raise GmailPermanentImportError("400 Invalid MIME")
        imported_payloads.append(raw)
        return f"id-{len(imported_payloads)}"

    fake_gmail.import_message.side_effect = import_side_effect

    acct = _acct("isp", batch_size=2)
    cfg = _app_cfg(tmp_path, [acct], max_size=200)
    engine = SyncEngine(cfg, fake_gmail, pop3_client_factory=lambda _a: mailbox)

    summary = engine.sync_account(acct)

    assert imported_payloads == [good_1, good_2, good_3]
    assert summary.imported == 3
    assert summary.deleted == 3
    assert summary.skipped_oversize == 1
    assert summary.failed == 1
    assert summary.aborted is False
    assert summary.ok is False
    # Oversize and permanently rejected messages remain untouched on POP3 server!
    assert mailbox.messages == [oversize_msg, bad_mime_msg]


def test_partial_batch_transient_and_auth_errors_still_commit_quit(tmp_path: Path) -> None:
    msg1 = b"Subject: 1\r\n\r\n1\r\n"
    msg2 = b"Subject: 2\r\n\r\n2\r\n"
    msg3 = b"Subject: 3\r\n\r\n3\r\n"
    mailbox = InMemoryMailboxPop3([msg1, msg2, msg3])

    fake_gmail = MagicMock()
    fake_gmail.import_message.side_effect = ["id-1", "id-2", GmailTransientError("503 outage")]

    acct = _acct("isp", batch_size=10)
    cfg = _app_cfg(tmp_path, [acct])
    engine = SyncEngine(cfg, fake_gmail, pop3_client_factory=lambda _a: mailbox)

    summary = engine.sync_account(acct)
    assert summary.imported == 2
    assert summary.deleted == 2
    assert summary.aborted is True
    assert mailbox.quit_calls == 1
    # Messages 1 & 2 WERE expunged via QUIT; message 3 remains for next poll!
    assert mailbox.messages == [msg3]

    # Now verify GmailAuthError ALSO commits prior DELEs via QUIT before propagating!
    mailbox2 = InMemoryMailboxPop3([msg1, msg2])
    fake_gmail.import_message.side_effect = ["id-1", GmailAuthError("Token revoked")]
    engine2 = SyncEngine(cfg, fake_gmail, pop3_client_factory=lambda _a: mailbox2)

    with pytest.raises(GmailAuthError):
        engine2.sync_all()

    assert mailbox2.quit_calls == 1
    assert mailbox2.messages == [msg2]


def test_account_isolation_and_dry_run(tmp_path: Path) -> None:
    broken_box = InMemoryMailboxPop3([], fail_connect=True)
    healthy_box = InMemoryMailboxPop3([b"Subject: OK\r\n\r\nHello\r\n"])
    disabled_box = InMemoryMailboxPop3([b"Subject: Disabled\r\n\r\nSkip\r\n"])

    boxes = {"broken": broken_box, "healthy": healthy_box, "disabled": disabled_box}
    accts = [_acct("broken"), _acct("healthy"), _acct("disabled", enabled=False)]
    cfg = _app_cfg(tmp_path, accts)
    fake_gmail = MagicMock()
    fake_gmail.import_message.return_value = "gmail-1"

    engine = SyncEngine(cfg, fake_gmail, pop3_client_factory=lambda a: boxes[a.name])

    # Dry run on healthy account neither imports nor deletes
    dry_res = engine.sync_all(account_filter="healthy", dry_run=True)
    assert dry_res.ok is True
    assert dry_res.summaries[0].discovered == 1
    assert dry_res.summaries[0].imported == 0
    fake_gmail.import_message.assert_not_called()
    assert len(healthy_box.messages) == 1

    # Full sync: broken aborts, healthy succeeds, disabled ignored
    full_res = engine.sync_all()
    assert len(full_res.summaries) == 2
    assert full_res.summaries[0].account_name == "broken"
    assert full_res.summaries[0].aborted is True
    assert full_res.summaries[1].account_name == "healthy"
    assert full_res.summaries[1].imported == 1
    assert full_res.ok is False
    assert healthy_box.messages == []
    assert len(disabled_box.messages) == 1


def test_stop_event_finishes_current_message_cleanly_and_daemon_schedules(tmp_path: Path) -> None:
    stop = threading.Event()
    mailbox = InMemoryMailboxPop3([b"M1", b"M2"])
    fake_gmail = MagicMock()

    def import_and_trigger_stop(raw: bytes) -> str:
        stop.set()
        return "id-1"

    fake_gmail.import_message.side_effect = import_and_trigger_stop
    acct = _acct("isp", poll=30)
    cfg = _app_cfg(tmp_path, [acct])
    engine = SyncEngine(cfg, fake_gmail, pop3_client_factory=lambda _a: mailbox)

    summary = engine.sync_account(acct, stop_event=stop)
    assert summary.imported == 1
    assert summary.deleted == 1
    assert summary.aborted is False
    # M1 imported AND deleted via QUIT; M2 left untouched for next startup
    assert mailbox.messages == [b"M2"]

    # Daemon loop runs one poll cycle then exits cleanly when stop_event is set during wait
    daemon_stop = threading.Event()
    sync_calls = 0

    def fake_sync_account(account: Pop3AccountConfig, **kwargs: Any) -> Any:
        nonlocal sync_calls
        sync_calls += 1
        daemon_stop.set()
        return MagicMock(ok=True)

    engine.sync_account = fake_sync_account  # type: ignore[method-assign]
    run_daemon(engine, cfg, daemon_stop)
    assert sync_calls == 1


def test_cli_auth_and_sync_first_run_behaviors_and_exit_codes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
state_dir = "{state_dir}"
[gmail]
client_id = "cid"
client_secret = "csec-secret-123"
[[pop3_accounts]]
name = "isp"
host = "pop.isp.test"
username = "alice"
password = "pop-password-456"
""",
        encoding="utf-8",
    )

    # 1. Detached sync before auth -> Behavior A fails fast with exit code 2
    code_detached = main(["sync", "--config", str(cfg_path)], is_interactive=False)
    assert code_detached == 2
    assert load_refresh_token(state_dir / "refresh_token") is None

    # 2. Explicit `auth` command WITHOUT --config uses POP3_TO_GMAIL_CONFIG / default path
    with (
        patch.dict("os.environ", {"POP3_TO_GMAIL_CONFIG": str(cfg_path)}),
        patch("pop3_to_gmail.cli.run_oauth_flow", return_value="1//saved-by-auth-cmd"),
    ):
        code_auth = main(["auth"], is_interactive=True)
    assert code_auth == 0
    assert load_refresh_token(state_dir / "refresh_token") == "1//saved-by-auth-cmd"

    # 3. Interactive first-run `sync` when token missing auto-bootstraps OAuth & syncs!
    (state_dir / "refresh_token").unlink()
    fake_mailbox = InMemoryMailboxPop3([b"Subject: FirstRun\r\n\r\nBody\r\n"])
    with (
        patch("pop3_to_gmail.cli.run_oauth_flow", return_value="1//auto-bootstrapped"),
        patch("pop3_to_gmail.cli.GmailClient") as mock_gmail_cls,
        patch("pop3_to_gmail.cli.Pop3Client", side_effect=lambda _a: fake_mailbox),
    ):
        mock_gmail_cls.return_value.import_message.return_value = "gmail-1"
        code_sync = main(["sync", "--config", str(cfg_path)], is_interactive=True)

    assert code_sync == 0
    assert load_refresh_token(state_dir / "refresh_token") == "1//auto-bootstrapped"

    # 4. Sync with unknown --account returns exit code 2
    save_refresh_token(state_dir / "refresh_token", "1//tok")
    with patch("pop3_to_gmail.cli.GmailClient"):
        assert (
            main(["sync", "--config", str(cfg_path), "--account", "unknown"], is_interactive=False)
            == 2
        )

    # 5. Sync when POP3 account fails returns exit code 1
    broken_mailbox = InMemoryMailboxPop3([], fail_connect=True)
    with (
        patch("pop3_to_gmail.cli.GmailClient"),
        patch("pop3_to_gmail.cli.Pop3Client", side_effect=lambda _a: broken_mailbox),
    ):
        assert main(["sync", "--config", str(cfg_path)], is_interactive=False) == 1


def test_secret_redaction_filter() -> None:
    redactor = SecretRedactionFilter(["my-client-secret", "my-refresh-token", "my-pop-pass"])
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=10,
        msg="Failed auth with %s and token my-refresh-token (pw=my-pop-pass)",
        args=("my-client-secret",),
        exc_info=None,
    )
    assert redactor.filter(record) is True
    rendered = record.getMessage()
    assert "my-client-secret" not in rendered
    assert "my-refresh-token" not in rendered
    assert "my-pop-pass" not in rendered
    assert "[REDACTED]" in rendered


def test_cli_version_flag_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    from pop3_to_gmail import __version__

    assert __version__
    assert main(["--version"]) == 0
    assert __version__ in capsys.readouterr().out
