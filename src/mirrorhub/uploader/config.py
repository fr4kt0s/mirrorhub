"""Uploader configuration loaded from a TOML file."""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mirrorhub.uploader.errors import ConfigError

PASSWORD_ENV = "MIRRORHUB_UPLOADER_PASSWORD"  # noqa: S105 - name of a variable
AFTER_UPLOAD = ("keep", "delete", "move")
TARGET_TYPES = ("ftp", "directory")

KNOWN_KEYS = frozenset(
    {
        "source_dir",
        "state_dir",
        "poll_interval",
        "settle_seconds",
        "events_settle_seconds",
        "check_open_files",
        "verify",
        "after_upload",
        "archive_dir",
        "archive_keep_days",
        "events",
        "events_after_upload",
        "slugs",
        "target",
        "quarantine",
        "quarantine_dir",
    }
)
QUARANTINE_MODES = ("report", "files")
TARGET_KEYS = {
    "ftp": frozenset(
        {
            "type",
            "host",
            "port",
            "user",
            "password",
            "password_file",
            "tls",
            "ca_file",
            "passive",
            "remote_dir",
            "timeout",
        }
    ),
    "directory": frozenset({"type", "path"}),
}


@dataclass(frozen=True)
class FtpTarget:
    """An FTP or explicit FTPS (AUTH TLS) server."""

    host: str
    port: int = 21
    user: str = "anonymous"
    password: str = field(default="", repr=False)
    tls: bool = False
    ca_file: Path | None = None
    passive: bool = True
    remote_dir: str = "/"
    timeout: float = 60.0


@dataclass(frozen=True)
class DirectoryTarget:
    """A local directory (NFS mount, USB disk, tests); same layout as on the server."""

    path: Path


Target = FtpTarget | DirectoryTarget


@dataclass(frozen=True)
class Config:
    """Uploader settings.

    source_dir is the sender's drop folder (EXPORT_DIR): <slug>/<export-id>/ and _events/.
    """

    source_dir: Path
    state_dir: Path
    target: Target
    poll_interval: float = 5.0
    settle_seconds: float = 60.0
    events_settle_seconds: float = 2.0
    check_open_files: bool = True
    verify: bool = False
    after_upload: str = "keep"
    archive_dir: Path | None = None
    # Archived exports older than this are deleted; None keeps them forever.
    archive_keep_days: float | None = None
    events: bool = True
    events_after_upload: str = "keep"
    slugs: tuple[str, ...] = ()
    # Quarantine incidents (files that failed the sender's integrity check): "report"
    # leaves them on the sender (the report travels as event "quarantine"); "files"
    # also uploads the incidents (files.tar, report.json) to _quarantine/ on the target.
    quarantine: str = "report"
    # Where the incidents are; None: <source_dir>/_quarantine (Compose default).
    quarantine_dir: Path | None = None


def _path(base: Path, value: Any, key: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"config key {key!r} must be a non-empty string")
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _number(raw: dict[str, Any], key: str, default: float, minimum: float = 0) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < minimum:
        raise ConfigError(f"config key {key!r} must be a number >= {minimum:g}")
    return float(value)


def _bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"config key {key!r} must be true or false")
    return value


def _choice(raw: dict[str, Any], key: str, default: str, choices: tuple[str, ...]) -> str:
    value = raw.get(key, default)
    if value not in choices:
        raise ConfigError(f"config key {key!r} must be one of: {', '.join(choices)}")
    return str(value)


def _password(base: Path, raw: dict[str, Any], config_path: Path) -> str:
    """Password from the environment, password_file or password (in that order)."""
    from_env = os.environ.get(PASSWORD_ENV)
    if from_env is not None:
        return from_env
    if "password_file" in raw:
        path = _path(base, raw["password_file"], "target.password_file")
        try:
            return path.read_text(encoding="utf-8").strip("\r\n")
        except OSError as exc:
            raise ConfigError(f"cannot read target.password_file {path}: {exc}") from exc
    password = raw.get("password", "")
    if not isinstance(password, str):
        raise ConfigError("config key 'target.password' must be a string")
    if password:
        try:
            mode = config_path.stat().st_mode
        except OSError:
            mode = 0
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(
                f"{config_path} contains target.password but is readable by group/others; "
                f"chmod 600 it, or use target.password_file or {PASSWORD_ENV}"
            )
    return password


