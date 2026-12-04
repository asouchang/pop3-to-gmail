"""Stateless POP3-to-Gmail batch synchronization engine and monotonic daemon scheduler."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from pop3_to_gmail.config import ConfigError
from pop3_to_gmail.gmail_client import (
    GmailAuthError,
    GmailClient,
    GmailPermanentImportError,
    GmailTransientError,
)
from pop3_to_gmail.models import (
    AccountSyncSummary,
    AppConfig,
    Pop3AccountConfig,
    SyncResult,
)
from pop3_to_gmail.pop3_client import Pop3Client, Pop3ClientProtocol, Pop3Error

logger = logging.getLogger(__name__)


class SyncEngine:
    """Fetches POP3 messages in batches, imports into Gmail, and deletes only after import."""

    def __init__(
        self,
        config: AppConfig,
        gmail_client: GmailClient,
        pop3_client_factory: Callable[[Pop3AccountConfig], Pop3ClientProtocol] = Pop3Client,
    ) -> None:
        self._config = config
        self._gmail_client = gmail_client
        self._pop3_client_factory = pop3_client_factory

    def sync_all(
        self,
        *,
        account_filter: str | None = None,
        dry_run: bool = False,
        stop_event: threading.Event | None = None,
    ) -> SyncResult:
        if account_filter is not None:
            matched = [a for a in self._config.pop3_accounts if a.name == account_filter]
            if not matched:
                raise ConfigError(f"Unknown POP3 account {account_filter!r}")
            targets = matched
        else:
            targets = [a for a in self._config.pop3_accounts if a.enabled]

        summaries: list[AccountSyncSummary] = []
        for account in targets:
            if stop_event is not None and stop_event.is_set():
                break
            summary = self.sync_account(account, dry_run=dry_run, stop_event=stop_event)
            summaries.append(summary)

        return SyncResult(summaries=tuple(summaries))

    def sync_account(
        self,
        account: Pop3AccountConfig,
        *,
        dry_run: bool = False,
        stop_event: threading.Event | None = None,
    ) -> AccountSyncSummary:
        discovered = 0
        imported = 0
        deleted = 0
        skipped_oversize = 0
        failed = 0
        undeleted_prefix_count = 0
        aborted = False
        error_message: str | None = None

        max_size = self._config.gmail.max_message_size_bytes

        while True:
            if stop_event is not None and stop_event.is_set():
                break

            client = self._pop3_client_factory(account)
            in_flight_exc: BaseException | None = None
            try:
                client.connect()
                messages = client.list_messages()

                if dry_run:
                    discovered = len(messages)
                    for msg in messages:
                        if msg.size_bytes > max_size:
                            skipped_oversize += 1
                    logger.info(
                        "[%s] Dry run: discovered %d messages (%d oversize)",
                        account.name,
                        discovered,
                        skipped_oversize,
                    )
                    break

                batch = messages[
                    undeleted_prefix_count : undeleted_prefix_count + account.batch_size
                ]
                if not batch:
                    break

                for msg in batch:
                    if stop_event is not None and stop_event.is_set():
                        break

                    discovered += 1
                    if msg.size_bytes > max_size:
                        logger.error(
                            "[%s] Skipping message #%d (%d bytes exceeds max %d bytes); "
                            "leaving on POP3 server",
                            account.name,
                            msg.msg_num,
                            msg.size_bytes,
                            max_size,
                        )
                        skipped_oversize += 1
                        undeleted_prefix_count += 1
                        continue

                    raw_rfc822 = client.retrieve_message(msg.msg_num)
                    try:
                        gmail_id = self._gmail_client.import_message(raw_rfc822)
                    except GmailPermanentImportError as exc:
                        logger.error(
                            "[%s] Permanent Gmail import rejection for message #%d (%s); "
                            "leaving on POP3 server",
                            account.name,
                            msg.msg_num,
                            exc,
                        )
                        failed += 1
                        undeleted_prefix_count += 1
                        continue

                    client.delete_message(msg.msg_num)
                    imported += 1
                    deleted += 1
                    logger.debug(
                        "[%s] Imported message #%d -> Gmail ID %s and marked DELE",
                        account.name,
                        msg.msg_num,
                        gmail_id,
                    )

            except GmailAuthError as exc:
                in_flight_exc = exc
                raise
            except (Pop3Error, GmailTransientError) as exc:
                in_flight_exc = exc
                aborted = True
                error_message = str(exc)
                logger.error("[%s] Sync session aborted: %s", account.name, exc)
                break
            finally:
                try:
                    client.commit_and_close()
                except Pop3Error as quit_exc:
                    if in_flight_exc is not None:
                        logger.warning(
                            "[%s] POP3 QUIT also failed during error cleanup: %s",
                            account.name,
                            quit_exc,
                        )
                    else:
                        aborted = True
                        error_message = str(quit_exc)
                        logger.error(
                            "[%s] Failed to commit POP3 deletions via QUIT: %s",
                            account.name,
                            quit_exc,
                        )

            if aborted:
                break

        logger.info(
            "[%s] Sync complete: discovered=%d imported=%d deleted=%d "
            "skipped_oversize=%d failed=%d aborted=%s",
            account.name,
            discovered,
            imported,
            deleted,
            skipped_oversize,
            failed,
            aborted,
        )
        return AccountSyncSummary(
            account_name=account.name,
            discovered=discovered,
            imported=imported,
            deleted=deleted,
            skipped_oversize=skipped_oversize,
            failed=failed,
            aborted=aborted,
            error_message=error_message,
        )


def run_daemon(
    engine: SyncEngine,
    config: AppConfig,
    stop_event: threading.Event,
    *,
    clock_fn: Callable[[], float] = time.monotonic,
) -> None:
    """Polls each enabled POP3 account on its configured interval until stop_event is set."""
    enabled_accounts = [acct for acct in config.pop3_accounts if acct.enabled]
    if not enabled_accounts:
        logger.warning("No enabled POP3 accounts configured; daemon exiting")
        return

    next_due: dict[str, float] = {acct.name: clock_fn() for acct in enabled_accounts}
    logger.info("Daemon started for %d POP3 account(s)", len(enabled_accounts))

    while not stop_event.is_set():
        now = clock_fn()
        for acct in enabled_accounts:
            if stop_event.is_set():
                break
            if next_due[acct.name] <= now:
                engine.sync_account(acct, stop_event=stop_event)
                interval = acct.poll_interval_seconds or config.poll_interval_seconds
                next_due[acct.name] = clock_fn() + interval

        if stop_event.is_set():
            break

        wait_seconds = max(0.0, min(next_due.values()) - clock_fn())
        stop_event.wait(timeout=wait_seconds)

    logger.info("Daemon stopped cleanly")
