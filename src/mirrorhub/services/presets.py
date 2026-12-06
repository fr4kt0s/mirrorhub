"""Presets: editable seed data, cloned into repositories. Never hard-coded behaviour."""

from __future__ import annotations

from typing import Any

from sqlmodel import Session, col, select

from mirrorhub.models import Preset, Repository, default_retry_policy
from mirrorhub.services import appsettings, audit

# Names of seed presets the admin deleted; seed() does not bring them back.
REMOVED_SEEDS_KEY = "presets_removed_seeds"

DEBIAN_SECTIONS = ["main", "contrib", "non-free", "non-free-firmware"]
UBUNTU_SECTIONS = ["main", "restricted", "universe", "multiverse"]

SEED_PRESETS: list[dict[str, Any]] = [
    {
        "name": "Debian 12 (bookworm)",
        "kind": "apt",
        "config": {
            "kind": "apt",
            "tool": "debmirror",
            "method": "https",
            "upstream_host": "deb.debian.org",
            "upstream_root": "/debian",
            "suites": ["bookworm", "bookworm-updates", "bookworm-backports"],
            "sections": DEBIAN_SECTIONS,
            "architectures": ["amd64"],
            "arch_exclude": [],
            "include_source": False,
            "diff_mode": "use",
            "cleanup_mode": "post",
            "verify_signatures": True,
            "rsync_extra": [],
            "include_patterns": [],
            "exclude_patterns": [],
            "extra_args": [],
            "bwlimit_kbps": 0,
            "export_mode": "incr",
            "export_format": "tar.zst",
            "export_split_mb": 0,
            "chain_export": False,
            "index_check": "block",
            "signature_check": "block",
            "max_release_age_days": 0,
            "signing_keys": [
                "B8B80B5B623EAB6AD8775C45B7C5D7D6350947F8",
                "4D64FEC119C2029067D6E791F8D2585B8783D481",
                "04B54C3CDCA79751B16BC6B5225629DF75B188BD",
            ],
            "enabled": True,
        },
    },
    {
        "name": "Ubuntu 24.04 LTS (noble)",
        "kind": "apt",
        "config": {
            "kind": "apt",
            "tool": "debmirror",
            "method": "https",
            "upstream_host": "archive.ubuntu.com",
            "upstream_root": "/ubuntu",
            "suites": ["noble", "noble-updates", "noble-security"],
            "sections": UBUNTU_SECTIONS,
            "architectures": ["amd64"],
            "arch_exclude": [],
            "include_source": False,
            "diff_mode": "use",
            "cleanup_mode": "post",
            "verify_signatures": True,
            "rsync_extra": [],
            "include_patterns": [],
            "exclude_patterns": [],
            "extra_args": [],
            "bwlimit_kbps": 0,
            "export_mode": "incr",
            "export_format": "tar.zst",
            "export_split_mb": 0,
            "chain_export": False,
            "index_check": "block",
            "signature_check": "block",
            "max_release_age_days": 0,
            "signing_keys": ["F6ECB3762474EDA9D21B7022871920D1991BC93C"],
            "enabled": True,
        },
    },
    {
        # Docker's APT repository: one component per channel (stable, test), packages
        # under dists/<suite>/pool/. Import https://download.docker.com/linux/ubuntu/gpg
        # on the Keys page before the first sync. Adjust the suites to your Ubuntu releases.
        "name": "Docker CE (Ubuntu)",
        "kind": "apt",
        "config": {
            "kind": "apt",
            "tool": "debmirror",
            "method": "https",
            "upstream_host": "download.docker.com",
            "upstream_root": "/linux/ubuntu",
            "suites": ["noble"],
            "sections": ["stable"],
            "architectures": ["amd64"],
            "arch_exclude": [],
            "include_source": False,
            "diff_mode": "none",
            "cleanup_mode": "post",
            "verify_signatures": True,
            "rsync_extra": [],
            "include_patterns": [],
            "exclude_patterns": [],
            "extra_args": [],
            "bwlimit_kbps": 0,
            "export_mode": "incr",
            "export_format": "tar.zst",
            "export_split_mb": 0,
            "chain_export": False,
            "index_check": "block",
            "signature_check": "block",
            "max_release_age_days": 0,
            "signing_keys": ["9DC858229FC7DD38854AE2D88D81803C0EBFCD88"],
            "enabled": True,
        },
    },
    {
        "name": "Arch Linux (x86_64)",
        "kind": "arch",
        "config": {
            "kind": "arch",
            "tool": "rsync",
            "method": "rsync",
            "upstream_host": "geo.mirror.pkgbuild.com",
            "upstream_root": "/packages",
            "suites": ["core", "extra", "multilib"],
            "sections": [],
            "architectures": ["x86_64"],
            "arch_exclude": [],
            "include_source": False,
            "diff_mode": "none",
            "cleanup_mode": "post",
            "verify_signatures": True,
            "rsync_extra": [],
            "include_patterns": [],
            "exclude_patterns": [],
            "extra_args": [],
            "bwlimit_kbps": 0,
            "export_mode": "incr",
            "export_format": "tar.zst",
            "export_split_mb": 0,
            "chain_export": False,
            "index_check": "block",
            "signature_check": "block",
            "max_release_age_days": 0,
            "signing_keys": [],
            "enabled": True,
        },
    },
]

