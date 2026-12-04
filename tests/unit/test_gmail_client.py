"""Unit tests for GmailClient, refresh_token persistence, in-RAM renewal, and OAuth flow."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from pop3_to_gmail.gmail_client import (
    GMAIL_INSERT_SCOPE,
    GmailAuthError,
    GmailClient,
    GmailPermanentImportError,
    GmailTransientError,
    load_refresh_token,
    run_oauth_flow,
    save_refresh_token,
)
from pop3_to_gmail.models import GmailConfig


def _make_gmail_config(max_retries: int = 2) -> GmailConfig:
    return GmailConfig(
        client_id="cid-123.apps.googleusercontent.com",
        client_secret="csecret-456",
        user_id="me",
        max_retries=max_retries,
    )


def _http_error(
    status: int, reason: str = "Error", body: bytes = b'{"error": "fail"}'
) -> HttpError:
    resp = httplib2.Response({"status": str(status), "reason": reason})
    return HttpError(resp=resp, content=body)


def test_save_and_load_refresh_token_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "nested" / "state"
    token_path = state_dir / "refresh_token"

    assert load_refresh_token(token_path) is None

    save_refresh_token(token_path, "  1//refresh-token-abc\n")
    assert load_refresh_token(token_path) == "1//refresh-token-abc"

    file_mode = stat.S_IMODE(token_path.stat().st_mode)
    dir_mode = stat.S_IMODE(state_dir.stat().st_mode)
    assert file_mode == 0o600
    assert dir_mode == 0o700


def test_save_empty_refresh_token_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_refresh_token(tmp_path / "refresh_token", "   ")


def test_gmail_client_missing_refresh_token_raises_auth_error(tmp_path: Path) -> None:
    with pytest.raises(GmailAuthError, match="refresh_token"):
        GmailClient(_make_gmail_config(), tmp_path / "missing_refresh_token")


def test_in_ram_access_token_refresh_and_rotation_handling(tmp_path: Path) -> None:
    token_path = tmp_path / "state" / "refresh_token"
    save_refresh_token(token_path, "1//initial-refresh-token")

    fake_execute = MagicMock(return_value={"id": "gmail-msg-1"})
    fake_import = MagicMock(return_value=MagicMock(execute=fake_execute))
    fake_service = MagicMock()
    fake_service.users.return_value.messages.return_value.import_ = fake_import

    refresh_calls = 0

    def fake_refresh(request: Any) -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        assert client._creds is not None
        client._creds.token = f"ya29.access-{refresh_calls}"

    with patch("pop3_to_gmail.gmail_client.build", return_value=fake_service):
        client = GmailClient(_make_gmail_config(), token_path)
        assert client._creds is not None
        with (
            patch.object(client._creds, "refresh", side_effect=fake_refresh),
            patch("pop3_to_gmail.gmail_client.save_refresh_token") as spy_save,
        ):
            msg_id = client.import_message(b"Subject: Test\r\n\r\nHello\r\n")
            assert msg_id == "gmail-msg-1"
            assert refresh_calls == 1
            # Access token is valid in RAM now -> second call does NOT refresh or write disk
            msg_id_2 = client.import_message(b"Subject: Test 2\r\n\r\nWorld\r\n")
            assert msg_id_2 == "gmail-msg-1"
            assert refresh_calls == 1
            spy_save.assert_not_called()

        # Verify that if Google ever rotates refresh_token during refresh, it IS persisted
        def rotating_refresh(request: Any) -> None:
            assert client._creds is not None
            client._creds.token = "ya29.rotated"
            client._creds._refresh_token = "1//rotated-refresh-token"  # type: ignore[attr-defined]

        client._creds.token = None  # force expired/missing access_token
        with patch.object(client._creds, "refresh", side_effect=rotating_refresh):
            client.import_message(b"Subject: Test 3\r\n\r\nRotated\r\n")

        assert load_refresh_token(token_path) == "1//rotated-refresh-token"


def test_refresh_error_raises_gmail_auth_error(tmp_path: Path) -> None:
    token_path = tmp_path / "refresh_token"
    save_refresh_token(token_path, "1//revoked-token")

    with patch("pop3_to_gmail.gmail_client.build", return_value=MagicMock()):
        client = GmailClient(_make_gmail_config(), token_path)
        assert client._creds is not None
        with (
            patch.object(client._creds, "refresh", side_effect=RefreshError("invalid_grant")),
            pytest.raises(GmailAuthError, match="invalid_grant|re-run|auth"),
        ):
            client.import_message(b"Subject: Hi\r\n\r\nBody\r\n")


def test_import_message_parameters_and_date_header_fallback(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fake_import(**kwargs: Any) -> Any:
        calls.append(kwargs)
        req = MagicMock()
        if kwargs["internalDateSource"] == "dateHeader":
            req.execute.side_effect = _http_error(
                400, "Bad Request", b"Invalid value for header Date"
            )
        else:
            req.execute.return_value = {"id": "fallback-id-42"}
        return req

    fake_service = MagicMock()
    fake_service.users.return_value.messages.return_value.import_.side_effect = fake_import

    client = GmailClient(_make_gmail_config(), tmp_path / "unused", service=fake_service)
    msg_id = client.import_message(b"From: a@b.com\r\nDate: bogus-date\r\n\r\nHi\r\n")

    assert msg_id == "fallback-id-42"
    assert len(calls) == 2
    assert calls[0]["userId"] == "me"
    assert calls[0]["body"] == {"labelIds": ["INBOX", "UNREAD"]}
    assert calls[0]["internalDateSource"] == "dateHeader"
    assert calls[0]["neverMarkSpam"] is False
    assert calls[1]["internalDateSource"] == "receivedTime"


def test_import_permanent_4xx_and_auth_401_403_and_transient_retries(tmp_path: Path) -> None:
    sleeps: list[float] = []

    # 1. Transient 503 twice then 200 OK
    attempt = 0

    def flaky_import(**kwargs: Any) -> Any:
        nonlocal attempt
        attempt += 1
        req = MagicMock()
        if attempt <= 2:
            req.execute.side_effect = _http_error(503, "Service Unavailable")
        else:
            req.execute.return_value = {"id": "recovered-99"}
        return req

    svc = MagicMock()
    svc.users.return_value.messages.return_value.import_.side_effect = flaky_import
    client = GmailClient(
        _make_gmail_config(max_retries=2), tmp_path / "u", service=svc, sleep_fn=sleeps.append
    )
    assert client.import_message(b"Subject: Retry\r\n\r\nBody\r\n") == "recovered-99"
    assert len(sleeps) == 2

    # 2. Exhausted 429 -> GmailTransientError
    svc.users.return_value.messages.return_value.import_.side_effect = lambda **kw: MagicMock(
        execute=MagicMock(side_effect=_http_error(429, "Too Many Requests"))
    )
    with pytest.raises(GmailTransientError):
        client.import_message(b"Subject: RateLimit\r\n\r\nBody\r\n")

    # 3. 401/403 -> GmailAuthError immediately without retry
    sleeps.clear()
    svc.users.return_value.messages.return_value.import_.side_effect = lambda **kw: MagicMock(
        execute=MagicMock(side_effect=_http_error(403, "Forbidden"))
    )
    with pytest.raises(GmailAuthError):
        client.import_message(b"Subject: Forbidden\r\n\r\nBody\r\n")
    assert sleeps == []

    # 4. Permanent 400 on both dateHeader and receivedTime -> GmailPermanentImportError
    svc.users.return_value.messages.return_value.import_.side_effect = lambda **kw: MagicMock(
        execute=MagicMock(side_effect=_http_error(400, "Bad MIME"))
    )
    with pytest.raises(GmailPermanentImportError):
        client.import_message(b"corrupt")


def test_run_oauth_flow_local_server_and_headless_paste(capsys: pytest.CaptureFixture[str]) -> None:
    fake_flow = MagicMock()
    fake_flow.credentials.refresh_token = "1//local-browser-refresh-token"
    fake_flow.run_local_server.return_value = fake_flow.credentials

    with patch(
        "pop3_to_gmail.gmail_client.InstalledAppFlow.from_client_config",
        return_value=fake_flow,
    ) as mock_from_cfg:
        token = run_oauth_flow("cid", "csec", open_browser=True, port=8090)
        assert token == "1//local-browser-refresh-token"
        _, kwargs = mock_from_cfg.call_args
        assert kwargs["scopes"] == [GMAIL_INSERT_SCOPE]
        fake_flow.run_local_server.assert_called_once()

    # Headless (--no-browser) accepting full redirected localhost URL
    headless_flow = MagicMock()
    headless_flow.authorization_url.return_value = (
        "https://accounts.google.com/o/oauth2/auth?x=1",
        "st",
    )
    headless_flow.credentials.refresh_token = "1//headless-refresh-token"

    with patch(
        "pop3_to_gmail.gmail_client.InstalledAppFlow.from_client_config",
        return_value=headless_flow,
    ):
        token_headless = run_oauth_flow(
            "cid",
            "csec",
            open_browser=False,
            input_fn=lambda _prompt: (
                "http://localhost:8085/?state=st&code=4/0A-auth-code-xyz&scope=gmail"
            ),
        )
        assert token_headless == "1//headless-refresh-token"
        headless_flow.fetch_token.assert_called_once_with(code="4/0A-auth-code-xyz")
        captured = capsys.readouterr()
        assert "https://accounts.google.com/o/oauth2/auth?x=1" in captured.err
        assert captured.out == ""
