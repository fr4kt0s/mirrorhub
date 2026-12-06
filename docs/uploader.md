# MirrorHub uploader (sender side)

Status: experimental. Tested against a minimal FTP server in the test suite
(`tests/test_uploader.py`), not yet against the real diode inbox.

The uploader is a pickup tool in the sense of `export-contract.md`: it carries
published exports and the event files of the file notification channel from the
drop folder (`MIRRORHUB_EXPORT_DIR`) to a target. The first target is an FTP
server (plain FTP or explicit FTPS); a local directory (NFS mount, USB disk) works
the same way. Other transports can be added in `src/mirrorhub/uploader/targets.py`.

## Build and installation

Like the importer, the uploader needs only the Python standard library (3.11 or
newer) and is built as one file:

    make uploader                      # or: python3 scripts/build_uploader.py
    # -> dist/mirrorhub-uploader.pyz and dist/mirrorhub-uploader.pyz.sha256

    cp uploader.example.toml /etc/mirrorhub/uploader.toml   # and edit it
    python3 dist/mirrorhub-uploader.pyz --config /etc/mirrorhub/uploader.toml test
    python3 dist/mirrorhub-uploader.pyz --config /etc/mirrorhub/uploader.toml run --dry-run

Without the archive, `python3 -m mirrorhub.uploader …` from a checkout (`src/` on
`PYTHONPATH`) works the same way. The config path can also be set with
`MIRRORHUB_UPLOADER_CONFIG`.

Run it as a user that can read the drop folder (and write it for `after_upload =
"delete"` or `"move"`), on the host that mounts it.

## Commands

| Command | Purpose |
| --- | --- |
| `run [--dry-run]` | One pass, then exit (systemd timer, cron). |
| `watch` | Keep running: a pass every `poll_interval` seconds until SIGTERM/SIGINT. |
| `status` | Uploaded, waiting and pending exports; pending event files. |
| `test` | Connect, store a probe file, check its size, delete it. |

Exit codes: 0 ok (waiting exports are not an error), 1 an upload failed,
2 configuration error or another uploader holds the lock. `run` and `watch` take
`<state_dir>/uploader.lock`, so a timer run and a running `watch` never overlap.

## What is uploaded when

- **Event files** (`<drop>/_events/*.json`, `*.log`) go out immediately: at the
  start of every pass and, while a large export is being uploaded, between its
  files at least every `poll_interval` seconds. They only need
  `events_settle_seconds` (default 2) of quiet. Each `.log` goes before the
  `.json` of the same event.
- **Exports** (`<drop>/<slug>/<export-id>/`) go out only after `.done` exists,
  slug by slug, oldest export id first. A slug stops at the first export that is
  not ready or fails, so an incremental export never reaches the target before
  the export it builds on.

## Safety against files that are still being written

Before a file is uploaded, all of these must hold:

1. **Contract.** Only directories with `.done` (written last by the exporter);
   `*.tmp` directories, hidden temporary files (`.<name>.tmp`) and other `_`
   directories are ignored. An unexpected hidden file or a symlink inside an
   export blocks it.
2. **Quiet period.** Neither the export directory nor any of its files changed
   for `settle_seconds` (default 60). Both mtime *and* ctime count: ctime cannot be
   set back from user space and also moves on rename and truncation, so a file
   whose mtime was preserved (`cp -p`, `touch -d`) still has to wait. A new file in
   the export changes the directory's mtime.
3. **Open writers.** No process on this host holds one of the files open for
   writing (`/proc/<pid>/fdinfo`; `check_open_files`, default on). Best effort:
   writers of other users are only visible to root, writers on other NFS clients
   not at all — that is what the quiet period is for.
4. **Snapshot.** Inode, size, mtime and ctime are recorded before the upload and
   compared with the open file before and after it and with the path afterwards.
   Exactly the recorded size is sent. Any change discards the file on the target;
   the export is retried in a later pass, after a new quiet period.
5. **Optional hash check.** `verify = true` runs `mirrorhub.verify` (all
   SHA-256 sums of `MANIFEST.sha256`) before the upload, and checks afterwards
   that nothing changed while it ran.

## Layout on the target

    <remote_dir>/<slug>/<export-id>/<files>   exports, .done last
    <remote_dir>/_events/<name>               event files

Files are copied as they are, under their own names: no temporary names, no
rename on the target. After each file the uploader compares its size on the
target (FTP `SIZE`; if the server does not implement it, this check is skipped
with a warning).

