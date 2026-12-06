# MirrorHub

MirrorHub configures and runs offline APT and Arch package mirrors and prepares
full or incremental packages for transfer through an external data diode tool.

## Release status

Version 0.11.0: feature complete, acceptance tests on the hosts still open; 1.0.0
follows once `docs/acceptance-p1.md` has passed. Not approved for production
before that. Versioning rules and the changes per version: CHANGELOG.md.

New here or just need the commands from the sender login to the finished import:
[docs/quick-start.md](docs/quick-start.md).

Passing unit tests alone does not establish mirror correctness, export
consistency, secure deployment, or compliance with all project requirements.

Review docs/release-checklist.md before deployment.

Operations (deployment, updates, tests to tick off, key commands, what to do
when something goes wrong): docs/operations-handbook.md. The P1 tests alone, as
a sign-off sheet: docs/acceptance-p1.md.

## Stack

- Python 3.12.
- FastAPI, SQLModel and SQLite.
- Jinja2 and vendored HTMX.
- Docker Compose.
- Caddy internal TLS.
- A universal worker for debmirror, rsync, wget and ftpsync.
- A separate export worker.
- No Redis, Node build process or Docker socket.

## Prerequisites

- A single Linux Docker host.
- Docker Engine and Docker Compose.
- Python 3.12 for local checks; Python 3.10 or newer on the Docker host for the
  smoke test.
- Local project directory and local Docker named volumes.
- Mirror and export directories provisioned for the selected UID/GID.
- DNS or client host entries for the configured HTTPS hostname.
- Internet access during dependency resolution and image builds, or suitable
  internal package registries and mirrors.

Runtime operation does not require a CDN.

## Configuration

Copy .env.example to .env and edit it. Every container reads .env; Compose also
uses it for variable substitution.

### Required for every deployment

| Variable | Default | Purpose |
|---|---|---|
| PUID, PGID | 1000 | Non-root numeric IDs of all containers. Must be able to write the NFS directories. Rebuild images after changing them. |
| HOST_DATA_DIR | /mnt/repository | Host path of the mirror tree, seen as /data in the containers. |
| HOST_EXPORT_DIR | /mnt/repository/export | Host path of the drop folder, seen as /export. |
| HOST_QUARANTINE_DIR | HOST_EXPORT_DIR/_quarantine | Host path of the quarantine, seen as /quarantine in web and the sync workers; must exist (operations handbook 4.12). |
| MIRRORHUB_QUARANTINE_MAX_INCIDENT_MB, _MAX_TOTAL_MB, _KEEP_DAYS | 2048, 20480, 90 | Quarantine limits; above them only the report is kept. Investigated incidents are removed after KEEP_DAYS. |
| MIRRORHUB_HOSTNAME | localhost | Name clients use. Caddy serves exactly this name and issues its internal-CA certificate for it. |
| HTTPS_PORT | 8443 | Published host port. The container port is always 8443. |
| MIRRORHUB_PUBLIC_ORIGIN | https://localhost:8443 | Exact origin in the browser address bar: `https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT>`. Used for CSRF origin checks; a mismatch rejects the login and every form with 403. |
| MIRRORHUB_ADMIN_PASSWORD | empty | Initial admin password. Empty: a one-time password is printed to the first web log. Does not reset an existing account. |

### Optional

| Variable | Default | Purpose |
|---|---|---|
| MIRRORHUB_ADMIN_USERNAME | admin | Initial admin username. |
| MIRRORHUB_SECRET_KEY | generated | Encrypts notification secrets. Empty: generated once and stored on the state volume. Back it up with the database. |
| MIRRORHUB_LOG_FORMAT | text | `text` or `json`. |
| MIRRORHUB_LOG_LEVEL | INFO | Python log level. |
| MIRRORHUB_WORKER_REPLICAS | 3 | Number of universal sync worker containers. |
| MIRRORHUB_WORKER_CONCURRENCY | 1 | Sync jobs per worker container. |
| MIRRORHUB_GLOBAL_CONCURRENCY | 2 | Initial global limit of parallel jobs; later changed on the Settings page. |
| MIRRORHUB_HEARTBEAT_INTERVAL_S | 10 | Initial worker heartbeat interval; Settings page afterwards. |
| MIRRORHUB_HEARTBEAT_STALE_S | 60 | Initial stale-job threshold; Settings page afterwards. |
| MIRRORHUB_LOG_RETENTION_DAYS | 30 | Initial retention of job logs and finished jobs; Settings page afterwards. |
| MIRRORHUB_EXPORT_META_KEEP | 30 | Export metadata copies kept per repository on the state volume (minimum 1). Each can be the base of an "incremental since" export. |
| MIRRORHUB_INVENTORY_THREADS | 8 | Threads (inside one process, not containers) that stat and hash files while an inventory is built: export, its post-check, and the sync inventory before "export after sync" (1–64). 8–16 on NFS, 1–4 on a local disk. Old name `MIRRORHUB_EXPORT_WORKERS` is still read, with a warning. |
| MIRRORHUB_SESSION_TTL_S | 28800 | Login session lifetime (minimum 300). |
| MIRRORHUB_LOGIN_MAX_ATTEMPTS | 5 | Failed logins per username and client IP before a lockout. |
| MIRRORHUB_LOGIN_LOCKOUT_S | 300 | First lockout; doubles with each further failure, capped at one hour. |
| MIRRORHUB_MAX_GPG_UPLOAD_BYTES | 2097152 | Maximum size of an uploaded key file. |
| MIRRORHUB_MAX_REQUEST_BODY | 16MB | Largest request body Caddy passes to the web container (Caddy size syntax). Keep it above MIRRORHUB_MAX_GPG_UPLOAD_BYTES and the 1 MiB YAML import limit. |
| MIRRORHUB_TAG | dev | Image tag. Set it to the version (e.g. `0.9.0`) to keep the previous images for a rollback. |

### Proxy network

Caddy and the web container share a private network. Change these only if
172.31.254.0/28 overlaps a network the Docker host can reach, and then change all
three together:

| Variable | Default | Rule |
|---|---|---|
| MIRRORHUB_FRONTEND_SUBNET | 172.31.254.0/28 | Free private subnet. |
| MIRRORHUB_FRONTEND_IP_RANGE | 172.31.254.8/29 | Inside the subnet; addresses for other containers. |
| MIRRORHUB_PROXY_IP | 172.31.254.2 | Inside the subnet, outside the IP range, not the gateway (.1). |

