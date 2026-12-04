"""Gmail API client, automatic refresh_token persistence, and in-RAM access_token renewal."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import random
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from pop3_to_gmail.models import GmailConfig

logger = logging.getLogger(__name__)

GMAIL_INSERT_SCOPE = "https://www.googleapis.com/auth/gmail.insert"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"

_TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


class GmailAuthError(Exception):
    """Unrecoverable OAuth 2.0 authentication or authorization failure."""


class GmailPermanentImportError(Exception):
    """Permanent 4xx rejection for a single RFC 5322 message."""


class GmailTransientError(Exception):
    """Retry-exhausted 5xx, 429 rate-limit, or network transport error."""


def ensure_state_dir_writable(state_dir: Path) -> None:
    """Ensures state_dir exists with 0700 permissions and is writable."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    fd, probe_path = tempfile.mkstemp(prefix=".write_check.", dir=state_dir)
    os.close(fd)
    os.unlink(probe_path)


def save_refresh_token(path: Path, refresh_token: str) -> None:
    """Creates parent state_dir (0700) and atomically writes refresh_token (0600)."""
    cleaned = refresh_token.strip()
    if not cleaned:
        raise ValueError("refresh_token must not be empty")

    state_dir = path.parent
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_dir,
            prefix=".refresh_token.",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            os.chmod(tmp_path, 0o600)
            tmp_file.write(cleaned)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def load_refresh_token(path: Path) -> str | None:
    """Returns stored refresh_token stripped of whitespace, or None if missing."""
    if not path.exists():
        return None
    cleaned = path.read_text(encoding="utf-8").strip()
    return cleaned or None


def _extract_auth_code(user_response: str) -> str:
    trimmed = user_response.strip()
    if not trimmed:
        return ""
    if trimmed.startswith(("http://", "https://")) or "code=" in trimmed:
        parsed = urlparse(trimmed if "://" in trimmed else f"http://localhost/?{trimmed}")
        codes = parse_qs(parsed.query).get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
    return trimmed


def run_oauth_flow(
    client_id: str,
    client_secret: str,
    *,
    open_browser: bool = True,
    port: int = 0,
    input_fn: Callable[[str], str] = input,
) -> str:
    """Runs the OAuth 2.0 user consent flow and returns the obtained refresh_token."""
    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
            "redirect_uris": ["http://localhost"],
        }
    }
    try:
        flow = InstalledAppFlow.from_client_config(
            client_config,
            scopes=[GMAIL_INSERT_SCOPE],
        )
        if open_browser:
            creds = flow.run_local_server(
                port=port,
                open_browser=True,
                access_type="offline",
                prompt="consent",
            )
        else:
            callback_port = port if port > 0 else 8085
            flow.redirect_uri = f"http://localhost:{callback_port}/"
            auth_url, _ = flow.authorization_url(
                access_type="offline",
                prompt="consent",
            )
            print(
                "\nOpen the following URL in a browser to authorize Gmail import access:\n\n"
                f"  {auth_url}\n\n"
                "After clicking Allow, copy the full redirected http://localhost... URL "
                "from your browser's address bar and paste it below.\n",
                file=sys.stderr,
            )
            raw_reply = input_fn("Redirect URL (or code): ")
            code = _extract_auth_code(raw_reply)
            if not code:
                raise GmailAuthError("No authorization code provided")
            flow.fetch_token(code=code)
            creds = flow.credentials
    except GmailAuthError:
        raise
    except Exception as exc:
        raise GmailAuthError(f"OAuth 2.0 authorization flow failed: {exc}") from exc

    refresh_token = getattr(creds, "refresh_token", None)
    if not refresh_token or not str(refresh_token).strip():
        raise GmailAuthError(
            "Google did not return a refresh_token; revoke prior app consent or "
            "re-run authorization with prompt='consent'"
        )
    return str(refresh_token).strip()


