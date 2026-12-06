"""SQLModel tables.

All datetimes are stored as naive UTC (timestamps are UTC everywhere in MirrorHub).

Recent SQLModel releases reject naive values on plain `datetime` fields with
"Datetime values must have timezone information". Every timestamp field therefore sets
`sa_type=UTCDateTime`: SQLModel still builds the column normally (primary keys, indexes,
defaults all keep working) but binds through our own type, which skips that check.

`UTCDateTime` writes naive UTC and always returns naive UTC on read.

Enum-like fields are stored as strings (values in mirrorhub.enums); validation lives in
the service layer.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Column, DateTime, Index, UniqueConstraint
from sqlalchemy.types import TypeDecorator
from sqlmodel import Field, SQLModel

from mirrorhub.enums import (
    CleanupMode,
    DiffMode,
    ExportFormat,
    ExportMode,
    ExportStatus,
    IndexCheck,
    JobStatus,
    JobType,
    Method,
    RepoKind,
    SignatureCheck,
    Tool,
    Trigger,
)


class UTCDateTime(TypeDecorator[datetime]):
    """SQLite has no timezone support: store naive UTC, always return naive UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        """Convert an aware time to naive UTC before storing it."""
        if value is None:
            return None
        if value.tzinfo is None or value.tzinfo is None:
            return value
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        """Return stored times as naive UTC."""
        if value is None:
            return None
        if value.tzinfo is None:
            return value
        return value.astimezone(UTC).replace(tzinfo=None)