The web container trusts X-Forwarded-For only from MIRRORHUB_PROXY_IP. Changing
these values requires `docker compose down` before `docker compose up -d`,
because Docker cannot change an existing network.

### Storage rules

HOST_DATA_DIR, HOST_EXPORT_DIR and the quarantine directory (HOST_QUARANTINE_DIR,
default HOST_EXPORT_DIR/_quarantine) are host-side mount sources. Create them
before starting Compose (also the quarantine directory when upgrading to a
release with it), and arrange ownership and permissions on the NFS server when
NFS is used.

Do not put SQLite, its WAL files, the project directory or local worker guard
files on NFS. They live on the local `state` volume, together with sync
inventories, the hash cache and export metadata copies.

The repository ships docker-compose.override.yml, which Compose loads
automatically. It builds the proxy image with your PUID/PGID and supplies the
MIRRORHUB_PUBLIC_ORIGIN default.

## Dependencies and lockfiles

Install uv in a Python 3.12 tooling environment:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install uv
```

Resolve and export dependencies:

```sh
.venv/bin/python -m uv lock
.venv/bin/python -m uv export \
  --locked \
  --no-dev \
  --no-emit-project \
  --format requirements-txt \
  --output-file requirements.txt
```

Commit uv.lock and the generated requirements.txt.

Do not use a comment-only requirements.txt. Do not fabricate hashes or replace
the hashed export with pip freeze.

The Dockerfile installs the runtime requirements with --require-hashes.

Install the locked development environment:

```sh
.venv/bin/python -m uv sync --locked
```

Review resolved dependency versions and vulnerabilities before release.

Base images and operating-system packages also need a controlled update policy;
the Python lockfile does not pin them.

## Vendored browser assets

Run the existing vendor script on a connected machine:

```sh
sh scripts/vendor_htmx.sh
```

The script saves the file only if its SHA-384 hash matches `EXPECTED_SHA384`,
the integrity value htmx publishes for the pinned version; commit the file.
`tests/test_vendored_assets.py` checks the committed file against the same value.
To update htmx, change `VERSION` and `EXPECTED_SHA384` (from htmx's documentation,
not from the downloaded file) together.

## First deployment

Run all commands on the Docker host in the project directory.

1. Create the host directories and give them to PUID:PGID. On NFS with
   root_squash, set the ownership on the NFS server instead:

   ```sh
   sudo mkdir -p /mnt/repository/export
   sudo chown -R 1000:1000 /mnt/repository
   ```

2. Create and edit .env (see Configuration):

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

3. Check that the proxy subnet is free. 172.31.254.x must not appear:

   ```sh
   docker network ls -q | xargs docker network inspect -f '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
   ip -4 route
   ```

4. Validate, build and start:

   ```sh
   docker compose config --quiet
   docker compose build
   docker compose up -d
   docker compose ps
   ```

   All services must become `healthy`; init-volumes ends as `exited (0)`.

   The web process runs the database migrations before starting. Workers wait
   for the schema. The web process is single-instance because it owns the
   scheduler.

5. Check the database revision. It must equal the newest file in
   migrations/versions:

   ```sh
   docker compose exec web python -c "import sqlite3; print(sqlite3.connect('/var/lib/mirrorhub/db/mirrorhub.sqlite3').execute('select version_num from alembic_version').fetchone()[0])"
   ls migrations/versions
   ```

6. Export the internal CA certificate and install it on the clients (see TLS
   trust):

   ```sh
   make root-cert
   ```

7. Open MIRRORHUB_PUBLIC_ORIGIN in a browser and log in (see Initial login).

8. Import the archive keys on the *GPG keys* page (*Mirrors → GPG keys*), then create the first repository.

9. Run the smoke test (see Testing):

   ```sh
   MIRRORHUB_URL=https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT> sh scripts/smoke_test.sh
   ```

## Upgrading

1. Read CHANGELOG.md and the commit log for new .env variables and migrations:

   ```sh
   git fetch origin
   git log --oneline HEAD..origin/master
   git diff HEAD..origin/master -- .env.example migrations/versions
   ```

2. Back up the database (see Backup).

3. Update the code and add new variables from .env.example to .env (the
   comparison needs bash):

   ```sh
   git switch master
   git pull
   diff <(grep -o '^[A-Z_]*=' .env.example | sort) <(grep -o '^[A-Z_]*=' .env | sort)
   ```

   Lines starting with `<` exist only in .env.example. Their defaults apply
   unless you add them to .env.

4. Rebuild and restart. Use `docker compose down` first when the proxy network
   changed (new or changed MIRRORHUB_FRONTEND_* or MIRRORHUB_PROXY_IP values, or
   an upgrade that introduces them). Volumes are kept.

   ```sh
   docker compose down                     # only when the network changed
   docker compose build --pull
   docker compose up -d --remove-orphans
   docker compose ps
   ```

   `--pull` fetches newer base images. Cached build layers keep the Debian
   packages (rsync, wget, gpgv …) at the version of the first build: once a month
   and after security advisories rebuild with `docker compose build --pull
   --no-cache` (operations handbook, section 4.10).

   `--remove-orphans` removes containers of services that no longer exist, for
   example the old per-tool workers.

5. Check the database revision (First deployment, step 5) and run the smoke
   test.

## Initial login

The default administrator username is admin (MIRRORHUB_ADMIN_USERNAME).

Set MIRRORHUB_ADMIN_PASSWORD before first start, or retrieve the one-time
generated password from the first web startup log.

The bootstrap environment variable does not reset an existing account.

Protect logs containing generated bootstrap credentials.

## Navigation

The sidebar groups the pages; the addresses stay the same (`/jobs`, `/exports`, …):

| Group | Pages |
|---|---|
| — | Dashboard |
| Mirrors | Repositories, Presets, GPG keys |
| Operations | Jobs, Exports, Schedules, Quarantine, Storage |
| Administration | Notifications, Settings, Config, Audit log |

Each group can be collapsed; the browser remembers which groups are open, and the
group of the current page is always open. A collapsed group shows when something in
it needs attention (for example open quarantine incidents). Below 860 px a *Menu*
button opens the groups, the theme switch and the logout as a list.

## TLS trust

Export the internal CA certificate:

```sh
make root-cert
```

This copies proxy:/data/caddy/pki/authorities/local/root.crt to
./caddy-root.crt.

Install it into the trust stores of authorized clients through your organization's
normal certificate distribution process.

For command-line diagnostics, prefer explicitly trusting that certificate over
disabling certificate verification.

Changing the Caddy CA volume changes the CA identity. Back up that volume.

## Login and proxy security

- Failed logins are counted per username and client IP. After
  MIRRORHUB_LOGIN_MAX_ATTEMPTS failures that address is locked for
  MIRRORHUB_LOGIN_LOCKOUT_S, doubling with every further failure up to one hour.
  Other addresses can still log in, so an attacker cannot lock the administrator
  out. Counters reset after 24 hours without failures.
- An attacker with many source addresses still gets that many guesses per
  address. Use a strong administrator password.
- The client IP comes from X-Forwarded-For, trusted only from Caddy
  (MIRRORHUB_PROXY_IP). Browsers on the Docker host itself appear as the
  network gateway, for example 172.31.254.1; remote clients appear with their
  own address.
- Each client IP gets at most 10 login attempts per minute. Further attempts are
  rejected without a password check, and only the first rejection per address and
  minute is written to the audit log. At most four password checks (argon2,
  64 MiB each) run at the same time.
- Caddy rejects request bodies larger than MIRRORHUB_MAX_REQUEST_BODY before they
  reach the web container.
- Only the web container receives MIRRORHUB_ADMIN_PASSWORD and
  MIRRORHUB_SECRET_KEY; docker-compose.yml blanks both for the workers, which
  process data from foreign upstreams. Remove MIRRORHUB_ADMIN_PASSWORD from
  `.env` after the first start.
- Expired sessions and login lockout entries older than 24 hours are removed by
  the scheduler every 30 seconds. A live job log stops streaming when the
  session ends.
- `scripts/reset_password.sh` sets a new password, ends all sessions and lifts
  all login lockouts. `--remove-security-keys` also removes all security keys,
  `--security-keys-only` removes only the keys.
- Optional FIDO2 security keys (e.g. YubiKey), registered under *Settings*: log in
  with password **or** key (the key alone needs its PIN), or switch to password
  **and** key (two-factor). Needs `MIRRORHUB_PUBLIC_ORIGIN` with a host name and a
  trusted certificate (Caddy's root certificate imported on the admin computers);
  see the operations handbook, section 4.9.

## UID/GID and NFS

The runtime images create the mirror user with the build-time PUID/PGID.

Rebuild images after changing PUID/PGID.

Pre-provision NFS directories so those numeric IDs can write. NFS root_squash
does not grant the application permission to fix server-side ownership.

The current init-volumes service is a root initialization exception that changes
ownership only on local named volumes. Runtime web, workers and proxy use the
configured non-root identity.

If the requirement is strictly that every service must run non-root, replace
this initialization approach before deployment.

## Alternative NFS named volumes

The supplied Compose file documents an alternative to host-mounted NFS bind
sources.

Example volume definition:

```yaml
volumes:
  mirror_data:
    driver: local
    driver_opts:
      type: nfs
      o: "addr=nas.example.lan,nfsvers=4.2,rw,hard,nconnect=8,rsize=1048576,wsize=1048576,noatime"
      device: ":/export/mirrors"
