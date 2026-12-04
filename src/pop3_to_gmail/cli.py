"""CLI entrypoint (`auth`, `sync`, `daemon`) and credential-redacting log configuration."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from types import FrameType

from pop3_to_gmail import __version__
from pop3_to_gmail.config import CONTAINER_MARKER_PATHS, ConfigError, load_config
from pop3_to_gmail.gmail_client import (
    GmailAuthError,
    GmailClient,
    ensure_state_dir_writable,
    load_refresh_token,
    run_oauth_flow,
    save_refresh_token,
)
from pop3_to_gmail.pop3_client import Pop3Client
from pop3_to_gmail.sync import SyncEngine, run_daemon

logger = logging.getLogger(__name__)


class SecretRedactionFilter(logging.Filter):
    """Scrubs configured secrets from log messages, format arguments, and tracebacks."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: list[str] = []
        self.update_secrets(secrets)

    def update_secrets(self, secrets: Iterable[str]) -> None:
        unique = {s for s in secrets if len(s) >= 4}
        self._secrets = sorted(unique, key=len, reverse=True)

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            rendered = self._scrub(record.getMessage())
            record.msg = rendered
            record.args = ()
            if record.exc_text:
                record.exc_text = self._scrub(record.exc_text)
        return True


def _configure_logging(level_name: str, secrets: Iterable[str]) -> SecretRedactionFilter:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level_name.upper(), logging.INFO))

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    redactor = SecretRedactionFilter(secrets)
    handler.addFilter(redactor)
    root.addHandler(handler)
    return redactor


def _can_open_browser() -> bool:
    if any(marker.exists() for marker in CONTAINER_MARKER_PATHS):
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pop3-to-gmail",
        description="Fetch emails via POP3 and import them into Gmail via the Gmail API.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    config_help = (
        "Path to config.toml (defaults to /config.toml in containers or "
        "~/.config/pop3-to-gmail/config.toml on host)."
    )

    auth_p = sub.add_parser(
        "auth",
        help="Run one-time OAuth 2.0 authorization and save refresh_token to state_dir.",
    )
    auth_p.add_argument("--config", default=None, help=config_help)
    auth_p.add_argument(
        "--no-browser",
        action="store_true",
        help="Print authorization URL and paste redirect URL instead of opening a local browser.",
    )
    auth_p.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local callback port (default: ephemeral port or 8085 with --no-browser).",
    )

    sync_p = sub.add_parser(
        "sync",
        help="Run a one-shot POP3-to-Gmail synchronization pass.",
    )
    sync_p.add_argument("--config", default=None, help=config_help)
    sync_p.add_argument("--account", default=None, help="Sync only the named POP3 account.")
    sync_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Connect and list messages without importing into Gmail or deleting from POP3.",
    )

    daemon_p = sub.add_parser(
        "daemon",
        help="Continuously poll POP3 servers and import messages into Gmail.",
    )
    daemon_p.add_argument("--config", default=None, help=config_help)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    is_interactive: bool | None = None,
    input_fn: Callable[[str], str] = input,
) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    root_logger = logging.getLogger()
    prev_level = root_logger.level
    prev_handlers = list(root_logger.handlers)
    secrets = [config.gmail.client_secret, *(acct.password for acct in config.pop3_accounts)]
    redactor = _configure_logging(config.log_level, secrets)

    try:
        if args.command == "auth":
            ensure_state_dir_writable(config.state_dir)
            open_browser = not args.no_browser and _can_open_browser()
            refresh_token = run_oauth_flow(
                config.gmail.client_id,
                config.gmail.client_secret,
                open_browser=open_browser,
                port=args.port,
                input_fn=input_fn,
            )
            secrets.append(refresh_token)
            redactor.update_secrets(secrets)
            save_refresh_token(config.refresh_token_path, refresh_token)
            logger.info("Saved Gmail refresh_token to %s", config.refresh_token_path)
            return 0

        existing_token = load_refresh_token(config.refresh_token_path)
        if existing_token is None:
            interactive = sys.stdin.isatty() if is_interactive is None else is_interactive
            if not interactive:
                auth_hint = (
                    f"pop3-to-gmail auth --config {args.config}"
                    if args.config
                    else "pop3-to-gmail auth"
                )
                logger.error(
                    "No refresh_token found at %s. Run '%s' first.",
                    config.refresh_token_path,
                    auth_hint,
                )
                return 2

            logger.info(
                "No refresh_token found at %s; starting initial OAuth 2.0 authorization...",
                config.refresh_token_path,
            )
            ensure_state_dir_writable(config.state_dir)
            existing_token = run_oauth_flow(
                config.gmail.client_id,
                config.gmail.client_secret,
                open_browser=_can_open_browser(),
                input_fn=input_fn,
            )
            save_refresh_token(config.refresh_token_path, existing_token)
            logger.info("Saved Gmail refresh_token to %s", config.refresh_token_path)

        secrets.append(existing_token)
        redactor.update_secrets(secrets)

        gmail_client = GmailClient(config.gmail, config.refresh_token_path)
        engine = SyncEngine(config, gmail_client, pop3_client_factory=Pop3Client)

        if args.command == "sync":
            result = engine.sync_all(account_filter=args.account, dry_run=args.dry_run)
            return 0 if result.ok else 1

        stop_event = threading.Event()

        def _handle_signal(signum: int, _frame: FrameType | None) -> None:
            logger.info("Received signal %d; finishing current work and shutting down...", signum)
            stop_event.set()

        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        try:
            run_daemon(engine, config, stop_event)
        finally:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)
        return 0

    except (ConfigError, GmailAuthError, OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 2
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            h.close()
        root_logger.setLevel(prev_level)
        for h in prev_handlers:
            root_logger.addHandler(h)


if __name__ == "__main__":
    raise SystemExit(main())