def _target(base: Path, raw: Any, config_path: Path) -> Target:
    if not isinstance(raw, dict):
        raise ConfigError("missing table [target]")
    kind = _choice(raw, "type", "ftp", TARGET_TYPES)
    unknown = set(raw) - TARGET_KEYS[kind]
    if unknown:
        raise ConfigError(f"unknown keys in [target]: {', '.join(sorted(unknown))}")
    if kind == "directory":
        return DirectoryTarget(path=_path(base, raw.get("path"), "target.path"))

    host = raw.get("host")
    if not isinstance(host, str) or not host:
        raise ConfigError("config key 'target.host' must be a non-empty string")
    port = raw.get("port", 21)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ConfigError("config key 'target.port' must be a port number")
    user = raw.get("user", "anonymous")
    remote_dir = raw.get("remote_dir", "/")
    for key, value in (("user", user), ("remote_dir", remote_dir)):
        if not isinstance(value, str) or not value or any(c in value for c in "\r\n\0"):
            raise ConfigError(f"config key 'target.{key}' must be a non-empty single line")
    ca_file = raw.get("ca_file")
    return FtpTarget(
        host=host,
        port=port,
        user=user,
        password=_password(base, raw, config_path),
        tls=_bool(raw, "tls", False),
        ca_file=_path(base, ca_file, "target.ca_file") if ca_file else None,
        passive=_bool(raw, "passive", True),
        remote_dir=remote_dir,
        timeout=_number(raw, "timeout", 60.0, minimum=1),
    )


def load_config(path: Path) -> Config:
    """Read and check the uploader's TOML configuration (ConfigError if invalid)."""
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from exc

    unknown = set(raw) - KNOWN_KEYS
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    for key in ("source_dir", "state_dir"):
        if key not in raw:
            raise ConfigError(f"missing config key {key!r}")

    base = path.resolve().parent
    after_upload = _choice(raw, "after_upload", "keep", AFTER_UPLOAD)
    archive_dir = raw.get("archive_dir")
    if after_upload == "move" and not archive_dir:
        raise ConfigError("after_upload = 'move' needs archive_dir")
    keep_days: float | None = None
    if "archive_keep_days" in raw:
        if after_upload != "move":
            raise ConfigError("archive_keep_days needs after_upload = 'move'")
        keep_days = _number(raw, "archive_keep_days", 0)
        if keep_days <= 0:
            raise ConfigError("config key 'archive_keep_days' must be a number > 0")
    slugs = raw.get("slugs", [])
    if not isinstance(slugs, list) or not all(isinstance(s, str) and s for s in slugs):
        raise ConfigError("config key 'slugs' must be a list of repository slugs")

    config = Config(
        source_dir=_path(base, raw["source_dir"], "source_dir"),
        state_dir=_path(base, raw["state_dir"], "state_dir"),
        target=_target(base, raw.get("target"), path),
        poll_interval=_number(raw, "poll_interval", 5.0, minimum=1),
        settle_seconds=_number(raw, "settle_seconds", 60.0),
        events_settle_seconds=_number(raw, "events_settle_seconds", 2.0),
        check_open_files=_bool(raw, "check_open_files", True),
        verify=_bool(raw, "verify", False),
        after_upload=after_upload,
        archive_dir=_path(base, archive_dir, "archive_dir") if archive_dir else None,
        archive_keep_days=keep_days,
        events=_bool(raw, "events", True),
        events_after_upload=_choice(raw, "events_after_upload", "keep", ("keep", "delete")),
        slugs=tuple(slugs),
        quarantine=_choice(raw, "quarantine", "report", QUARANTINE_MODES),
        quarantine_dir=(
            _path(base, raw["quarantine_dir"], "quarantine_dir")
            if "quarantine_dir" in raw
            else None
        ),
    )
    state = config.state_dir.resolve()
    source = config.source_dir.resolve()
    if state == source or state.is_relative_to(source):
        raise ConfigError("state_dir must be outside source_dir")
    if config.archive_dir is not None:
        archive = config.archive_dir.resolve()
        for other, name in ((source, "source_dir"), (state, "state_dir")):
            if archive.is_relative_to(other) or other.is_relative_to(archive):
                raise ConfigError(f"archive_dir and {name} must not contain each other")
    return config
