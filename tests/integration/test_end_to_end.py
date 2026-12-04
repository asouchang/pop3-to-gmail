"""End-to-end integration & edge-case tests using real loopback POP3 / POP3S / STARTTLS sockets."""

from __future__ import annotations

import datetime as dt
import json
import socket
import socketserver
import ssl
import threading
from pathlib import Path
from typing import Any

import httplib2
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from googleapiclient.discovery import build

from pop3_to_gmail.cli import main
from pop3_to_gmail.gmail_client import GmailClient, save_refresh_token
from pop3_to_gmail.models import AppConfig, GmailConfig, Pop3AccountConfig, TlsMode
from pop3_to_gmail.pop3_client import Pop3Client
from pop3_to_gmail.sync import SyncEngine


def _generate_self_signed_tls_pair(tmp_path: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class LocalPop3Server:
    """Real RFC 1939 POP3 / POP3S / STARTTLS TCP server for integration testing."""

    def __init__(
        self,
        messages: list[bytes],
        *,
        username: str = "alice",
        password: str = "secret123",
        implicit_tls_ctx: ssl.SSLContext | None = None,
        starttls_ctx: ssl.SSLContext | None = None,
        drop_on_retr_msg_num: int | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.messages = list(messages)
        self.username = username
        self.password = password
        self.implicit_tls_ctx = implicit_tls_ctx
        self.starttls_ctx = starttls_ctx
        self.drop_on_retr_msg_num = drop_on_retr_msg_num
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def __enter__(self) -> LocalPop3Server:
        parent = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sock: socket.socket = self.request
                if parent.implicit_tls_ctx is not None:
                    try:
                        sock = parent.implicit_tls_ctx.wrap_socket(sock, server_side=True)
                    except ssl.SSLError:
                        return
                rfile = sock.makefile("rb")
                sock.sendall(b"+OK LocalPop3Server ready\r\n")

                authed_user: str | None = None
                logged_in = False
                tls_active = parent.implicit_tls_ctx is not None
                session_snapshot: list[bytes] = []
                marked_deleted: set[int] = set()

                while True:
                    line = rfile.readline()
                    if not line:
                        break
                    parts = line.decode("utf-8", errors="replace").rstrip("\r\n").split(" ", 1)
                    cmd = parts[0].upper()
                    arg = parts[1] if len(parts) > 1 else ""

                    if cmd == "CAPA":
                        caps = [b"+OK Capability list follows", b"USER"]
                        if parent.starttls_ctx is not None and not tls_active:
                            caps.append(b"STLS")
                        caps.append(b".")
                        sock.sendall(b"\r\n".join(caps) + b"\r\n")
                    elif cmd == "STLS" and parent.starttls_ctx is not None and not tls_active:
                        sock.sendall(b"+OK Begin TLS negotiation\r\n")
                        rfile.close()
                        sock = parent.starttls_ctx.wrap_socket(sock, server_side=True)
                        rfile = sock.makefile("rb")
                        tls_active = True
                    elif cmd == "USER":
                        authed_user = arg
                        sock.sendall(b"+OK user accepted\r\n")
                    elif cmd == "PASS":
                        if authed_user == parent.username and arg == parent.password:
                            logged_in = True
                            with parent.lock:
                                session_snapshot = list(parent.messages)
                            sock.sendall(b"+OK logged in\r\n")
                        else:
                            sock.sendall(b"-ERR invalid credentials\r\n")
                    elif not logged_in and cmd != "QUIT":
                        sock.sendall(b"-ERR authenticate first\r\n")
                    elif cmd == "STAT":
                        active = [
                            m for i, m in enumerate(session_snapshot, 1) if i not in marked_deleted
                        ]
                        sock.sendall(
                            f"+OK {len(active)} {sum(len(m) for m in active)}\r\n".encode()
                        )
                    elif cmd == "LIST":
                        lines = [b"+OK scan listing follows"]
                        for idx, raw in enumerate(session_snapshot, 1):
                            if idx not in marked_deleted:
                                lines.append(f"{idx} {len(raw)}".encode())
                        lines.append(b".")
                        sock.sendall(b"\r\n".join(lines) + b"\r\n")
                    elif cmd == "RETR":
                        msg_num = int(arg)
                        if parent.drop_on_retr_msg_num == msg_num:
                            sock.close()
                            return
                        raw = session_snapshot[msg_num - 1]
                        out = [f"+OK {len(raw)} octets".encode()]
                        for raw_line in raw.rstrip(b"\r\n").split(b"\r\n"):
                            # RFC 1939 byte-stuff leading '.'
                            if raw_line.startswith(b"."):
                                out.append(b"." + raw_line)
                            else:
                                out.append(raw_line)
                        out.append(b".")
                        sock.sendall(b"\r\n".join(out) + b"\r\n")
                    elif cmd == "DELE":
                        marked_deleted.add(int(arg))
                        sock.sendall(b"+OK marked deleted\r\n")
                    elif cmd == "QUIT":
                        if logged_in and marked_deleted:
                            with parent.lock:
                                for idx in sorted(marked_deleted, reverse=True):
                                    del parent.messages[idx - 1]
                        sock.sendall(b"+OK bye\r\n")
                        break
                    else:
                        sock.sendall(b"-ERR unknown command\r\n")

        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._server = ReusableTCPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class RecordingGmailHttp:
    """Deterministic httplib2 transport capturing actual multipart Gmail API uploads."""

    def __init__(
        self, *, reject_date_header_once: bool = False, fail_second_with_503: bool = False
    ) -> None:
        self.requests: list[tuple[str, str, bytes]] = []
        self.reject_date_header_once = reject_date_header_once
        self.fail_second_with_503 = fail_second_with_503
        self._calls = 0

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        redirections: int = 5,
        connection_type: Any = None,
    ) -> tuple[httplib2.Response, bytes]:
        self._calls += 1
        raw_body = body.encode("utf-8") if isinstance(body, str) else (body or b"")
        self.requests.append((method, uri, raw_body))

        if self.reject_date_header_once and "internalDateSource=dateHeader" in uri:
            self.reject_date_header_once = False
            return (
                httplib2.Response({"status": "400", "content-type": "application/json"}),
                b'{"error": {"code": 400, "message": "Invalid Date header"}}',
            )

        if self.fail_second_with_503 and self._calls >= 2:
            return (
                httplib2.Response({"status": "503", "content-type": "application/json"}),
                b'{"error": {"code": 503, "message": "Backend Error"}}',
            )

        payload = json.dumps(
            {"id": f"gmail-imported-{self._calls}", "labelIds": ["INBOX", "UNREAD"]}
        ).encode()
        return httplib2.Response({"status": "200", "content-type": "application/json"}), payload


def test_end_to_end_pop3s_and_starttls_dot_stuffed_fidelity(tmp_path: Path) -> None:
    cert_path, key_path = _generate_self_signed_tls_pair(tmp_path)
    server_ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

    dot_stuffed_email = (
        b"From: sender@isp.example\r\n"
        b"To: dest@gmail.com\r\n"
        b"Subject: Dot-stuffing & MIME test\r\n"
        b"Date: Thu, 03 Dec 2026 10:00:00 +0800\r\n"
        b"\r\n"
        b"Normal line\r\n"
        b".Line starting with single dot\r\n"
        b"..Line starting with double dot\r\n"
    )
    starttls_email = (
        b"From: second@other.example\r\n"
        b"To: dest@gmail.com\r\n"
        b"Subject: Malformed date test\r\n"
        b"Date: NOT-A-VALID-DATE\r\n"
        b"\r\n"
        b"Delivered via STARTTLS!\r\n"
    )

    http_recorder = RecordingGmailHttp(reject_date_header_once=False)
    gmail_service = build("gmail", "v1", http=http_recorder, cache_discovery=False)

    with (
        LocalPop3Server([dot_stuffed_email], implicit_tls_ctx=server_ssl_ctx) as pop3s_srv,
        LocalPop3Server([starttls_email], starttls_ctx=server_ssl_ctx) as starttls_srv,
    ):
        accts = [
            Pop3AccountConfig(
                name="pop3s-srv",
                host="127.0.0.1",
                port=pop3s_srv.port,
                tls_mode=TlsMode.SSL,
                username="alice",
                password="secret123",
            ),
            Pop3AccountConfig(
                name="starttls-srv",
                host="127.0.0.1",
                port=starttls_srv.port,
                tls_mode=TlsMode.STARTTLS,
                username="alice",
                password="secret123",
            ),
        ]
        app_cfg = AppConfig(
            gmail=GmailConfig(client_id="cid", client_secret="csec", max_retries=0),
            pop3_accounts=tuple(accts),
            state_dir=tmp_path / "state",
        )
        gmail_client = GmailClient(app_cfg.gmail, app_cfg.refresh_token_path, service=gmail_service)
        engine = SyncEngine(
            app_cfg,
            gmail_client,
            pop3_client_factory=lambda a: Pop3Client(a, ssl_context=client_ssl_ctx),
        )

        # Configure second message to trigger 400 -> receivedTime fallback
        result1 = engine.sync_account(accts[0])
        assert result1.ok is True
        assert result1.imported == 1
        assert pop3s_srv.messages == []
        # Verify exact dot-unstuffed RFC 5322 bytes arrived in the Gmail multipart upload
        assert dot_stuffed_email in http_recorder.requests[0][2]
        assert b'"INBOX"' in http_recorder.requests[0][2]
        assert b'"UNREAD"' in http_recorder.requests[0][2]

        http_recorder.reject_date_header_once = True
        result2 = engine.sync_account(accts[1])
        assert result2.ok is True
        assert result2.imported == 1
        assert starttls_srv.messages == []
        assert any("internalDateSource=receivedTime" in uri for _, uri, _ in http_recorder.requests)

        # Second sync pass sees empty mailboxes -> 0 duplicate imports
        rerun = engine.sync_all()
        assert rerun.ok is True
        assert sum(s.imported for s in rerun.summaries) == 0


def test_end_to_end_tls_verification_and_transactional_quit_and_unwritable_state_dir(
    tmp_path: Path,
) -> None:
    cert_path, key_path = _generate_self_signed_tls_pair(tmp_path)
    server_ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    m1 = b"Subject: Msg 1\r\n\r\nFirst\r\n"
    m2 = b"Subject: Msg 2\r\n\r\nSecond\r\n"

    # 1. Self-signed server with default trust store fails verify_tls=True, succeeds when False
    http_rec = RecordingGmailHttp(fail_second_with_503=True)
    gmail_service = build("gmail", "v1", http=http_rec, cache_discovery=False)

    with LocalPop3Server([m1, m2], implicit_tls_ctx=server_ssl_ctx) as srv:
        strict_acct = Pop3AccountConfig(
            name="strict",
            host="127.0.0.1",
            port=srv.port,
            tls_mode=TlsMode.SSL,
            verify_tls=True,
            username="alice",
            password="secret123",
        )
        app_cfg = AppConfig(
            gmail=GmailConfig(client_id="cid", client_secret="csec", max_retries=0),
            pop3_accounts=(strict_acct,),
            state_dir=tmp_path / "state",
        )
        gmail_client = GmailClient(app_cfg.gmail, app_cfg.refresh_token_path, service=gmail_service)
        strict_engine = SyncEngine(app_cfg, gmail_client)
        strict_summary = strict_engine.sync_account(strict_acct)
        assert strict_summary.aborted is True
        assert len(srv.messages) == 2  # untouched!

        # verify_tls=False: Msg 1 imports & DELEs, Msg 2 hits 503 -> QUIT keeps Msg 2
        relaxed_acct = Pop3AccountConfig(
            name="relaxed",
            host="127.0.0.1",
            port=srv.port,
            tls_mode=TlsMode.SSL,
            verify_tls=False,
            username="alice",
            password="secret123",
        )
        relaxed_summary = strict_engine.sync_account(relaxed_acct)
        assert relaxed_summary.imported == 1
        assert relaxed_summary.deleted == 1
        assert relaxed_summary.aborted is True
        assert srv.messages == [m2]

    # 2. Server drop mid-RETR rolls back any uncommitted POP3 state cleanly
    with LocalPop3Server([m2], drop_on_retr_msg_num=1) as drop_srv:
        plain_acct = Pop3AccountConfig(
            name="drop",
            host="127.0.0.1",
            port=drop_srv.port,
            tls_mode=TlsMode.NONE,
            username="alice",
            password="secret123",
        )
        app_cfg2 = AppConfig(
            gmail=GmailConfig(client_id="cid", client_secret="csec", max_retries=0),
            pop3_accounts=(plain_acct,),
            state_dir=tmp_path / "state2",
        )
        gmail_client2 = GmailClient(
            app_cfg2.gmail, app_cfg2.refresh_token_path, service=gmail_service
        )
        drop_summary = SyncEngine(app_cfg2, gmail_client2).sync_account(plain_acct)
        assert drop_summary.aborted is True
        assert drop_srv.messages == [m2]

    # 3. Unwritable state_dir (file blocking directory creation) returns exit code 2 cleanly
    blocker_file = tmp_path / "file_not_a_dir"
    blocker_file.write_text("blocking", encoding="utf-8")
    bad_cfg = tmp_path / "bad_state.toml"
    bad_cfg.write_text(
        f"""
state_dir = "{blocker_file / "subdir"}"
[gmail]
client_id = "cid"
client_secret = "csec"
[[pop3_accounts]]
name = "isp"
host = "127.0.0.1"
username = "u"
password = "p"
""",
        encoding="utf-8",
    )
    save_token_check = main(["auth", "--config", str(bad_cfg), "--no-browser"], is_interactive=True)
    assert save_token_check == 2
    assert not (blocker_file / "subdir" / "refresh_token").exists()

    # Sanity check save_refresh_token works on valid path
    valid_tok = tmp_path / "ok_state" / "refresh_token"
    save_refresh_token(valid_tok, "1//ok")
    assert valid_tok.read_text(encoding="utf-8") == "1//ok"


def test_end_to_end_long_unwrapped_html_and_dot_stuffed_lines(tmp_path: Path) -> None:
    cert_path, key_path = _generate_self_signed_tls_pair(tmp_path)
    server_ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

    long_html_line = b"<div>" + (b"a" * 65_536) + b"</div>"
    long_dot_line = b"." + (b"d" * 10_000)
    long_line_email = (
        b"From: newsletter@isp.example\r\n"
        b"To: dest@gmail.com\r\n"
        b"Subject: Unwrapped 64KiB HTML newsletter\r\n"
        b"Date: Fri, 04 Dec 2026 12:00:00 +0800\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"\r\n" + long_html_line + b"\r\n" + long_dot_line + b"\r\n"
    )
    second_email = (
        b"From: followup@isp.example\r\n"
        b"To: dest@gmail.com\r\n"
        b"Subject: Subsequent message not blocked\r\n"
        b"Date: Fri, 04 Dec 2026 12:01:00 +0800\r\n"
        b"\r\n"
        b"Short body after long-line email.\r\n"
    )

    http_recorder = RecordingGmailHttp()
    gmail_service = build("gmail", "v1", http=http_recorder, cache_discovery=False)

    with LocalPop3Server([long_line_email, second_email], implicit_tls_ctx=server_ssl_ctx) as srv:
        acct = Pop3AccountConfig(
            name="long-line-pop3s",
            host="127.0.0.1",
            port=srv.port,
            tls_mode=TlsMode.SSL,
            username="alice",
            password="secret123",
        )
        app_cfg = AppConfig(
            gmail=GmailConfig(client_id="cid", client_secret="csec", max_retries=0),
            pop3_accounts=(acct,),
            state_dir=tmp_path / "state",
        )
        gmail_client = GmailClient(app_cfg.gmail, app_cfg.refresh_token_path, service=gmail_service)
        engine = SyncEngine(
            app_cfg,
            gmail_client,
            pop3_client_factory=lambda a: Pop3Client(a, ssl_context=client_ssl_ctx),
        )

        summary = engine.sync_account(acct)
        assert summary.ok is True
        assert summary.aborted is False
        assert summary.imported == 2
        assert summary.deleted == 2
        assert srv.messages == []
        assert long_line_email in http_recorder.requests[0][2]
        assert second_email in http_recorder.requests[1][2]