```

Mount options, readahead and server settings for good throughput:
`docs/operations-handbook.md`, section 4.8.

Apply the same pattern to export_dir.

Do not apply it to the SQLite state or GPG volumes.

Test NFS permissions, rename behavior and fsync support against the actual
server before relying on export publication.

## Sync architecture

A sync job is first converted into a typed `SyncPlan`. The plan records the job,
repository, upstream, target paths and tool-specific configuration.

Each supported tool has an adapter:

- `FtpsyncAdapter` for Debian-style FTPsync mirrors.
- `RsyncAdapter` for generic and Arch rsync mirrors.
- `DebmirrorAdapter` for APT repositories synchronized with debmirror.
- `WgetAdapter` for HTTP directory trees and extra-file downloads.

The adapter validates its plan, delegates to the tool-specific builder and
interprets the runner result. The shared `SyncAdapter` base class handles common
success, failure and cancellation interpretation.

The worker executes sync jobs only through these adapters. Tool-specific builders
remain responsible for command construction, validation and tool-specific safety
rules.

## Repository setup

Create a repository directly or clone an editable preset. Deleted seed presets
stay deleted, also across restarts; *Restore missing seed presets* on the Presets
page brings them back.

For APT, configure suites, components and architectures explicitly.

Import the relevant archive verification keys on the *GPG keys* page (*Mirrors → GPG keys*).

Keep signature checking enabled unless a documented exception is necessary.
Disabling it requires explicit confirmation and produces an audit entry.

For generic wget repositories, choose the download mode: *Whole directory tree*
mirrors everything below the upstream root (optionally filtered by regex);
*File list* downloads only the listed files, one URL per line. A plain URL is
stored under its URL path; `URL -> relative/path` sets the target path.
In tree mode, *Architectures to keep* (e.g. `amd64, i386`) skips all other
known architectures, and the form shows the complete wget command, which can
be edited by hand within an allowlist of options; details in
`docs/operations-handbook.md` 4.6.

The web data mount is read-only. Workers write mirror data.

Review the known limitations in docs/release-checklist.md before
starting large or production mirrors.

## Worker scaling

The `worker` service is a universal sync worker. It handles FTPsync, rsync,
debmirror and wget jobs.

Set the number of worker containers in `.env`:

```sh
MIRRORHUB_WORKER_REPLICAS=3
```

Apply the change with:

```sh
docker compose up -d
```

Alternatively, override the replica count for one deployment:

```sh
docker compose up -d --scale worker=3
```

Each worker can run multiple jobs concurrently:

```sh
MIRRORHUB_WORKER_CONCURRENCY=2
```

For example, three workers with a concurrency of two can run up to six sync
jobs in parallel, subject to the configured global concurrency limit and
per-repository locks.

The SQLite queue enforces the configured global concurrency limit.

Repository guards on the local state volume protect execution against overlap
with a stale process. A repository is never synchronized concurrently by two
jobs.

Do not scale web or distribute these services across multiple Docker hosts.

## Jobs and schedules

Jobs support manual start, dry run and cancellation.

Cron expressions use five fields and are read in the schedule time zone: UTC by
default, or an IANA name such as `Europe/Berlin` set under *Schedules → Time
zone*. With a local zone a daily 03:00 job runs at 03:00 local time in summer and
winter; saving the zone recomputes every schedule's next run. *Next run* and *Last
run* (schedules page, dashboard) are shown in that zone; job and audit times stay
in UTC.

The scheduler runs in web. A disabled repository is skipped by scheduled syncs.

Stopping a subprocess sends SIGTERM, followed by SIGKILL after its grace period.

Exports cancel cooperatively until publication begins.

The job page shows the last 200 lines of the job log, live while the job runs.
**Download job log** gives the complete log of any job (sync, export, rehash;
while it runs: as far as written). ftpsync jobs also offer **Download rsync log**
("Inspect FTPsync job logs").

Finished jobs are deleted together with their logs after the job and log
retention from the Settings page (default 30 days; checked once an hour). The
newest finished job of each repository and job type is always kept, and so is
any job whose notification has not been queued yet. Deleting a job by hand also
deletes its log file.

Job ids are never reused (SQLite `AUTOINCREMENT`, migration 0006), and each job
log is `<state>/logs/jobs/<id>.log`. Every run starts with a header line such as
`# run job 18 attempt 1 repo packages.linuxmint.com type sync tool ftpsync worker … started …`;
retries append to the same file. A log file found before a job's first run
belongs to an earlier job with the same id (ids were reused before 0006); the
worker moves it to `<id>.stale-<UTC time>.log`, which the log retention removes.