# Debian security lives on security.debian.org; the preset note tells the operator to
# add a second repository for bookworm-security rather than mixing hosts.


def _removed_seeds(db: Session) -> list[str]:
    value = appsettings.get(db, REMOVED_SEEDS_KEY, [])
    return [str(name) for name in value] if isinstance(value, list) else []


def seed(db: Session, *, restore: bool = False) -> int:
    """Insert missing seed presets. Idempotent; existing presets are never overwritten.

    Seed presets the admin deleted stay deleted unless ``restore`` is set (the
    "Restore missing seed presets" button), which also forgets those deletions.
    """
    removed: set[str] = set() if restore else set(_removed_seeds(db))
    if restore and _removed_seeds(db):
        appsettings.set_value(db, REMOVED_SEEDS_KEY, [], commit=False)
    created = 0
    for item in SEED_PRESETS:
        if item["name"] in removed:
            continue
        existing = db.exec(select(Preset).where(Preset.name == item["name"])).first()
        if existing is not None:
            continue
        config = dict(item["config"])
        config.setdefault("retry_policy", default_retry_policy())
        db.add(Preset(name=item["name"], kind=item["kind"], config=config, is_seed=True))
        created += 1
    db.commit()
    return created


def list_all(db: Session) -> list[Preset]:
    """Return all presets, by name."""
    return list(db.exec(select(Preset).order_by(col(Preset.name))).all())


def get(db: Session, preset_id: int) -> Preset | None:
    """Return a preset by id."""
    return db.get(Preset, preset_id)


def config_for_repo(repo: Repository) -> dict[str, Any]:
    """Return a repository's settings in the form a preset stores them."""
    config = {
        "kind": repo.kind,
        "tool": repo.tool,
        "method": repo.method,
        "upstream_host": repo.upstream_host,
        "upstream_root": repo.upstream_root,
        "suites": repo.suites,
        "sections": repo.sections,
        "architectures": repo.architectures,
        "arch_exclude": repo.arch_exclude,
        "include_source": repo.include_source,
        "diff_mode": repo.diff_mode,
        "cleanup_mode": repo.cleanup_mode,
        "verify_signatures": repo.verify_signatures,
        "rsync_extra": repo.rsync_extra,
        "include_patterns": repo.include_patterns,
        "exclude_patterns": repo.exclude_patterns,
        "include_regex": repo.include_regex,
        "exclude_regex": repo.exclude_regex,
        "wget_keep_arches": repo.wget_keep_arches,
        "wget_custom_args": repo.wget_custom_args,
        "extra_args": repo.extra_args,
        "extra_files": repo.extra_files,
        "bwlimit_kbps": repo.bwlimit_kbps,
        "retry_policy": repo.retry_policy,
        "export_mode": repo.export_mode,
        "export_format": repo.export_format,
        "export_split_mb": repo.export_split_mb,
        "chain_export": repo.chain_export,
        "index_check": repo.index_check,
        "signature_check": repo.signature_check,
        "signing_keys": repo.signing_keys,
        "max_release_age_days": repo.max_release_age_days,
        "enabled": repo.enabled,
    }
    if repo.tool == "rsync":
        config["method"] = "rsync"
        config["diff_mode"] = "none"
        config["cleanup_mode"] = "none"
        config["include_source"] = False
        config["rsync_extra"] = []
    elif repo.tool == "wget":
        config["diff_mode"] = "none"
        config["cleanup_mode"] = "none"
        config["include_source"] = False
        config["rsync_extra"] = []
    return config


def save_from_repo(
    db: Session, repo: Repository, name: str, *, actor: str, ip: str = "", overwrite: bool = False
) -> Preset:
    """Save a repository's settings as a preset (ValueError if the name exists)."""
    clean = name.strip()[:128] or repo.name
    existing = db.exec(select(Preset).where(Preset.name == clean)).first()
    if existing is not None and not overwrite:
        raise ValueError(f"preset '{clean}' already exists")
    config = config_for_repo(repo)
    if existing is not None:
        existing.config = config
        existing.kind = repo.kind
        db.add(existing)
        preset = existing
        action = "preset.update"
    else:
        preset = Preset(name=clean, kind=repo.kind, config=config, is_seed=False)
        db.add(preset)
        action = "preset.create"
    audit.record(
        db,
        actor=actor,
        ip=ip,
        action=action,
        target_type="preset",
        target_id=clean,
        detail={"from_repository": repo.slug},
        commit=False,
    )
    db.commit()
    db.refresh(preset)
    return preset


def delete(db: Session, preset: Preset, *, actor: str, ip: str = "") -> None:
    """Delete a preset; a deleted seed preset is remembered and not seeded again."""
    audit.record(
        db,
        actor=actor,
        ip=ip,
        action="preset.delete",
        target_type="preset",
        target_id=preset.name,
        detail={"was_seed": preset.is_seed},
        commit=False,
    )
    seed_names = {item["name"] for item in SEED_PRESETS}
    if preset.is_seed and preset.name in seed_names:
        removed = _removed_seeds(db)
        if preset.name not in removed:
            appsettings.set_value(db, REMOVED_SEEDS_KEY, [*removed, preset.name], commit=False)
    db.delete(preset)
    db.commit()
