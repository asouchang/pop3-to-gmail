"""Immutable domain models for configuration and synchronization telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class TlsMode(StrEnum):
    SSL = "ssl"
    STARTTLS = "starttls"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class GmailConfig:
    client_id: str
    client_secret: str = field(repr=False)
    user_id: str = "me"
    max_message_size_bytes: int = 50 * 1024 * 1024
    request_timeout_seconds: int = 60
    max_retries: int = 3


@dataclass(frozen=True, slots=True)
class Pop3AccountConfig:
    name: str
    host: str
    username: str
    password: str = field(repr=False)
    port: int = 995
    tls_mode: TlsMode = TlsMode.SSL
    verify_tls: bool = True
    enabled: bool = True
    timeout_seconds: int = 30
    poll_interval_seconds: int | None = None
    batch_size: int = 100


@dataclass(frozen=True, slots=True)
class AppConfig:
    gmail: GmailConfig
    pop3_accounts: tuple[Pop3AccountConfig, ...]
    state_dir: Path
    poll_interval_seconds: int = 300
    log_level: str = "INFO"

    @property
    def refresh_token_path(self) -> Path:
        return self.state_dir / "refresh_token"


@dataclass(frozen=True, slots=True)
class Pop3MessageInfo:
    msg_num: int
    size_bytes: int


@dataclass(frozen=True, slots=True)
class AccountSyncSummary:
    account_name: str
    discovered: int = 0
    imported: int = 0
    deleted: int = 0
    skipped_oversize: int = 0
    failed: int = 0
    aborted: bool = False
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return not self.aborted and self.failed == 0 and self.skipped_oversize == 0


@dataclass(frozen=True, slots=True)
class SyncResult:
    summaries: tuple[AccountSyncSummary, ...]

    @property
    def ok(self) -> bool:
        return all(summary.ok for summary in self.summaries)