"Export after a successful sync" can be set on the repository and on each
schedule:

- Repository checkbox: applies to manual syncs and to schedules set to "Use the
  repository setting" (the default for new schedules).
- Schedule "Always" or "Never": overrides the repository for syncs started by
  that schedule.

Only a sync that chains an export writes a sync inventory; it is deleted after
the export succeeded. Leftovers older than seven days are removed automatically.

A schedule runs one job type: *Sync*, *Export* (in the repository's export mode)
or *Rehash*. "Export after a successful sync" applies to sync schedules only.
*Edit* on the Schedules page changes every field of a schedule (repository, job
type, time, enabled, export after sync); saving recomputes the next run. The
audit entry `schedule.update` lists the changed fields.

The *When* box builds the cron expression: *Repeat* every hour (at a minute),
every 2–12 hours (from a start time), daily, weekly on ticked weekdays or monthly
on a day, plus the time in the schedule time zone. The expression below it stays editable; an
expression the helper cannot show (e.g. `*/5 * * * *`) sets *Repeat* to
*Custom*. Under the field: a plain-English description and the next three runs
in the schedule time zone (with UTC also in the browser's local time). The schedules
page groups the schedules in collapsible sections *Sync*, *Export* and *Rehash*
(count, enabled, next run), each sorted by repository; whether a section is open
is remembered in the browser. The schedules table shows the
description below each expression; *Preset* is filled in when the expression
equals one of the presets.

### Rehash

Exports trust the hash cache for files whose inode, size, mtime and ctime are
unchanged. Content that changes without any stat change (silent disk corruption,
block-level edits on the storage) is not seen that way. A *Rehash* job (Jobs page,
or a schedule, e.g. monthly `0 4 1 * *`) reads every file once in the export
worker, compares each digest with a cache entry whose stat key still matches and
rebuilds the cache. It uses `MIRRORHUB_INVENTORY_THREADS` and holds the
repository guard, so syncs and exports of that repository wait for it.

- No difference: the job succeeds; the log line says how many files were read
  and checked.
- Differences: the job fails without a retry (a `job_failed` notification) and
  lists every path in the job log (`content changed without a stat change: …`).
  The old cache entry is kept, so the next incremental export neither sends the
  changed content nor packs the file as unchanged. Check the storage, then
  restore each file (delete it and sync again); a later rehash confirms. A full
  export ignores the cache and would send the current content: fix the files
  first.

## Notifications

1. Create a channel: SMTP, webhook (generic JSON, ntfy, Gotify, Slack) or file.
   An SMTP channel with a username requires TLS (STARTTLS, or implicit TLS on port
   465); without it the password would travel in clear text. Older channels saved
   with a username but without TLS now fail with "smtp login without TLS refused"
   until TLS is enabled. Gotify tokens are sent in the `X-Gotify-Key` header, not
   in the URL.
2. Send a channel test.
3. Create event rules for the events that should use the channel, optionally for
   one repository only.

A channel without rules does not receive events.

Events:

| Event | When |
|---|---|
| job_succeeded | A sync or export job finished successfully. |
| job_failed | A job failed and will not be retried any more. |
| retry_exhausted | Additionally to job_failed, when all attempts were used. |
| export_published | An export was published to the drop folder (export id, mode, base, file and deletion counts, archive size). |
| low_disk | Disk usage crossed the warning or critical threshold from the Settings page. |

Delivery:

- Every job is notified exactly once for its final state, in whatever order jobs
  finish. Retries of a job are not notified until the job succeeds or gives up.
- Events are queued and sent by a background thread in the web container within
  a few seconds. A slow or unreachable target does not delay schedules.
- Failed deliveries are retried after 1, 5, 15 and 30 minutes, then 1, 2 and 4
  hours. After that the delivery is marked failed and an audit entry
  `notify.delivery_failed` is written. The Notifications page lists recent
  deliveries with status and last error.
- Delivery history is kept for 30 days.

### File channel (events through the data diode)

A file channel writes one JSON file per event to `/export/_events/` (that is
`HOST_EXPORT_DIR/_events/` on the host), so the pickup tool can transfer events
together with the exports and a monitoring system on the other side, for example
Checkmk, can read them.

- File names: `<UTC time>-<event>-<repo>-d<delivery id>.json`, for example
  `20261120T214500Z-job_failed-ubuntu-d42.json`.
- Files are written under a hidden temporary name and renamed, so the pickup
  tool never sees a partial file. Collect only `*.json` and `*.log`.
- Job log detail, per channel:
  - `none`: event data only.
  - `tail`: the last N lines of the job log in the field `log_tail` (default 50,
    up to 1000).
  - `full` (verbose): the complete job log as `<same name>.log` next to the JSON;
    the JSON names it in `log_file`.
- Files the pickup tool has not taken are deleted after the channel's retention
  (default 14 days).
- `_events` is reserved: drop-folder housekeeping and the importer ignore
  directories starting with `_`.

Example:

```json
{
  "event": "job_failed",
  "title": "Mirror job 1234 failed",
  "message": "ubuntu: exit code 23. rsync: connection unexpectedly closed",
  "time": "2026-11-20T21:45:00Z",
  "repo": "ubuntu",
  "repo_id": 3,
  "job_id": 1234,
  "job_type": "sync",
  "trigger": "schedule",
  "dry_run": false,
  "status": "failed",
  "exit_code": 23,
  "attempt": 3,
  "max_attempts": 3,
  "error_summary": "rsync: connection unexpectedly closed",
  "created_at": "2026-11-20T20:00:00Z",
  "started_at": "2026-11-20T21:30:03Z",
  "finished_at": "2026-11-20T21:44:58Z",
  "log_tail": ["..."]
}
```

Webhooks in the generic JSON format receive the same fields.

### Importer web UI

`python3 mirrorhub-importer.pyz --config importer.toml serve` (or the Docker image
from `make importer-image`) offers all importer commands in a browser, with live
output: [docs/importer-ui.md](docs/importer-ui.md).

### Checkmk on the receiving side

`contrib/checkmk/mirrorhub_events.py` is a Checkmk local check for the receiving
host. It reads the sender's event files (file channel, after the data diode) and
the importer's event files (`events_dir` in `importer.toml`) and creates services
for syncs, exports, sender disk, imports (including exports published but not yet
imported), the receiver tree and the importer runs. Setup step by step, service and
configuration reference: [docs/checkmk.md](docs/checkmk.md).

Secrets are encrypted using the application secret. Back up that secret together
with the database.

## Data diode exports

Read docs/export-contract.md.

The pickup tool must consume only export directories with .done. It may move
them out of the drop folder and delete them later; moving the whole
`<slug>/<export-id>/` directory at once is preferred.

Incremental exports use complete manifests and SHA-256 comparisons, not a
timestamp-only filter.

Before an export is published, and after every sync, MirrorHub checks the
repository's APT indices (Release, Packages, Sources) and Arch databases
(`*.db`): every file they name must be present with the size and SHA-256 they
give (docs/export-contract.md, "Repository index check"). The repository setting
*Index check before publishing* decides what a finding does:

- `block` (default): the sync is retried while its retry policy has attempts
  left, then fails; the export is refused. The job log lists every finding. On
  the failed job's page, *Export anyway* publishes the current state once with
  the findings recorded in `manifest.json`.
- `warn`: sync and export succeed; the findings go to the job log, the job
  summary and `manifest.json`. For upstream repositories that are inconsistent
  themselves (missing files, unreadable indices). A file with another size or
  SHA-256 than its index names blocks in both modes and is quarantined (below).
- `off`: no index is read.

On the receiver, `check --index` runs the same check (docs/importer.md).

Before the index check, MirrorHub verifies every APT `InRelease` / `Release.gpg`
in the tree with gpgv against the keyring (*Mirrors → GPG keys*), whatever tool
fetched it, and reads the indices only from the signed text. A bad signature, a
Release older than one already accepted (rollback) or a Release replaced after
the check always stops the sync or export. Missing keys, unsigned or expired
Release files, Release files older than *Maximum Release age* and index files
the signed Release does not list stop it in mode `block` and are recorded in
`warn`. Setting *Upstream signature check* per repository (`block` for new
repositories, `warn` after the upgrade to `0013`). *Allowed signing keys* per
repository (migration `0014`, like APT's `signed-by`) limit which keys of the
keyring may sign it; a Release signed only by other keys always blocks. Introduction
and findings: operations handbook, section 4.11.

A file whose size or SHA-256 differs from its index (in every index check mode
but `off`), or a Release file with a bad signature, is never exported: after a
sync the worker moves it out of the mirror into the quarantine (page
*Quarantine*, `HOST_QUARANTINE_DIR`) and syncs again, so it is downloaded anew;
if the upstream serves it wrong again, the sync fails. Only the report crosses
the diode (event `quarantine`), unless the uploader is told otherwise.
Operations handbook, section 4.12.

What MirrorHub keeps on the local state volume:

- `export-meta/<slug>/<export-id>/`: files.json, manifest.json,
  MANIFEST.sha256(.sig) and deleted.txt of each export, written before .done,
  plus a `.published` marker written after .done. The next incremental export
  reads its base from the newest marked copy and does not need or hash the
  previous archive. The newest `MIRRORHUB_EXPORT_META_KEEP` copies (default 30)
  per repository and the newest published one are kept.
- The export history in the database is restored from the marked copies when
  rows are missing (scheduler, before each incremental export, or by hand with
  `docker compose exec web python -m mirrorhub.export.reconcile [--slug <slug>] [--dry-run]`).
  A lost database therefore does not force a full export as long as the state
  volume with export-meta/ is intact.
- `manifests/hashcache-<slug>.json`: SHA-256 cache for unchanged files (same
  inode, size, mtime and ctime). Incremental exports use it; full exports
  rehash every file and rebuild it.

Automatic cleanup in the drop folder (scheduler, about every 30 seconds):

- Empty export directories.
- Export directories holding only metadata files and .done, no archive part,
  unchanged for 24 hours.
- Empty repository directories without a running export.

`.tmp` directories and anything unexpected are never touched. The Exports page
shows for each export whether it is `present`, `partial` or `picked up`.

Exports that still contain archive parts are deleted only by the retention rule
on the Exports page, which also removes their metadata copies. With "chains to
keep" above 0 the scheduler applies the rule once an hour (audit
`exports.retention`, actor `scheduler`); 0 keeps everything.

### Incremental export since an earlier export

If an export was lost on the way to the receiver, do not start over with a full
export:

1. On the receiver, `python -m mirrorhub.importer status --slug <slug>` shows the
   last applied export.
2. On the Exports page, open *Incremental since* for the repository and select
   that export. The new export contains everything that changed since then and
   the deletions.
3. The receiver applies it; exports published in between are skipped as
   superseded when they arrive later.

Only exports whose metadata copy is still kept can be selected. If the
receiver's state is older, run a full export and import it with `--rebase`.

If the base of an incremental export is gone (no metadata copy and no export
directory), the export fails with "run a full export". Run a full export and
import it on the receiver with `--rebase`, or an incremental export since an
export the receiver has applied.

If files are missing or damaged in the receiver's tree, its `check` writes a
repair request (`repair-<slug>.json` with a `.sha256` file). Carry both to the
sender and upload them under *Exports → Repair export*: the repair export resends
only those files and removes extra ones, no full export needed
(`docs/export-contract.md`, "Repair exports").

### Uploader on the sender

`make uploader` builds `dist/mirrorhub-uploader.pyz` (plus `.sha256`), a pickup
tool for the drop folder that needs only the Python standard library: it uploads
event files (`_events/`) immediately and each export once its `.done` exists and
nothing in it changed for `settle_seconds`, to an FTP/FTPS server (or a local
directory). Files are copied as they are (no temporary names), size-checked,
`.done` goes last; an aborted upload is sent again completely. Configuration: `uploader.example.toml`; details, safety checks and a
systemd unit: [docs/uploader.md](docs/uploader.md).

### Importer on the receiver

The receiver needs only the importer, not the application. `make importer` builds
`dist/mirrorhub-importer.pyz` (plus `.sha256`), one file that runs with the Python
3.12 standard library: `python3 mirrorhub-importer.pyz --config importer.toml import --slug <slug>`.
The `check` workflow publishes the same file as artifact `mirrorhub-importer`.
Build it from the same checkout that runs the sender: `--version` and the page
footer show the commit, and the importer warns when an export comes from another
commit. After each import it compares the whole tree with the export's file list
and exits with 11 if files were deleted, changed or added by hand; run
`python3 mirrorhub-importer.pyz --config importer.toml check --all` regularly (for
example weekly from a timer) to find such changes in between. `--output-dir DIR`
writes the complete lists, one file per kind (`missing.txt`, `extra.txt`, …). See
docs/importer.md.

Verify an export:

```sh
docker compose exec worker-export python -m mirrorhub.verify /export/<slug>/<export-id>
```

The verifier uses only the standard library. It validates package checksums and
metadata, not GPG signature authenticity or receiver-side chain application.

Provision signature trust separately.

## Backup

Do not copy only the live mirrorhub.sqlite3 file while WAL activity continues.

Create a consistent backup inside the local state volume:

```sh
docker compose exec web python -m mirrorhub.backup \
  /var/lib/mirrorhub/db/mirrorhub.sqlite3 \
  /var/lib/mirrorhub/backups/mirrorhub-backup.sqlite3
```

The destination must not already exist.

Copy it, together with the export metadata copies, to protected backup storage
**outside the project directory** (a backup inside the checkout can be mixed up
with the code, committed by mistake or removed with the checkout):

```sh
D=$(date +%Y%m%d)
mkdir -p ~/mirrorhub-backups
chmod 700 ~/mirrorhub-backups
docker compose cp \
  web:/var/lib/mirrorhub/backups/mirrorhub-backup.sqlite3 \
  ~/mirrorhub-backups/mirrorhub-$D.sqlite3
docker compose cp web:/var/lib/mirrorhub/export-meta ~/mirrorhub-backups/export-meta-$D
```

The same steps with a dated database file are in the operations handbook
(`docs/operations-handbook.md`, section 2.1).

Also preserve:

- The generated state-volume secret_key, or the externally supplied secret.
- The GPG volume, including any configured signing key.
- The Caddy data volume containing the internal CA.
- .env, uv.lock, requirements.txt and deployment configuration.
- Mirror data according to your retention policy.

The state volume also holds export metadata copies (export-meta/) and the hash
cache (manifests/). Back up export-meta/ together with the database, to a place
outside the project directory and outside the state volume. export-meta/ alone
is enough to restore the export history; without it the next export after a
restore needs a full export first. A missing hash cache only costs time.

Database and filesystem backups taken at different times are not automatically
a consistent application snapshot. For a coordinated recovery point, stop jobs
and services before taking the complete volume/filesystem backup.

Keep signing keys and application secrets encrypted in backup storage.

### Database size and VACUUM

Removed rows (finished jobs, exports, notification deliveries, sessions, login
lockouts) free space inside mirrorhub.sqlite3, which SQLite reuses for new rows;
the file itself does not shrink. The audit log is append-only; only the operator
command below prunes it. To give freed space back to the disk, back up the database, then run
VACUUM with the services stopped:

```sh
docker compose stop worker worker-export web
docker compose run --rm --no-deps web python -m mirrorhub.db vacuum
docker compose up -d
```

It prints the size before and after and runs an integrity check. VACUUM needs
free space of about the database size next to the database (temporary files go
there, not to the small /tmp). Usually only worth it after deleting a lot, for
example many jobs at once.

### Pruning the audit log

Database triggers reject every UPDATE and DELETE on audit_log, so neither the web
interface nor the application can remove entries. An operator with access to the
Docker host can prune entries older than N days (at least 90):

```sh
docker compose stop worker worker-export web
docker compose run --rm --no-deps web python -m mirrorhub.audit purge --older-than-days 365 --dry-run
docker compose run --rm --no-deps web python -m mirrorhub.audit purge --older-than-days 365
docker compose up -d
```

In one transaction the command writes the removed entries to a JSON Lines
archive (default `/var/lib/mirrorhub/backups/audit-archive-<UTC time>.jsonl`,
mode 0600; `--archive PATH` to choose another file, which must not exist), drops
the delete trigger, deletes the entries, creates the trigger again and records
`audit.purge` (actor `cli`) with the cut-off, the count, the id range and the
archive path. If any step fails, nothing is deleted and the trigger stays. It
refuses to run when the trigger is missing. Copy the archive off the host like a
database backup and check it against your retention obligations. Run VACUUM
afterwards to shrink the file.

## Restore

1. Stop the deployment.
2. Restore the database into the local state volume.
3. Restore the matching application secret and GPG material.
4. Restore compatible mirror and export filesystem state.
5. Restore numeric ownership for PUID/PGID.
6. Start the deployment and inspect stale-job recovery.
7. Verify export bases before creating incremental exports.

Do not combine a database backup with unrelated export directories and assume
the incremental chain remains valid.

## Testing

### Local checks

```sh
sh scripts/check.sh
```

Runs compileall, ruff check, ruff format --check, mypy (strict), pytest and
`docker compose config`. The checks stop at the first failure. A mypy failure is
a failed release gate; do not disable strict mode to hide it.

Code style is PEP 8 (ruff, line length 100). Docstrings follow PEP 257 in
English: every public module, class, method and function has one, the first
line is a one-line summary in the imperative mood ("Return …", not
"Returns …"), and comments explain why rather than what. ruff enforces this
(rule set `D`, `ruff.toml`) for `src/`, `scripts/` and `contrib/`; tests and
migrations are exempt.

GitHub Actions (.github/workflows/check.yml) runs two jobs for every pull
request and push to master:

- `check`: the same gates as scripts/check.sh, plus a Caddyfile validation with
  the caddy image.
- `stack`: builds all images, starts the Compose stack with two worker replicas,
  waits until every container is healthy, imports the Debian archive keys, runs
  the smoke test, checks the migration revision and that the web container
  trusts only the proxy address, then removes the stack.

### Docker smoke test

Start the deployment first, then run:

```sh
MIRRORHUB_URL=https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT> sh scripts/smoke_test.sh
```

It needs Python 3.10 or newer on the host and no admin password. It only
reads, except for probe files in /export and /quarantine that it creates and
deletes. The nine checks:

| Check | Passes when |
|---|---|
| compose services | Every container of web, worker, worker-export and proxy is running and, with a healthcheck, healthy. `starting` is a warning. |
| login page | /login is served over HTTPS, verified against the Caddy internal CA. |
| auth redirect | /jobs without a session redirects to the login page. |
| worker tools | debmirror and gpgv exist in every worker replica. Missing patch or ed is a warning (no index diffs). |
| gpg keyring | /gnupg/trustedkeys.gpg contains public keys in every worker replica. |
| export tools | zstd, gpg and gpgv exist in worker-export. |
| export writable | worker-export can create and delete a file in /export. On failure it reports the container uid:gid and the directory's owner and mode. |
| quarantine writable | The first sync worker can create and delete a file in /quarantine (`HOST_QUARANTINE_DIR`). |
| mirror data space | /data has at least 10 % free (--min-free-pct). |

The exit code is 0 unless a check fails; warnings do not fail. Extra arguments
are passed to scripts/smoke_test.py, for example --json.

Wait until `docker compose ps` shows all services healthy before running it,
otherwise compose services reports `still starting`.

It does not sync a repository, publish an export, send a notification, or prove
upstream mirror correctness.

### Acceptance checks after deployment or upgrade

The full test catalogue (P1–P3) is in docs/operations-handbook.md, section 3;
the P1 sign-off sheet in docs/acceptance-p1.md.

Container health and restarts:

```sh
docker inspect -f '{{.Name}} restarts={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{end}}' $(docker compose ps -q)
docker compose logs --since 15m | grep -i -E "error|traceback|exception" || echo "no errors"
```

Proxy trust. The first command prints MIRRORHUB_PROXY_IP; the second must show
the proxy container at that address:

```sh
docker compose exec web printenv FORWARDED_ALLOW_IPS
docker network inspect mirrorhub_frontend -f '{{range .Containers}}{{.Name}}={{.IPv4Address}} {{end}}'
```

After a login, the Audit log page must show the client's real IP (or the
gateway address for a browser on the Docker host).

Signature keys for debmirror in the sync worker:

```sh
docker compose exec worker gpg --no-default-keyring --keyring /gnupg/trustedkeys.gpg --list-keys | grep -c '^pub'
```

Then run a small debmirror sync and follow `docker compose logs -f worker`.

Export chain after the pickup tool took an export. Use a small repository: the
full export needs as much space in the drop folder as the repository itself.
Deleting the export simulates the pickup tool without needing extra space:

```sh
EXPORT_DIR=$(grep '^HOST_EXPORT_DIR=' .env | cut -d= -f2)
SLUG=<slug>
# 1. Start a full export on the Exports page, then:
docker compose exec web ls /var/lib/mirrorhub/export-meta/$SLUG/
# 2. Simulate the pickup tool:
FULL=$(ls "$EXPORT_DIR/$SLUG" | grep -- '-full$' | tail -1)
sudo rm -rf "$EXPORT_DIR/$SLUG/$FULL"
# 3. Start an incremental export on the Exports page, then:
INCR=$(ls "$EXPORT_DIR/$SLUG" | grep -- '-incr$' | tail -1)
docker compose exec worker-export python -m mirrorhub.verify /export/$SLUG/$INCR
docker compose exec worker-export grep -o '"base_export_id": *"[^"]*"' /export/$SLUG/$INCR/manifest.json
```

The incremental export must succeed with base_export_id equal to $FULL, and the
Exports page must show the full export as `picked up`. The deleted export never
reached the receiver: if the receiver uses this repository, create an
*Incremental since* export with the receiver's last applied export (see Data
diode exports) instead of a full export.

