"""Tests for the sender-side uploader (mirrorhub.uploader), against a real FTP server."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ftpserver import FtpServer
from mirrorhub.uploader import targets
from mirrorhub.uploader.config import Config, DirectoryTarget, FtpTarget, load_config
from mirrorhub.uploader.errors import ConfigError
from mirrorhub.uploader.upload import Uploader

FULL = "20261201T100000Z-full"
INCR = "20261202T100000Z-incr"
LATER = time.time() + 3600  # a clock for which every file is long quiet


def make_export(source: Path, slug: str, export_id: str, done: bool = True) -> Path:
    directory = source / slug / export_id
    directory.mkdir(parents=True)
    (directory / "data.tar.zst.00000").write_bytes(os.urandom(300_000))
    (directory / "data.tar.zst.00001").write_bytes(os.urandom(1000))
    for name in ("manifest.json", "files.json", "MANIFEST.sha256"):
        (directory / name).write_text("{}\n")
    (directory / "deleted.txt").write_text("")
    if done:
        (directory / ".done").write_text(f"{export_id}\n")
    return directory


@pytest.fixture
def remote(tmp_path: Path) -> Iterator[tuple[FtpServer, Path]]:
    root = tmp_path / "ftproot"
    (root / "inbox").mkdir(parents=True)
    with FtpServer(root) as server:
        yield server, root / "inbox"


def ftp_config(tmp_path: Path, server: FtpServer, **overrides: object) -> Config:
    target = FtpTarget(
        host="127.0.0.1", port=server.port, user="up", password="secret", remote_dir="/inbox"
    )
    values: dict[str, object] = {
        "source_dir": tmp_path / "drop",
        "state_dir": tmp_path / "state",
        "target": target,
        "check_open_files": True,
    }
    values.update(overrides)
    (tmp_path / "drop").mkdir(exist_ok=True)
    return Config(**values)  # type: ignore[arg-type]


def tree(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


# -- full round trip -------------------------------------------------------------------


def test_uploads_exports_in_order_and_events(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    make_export(config.source_dir, "ubuntu", FULL)
    make_export(config.source_dir, "ubuntu", INCR)
    events = config.source_dir / "_events"
    events.mkdir()
    (events / "evt-1.log").write_text("log\n")
    (events / "evt-1.json").write_text("{}\n")
    (events / ".evt-2.json.tmp").write_text("half")  # exporter still writing: skipped
    (events / "notes.txt").write_text("not an event")  # only *.json and *.log

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert result.failures == []
    assert result.exports == [f"ubuntu/{FULL}", f"ubuntu/{INCR}"]
    assert result.events == ["evt-1.log", "evt-1.json"]
    for export_id in (FULL, INCR):
        local = config.source_dir / "ubuntu" / export_id
        for path in local.iterdir():
            assert (inbox / "ubuntu" / export_id / path.name).read_bytes() == path.read_bytes()
    assert tree(inbox / "_events") == {"evt-1.log", "evt-1.json"}
    # stored as they are: no temporary names, no rename
    assert not any(line.startswith(("RNFR", "RNTO")) for line in server.log)
    assert not any(".part" in line for line in server.log)
    # .done is the last file stored for each export, after all data
    stores = [line for line in server.log if line.startswith("STOR")]
    full = [line for line in stores if FULL in line]
    assert full[-1].endswith(f"{FULL}/.done")
    assert stores.index(full[-1]) < stores.index(next(s for s in stores if INCR in s))

    # second pass: nothing new
    again = Uploader(config, clock=lambda: LATER).run_pass()
    assert again.exports == [] and again.events == [] and again.failures == []


def test_without_done_nothing_is_uploaded(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    make_export(config.source_dir, "ubuntu", FULL, done=False)
    (config.source_dir / "ubuntu" / f"{INCR}.tmp").mkdir()

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert result.exports == [] and result.failures == []
    assert tree(inbox) == set()
    assert not any(line.startswith("USER") for line in server.log)  # no work, no connection


# -- safety against files being written ------------------------------------------------


def test_recent_files_wait_and_block_later_exports(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server, settle_seconds=60)
    full = make_export(config.source_dir, "ubuntu", FULL)
    make_export(config.source_dir, "ubuntu", INCR)
    old = time.time() - 600
    for path in [full, *full.iterdir()]:
        os.utime(path, (old, old))  # mtime looks old, but ctime still says "just now"
    result = Uploader(config).run_pass()

    assert result.exports == []
    # only FULL is reported: INCR is not even tried while its base waits
    assert len(result.waiting) == 1 and FULL in result.waiting[0]
    assert "quiet" in result.waiting[0]
    assert tree(inbox) == set()
    assert full.is_dir()


def test_hidden_file_in_export_waits(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    directory = make_export(config.source_dir, "ubuntu", FULL)
    (directory / ".data.tar.zst.00002.tmp").write_bytes(b"x")

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert result.exports == []
    assert "unexpected hidden file" in result.waiting[0]
    assert tree(inbox) == set()


@pytest.mark.skipif(not Path("/proc/self/fdinfo").is_dir(), reason="needs /proc")
def test_file_open_for_writing_waits(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    directory = make_export(config.source_dir, "ubuntu", FULL)
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time; f=open(sys.argv[1],'ab'); print('ok',flush=True); time.sleep(60)",
            str(directory / "data.tar.zst.00001"),
        ],
        stdout=subprocess.PIPE,
    )
    try:
        assert writer.stdout is not None and writer.stdout.readline().strip() == b"ok"
        result = Uploader(config, clock=lambda: LATER).run_pass()
    finally:
        writer.kill()
        writer.wait()

    assert result.exports == []
    assert f"open for writing by pid {writer.pid}" in result.waiting[0]
    assert tree(inbox) == set()

    # without check_open_files the export goes (quiet period alone)
    relaxed = ftp_config(tmp_path, server, check_open_files=False)
    assert Uploader(relaxed, clock=lambda: LATER).run_pass().exports == [f"ubuntu/{FULL}"]


class _GrowingClient:
    """Wraps a client; appends to a source file while the first data part is read."""

    def __init__(self, inner: targets.Client, victim: Path) -> None:
        self.inner = inner
        self.victim = victim

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)

    def put(self, reader: targets.Reader, relative: str) -> None:
        if relative.endswith(f"/{self.victim.name}"):
            first = reader.read(1000)
            with self.victim.open("ab") as handle:
                handle.write(b"more data")
            rest = reader.read()
            self.inner.put(io.BytesIO(first + rest), relative)
        else:
            self.inner.put(reader, relative)


def test_file_changed_during_upload_is_discarded(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    directory = make_export(config.source_dir, "ubuntu", FULL)
    victim = directory / "data.tar.zst.00000"
    uploader = Uploader(
        config,
        clock=lambda: LATER,
        connect=lambda: _GrowingClient(  # type: ignore[arg-type,return-value]
            targets.connect(config.target), victim
        ),
    )

    result = uploader.run_pass()

    assert result.exports == []
    assert "changed during the upload" in result.waiting[0]
    remote_files = tree(inbox)
    assert f"ubuntu/{FULL}/.done" not in remote_files
    # the partly sent file was deleted on the target
    assert f"ubuntu/{FULL}/data.tar.zst.00000" not in remote_files


def test_size_mismatch_on_target_fails(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    make_export(config.source_dir, "ubuntu", FULL)
    server.lie_about_size(-1)

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert result.exports == []
    assert "expected" in result.failures[0]
    assert f"ubuntu/{FULL}/.done" not in tree(inbox)


# -- resume, dedupe, after-upload --------------------------------------------------------


def test_aborted_upload_is_sent_again_completely(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    directory = make_export(config.source_dir, "ubuntu", FULL)
    part = directory / "data.tar.zst.00000"
    # left over from an aborted run: right size, wrong content
    (inbox / "ubuntu" / FULL).mkdir(parents=True)
    (inbox / "ubuntu" / FULL / part.name).write_bytes(b"\0" * part.stat().st_size)

    assert Uploader(config, clock=lambda: LATER).run_pass().exports == [f"ubuntu/{FULL}"]
    assert f"STOR /inbox/ubuntu/{FULL}/{part.name}" in server.log
    assert (inbox / "ubuntu" / FULL / part.name).read_bytes() == part.read_bytes()

    # state lost, but the target has the complete export (.done): recorded, not re-sent
    other = ftp_config(tmp_path, server, state_dir=tmp_path / "state2")
    server.log.clear()
    assert Uploader(other, clock=lambda: LATER).run_pass().exports == [f"ubuntu/{FULL}"]
    assert not any(line.startswith("STOR") for line in server.log)


def test_server_without_size_still_uploads(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    server.without_size()
    config = ftp_config(tmp_path, server)
    make_export(config.source_dir, "ubuntu", FULL)

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert result.failures == [] and result.exports == [f"ubuntu/{FULL}"]
    assert f"ubuntu/{FULL}/.done" in tree(inbox)


def test_after_upload_delete_and_move(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, _inbox = remote
    config = ftp_config(tmp_path, server, after_upload="delete")
    directory = make_export(config.source_dir, "ubuntu", FULL)
    assert Uploader(config, clock=lambda: LATER).run_pass().exports == [f"ubuntu/{FULL}"]
    assert not directory.exists()

    archive = tmp_path / "archive"
    moving = ftp_config(tmp_path, server, after_upload="move", archive_dir=archive)
    make_export(moving.source_dir, "ubuntu", INCR)
    assert Uploader(moving, clock=lambda: LATER).run_pass().exports == [f"ubuntu/{INCR}"]
    assert (archive / "ubuntu" / INCR / ".done").is_file()


def test_archive_keeps_moved_exports_for_keep_days(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, _inbox = remote
    archive = tmp_path / "archive"
    config = ftp_config(
        tmp_path, server, after_upload="move", archive_dir=archive, archive_keep_days=7
    )
    make_export(config.source_dir, "ubuntu", FULL)
    day = 86400.0
    now = {"t": LATER}

    assert Uploader(config, clock=lambda: now["t"]).run_pass().exports == [f"ubuntu/{FULL}"]
    archived = archive / "ubuntu" / FULL
    assert (archived / ".done").is_file()

    now["t"] = LATER + 6 * day  # within the retention: kept
    assert Uploader(config, clock=lambda: now["t"]).run_pass().purged == []
    assert archived.is_dir()

    now["t"] = LATER + 8 * day  # dry run only reports
    dry = Uploader(config, clock=lambda: now["t"], dry_run=True).run_pass()
    assert dry.planned == [f"deletion of archived export ubuntu/{FULL}"]
    assert archived.is_dir()

    result = Uploader(config, clock=lambda: now["t"]).run_pass()
    assert result.purged == [f"ubuntu/{FULL}"] and result.failures == []
    assert not (archive / "ubuntu").exists()  # empty slug directory removed too
    assert archive.is_dir()


def test_archive_cleanup_touches_only_export_directories(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    (archive / "ubuntu" / "notes").mkdir(parents=True)  # not an export id
    (archive / "ubuntu" / "README").write_text("mine")
    old_export = archive / "ubuntu" / FULL
    old_export.mkdir()
    outside = tmp_path / "elsewhere" / FULL  # reachable only through a symlink
    outside.mkdir(parents=True)
    (archive / "debian").symlink_to(tmp_path / "elsewhere")
    target = tmp_path / "target"
    target.mkdir()
    config = Config(
        source_dir=tmp_path / "drop",
        state_dir=tmp_path / "state",
        target=DirectoryTarget(target),
        after_upload="move",
        archive_dir=archive,
        archive_keep_days=1,
    )
    (tmp_path / "drop").mkdir()

    # no state record: the age comes from the directory (ctime), so "now + 2 days"
    result = Uploader(config, clock=lambda: time.time() + 2 * 86400).run_pass()

    assert result.purged == [f"ubuntu/{FULL}"]
    assert (archive / "ubuntu" / "notes").is_dir()
    assert (archive / "ubuntu" / "README").is_file()
    assert outside.is_dir() and (archive / "debian").is_symlink()


def test_events_flow_during_long_export(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    config = Config(
        source_dir=tmp_path / "drop",
        state_dir=tmp_path / "state",
        target=DirectoryTarget(target),
        poll_interval=1,
    )
    make_export(config.source_dir, "ubuntu", FULL)
    events = config.source_dir / "_events"
    events.mkdir()
    ticks = iter(range(10_000))
    late = {"created": False}

    def clock() -> float:
        # Each call advances 2s; once the export upload is running, an event appears.
        if not late["created"] and (target / "ubuntu" / FULL).is_dir():
            (events / "late.json").write_text("{}\n")
            past = time.time() - 60
            os.utime(events / "late.json", (past, past))
            late["created"] = True
        return LATER + 2 * next(ticks)

    result = Uploader(config, clock=clock).run_pass()

    assert result.exports == [f"ubuntu/{FULL}"]
    assert result.events == ["late.json"]
    assert (target / "_events" / "late.json").is_file()


def test_verify_option_rejects_broken_export(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server, verify=True)
    make_export(config.source_dir, "ubuntu", FULL)  # dummy metadata: verification fails

    result = Uploader(config, clock=lambda: LATER).run_pass()

    assert "failed verification" in result.failures[0]
    assert tree(inbox) == set()


# -- configuration ---------------------------------------------------------------------


def write_config(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text)
    path.chmod(mode)
    return path


def test_config_loads_example(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MIRRORHUB_UPLOADER_PASSWORD", "from-env")
    example = Path(__file__).resolve().parents[1] / "uploader.example.toml"
    config = load_config(example)
    assert isinstance(config.target, FtpTarget)
    assert config.target.tls and config.target.password == "from-env"
    assert config.settle_seconds == 60 and config.after_upload == "keep"
    assert "from-env" not in repr(config)


def test_config_password_rules(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MIRRORHUB_UPLOADER_PASSWORD", raising=False)
    body = 'source_dir = "drop"\nstate_dir = "state"\n[target]\nhost = "h"\npassword = "pw"\n'
    loose = write_config(tmp_path / "loose.toml", body, 0o644)
    with pytest.raises(ConfigError, match="readable by group/others"):
        load_config(loose)
    tight = load_config(write_config(tmp_path / "tight.toml", body))
    assert isinstance(tight.target, FtpTarget) and tight.target.password == "pw"

    (tmp_path / "pw.txt").write_text("from-file\n")
    with_file = body.replace('password = "pw"', 'password_file = "pw.txt"')
    config = load_config(write_config(tmp_path / "file.toml", with_file, 0o644))
    assert isinstance(config.target, FtpTarget) and config.target.password == "from-file"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('state_dir = "s"\n[target]\nhost = "h"\n', "source_dir"),
        ('source_dir = "d"\nstate_dir = "d/state"\n[target]\nhost = "h"\n', "outside"),
        (
            'source_dir = "d"\nstate_dir = "s"\nafter_upload = "move"\n[target]\nhost = "h"\n',
            "archive_dir",
        ),
        ('source_dir = "d"\nstate_dir = "s"\n[target]\nhost = "h"\nbogus = 1\n', "unknown keys"),
        (
            'source_dir = "d"\nstate_dir = "s"\n[target]\nhost = "h"\nuser = "a\\r\\nDELE x"\n',
            "single line",
        ),
        ('source_dir = "d"\nstate_dir = "s"\nfoo = 1\n[target]\nhost = "h"\n', "unknown config"),
        (
            'source_dir = "d"\nstate_dir = "s"\narchive_keep_days = 7\n[target]\nhost = "h"\n',
            "needs after_upload",
        ),
        (
            'source_dir = "d"\nstate_dir = "s"\nafter_upload = "move"\narchive_dir = "a"\n'
            'archive_keep_days = 0\n[target]\nhost = "h"\n',
            "> 0",
        ),
        (
            'source_dir = "d"\nstate_dir = "s"\nafter_upload = "move"\narchive_dir = "d/old"\n'
            '[target]\nhost = "h"\n',
            "must not contain",
        ),
    ],
)
def test_config_errors(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path / "c.toml", text))


# -- build and CLI ---------------------------------------------------------------------


def test_build_and_run_zipapp(tmp_path: Path, remote: tuple[FtpServer, Path]) -> None:
    server, inbox = remote
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_uploader.py"
    archive = tmp_path / "mirrorhub-uploader.pyz"
    subprocess.run([sys.executable, str(script), "--output", str(archive)], check=True)
    again = tmp_path / "again.pyz"
    subprocess.run([sys.executable, str(script), "--output", str(again)], check=True)
    assert archive.read_bytes() == again.read_bytes()  # reproducible

    make_export(tmp_path / "drop", "debian", FULL)
    # ctime cannot be set back, so the real clock needs settle_seconds = 0 here
    config = write_config(
        tmp_path / "uploader.toml",
        'source_dir = "drop"\nstate_dir = "state"\nsettle_seconds = 0\n'
        f'[target]\nhost = "127.0.0.1"\nport = {server.port}\nuser = "up"\n'
        'password_file = "pw"\nremote_dir = "/inbox"\n',
    )
    (tmp_path / "pw").write_text("secret\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MIRRORHUB_")}
    env["PYTHONPATH"] = ""  # only the archive's own modules

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(archive), "--config", str(config), *arguments],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            check=False,
        )

    assert run("test").returncode == 0
    dry = run("run", "--dry-run")
    assert dry.returncode == 0 and f"would upload export debian/{FULL}" in dry.stdout
    assert tree(inbox) == set()
    done = run("run")
    assert done.returncode == 0, done.stderr
    assert f"debian/{FULL}/.done" in tree(inbox)
    status = run("status")
    assert f"uploaded  debian/{FULL}" in status.stdout


# -- quarantine ------------------------------------------------------------------------


def _incident(source: Path, report: bytes = b'{"files": []}\n') -> Path:
    directory = source / "_quarantine" / "ubuntu" / "20261206T120000Z-job7"
    directory.mkdir(parents=True)
    (directory / "files.tar").write_bytes(b"tar" * 100)
    (directory / "report.json").write_bytes(report)
    digest = hashlib.sha256(report).hexdigest()
    (directory / "report.json.sha256").write_text(f"{digest}  report.json\n")
    (directory / "state.json").write_text('{"state": "open"}\n')
    (directory / ".done").write_text("")
    return directory


def test_quarantine_stays_on_the_sender_by_default(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server)
    _incident(config.source_dir)
    result = Uploader(config, clock=lambda: LATER).run_pass()
    assert result.failures == []
    assert not (inbox / "_quarantine").exists()


def test_quarantine_files_are_uploaded_when_enabled(
    tmp_path: Path, remote: tuple[FtpServer, Path]
) -> None:
    server, inbox = remote
    config = ftp_config(tmp_path, server, quarantine="files")
    incident = _incident(config.source_dir)
    result = Uploader(config, clock=lambda: LATER).run_pass()
    assert result.failures == []
    remote_dir = inbox / "_quarantine" / "ubuntu" / incident.name
    assert tree(remote_dir) == {"files.tar", "report.json", "report.json.sha256", ".done"}
    stores = [line for line in server.log if line.startswith("STOR")]
    assert stores[-1].endswith(".done")  # last

    # Uploaded once; again only when the report changes (a later attempt added files).
    before = len(server.log)
    Uploader(config, clock=lambda: LATER).run_pass()
    assert not any(line.startswith("STOR") for line in server.log[before:])
    new_report = b'{"files": [1]}\n'
    (incident / "report.json").write_bytes(new_report)
    digest = hashlib.sha256(new_report).hexdigest()
    (incident / "report.json.sha256").write_text(f"{digest}  report.json\n")
    Uploader(config, clock=lambda: LATER).run_pass()
    assert (remote_dir / "report.json").read_bytes() == new_report


def test_quarantine_config(tmp_path: Path) -> None:
    text = (
        'source_dir = "drop"\nstate_dir = "state"\nquarantine = "files"\n'
        'quarantine_dir = "/srv/q"\n[target]\ntype = "directory"\npath = "out"\n'
    )
    config = load_config(write_config(tmp_path / "u.toml", text))
    assert config.quarantine == "files"
    assert config.quarantine_dir == Path("/srv/q")
    bad = write_config(tmp_path / "bad.toml", text.replace('"files"', '"all"'))
    with pytest.raises(ConfigError, match="quarantine"):
        load_config(bad)