def utcnow() -> datetime:
    """Return the current time as naive UTC (the form every stored time has)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _json() -> Any:
    return Column(JSON, nullable=False)


def default_retry_policy() -> dict[str, Any]:
    """Return the retry policy of a new repository (3 attempts, exponential backoff)."""
    return {
        "max_attempts": 3,
        "backoff": "exponential",  # fixed | linear | exponential
        "base_seconds": 60,
        "max_seconds": 3600,
        "retryable_exit_codes": [1, 2, 10, 11, 12, 20, 23, 24, 30, 35, 255],
    }


class Admin(SQLModel, table=True):
    """The administrator account (one per installation)."""

    __tablename__ = "admin"
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(unique=True, index=True, max_length=64)
    password_hash: str
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class LoginThrottle(SQLModel, table=True):
    r"""Failed-login counter and lockout per (username, client IP).

    Locking per pair instead of per account means an attacker cannot lock the admin
    out from another address. ``key`` is the SHA-256 of ``username\0ip``.
    """

    __tablename__ = "login_throttle"
    key: str = Field(primary_key=True, max_length=64)
    username: str = Field(max_length=64, index=True)
    ip: str = Field(default="", max_length=64)
    failed_attempts: int = 0
    locked_until: datetime | None = Field(default=None, sa_type=UTCDateTime)
    updated_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime, index=True)


class AuthSession(SQLModel, table=True):
    """A login session; the cookie carries a token, the table its hash and CSRF secret."""

    __tablename__ = "session"
    id: str = Field(primary_key=True, max_length=64)  # SHA-256 of the cookie token
    admin_id: int = Field(foreign_key="admin.id", index=True)
    csrf_secret: str
    ip: str = ""
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    expires_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime, index=True)


class SecurityKey(SQLModel, table=True):
    """A FIDO2 security key (WebAuthn credential) registered for the admin.

    Only the public key is stored; the private key never leaves the stick.
    """

    __tablename__ = "security_key"
    id: int | None = Field(default=None, primary_key=True)
    admin_id: int = Field(foreign_key="admin.id", index=True)
    name: str = Field(max_length=64)
    credential_id: str = Field(unique=True, index=True, max_length=1400)  # base64url
    public_key: str  # COSE key, base64url
    sign_count: int = 0
    aaguid: str = ""
    transports: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    last_used_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class WebAuthnChallenge(SQLModel, table=True):
    """A pending WebAuthn ceremony: single-use challenge, valid for a few minutes.

    The browser holds a random token in a cookie; the table stores its hash. For a
    registration or the second factor the admin is already known (``admin_id``).
    """

    __tablename__ = "webauthn_challenge"
    id: str = Field(primary_key=True, max_length=64)  # SHA-256 of the cookie token
    purpose: str = Field(max_length=16)  # register | login | second
    challenge: str  # base64url
    admin_id: int | None = Field(default=None, foreign_key="admin.id")
    name: str = Field(default="", max_length=64)  # key name while registering
    expires_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime, index=True)


class Repository(SQLModel, table=True):
    """A mirrored repository: upstream, sync tool and options, export settings."""

    __tablename__ = "repository"
    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(unique=True, index=True, max_length=64)
    name: str = Field(max_length=128)
    kind: str = RepoKind.APT.value
    tool: str = Tool.DEBMIRROR.value
    enabled: bool = True

    upstream_host: str = ""
    upstream_root: str = ""
    method: str = Method.HTTPS.value
    suites: list[str] = Field(default_factory=list, sa_column=_json())
    sections: list[str] = Field(default_factory=list, sa_column=_json())
    architectures: list[str] = Field(default_factory=list, sa_column=_json())
    arch_exclude: list[str] = Field(default_factory=list, sa_column=_json())
    include_source: bool = False
    rsync_extra: list[str] = Field(default_factory=list, sa_column=_json())
    extra_files: list[dict[str, str]] = Field(default_factory=list, sa_column=_json())

    bwlimit_kbps: int = 0
    diff_mode: str = DiffMode.USE.value
    cleanup_mode: str = CleanupMode.POST.value
    verify_signatures: bool = True
    keyring_name: str = "trustedkeys.gpg"
    include_patterns: list[str] = Field(default_factory=list, sa_column=_json())
    exclude_patterns: list[str] = Field(default_factory=list, sa_column=_json())
    include_regex: str = ""
    exclude_regex: str = ""
    # wget tree mode: architectures to keep; empty = all (see mirrorhub.archfilter).
    wget_keep_arches: list[str] = Field(default_factory=list, sa_column=_json())
    # wget tree mode: hand-edited options replacing the generated ones; empty = generated
    # (see mirrorhub.wgetcmd).
    wget_custom_args: list[str] = Field(default_factory=list, sa_column=_json())
    extra_args: list[str] = Field(default_factory=list, sa_column=_json())

    retry_policy: dict[str, Any] = Field(default_factory=default_retry_policy, sa_column=_json())

    export_mode: str = ExportMode.INCR.value
    export_format: str = ExportFormat.TAR.value
    export_split_mb: int = 0
    chain_export: bool = False
    # mirrorhub.indexcheck before publishing an export (mirrorhub.enums.IndexCheck)
    index_check: str = IndexCheck.BLOCK.value
    # mirrorhub.export.signatures: upstream Release signatures and dates
    # (mirrorhub.enums.SignatureCheck); existing rows were migrated with warn (0013)
    signature_check: str = SignatureCheck.BLOCK.value
    # Date of a verified Release older than this many days is "stale"; 0 = no limit
    max_release_age_days: int = 0
    # Primary key fingerprints that may sign this repository's Release files (like
    # APT's signed-by); empty = any key in the keyring (migration 0014)
    signing_keys: list[str] = Field(default_factory=list, sa_column=_json())

    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_type=UTCDateTime,
        sa_column_kwargs={"onupdate": utcnow},
    )


class Preset(SQLModel, table=True):
    """Editable seed data, cloned into repositories. Not hard-coded behavior."""

    __tablename__ = "preset"
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=128)
    kind: str = RepoKind.APT.value
    config: dict[str, Any] = Field(default_factory=dict, sa_column=_json())
    is_seed: bool = False
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class Job(SQLModel, table=True):
    """A queued, running or finished sync, export or rehash of a repository."""

    __tablename__ = "job"
    __table_args__ = (
        Index("ix_job_claim", "status", "tool", "next_run_at"),
        Index("ix_job_repo_status", "repo_id", "status"),
        # Job ids name the log files (<log_dir>/jobs/<id>.log); without AUTOINCREMENT
        # SQLite reuses the highest id after deletions and a new job inherits a stale log.
        {"sqlite_autoincrement": True},
    )
    id: int | None = Field(default=None, primary_key=True)
    repo_id: int = Field(foreign_key="repository.id")
    type: str = JobType.SYNC.value
    tool: str = Tool.DEBMIRROR.value
    trigger: str = Trigger.MANUAL.value
    dry_run: bool = False
    params: dict[str, Any] = Field(default_factory=dict, sa_column=_json())

    status: str = Field(default=JobStatus.QUEUED.value, index=True)
    attempt: int = 1
    max_attempts: int = 1
    next_run_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    claimed_by: str | None = None
    heartbeat_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    started_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    finished_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    exit_code: int | None = None
    progress_pct: float | None = None
    progress_text: str = ""
    log_path: str = ""
    parent_job_id: int | None = Field(default=None, foreign_key="job.id")
    cancel_requested: bool = False
    error_summary: str = ""
    requested_by: str = "system"
    # Set once notifications for the job's final state were queued.
    notified_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class RepoLock(SQLModel, table=True):
    """Primary key on repo_id guarantees at most one active run per repository."""

    __tablename__ = "repo_lock"
    repo_id: int = Field(primary_key=True, foreign_key="repository.id")
    job_id: int = Field(foreign_key="job.id", unique=True)
    worker_id: str
    acquired_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    heartbeat_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class Schedule(SQLModel, table=True):
    """A cron schedule that queues one job type for a repository."""

    __tablename__ = "schedule"
    id: int | None = Field(default=None, primary_key=True)
    repo_id: int = Field(foreign_key="repository.id", index=True)
    job_type: str = JobType.SYNC.value
    cron_expr: str = "0 3 * * *"
    preset_label: str = ""
    enabled: bool = True
    # None: use the repository's chain_export. True/False: override it for this schedule.
    chain_export: bool | None = None
    last_fire_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    next_fire_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class Export(SQLModel, table=True):
    """An export of a repository in the drop folder (building, published or failed)."""

    __tablename__ = "export"
    __table_args__ = (UniqueConstraint("repo_id", "export_id"),)
    id: int | None = Field(default=None, primary_key=True)
    export_id: str = Field(index=True)  # e.g. 20261103T201500Z-incr
    repo_id: int = Field(foreign_key="repository.id", index=True)
    mode: str = ExportMode.INCR.value
    base_export_id: str | None = None
    path: str = ""
    status: str = ExportStatus.BUILDING.value
    file_count: int = 0
    total_bytes: int = 0
    deleted_count: int = 0
    signed: bool = False
    job_id: int | None = Field(default=None, foreign_key="job.id")
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class ManifestSnapshot(SQLModel, table=True):
    """Legacy file list of an export (no longer written).

    Incremental exports take their base from the metadata copies on the state volume
    (export/metadata_store.py). The table remains for old rows; deleting a job or
    repository still unlinks or removes them.
    """

    __tablename__ = "manifest_snapshot"
    id: int | None = Field(default=None, primary_key=True)
    repo_id: int = Field(foreign_key="repository.id", index=True)
    job_id: int | None = Field(default=None, foreign_key="job.id")
    export_id: str | None = None
    path: str
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class GpgKey(SQLModel, table=True):
    """A key imported into the trusted keyring."""

    __tablename__ = "gpg_key"
    fingerprint: str = Field(primary_key=True, unique=True, index=True)
    uid: str = ""
    source: str = "upload"  # upload | package
    keyring_name: str = "trustedkeys.gpg"
    imported_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)


class NotificationChannel(SQLModel, table=True):
    """Where notifications go (SMTP, webhook or event files); secrets encrypted."""

    __tablename__ = "notification_channel"
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=64)
    type: str
    config: dict[str, Any] = Field(default_factory=dict, sa_column=_json())  # secrets encrypted
    enabled: bool = True


class NotificationRule(SQLModel, table=True):
    """Sends an event, optionally only for one repository, to a channel."""

    __tablename__ = "notification_rule"
    id: int | None = Field(default=None, primary_key=True)
    channel_id: int = Field(foreign_key="notification_channel.id", index=True)
    event: str
    repo_id: int | None = Field(default=None, foreign_key="repository.id")


class NotificationDelivery(SQLModel, table=True):
    """Notification outbox: one row per (event, channel).

    The sender thread delivers due rows and retries failed ones with backoff, so a
    slow or unreachable target never blocks the scheduler and no event is lost while
    it is down.
    """

    __tablename__ = "notification_delivery"
    __table_args__ = (Index("ix_notification_delivery_due", "status", "next_attempt_at"),)
    id: int | None = Field(default=None, primary_key=True)
    channel_id: int = Field(foreign_key="notification_channel.id", index=True)
    event: str
    title: str = ""
    message: str = ""
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=_json())
    repo_id: int | None = None
    job_id: int | None = None
    status: str = "pending"  # pending | sent | failed
    attempts: int = 0
    next_attempt_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    last_error: str = ""
    created_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    sent_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class AuditLog(SQLModel, table=True):
    """Append-only (DB triggers in migration 0001 reject UPDATE and DELETE)."""

    __tablename__ = "audit_log"
    id: int | None = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
    actor: str = Field(index=True)
    ip: str = ""
    action: str = Field(index=True)
    target_type: str = ""
    target_id: str = ""
    detail: dict[str, Any] = Field(default_factory=dict, sa_column=_json())


class Setting(SQLModel, table=True):
    """A key-value setting changed on the Settings or Exports page."""

    __tablename__ = "setting"
    key: str = Field(primary_key=True, max_length=64)
    value: Any = Field(default=None, sa_column=Column(JSON))


class StorageCache(SQLModel, table=True):
    """Cached size of a repository's tree, per architecture (Storage page)."""

    __tablename__ = "storage_cache"
    repo_id: int = Field(primary_key=True, foreign_key="repository.id")
    bytes: int = 0
    per_arch_bytes: dict[str, int] = Field(default_factory=dict, sa_column=_json())
    computed_at: datetime = Field(default_factory=utcnow, sa_type=UTCDateTime)