Drop-folder cleanup. The directory must disappear within about a minute, and
the Audit log shows `exports.drop_folder_cleanup`:

```sh
sudo mkdir "$EXPORT_DIR/$SLUG/20260101T000000Z-incr"
sleep 60; ls "$EXPORT_DIR/$SLUG/"
```

Login lockout (optional): five wrong passwords from client A lock only A; a
correct login from client B must still work.

Login/logout and rejected requests may create audit records.

#### Build commit, export markers and receiver importer

Sender and receiver importer must come from the same commit. The page footer
shows the sender's commit; the containers must report the checked-out commit:

```sh
git rev-parse --short=12 HEAD
docker compose exec web python -c "from mirrorhub import buildinfo; print(buildinfo.describe())"
```

The images read the commit from `.git` (only `HEAD` and the branch refs are copied).
A checkout without `.git` (GitHub ZIP or tarball, `git archive`, a `git worktree`)
still builds; the footer then shows "unknown commit". Pass the commit explicitly
in that case, with 7 or 12 digits as shown on GitHub:

```sh
MIRRORHUB_COMMIT=7a3f3b2 docker compose build
```

Deploying with `git clone` is still preferred: `make importer` needs the checkout too.

Every published export's metadata copy carries a `.published` marker (existing
copies get one on the first scheduler tick after the upgrade; the Audit log shows
`exports.reconcile`). Both numbers should be equal:

```sh
docker compose exec web sh -c 'ls -d /var/lib/mirrorhub/export-meta/*/*/ | grep -vc "\.tmp/$"'
docker compose exec web sh -c 'ls /var/lib/mirrorhub/export-meta/*/*/.published | wc -l'
```

An export directory without marker belongs to an export that was never
published; the count may differ by those. The Exports page shows *Incremental
since …* for every repository with kept copies.

Build the receiver importer from the same checkout and check it on the receiver:

```sh
make importer                                         # sender host
sha256sum -c mirrorhub-importer.pyz.sha256            # receiver
python3 mirrorhub-importer.pyz --version              # same commit as the footer
python3 mirrorhub-importer.pyz --config importer.toml check --all --output-dir /tmp/mh-check
```

`check` must exit with 0 and leave only empty lists in `/tmp/mh-check/<slug>/`.

#### Receiver: detection (practical test)

Rename one unimportant file in a receiver tree, check, rename it back:

```sh
mv /srv/mirrorhub/mirror/<slug>/<path> /srv/mirrorhub/mirror/<slug>/<path>.moved
python3 mirrorhub-importer.pyz --config importer.toml check --slug <slug> --output-dir /tmp/mh-check
echo "exit $?"                                        # 11
cat /tmp/mh-check/<slug>/missing.txt /tmp/mh-check/<slug>/extra.txt
mv /srv/mirrorhub/mirror/<slug>/<path>.moved /srv/mirrorhub/mirror/<slug>/<path>
python3 mirrorhub-importer.pyz --config importer.toml check --slug <slug>   # exit 0
```