An export's `.done` is uploaded after all other files and after a last check
that the local export is unchanged. While an export is being uploaded, its
directory on the target exists without `.done`; a receiver that follows the
contract ignores it until `.done` arrives.

A file whose upload fails or is aborted is deleted on the target, and the export
is sent again in a later pass, every file completely (no resume). Only an export
whose `.done` is already on the target counts as complete and is recorded
without sending anything (for example after the state directory was lost).

## Event files (no .done)

`_events/` has no `.done`, and needs none: every event is a single small file
that the sender writes under a hidden temporary name (`.<name>.tmp`) and then
renames, so a visible `*.json` or `*.log` is always complete. If the job log is
attached (`full`), the `.log` is renamed into place before the `.json`, so the
`.json` marks the event as complete. The uploader therefore

- skips hidden files and everything that is not `*.json` or `*.log`,
- still waits `events_settle_seconds` (default 2) of quiet and checks for open
  writers and the before/after snapshot, like for export files,
- uploads each `.log` before the `.json` of the same event, oldest event first,
- deletes a partly sent event file on the target and sends it again later.

On the target, an event file is visible under its name while it is being
written (a few KB, usually a fraction of a second). A receiver that cannot
tolerate that should only pick up event files that have not changed for a few
seconds.

## Quarantine incidents

The sender moves files that fail its integrity check into incidents below
`_quarantine/<slug>/<incident>/` (operations handbook 4.12). By default
(`quarantine = "report"`) the uploader leaves them alone: the report reaches
the receiver as event `quarantine` in `_events/`, the files stay on the sender
for the investigation. With

```toml
quarantine = "files"
# quarantine_dir = "/mnt/repository/export/_quarantine"   # default: <source_dir>/_quarantine
```

it also uploads each complete incident (`.done` present) to
`_quarantine/<slug>/<incident>/` on the target: `files.tar`, `report.json`,
`report.json.sha256`, then `.done`. An incident is uploaded again when its
report changes (a later attempt of the same sync added files). Nothing is moved
or deleted on the sender. The importer never imports anything from
`_quarantine/`; `importer status` lists what arrived. The files are evidence of
a possibly tampered upstream: open them only on an isolated system.

## After the upload

`<state_dir>/exports/<slug>/<export-id>.json` records each uploaded export
(files, bytes, target, time) and prevents a second upload. Then, by
`after_upload`:

- `keep` (default): the export stays in the drop folder; the sender's
  housekeeping does not remove published exports, so clean up yourself or use
  one of the other modes.
- `delete`: `.done` first (so a half-deleted directory is never "published"),
  then the files and the directory.
- `move`: the whole directory to `archive_dir/<slug>/<export-id>/` (a rename on
  the same filesystem), right after the export's `.done` reached the target. The
  contract prefers moving whole directories. `archive_dir` must lie outside
  `source_dir` and `state_dir`.

With `move`, `archive_keep_days` sets how long archived exports are kept (default:
forever). After every pass the uploader deletes `archive_dir/<slug>/<export-id>/`
directories that were moved more than that many days ago; the time of the move is
recorded in the state (for directories without a record, the directory's ctime
counts, which the move sets). Only directories named like an export id are
deleted, never other files, and no symlink is followed; empty `<slug>` directories
are removed too. `run --dry-run` lists what would be deleted, `status` shows how
many exports the archive holds.

Event files are either marked in `<state_dir>/events/` (`events_after_upload =
"keep"`; the sender deletes them after the channel's retention, and markers of
vanished files are pruned) or deleted after the upload (`"delete"`).

## Credentials and TLS

The password comes from `MIRRORHUB_UPLOADER_PASSWORD`, else `target.password_file`,
else `target.password`; a config file with `password` must not be readable by
group or others (the uploader refuses it). Use `tls = true` (explicit FTPS, AUTH
TLS with protected data channel) wherever the server supports it; `ca_file` names
a private CA. Passive mode is the default; the address in the server's PASV reply
is ignored in favour of the control connection's (ftplib default), which helps
behind NAT. File names are restricted to a safe character set, so no name can
inject FTP commands.

## systemd

Service for `watch` (exports and events go out as soon as they are ready):

    [Unit]
    Description=MirrorHub uploader
    After=network-online.target remote-fs.target
    Wants=network-online.target

    [Service]
    User=mirrorhub-upload
    ExecStart=/usr/bin/python3 /opt/mirrorhub/mirrorhub-uploader.pyz --config /etc/mirrorhub/uploader.toml watch
    Restart=on-failure
    RestartSec=30

    [Install]
    WantedBy=multi-user.target

Alternatively a timer running `run` every minute; events then go out once a minute.
