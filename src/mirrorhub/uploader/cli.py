"""Command line interface: python -m mirrorhub.uploader (or mirrorhub-uploader.pyz).

    run      one pass (systemd timer, cron)
    watch    keep running: events every poll_interval seconds, exports as they appear
    status   what is uploaded, waiting or pending
    test     connect to the target and store, check and delete a probe file
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from mirrorhub import buildinfo
from mirrorhub.uploader import scan, targets
from mirrorhub.uploader.config import Config, load_config
from mirrorhub.uploader.errors import ConfigError, LockError, NotReady, UploaderError
from mirrorhub.uploader.state import State
from mirrorhub.uploader.upload import PassResult, Uploader

CONFIG_ENV = "MIRRORHUB_UPLOADER_CONFIG"
log = logging.getLogger("mirrorhub.uploader")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirrorhub.uploader", description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {buildinfo.describe()}")
    parser.add_argument("--config", type=Path, help=f"TOML file (or set {CONFIG_ENV})")
    parser.add_argument(
        "--log-level", type=str.lower, choices=("debug", "info", "warning", "error"), default="info"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="upload once and exit")
    run.add_argument("--dry-run", action="store_true", help="only show what would be uploaded")
    commands.add_parser("watch", help="keep uploading until SIGTERM/SIGINT")
    commands.add_parser("status", help="show uploaded, waiting and pending exports")
    commands.add_parser("test", help="check the target with a probe file")
    return parser


def _print_result(result: PassResult) -> None:
    for line in result.planned:
        print(f"would upload {line}")
    for line in result.waiting:
        print(f"waiting  {line}")
    for line in result.failures:
        print(f"FAILED   {line}", file=sys.stderr)


def _run(config: Config, dry_run: bool) -> int:
    uploader = Uploader(config, dry_run=dry_run)
    result = uploader.run_pass()
    _print_result(result)
    if not dry_run:
        print(f"uploaded {len(result.exports)} export(s), {len(result.events)} event file(s)")
        if result.purged:
            print(f"deleted {len(result.purged)} archived export(s)")
    return 1 if result.failures else 0


def _watch(config: Config) -> int:
    stop = threading.Event()

    def _stop(signum: int, _frame: FrameType | None) -> None:
        log.info("signal %d: stopping after the current file", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    uploader = Uploader(config, should_stop=stop.is_set)
    log.info(
        "watching %s -> %s (every %gs, settle %gs)",
        config.source_dir,
        targets.describe(config.target),
        config.poll_interval,
        config.settle_seconds,
    )
    reported: set[str] = set()
    while not stop.is_set():
        result = uploader.run_pass()
        # Log each waiting item once, not every pass (the reason text has a counter).
        waiting = {line.split(": ", 1)[0]: line for line in result.waiting}
        for key in sorted(waiting.keys() - reported):
            log.info("waiting: %s", waiting[key])
        reported = set(waiting)
        stop.wait(config.poll_interval)
    return 0


def _status(config: Config) -> int:
    state = State(config.state_dir)
    now = time.time()
    for export in scan.find_exports(config.source_dir, config.slugs):
        if state.export_uploaded(export.slug, export.export_id):
            print(f"uploaded  {export.remote}  (still in the drop folder)")
            continue
        try:
            scan.check_export_ready(export, config.settle_seconds, now, config.check_open_files)
        except NotReady as exc:
            print(f"waiting   {export.remote}: {exc}")
        else:
            print(f"pending   {export.remote}")
    if config.archive_dir is not None and config.archive_dir.is_dir():
        archived = [
            path
            for path in config.archive_dir.glob("*/*")
            if scan.EXPORT_ID_RE.fullmatch(path.name) and path.is_dir()
        ]
        retention = (
            f"kept {config.archive_keep_days:g} days"
            if config.archive_keep_days is not None
            else "kept forever"
        )
        print(f"archive: {len(archived)} export(s) in {config.archive_dir} ({retention})")
    events = scan.find_events(config.source_dir)
    keep = config.events_after_upload == "keep"
    pending = [e for e in events if not (keep and state.event_uploaded(e.name))]
    print(f"event files: {len(pending)} pending, {len(events) - len(pending)} uploaded")
    for record in state.uploaded_exports()[-10:]:
        print(
            f"recent    {record.get('slug')}/{record.get('export_id')}  "
            f"{record.get('bytes')} bytes  {record.get('uploaded_at')}"
        )
    return 0


def _test(config: Config) -> int:
    name = f".mirrorhub-uploader-probe-{os.getpid()}"
    data = b"mirrorhub uploader probe\n"
    client = targets.connect(config.target)
    try:
        client.put(io.BytesIO(data), name)
        try:
            size: int | None = client.size(name)
        except targets.SizeUnsupported as exc:
            print(f"warning: {exc}; upload sizes will not be checked")
            size = len(data)
        client.delete(name)
    finally:
        client.close()
    if size != len(data):
        print(f"target reported {size} bytes for the probe, expected {len(data)}", file=sys.stderr)
        return 1
    print(f"ok: {targets.describe(config.target)} accepts uploads (store, SIZE, delete)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; returns the exit code (0 ok, 1 failures, 2 config/lock errors)."""
    arguments = _parser().parse_args(argv)
    logging.basicConfig(
        level=arguments.log_level.upper(),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    config_path = arguments.config or (
        Path(os.environ[CONFIG_ENV]) if os.environ.get(CONFIG_ENV) else None
    )
    if config_path is None:
        print(f"error: --config or {CONFIG_ENV} is required", file=sys.stderr)
        return 2
    try:
        config = load_config(config_path)
        if arguments.command == "status":
            return _status(config)
        if arguments.command == "test":
            return _test(config)
        with State(config.state_dir).locked():
            if arguments.command == "watch":
                return _watch(config)
            return _run(config, arguments.dry_run)
    except (ConfigError, LockError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except UploaderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