`missing.txt` lists `<path>`, `extra.txt` lists `<path>.moved`.

#### Lost export and "incremental since" (practical test)

Start on a receiver whose state is current (`status` shows the newest export as
`last`, call it E0):

1. Sender: start an incremental export (E1).
2. Receiver: move E1 out of the inbox before importing it (simulated loss).
3. Sender: on the Exports page use *Incremental since …* with E0 (export E2).
4. Receiver: `import --slug <slug>` applies E2; `status` shows `last=E2`.
5. Receiver: move E1 back into the inbox and run `import --slug <slug>` again. It
   reports E1 as `superseded`, exits with 0, and `status` shows `superseded=1`.
   The sender's Exports page marks E1 as superseded.

## Troubleshooting

### Package has no installation candidate

Inspect the full apt build output. Do not interpret every apt exit code 100 as
a network failure.

Ubuntu archive keys can be uploaded; ubuntu-keyring is not guaranteed to be
available in the Debian image's package sources.

### Import errors or missing module functions

Check exact filenames and whether the file was saved completely.

Package initialization files are named __init__.py, with two underscores on
each side.

Use:

```sh
python -m compileall -q src
python -m pytest
```

### Syntax error at the end of a file

A bare if or incomplete expression indicates an incomplete source file.
Replace the complete file, then run py_compile before pytest.