class GmailClient:
    """Imports RFC 5322 emails via Gmail API users.messages.import with in-RAM token renewal."""

    def __init__(
        self,
        config: GmailConfig,
        refresh_token_path: Path,
        service: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._refresh_token_path = refresh_token_path
        self._sleep_fn = sleep_fn

        if service is not None:
            self._creds: Credentials | None = None
            self._service = service
        else:
            stored_refresh_token = load_refresh_token(refresh_token_path)
            if not stored_refresh_token:
                raise GmailAuthError(
                    f"No refresh_token found at {refresh_token_path}; "
                    "run 'pop3-to-gmail auth' first"
                )
            self._creds = Credentials(
                token=None,
                refresh_token=stored_refresh_token,
                token_uri=GOOGLE_TOKEN_URI,
                client_id=config.client_id,
                client_secret=config.client_secret,
                scopes=[GMAIL_INSERT_SCOPE],
            )
            self._service = build(
                "gmail",
                "v1",
                credentials=self._creds,
                cache_discovery=False,
            )

    def _ensure_valid_access_token(self) -> None:
        if self._creds is None or self._creds.valid:
            return
        previous_refresh_token = self._creds.refresh_token
        try:
            self._creds.refresh(GoogleAuthRequest())
        except RefreshError as exc:
            raise GmailAuthError(
                f"Gmail OAuth token refresh failed ({exc}); "
                "re-run 'pop3-to-gmail auth' to re-authorize"
            ) from exc
        except OSError as exc:
            raise GmailTransientError(
                f"Network error while refreshing Gmail access token: {exc}"
            ) from exc

        if self._creds.refresh_token and self._creds.refresh_token != previous_refresh_token:
            save_refresh_token(self._refresh_token_path, self._creds.refresh_token)

    def _execute_import(self, raw_rfc822: bytes, *, internal_date_source: str) -> str:
        for attempt in range(self._config.max_retries + 1):
            self._ensure_valid_access_token()
            media = MediaIoBaseUpload(
                io.BytesIO(raw_rfc822),
                mimetype="message/rfc822",
                resumable=False,
            )
            try:
                response = (
                    self._service.users()
                    .messages()
                    .import_(
                        userId=self._config.user_id,
                        internalDateSource=internal_date_source,
                        neverMarkSpam=False,
                        processForCalendar=False,
                        body={"labelIds": ["INBOX", "UNREAD"]},
                        media_body=media,
                    )
                    .execute()
                )
                return str(response.get("id", ""))
            except RefreshError as exc:
                raise GmailAuthError(
                    f"Gmail OAuth token rejected during import ({exc}); re-run 'pop3-to-gmail auth'"
                ) from exc
            except HttpError as exc:
                status = int(exc.resp.status)
                if status in (401, 403):
                    raise GmailAuthError(
                        f"Gmail API authorization failed with HTTP {status}; "
                        "verify gmail.insert scope or re-run 'pop3-to-gmail auth'"
                    ) from exc
                if status == 400 and internal_date_source == "dateHeader":
                    raise
                if status in _TRANSIENT_HTTP_STATUSES:
                    if attempt < self._config.max_retries:
                        backoff = (2**attempt) * 0.5 + random.uniform(0.0, 0.25)
                        logger.warning(
                            "Transient Gmail API HTTP %d (attempt %d/%d); retrying in %.2fs",
                            status,
                            attempt + 1,
                            self._config.max_retries + 1,
                            backoff,
                        )
                        self._sleep_fn(backoff)
                        continue
                    raise GmailTransientError(
                        f"Gmail API HTTP {status} persisted after "
                        f"{self._config.max_retries + 1} attempts: {exc}"
                    ) from exc
                raise GmailPermanentImportError(
                    f"Gmail API permanently rejected message with HTTP {status}: {exc}"
                ) from exc
            except (TimeoutError, OSError) as exc:
                if attempt < self._config.max_retries:
                    backoff = (2**attempt) * 0.5 + random.uniform(0.0, 0.25)
                    logger.warning(
                        "Transient network error importing to Gmail (%s, attempt %d/%d); "
                        "retrying in %.2fs",
                        exc,
                        attempt + 1,
                        self._config.max_retries + 1,
                        backoff,
                    )
                    self._sleep_fn(backoff)
                    continue
                raise GmailTransientError(
                    f"Network error persisted importing to Gmail after "
                    f"{self._config.max_retries + 1} attempts: {exc}"
                ) from exc

        raise GmailTransientError("Exhausted Gmail import retry loop")

    def import_message(self, raw_rfc822: bytes) -> str:
        """Uploads raw RFC 5322 bytes via users.messages.import and returns the Gmail message ID."""
        try:
            return self._execute_import(raw_rfc822, internal_date_source="dateHeader")
        except HttpError as exc:
            if int(exc.resp.status) == 400:
                logger.warning(
                    "Gmail rejected Date header with HTTP 400; retrying with "
                    "internalDateSource='receivedTime'"
                )
                return self._execute_import(raw_rfc822, internal_date_source="receivedTime")
            raise GmailPermanentImportError(
                f"Gmail API rejected message with HTTP {exc.resp.status}: {exc}"
            ) from exc
