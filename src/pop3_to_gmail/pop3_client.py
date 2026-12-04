"""POP3 / POP3S / STARTTLS client wrapper around stdlib poplib."""

from __future__ import annotations

import contextlib
import logging
import poplib
import ssl
from typing import Final, Protocol

from pop3_to_gmail.models import Pop3AccountConfig, Pop3MessageInfo, TlsMode

logger = logging.getLogger(__name__)

# stdlib poplib defaults _MAXLINE to 2048 bytes (CVE-2013-1752), which rejects
# real-world HTML/MIME emails with long unwrapped lines. Match getmail6 by
# raising the per-line cap to 1 MiB while keeping socket readline() bounded.
POP3_MAXLINE: Final[int] = 1 << 20
poplib._MAXLINE = POP3_MAXLINE  # type: ignore[attr-defined]


class Pop3Error(Exception):
    """POP3 connection, TLS, authentication, or command error."""


class Pop3ClientProtocol(Protocol):
    """Structural interface for POP3 clients used by SyncEngine."""

    def connect(self) -> None: ...
    def list_messages(self) -> list[Pop3MessageInfo]: ...
    def retrieve_message(self, msg_num: int) -> bytes: ...
    def delete_message(self, msg_num: int) -> None: ...
    def commit_and_close(self) -> None: ...


class Pop3Client:
    """Transactional POP3 client supporting SSL, STARTTLS, and opt-in plaintext."""

    def __init__(
        self,
        config: Pop3AccountConfig,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._config = config
        self._ssl_context = ssl_context
        self._conn: poplib.POP3 | None = None

    def _build_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is not None:
            if not self._config.verify_tls:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                return ctx
            return self._ssl_context

        ctx = ssl.create_default_context()
        if not self._config.verify_tls:
            logger.warning(
                "TLS certificate verification is disabled for POP3 account %r (%s:%d)",
                self._config.name,
                self._config.host,
                self._config.port,
            )
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _require_conn(self) -> poplib.POP3:
        if self._conn is None:
            raise Pop3Error(f"POP3 client for {self._config.name!r} is not connected")
        return self._conn

    def connect(self) -> None:
        conn: poplib.POP3 | None = None
        try:
            if self._config.tls_mode is TlsMode.SSL:
                ctx = self._build_ssl_context()
                conn = poplib.POP3_SSL(
                    self._config.host,
                    self._config.port,
                    timeout=self._config.timeout_seconds,
                    context=ctx,
                )
            elif self._config.tls_mode is TlsMode.STARTTLS:
                ctx = self._build_ssl_context()
                conn = poplib.POP3(
                    self._config.host,
                    self._config.port,
                    timeout=self._config.timeout_seconds,
                )
                conn.stls(context=ctx)
            else:
                logger.warning(
                    "Connecting to POP3 account %r (%s:%d) over unencrypted plaintext connection",
                    self._config.name,
                    self._config.host,
                    self._config.port,
                )
                conn = poplib.POP3(
                    self._config.host,
                    self._config.port,
                    timeout=self._config.timeout_seconds,
                )

            conn.user(self._config.username)
            conn.pass_(self._config.password)
            self._conn = conn
        except (poplib.error_proto, OSError, ssl.SSLError) as exc:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            raise Pop3Error(
                f"Failed to connect/authenticate to POP3 account {self._config.name!r} "
                f"({self._config.host}:{self._config.port}, tls={self._config.tls_mode}): {exc}"
            ) from exc

    def list_messages(self) -> list[Pop3MessageInfo]:
        conn = self._require_conn()
        try:
            _, lines, _ = conn.list()
            result: list[Pop3MessageInfo] = []
            for raw_line in lines:
                decoded = raw_line.decode("ascii", errors="strict").strip()
                if not decoded:
                    continue
                parts = decoded.split()
                if len(parts) < 2:
                    raise Pop3Error(f"Malformed POP3 LIST entry: {decoded!r}")
                result.append(Pop3MessageInfo(msg_num=int(parts[0]), size_bytes=int(parts[1])))
            return result
        except (poplib.error_proto, OSError, ssl.SSLError, ValueError) as exc:
            if isinstance(exc, Pop3Error):
                raise
            raise Pop3Error(f"POP3 LIST failed for {self._config.name!r}: {exc}") from exc

    def retrieve_message(self, msg_num: int) -> bytes:
        conn = self._require_conn()
        try:
            _, lines, _ = conn.retr(msg_num)
            if not lines:
                return b""
            return b"\r\n".join(lines) + b"\r\n"
        except (poplib.error_proto, OSError, ssl.SSLError) as exc:
            raise Pop3Error(f"POP3 RETR {msg_num} failed for {self._config.name!r}: {exc}") from exc

    def delete_message(self, msg_num: int) -> None:
        conn = self._require_conn()
        try:
            conn.dele(msg_num)
        except (poplib.error_proto, OSError, ssl.SSLError) as exc:
            raise Pop3Error(f"POP3 DELE {msg_num} failed for {self._config.name!r}: {exc}") from exc

    def commit_and_close(self) -> None:
        conn = self._conn
        if conn is None:
            return
        self._conn = None
        try:
            conn.quit()
        except (poplib.error_proto, OSError, ssl.SSLError) as exc:
            raise Pop3Error(f"POP3 QUIT failed for {self._config.name!r}: {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                conn.close()