### NFS permission denied

Check server-side numeric UID/GID ownership and export permissions.
Do not disable root_squash as a substitute for correct ownership.

### Export checksum verification fails

Do not weaken the verifier or modify an already published export.
Preserve it for inspection and generate a new full export after correcting the
writer.

### Missing .done

The export is not published and must not be consumed, even if its final directory
exists.

### Incremental export fails with "run a full export"

Neither the metadata copy on the state volume nor the previous export directory
exists, for example after restoring the database without export-meta/, while the
database still lists that export as published. Use *Incremental since* with the
last export the receiver has applied, if its copy is kept; otherwise start a
full export and import it on the receiver with --rebase.

### Receiver lost its state file

If the importer's state file is gone but the mirror tree is intact, do not import
a full export again. On the receiver:

```sh
python3 mirrorhub-importer.pyz --config importer.toml adopt --slug <slug> --auto
```

`adopt` compares the tree with the newest published export in the inbox whose
files.json it matches exactly (paths, types, sizes, mtimes, symlink targets;
`--hash` also compares SHA-256) and writes the state. Only the export's metadata
files are needed, not its archive. See docs/importer.md.

### Login or forms fail with 403 "CSRF validation failed"

MIRRORHUB_PUBLIC_ORIGIN does not match the address in the browser. The web log
shows `CSRF rejected: reason=...`. Set it to
`https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT>` exactly and run
`docker compose up -d`.

### "Pool overlaps with other one on this address space"

The proxy subnet collides with an existing network. Change
MIRRORHUB_FRONTEND_SUBNET, MIRRORHUB_FRONTEND_IP_RANGE and MIRRORHUB_PROXY_IP
together (see Configuration), then `docker compose down` and
`docker compose up -d`.

### Workers cannot write /data or /export after the first start

Check the host directories: they must belong to PUID:PGID. Versions before the
`nocopy` volume mounts let Docker reset empty host directories to root:root 0755
on first start. Fix the ownership on the host (or the NFS server) and restart:

```sh
sudo chown 1000:1000 "$(grep '^HOST_DATA_DIR=' .env | cut -d= -f2)" "$(grep '^HOST_EXPORT_DIR=' .env | cut -d= -f2)"
docker compose up -d
```

### Image build cannot reach docker.io

`docker compose build` needs Docker Hub for the base images unless they are
cached. On hosts without registry access leave out `--pull` (the upgrade steps
use it) and rebuild with `--no-cache` only. Check with
`docker pull docker.io/library/caddy:2-alpine`.

### Caddy logs "aborting with incomplete response" for /jobs/<id>/events

The browser closed the live job-progress stream, for example by leaving the
page. This is harmless.

### SQLite locked

Confirm SQLite is local, web is single-instance, and no long-running transaction
is held across network or filesystem work.

Do not increase concurrency or busy_timeout without investigating the cause.

### Inspect FTPsync job logs

FTPsync writes its own protocol and the rsync output to files in its log
directory (`/var/lib/mirrorhub/tmp/ftpsync/<slug>/log/`), not to stdout. The
worker copies them into the job log while the job runs, each line with a prefix:

- `[ftpsync]` – FTPsync's own protocol (`ftpsync-<slug>.log`), complete.
- `[rsync error]` – what rsync wrote to stderr (`rsync-ftpsync-<slug>.error` or
  `.error.log`, depending on the FTPsync version),
  complete.
- `[rsync]` – the rsync output (`rsync-ftpsync-<slug>.log`): the first 500
  lines, then a note, and at the end the closing summary from `Number of files:`.

When the job ends, the complete rsync log is moved next to the job log as
`<state>/logs/jobs/<job id>.rsync.log`. The job page offers it with **Download
rsync log** (while the job runs: the file as far as written). It is deleted
together with the job and by the log retention.

To follow the rsync file directly while a job runs:

```sh
docker compose exec worker tail -f \
  /var/lib/mirrorhub/tmp/ftpsync/<slug>/log/rsync-ftpsync-<slug>.log
```

The universal worker also writes aggregate logs to stdout:

```sh
docker compose logs -f worker
```

### Job log shows output of another repository or tool

Before migration 0006, SQLite reused job ids after jobs were deleted, and the new
job appended to the old `<id>.log`. The command lines (`$ debmirror …`,
`$ … ftpsync sync:archive:<repo>`) show where each job's part starts. After
upgrading, new jobs get unused ids and leftover files are moved to
`<id>.stale-*.log` on the job's first run.

## Security boundary

MirrorHub runs package-transfer tools against administrator-configured upstreams.

Treat upstream metadata, downloaded packages, logs and uploaded key material as
untrusted input.

The single administrator is trusted to configure upstreams and notification
destinations.

A non-root container and a read-only root filesystem do not replace application
validation, filesystem containment checks or dependency maintenance.
