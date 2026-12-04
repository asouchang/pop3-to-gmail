"""Unit tests for Pop3Client (SSL, STARTTLS, plain POP3, LIST, RETR, DELE, QUIT)."""

from __future__ import annotations

import logging
import poplib
from unittest.mock import MagicMock, patch

import pytest

from pop3_to_gmail import pop3_client
from pop3_to_gmail.models import Pop3AccountConfig, Pop3MessageInfo, TlsMode
from pop3_to_gmail.pop3_client import Pop3Client, Pop3Error


def _make_account(tls_mode: TlsMode = TlsMode.SSL, verify_tls: bool = True) -> Pop3AccountConfig:
    port = 995 if tls_mode is TlsMode.SSL else 110
    return Pop3AccountConfig(
        name="acct",
        host="pop.example.com",
        port=port,
        tls_mode=tls_mode,
        verify_tls=verify_tls,
        username="alice@example.com",
        password="secret-pop-password",
        timeout_seconds=15,
    )


def test_ssl_connect_list_retrieve_delete_and_quit() -> None:
    fake_conn = MagicMock()
    fake_conn.list.return_value = (b"+OK 2 messages", [b"1 120", b"2 450"], 18)
    fake_conn.retr.return_value = (
        b"+OK 120 octets",
        [b"From: sender@example.com", b"Subject: Hi", b"", b"Body line"],
        120,
    )

    with patch("pop3_to_gmail.pop3_client.poplib.POP3_SSL", return_value=fake_conn) as mock_ssl:
        client = Pop3Client(_make_account(TlsMode.SSL))
        client.connect()

        mock_ssl.assert_called_once()
        _, kwargs = mock_ssl.call_args
        assert kwargs["timeout"] == 15
        assert kwargs["context"] is not None
        fake_conn.user.assert_called_once_with("alice@example.com")
        fake_conn.pass_.assert_called_once_with("secret-pop-password")

        messages = client.list_messages()
        assert messages == [
            Pop3MessageInfo(msg_num=1, size_bytes=120),
            Pop3MessageInfo(msg_num=2, size_bytes=450),
        ]

        raw = client.retrieve_message(1)
        assert raw == b"From: sender@example.com\r\nSubject: Hi\r\n\r\nBody line\r\n"

        client.delete_message(1)
        fake_conn.dele.assert_called_once_with(1)

        client.commit_and_close()
        fake_conn.quit.assert_called_once_with()


def test_starttls_calls_stls_strictly_before_credentials() -> None:
    call_order: list[str] = []
    fake_conn = MagicMock()
    fake_conn.stls.side_effect = lambda context=None: call_order.append("stls")
    fake_conn.user.side_effect = lambda u: call_order.append(f"user:{u}")
    fake_conn.pass_.side_effect = lambda p: call_order.append("pass")

    with patch("pop3_to_gmail.pop3_client.poplib.POP3", return_value=fake_conn):
        client = Pop3Client(_make_account(TlsMode.STARTTLS))
        client.connect()

    assert call_order == ["stls", "user:alice@example.com", "pass"]


def test_starttls_failure_never_sends_credentials_and_closes_socket() -> None:
    fake_conn = MagicMock()
    fake_conn.stls.side_effect = poplib.error_proto("-ERR TLS not supported")

    with patch("pop3_to_gmail.pop3_client.poplib.POP3", return_value=fake_conn):
        client = Pop3Client(_make_account(TlsMode.STARTTLS))
        with pytest.raises(Pop3Error, match="TLS"):
            client.connect()

    fake_conn.user.assert_not_called()
    fake_conn.pass_.assert_not_called()
    fake_conn.close.assert_called_once()


def test_plaintext_mode_logs_security_warning(caplog: pytest.LogCaptureFixture) -> None:
    fake_conn = MagicMock()
    with (
        patch("pop3_to_gmail.pop3_client.poplib.POP3", return_value=fake_conn),
        caplog.at_level(logging.WARNING),
    ):
        client = Pop3Client(_make_account(TlsMode.NONE))
        client.connect()

    assert any(
        "plaintext" in rec.message.lower() or "unencrypted" in rec.message.lower()
        for rec in caplog.records
    )
    fake_conn.stls.assert_not_called()
    fake_conn.user.assert_called_once()


def test_verify_tls_false_disables_cert_verification() -> None:
    fake_conn = MagicMock()
    with patch("pop3_to_gmail.pop3_client.poplib.POP3_SSL", return_value=fake_conn) as mock_ssl:
        client = Pop3Client(_make_account(TlsMode.SSL, verify_tls=False))
        client.connect()

        ctx = mock_ssl.call_args.kwargs["context"]
        assert ctx.check_hostname is False


def test_commit_and_close_closes_socket_when_quit_fails() -> None:
    fake_conn = MagicMock()
    fake_conn.quit.side_effect = OSError("Broken pipe during QUIT")

    with patch("pop3_to_gmail.pop3_client.poplib.POP3_SSL", return_value=fake_conn):
        client = Pop3Client(_make_account(TlsMode.SSL))
        client.connect()

        with pytest.raises(Pop3Error, match="QUIT"):
            client.commit_and_close()

    fake_conn.close.assert_called_once()


def test_operations_before_connect_raise_pop3_error() -> None:
    client = Pop3Client(_make_account(TlsMode.SSL))
    with pytest.raises(Pop3Error):
        client.list_messages()
    with pytest.raises(Pop3Error):
        client.retrieve_message(1)
    with pytest.raises(Pop3Error):
        client.delete_message(1)


def test_poplib_maxline_configured_to_one_mib() -> None:
    assert pop3_client.POP3_MAXLINE == 1 << 20
    assert poplib._MAXLINE == 1 << 20  # type: ignore[attr-defined]


def test_retrieve_message_wraps_line_too_long_proto_error() -> None:
    fake_conn = MagicMock()
    fake_conn.retr.side_effect = poplib.error_proto("line too long")

    with patch("pop3_to_gmail.pop3_client.poplib.POP3_SSL", return_value=fake_conn):
        client = Pop3Client(_make_account(TlsMode.SSL))
        client.connect()

        with pytest.raises(Pop3Error, match="line too long"):
            client.retrieve_message(7)
