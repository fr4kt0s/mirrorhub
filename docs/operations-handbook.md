# MirrorHub – Operations Handbook

As of 2 Dec 2026 (0.10.0). Repository: https://github.com/fr4kt0s/mirrorhub. This handbook lives in the repository (`docs/operations-handbook.md`) and describes the code of the same commit.

The commands of a normal run, from the sender login to the finished import, on one page: [quick-start.md](quick-start.md).

MirrorHub has two parts:

- **Sender** (Docker host with internet access): synchronises package mirrors and writes exports to the drop folder. A pickup tool carries them across the data diode.
- **Receiver** (behind the diode): the importer (`mirrorhub-importer.pyz`) applies the exports to a local mirror tree.

Sender and importer must be built from the same commit. The sender shows its commit at the bottom of every page, the importer with `--version`.

---

## 1. First deployment

### 1.1 Sender (Docker host)

Run all commands in the project directory on the Docker host.

1. Create the host directories and hand them to PUID:PGID (with NFS root_squash, set the ownership on the NFS server):

   ```sh
   sudo mkdir -p /mnt/repository/export
   sudo chown -R 1000:1000 /mnt/repository
   ```

2. Create and fill in `.env`:

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

   Required values:

   | Variable | Meaning |
   | --- | --- |
   | `PUID`, `PGID` | non-root IDs of all containers; must be able to write the NFS directories |
   | `HOST_DATA_DIR` | mirror tree on the host (`/data` in the container) |
   | `HOST_EXPORT_DIR` | drop folder on the host (`/export` in the container) |
   | `HOST_QUARANTINE_DIR` | optional; quarantine on the host (`/quarantine` in the container), default `HOST_EXPORT_DIR/_quarantine`; **must exist** (4.12) |
   | `MIRRORHUB_HOSTNAME` | name clients use to open the web interface |
   | `HTTPS_PORT` | published port (default 8443) |
   | `MIRRORHUB_PUBLIC_ORIGIN` | exactly `https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT>`, otherwise every login fails with 403 |
   | `MIRRORHUB_ADMIN_PASSWORD` | initial password; empty = one-time password in the first web log |

   Optional, new: `MIRRORHUB_EXPORT_META_KEEP` (default 30) – how many export metadata copies are kept per repository; each one can be the base for "Incremental since".

3. Check that the proxy subnet 172.31.254.x is free:

   ```sh
   docker network ls -q | xargs docker network inspect -f '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
   ip -4 route
   ```

4. Build and start:

   ```sh
   docker compose config --quiet
   docker compose build
   docker compose up -d
   docker compose ps          # all healthy, init-volumes "exited (0)"
   ```

5. Check the database revision (must match the newest file in `migrations/versions`, currently `0014`):

   ```sh
   docker compose exec web python -c "import sqlite3; print(sqlite3.connect('/var/lib/mirrorhub/db/mirrorhub.sqlite3').execute('select version_num from alembic_version').fetchone()[0])"
   ```

6. Export the CA certificate and install it on the clients: `make root-cert`
7. Open `MIRRORHUB_PUBLIC_ORIGIN` in the browser and log in.
8. On the *GPG keys* page (*Mirrors → GPG keys*), import the archive keys, then create the first repository.
9. Smoke test (9/9 expected):

   ```sh
   MIRRORHUB_URL=https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT> sh scripts/smoke_test.sh
   ```

10. Build the importer for the receiver (from the same checkout):

    ```sh
    make importer
    # -> dist/mirrorhub-importer.pyz and dist/mirrorhub-importer.pyz.sha256
    ```

### 1.2 Receiver

Requirements:

- Python 3.12 or newer (`python3 --version`)
- `zstd`, if a repository exports with archive format `tar.zst` (the default is `tar`)
- `gpgv`, if exports are signed and the signature should be checked

No database, web application or additional Python packages are needed.

1. Create the directories (example from `importer.example.toml`):

   ```sh
   sudo mkdir -p /srv/mirrorhub/inbox /srv/mirrorhub/mirror /var/lib/mirrorhub-importer /opt/mirrorhub /etc/mirrorhub
   ```

   - `inbox`: the pickup tool places `<slug>/<export-id>/` here.
   - `mirror`: one tree per repository, `mirror/<slug>/`, served by the web server.
   - State directory: **outside** the mirror tree.
   - Staging (default `mirror/.mirrorhub-import`) must be on the same file system as `mirror`.

   One user runs every importer command (import timer, `check`, web UI, manual runs); do not mix it with `sudo` runs, or the next run cannot change what the other user created (see 3.6 and `importer.md`, "User and permissions"). Example with a system user `mirrorhub`:

   ```sh
   sudo useradd --system --home-dir /var/lib/mirrorhub-importer --shell /usr/sbin/nologin mirrorhub
   sudo chown -R mirrorhub: /srv/mirrorhub/mirror /var/lib/mirrorhub-importer
   ```

   The user only reads `inbox`. A tree that was copied onto the receiver (`cp -a`, `rsync -a`, a moved disk) keeps its old owner, often a uid without a user on the receiver: `sudo chown -R mirrorhub: /srv/mirrorhub/mirror/<slug>` before the first import or `adopt`. Run manual commands as that user, e.g. `sudo -u mirrorhub python3 mirrorhub-importer.pyz …`.

2. Configuration `/etc/mirrorhub/importer.toml`:

   ```toml
   export_dir = "/srv/mirrorhub/inbox"
   mirror_root = "/srv/mirrorhub/mirror"
   state_dir = "/var/lib/mirrorhub-importer"
   # keyring = "/etc/mirrorhub/export-signers.gpg"
   # require_signature = false
   ```

3. Transfer and verify the importer:

   ```sh
   cd /opt/mirrorhub
   sha256sum -c mirrorhub-importer.pyz.sha256
   python3 mirrorhub-importer.pyz --version     # commit must match the sender's footer
   ```

4. Apply the first export (the first export of a repository is always a full export):

   ```sh
   python3 mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml import --slug <slug>
   python3 mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml status
   ```

   If the target tree already contains data, a full export is only allowed with `--rebase`. If the existing tree matches an export in the inbox exactly, `adopt --slug <slug> --auto` is enough instead (no transfer).

5. Check the tree and create the report directory:

   ```sh
   sudo mkdir -p /var/lib/mirrorhub-reports && sudo chown mirrorhub: /var/lib/mirrorhub-reports
   python3 mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml check --all --output-dir /var/lib/mirrorhub-reports
   ```

   Expected: exit code 0, all lists in `/var/lib/mirrorhub-reports/<slug>/` empty, no `warning: … cannot change … directories` (otherwise see 3.6).

6. Periodic check with a systemd timer:

   ```ini
   # /etc/systemd/system/mirrorhub-check.service
   [Service]
   Type=oneshot
   User=mirrorhub          # the same user as the import timer and the web UI
   UMask=0022              # new directories stay readable for the web server
   ExecStart=/usr/bin/python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml check --all --output-dir /var/lib/mirrorhub-reports

   # /etc/systemd/system/mirrorhub-check.timer
   [Timer]
   OnCalendar=weekly
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now mirrorhub-check.timer
   ```

   Exit code 11 means the tree differs. Add the service state (failed) to monitoring. Also run an occasional check with `--hash` (reads every file, finds silent corruption).

---

## 2. Updating an existing system

Always back up first (step 1); it is required before migrations that rebuild tables (`0006`, `0008`). Step 2 shows whether the update brings new migrations or `.env` variables.

### 2.1 Sender

1. Back up the database and the export metadata, **outside** the project directory:

   ```sh
   D=$(date +%Y%m%d)
   docker compose exec web python -m mirrorhub.backup /var/lib/mirrorhub/db/mirrorhub.sqlite3 /var/lib/mirrorhub/backups/mirrorhub-$D.sqlite3
   mkdir -p ~/mirrorhub-backups
   docker compose cp web:/var/lib/mirrorhub/backups/mirrorhub-$D.sqlite3 ~/mirrorhub-backups/
   docker compose cp web:/var/lib/mirrorhub/export-meta ~/mirrorhub-backups/export-meta-$D
   ```

2. Review CHANGELOG.md, new variables and migrations, then update:

   ```sh
   git fetch origin
   git log --oneline HEAD..origin/master
   git diff HEAD..origin/master -- .env.example migrations/versions
   git switch master && git pull
   diff <(grep -o '^[A-Z_]*=' .env.example | sort) <(grep -o '^[A-Z_]*=' .env | sort)
   ```

3. Build and start (`--pull` takes newer base images; once a month or after security advisories rebuild with `--no-cache` as well, 4.10):

   ```sh
   docker compose build --pull
   docker compose up -d --remove-orphans
   docker compose ps
   MIRRORHUB_URL=https://<MIRRORHUB_HOSTNAME>:<HTTPS_PORT> sh scripts/smoke_test.sh
   ```

4. Rebuild the importer: `make importer`

Release-specific steps:

- **Update to migrations `0013`/`0014` (upstream signature check, quarantine):** before step 3, create the quarantine directory (`HOST_QUARANTINE_DIR`, default `HOST_EXPORT_DIR/_quarantine`; command in 4.12), otherwise `docker compose up` fails. After step 3 the smoke test must report 9/9 and the database revision `0014`. Every repository then runs with *Upstream signature check* `warn` and empty *Allowed signing keys*: import the vendors' keys, check one sync and export per repository, enter the fingerprints and switch to `block` (4.11, checklists L1–L9 and Q1–Q6). New: a file whose SHA-256 or size differs from its index now always blocks and goes to the quarantine, also in index check mode `warn`. Way back if a repository gets stuck: 4.11, *Going back*.

### 2.2 Receiver

Replace `mirrorhub-importer.pyz` and `.sha256`, run `sha256sum -c`, compare `--version` with the sender's footer. The state files are kept; on the next import or `check`, the new importer creates the inventory copy under `<state_dir>/inventories/`.

Since PR #63 the importer checks the permissions before it changes a tree. After the update run `check --all` once as the importer's user: a `warning: … cannot change N directories` names directories the next import would stop at (exit code 9); fix them with `chown -R` as in 3.6.

---

## 3. Pending tests

3.1–3.4, 3.6 and 3.7 are concrete practical tests with commands; 3.5 is the full checklist.

### 3.1 After the update (#44–#49)

- [ ] The footer shows the commit; the containers report the same as `git rev-parse --short=12 HEAD`:

  ```sh
  git rev-parse --short=12 HEAD
  docker compose exec web python -c "from mirrorhub import buildinfo; print(buildinfo.describe())"
  ```

- [ ] The audit log shows `exports.reconcile`; every published metadata copy has a marker (both numbers equal; directories without a marker belong to exports that were never published):

  ```sh
  docker compose exec web sh -c 'ls -d /var/lib/mirrorhub/export-meta/*/*/ | grep -vc "\.tmp/$"'
  docker compose exec web sh -c 'ls /var/lib/mirrorhub/export-meta/*/*/.published | wc -l'
  ```

- [ ] The Exports page shows "Incremental since …" for each repository.
- [ ] Receiver: `--version` = sender commit; `check --all --output-dir …` ends with 0, all lists empty.
- [ ] A normal import runs through; `status` shows the new state.

### 3.2 Practical test "detection" (receiver)

- [ ] Rename an unimportant file, check, rename it back:

  ```sh
  M=/srv/mirrorhub/mirror/<slug>
  mv $M/<path> $M/<path>.moved
  python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml check --slug <slug> --output-dir /tmp/mh-check; echo "exit $?"
  cat /tmp/mh-check/<slug>/missing.txt /tmp/mh-check/<slug>/extra.txt
  mv $M/<path>.moved $M/<path>
  ```

  Expected: exit 11, `missing.txt` contains `<path>`, `extra.txt` contains `<path>.moved`; after renaming back, exit 0.

### 3.3 Practical test "lost export / incremental since"

Starting point: the receiver is current, `status` shows the newest export as `last` (E0).

- [ ] Sender: start an incremental export (E1).
- [ ] Receiver: move E1 out of the inbox before importing (simulated loss).
- [ ] Sender: Exports page → "Incremental since …" → choose E0 (E2).
- [ ] Receiver: `import --slug <slug>` applies E2, `status` shows `last=E2`.
- [ ] Receiver: put E1 back into the inbox, `import --slug <slug>` → E1 is reported as `superseded`, exit 0, `status` shows `superseded=1`. On the sender, E1 is marked "superseded".

### 3.4 Optional: `adopt` (receiver)

- [ ] Set the state file aside, run `adopt`, compare the result:

  ```sh
  S=/var/lib/mirrorhub-importer
  cp $S/<slug>.json /tmp/<slug>.json.bak && mv $S/<slug>.json /tmp/<slug>.json.moved
  python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml adopt --slug <slug> --auto
  python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml status --slug <slug>
  ```

  Expected: `adopted <export-id>` with the same export that was `last` before, no permission warning. Afterwards restore the old file (`cp /tmp/<slug>.json.bak $S/<slug>.json`) so the history is kept.

### 3.5 Test checklist

**Legend**

- **P1**: before production use. **P2**: soon after. **P3**: when convenient.
- **[test system]**: changes or destroys data. Run only on a test system or with a throwaway repository.
- `MH` is the shorthand from 4.2. `<slug>` stands for a small test repository.
- Each test is followed by the expected result (→). If it differs, note the date, commit (`--version` or footer) and output.

The practical tests 3.1–3.4 and 3.6–3.8 are referenced here, not repeated. The P1 tests alone, as a printable sign-off sheet: [`acceptance-p1.md`](acceptance-p1.md).

#### A. Sender: deployment, login, security

- [ ] **A1** (P1) `docker compose ps` → all services `healthy`, `init-volumes` `exited (0)`.
- [ ] **A2** (P1) Database revision (1.1 step 5) → `0014`.
- [ ] **A3** (P1) Smoke test → 9/9.
- [ ] **A4** (P1) Commit in the footer and in `web`, `worker` and `worker-export` equals `git rev-parse --short=12 HEAD`:
  `for s in web worker worker-export; do docker compose exec $s python -c "from mirrorhub import buildinfo; print('$s', buildinfo.describe())"; done`
- [ ] **A5** (P1) CA certificate (`make root-cert`) installed on a client → browser opens the interface without a certificate warning.
- [ ] **A6** (P1) Log in with the admin account → dashboard; wrong password → error message, no login.
- [ ] **A7** (P1) Open the interface via another name or the IP instead of `MIRRORHUB_HOSTNAME` → login rejected with 403 (confirms `MIRRORHUB_PUBLIC_ORIGIN` is in effect).
- [ ] **A8** (P2) `MIRRORHUB_LOGIN_MAX_ATTEMPTS` (default 5) failed attempts → account locked for `MIRRORHUB_LOGIN_LOCKOUT_S` (default 300 s); further failures double the lockout up to 1 h; afterwards login works again. Use a test user or a test system.
- [ ] **A9** (P2) Lockout applies per user name and IP: from a second client, login still works during the lockout.
- [ ] **A10** (P2) Session expires after `MIRRORHUB_SESSION_TTL_S` → next click leads to the login page.
- [ ] **A11** (P2) Without login: every page redirects to the login page; `/config/export.yaml` returns no content.
- [ ] **A12** (P2) POST without CSRF token (e.g. `curl -X POST …/jobs/cleanup` with a valid session cookie but no token) → rejected, nothing changed.
- [ ] **A13** (P2) Audit log shows the real client IP, not the proxy address from 172.31.254.x.
- [ ] **A14** (P2) Browser console on every page (Dashboard, Repositories, Presets, GPG keys, Jobs, Exports, Schedules, Quarantine, Storage, Notifications, Settings, Config, Audit log) → no CSP violations, all buttons work; the theme button (sidebar, bottom) switches auto → light → dark, the choice survives a reload, and "auto" follows the operating system.
- [ ] **A15** (P2) Phone width (browser developer tools, about 390 px, or a phone): no page scrolls sideways (wget form with *Architectures to keep* set, Dashboard); on the Dashboard *Next schedules* and *Recent failures* show one labelled block per entry. On a wide screen the content uses up to 1600 px; *Next schedules* is a full-width table above *Recent failures*.
- [ ] **A15** (P2) `docker compose restart` → all `healthy` again, repositories, jobs and settings unchanged.
- [ ] **A16** (P2) Restart the worker during a sync (`docker compose restart worker`) → the job does not stay `running` forever (detected after `MIRRORHUB_HEARTBEAT_STALE_S` at the latest); a new sync runs cleanly, the log has a new `# run` header.
- [ ] **A17** (P3) Reboot the Docker host → the stack starts by itself (`restart: unless-stopped`), A1 holds.
- [ ] **A18** (P3) `docker compose logs --since 1h | grep -i -E "traceback|exception"` after a normal day of operation → empty.
- [ ] **A19** (P2) Sidebar groups *Mirrors*, *Operations*, *Administration*: collapse one, reload → stays collapsed; open a page of a collapsed group (e.g. via the dashboard) → that group is open; with an open quarantine incident a collapsed *Operations* shows "N open". At phone width the *Menu* button opens and closes the list (also with Esc), theme and logout are inside it.

#### B. Keys

- [ ] **B1** (P1) Upload a key file (`.asc`/`.gpg`) → appears with fingerprint and user ID.
- [ ] **B2** (P1) Import keys from a keyring package (import package) → the contained keys appear.
- [ ] **B3** (P1) Sync a signed debmirror repository with the matching key → succeeds.
- [ ] **B4** (P2) [test system] Sync without the matching key → error with a signature hint in the log, mirror tree not damaged.
- [ ] **B5** (P2) Upload a text file instead of a key → clear error message, no crash.
- [ ] **B6** (P3) File larger than `MIRRORHUB_MAX_GPG_UPLOAD_BYTES` → rejected.
- [ ] **B7** (P3) Upload the same key twice → no duplicate entry.
- [ ] **B8** (P2) [test system] Delete a key → disappears from the list; the next sync of a repository that needs it fails as in B4.

#### C. Repositories and sync

- [ ] **C1** (P1) Create and sync a debmirror repository → job `succeeded`, `/data/<slug>/` contains `dists/` and `pool/`.
- [ ] **C2** (P1) ftpsync with empty *Architectures to include* → sync starts, no configuration error (#41).
- [ ] **C3** (P1) ftpsync with include only (e.g. `amd64`) → only that architecture under `dists/*/binary-*` and in `pool`.
- [ ] **C4** (P2) ftpsync with exclude only → excluded architectures are missing.
- [ ] **C5** (P2) ftpsync with include and exclude at the same time → form error, nothing saved.
- [ ] **C6** (P2) ftpsync with `none` as architecture → form error.
- [ ] **C7** (P1) Log of an ftpsync job → no debmirror entries (original finding).
- [ ] **C29** (P2) ftpsync job log → lines `[ftpsync]` (start and end of the run), `[rsync]` (first 500 lines, the note "further lines are not shown here" and the closing summary from `Number of files:`), `[rsync error]` if rsync reported errors; the last line `# complete log kept as <id>.rsync.log`. Job page *Download rsync log* → the complete rsync output (while running: as far as written). Delete the job → `<state>/logs/jobs/<id>.rsync.log` is gone.
- [ ] **C30** (P2) Job page of a debmirror, rsync, wget, export or rehash job with more than 200 log lines → *Download job log* gives the complete log (`job-<id>-<slug>-<type>.log`), also while the job runs; a job without a log file shows no button.
- [ ] **C31** (P2) Security keys (4.9): Caddy root certificate trusted, page opens without warning; register two keys (PIN asked), second registration of the same key refused; log out → *Sign in with security key* with PIN → dashboard; wrong PIN or another key → error, audit `login.key_failure`.
- [ ] **C32** (P2) Mode "password and security key": password alone → key step, dashboard only after touching the key; *Sign in with security key* no longer offered. `scripts/reset_password.sh --security-keys-only` → password alone logs in again.
- [ ] **C8** (P2) rsync repository → sync succeeds, tree complete.
- [ ] **C9** (P2) wget repository, mode *Whole directory tree* → saves without a file list (#51), sync succeeds, tree below the upstream root complete.
- [ ] **C26** (P2) wget tree `download.docker.com` `/linux/ubuntu` with *Architectures to keep* `amd64` → `/data/<slug>/dists/*/pool/stable/` contains only `amd64`; `binary-arm64` etc. missing; edit page shows the generated regex; include/exclude regex survive editing.
- [ ] **C27** (P2) Preset *Docker CE (Ubuntu)* with the Docker key imported → debmirror sync (dry run, then real) succeeds.
- [ ] **C28** (P2) wget tree: the form shows the full command and updates it when root path or *Architectures to keep* change; *Edit the command by hand* + `--wait=2` → saved, job log shows `--wait=2`; `--use-askpass=/bin/sh` or `-r` → form error, nothing saved; untick → generated command again.
- [ ] **C10** (P1) Configuration error (e.g. invalid option) → job `failed` at once, no retry, the message names the cause and does not contain "exit code None".
- [ ] **C11** (P2) Unreachable host → retries as configured, then `failed` and a `retry_exhausted` notification.
- [ ] **C12** (P2) Cancel a running sync → job `cancelled`, no sync process left (`docker compose exec worker ps aux`).
- [ ] **C13** (P2) Start a sync while the same repository's sync is queued or running → rejected ("already queued"), no second job.
- [ ] **C14** (P3) Start more repositories at once than `MIRRORHUB_GLOBAL_CONCURRENCY` / `MIRRORHUB_WORKER_CONCURRENCY` → at most that many run, the rest wait and start afterwards.
- [ ] **C15** (P2) Edit and save a repository → values persist after reload; the next sync uses them (visible in the log).
- [ ] **C16** (P2) [test system] Delete a repository → disappears from the list and the schedules; note what happens to `/data/<slug>/` and its exports.
- [ ] **C17** (P2) YAML export (`/config/export.yaml`) → contains all repositories and schedules; check whether credentials are included and protect the file accordingly.
- [ ] **C18** (P2) [test system] YAML import → the plan shows the changes before they are applied; afterwards the repositories are identical.
- [ ] **C19** (P2) YAML import with an error (e.g. unknown field, typo in the tool name) → error message in the plan, nothing applied.
- [ ] **C20** (P1) Create a schedule → sync starts at the scheduled time.
- [ ] **C21** (P2) Schedule with a following export → export starts only after a successful sync; no export after a failed sync.
- [ ] **C22** (P2) *Edit* a schedule (change repository, job type, cron, enabled) → the page shows the current values, saving recomputes *Next run*, audit `schedule.update` lists the changes; an invalid cron keeps the input and changes nothing. Delete a schedule → it no longer fires. *When* box: *Weekly*, tick Mon–Fri, 04:30 → expression `30 4 * * 1-5`, text "Every Mon, Tue, Wed, Thu, Fri at 04:30 UTC", three next runs with local time; type `0 2 1 * *` into the expression → *Repeat* switches to *Monthly*, day 1, 02:00.
- [ ] **C33** (P2) *Schedules → Time zone* `Europe/Berlin` → saved, audit `settings.schedule_timezone`; a daily `0 3 * * *` schedule shows "Daily at 03:00 Europe/Berlin", *Next run* `… 03:00 CET` (winter) or `CEST` (summer), and the job starts at 03:00 local time; the *When* box labels times with the zone. An unknown name is refused. Back to `UTC` restores the previous behaviour.
- [ ] **C23** (P3) Schedule becomes due while the same sync is still running → no second run.
- [ ] **C24** (P2) wget repository, mode *File list* with plain URLs from two different hosts and one `URL -> path` line → sync succeeds, files under the expected paths in `/data/<slug>/` (4.6).
- [ ] **C25** (P3) wget *File list*: empty list, 501 lines, two lines with the same target path, URL ending in `/`, URL with `?` → form error each time, nothing saved.

#### D. Jobs and logs

- [ ] **D1** (P1) Delete the newest job, start a new one → new, higher ID; an old ID is never reused (#39).
- [ ] **D2** (P1) Log starts with a `# run job <id>` header; a retry adds another header and keeps the old log.
- [ ] **D3** (P2) Delete a job → its log file is gone; a new job shows no foreign lines.
- [ ] **D4** (P2) Job detail during a sync → log updates live.
- [ ] **D5** (P2) Cleanup on the Jobs page → old finished jobs removed, running and queued jobs kept.
- [ ] **D6** (P3) Logs older than `MIRRORHUB_LOG_RETENTION_DAYS` are removed.
- [ ] **D7** (P3) Detail page of a deleted job → 404, no traceback.
- [ ] **D8** (P2) Failed job → the cause is in the last log lines and in the job list.
- [ ] **D9** (P3, from PR #50) Finished jobs older than the job and log retention (Settings) disappear within an hour; the newest finished job per repository and type stays; audit entry `jobs.retention` with actor `scheduler`.

#### E. Exports (sender)

- [ ] **E1** (P1) First export of a repository requested as `incr` → created as `full`.
- [ ] **E2** (P1) `incr` after changes to the mirror → contains only changed and new files; `deleted.txt` lists removed ones.
- [ ] **E3** (P1) Export directory contains `MANIFEST.sha256`, `files.json`, `manifest.json`, `deleted.txt` and, last, `.done`.
- [ ] **E4** (P1) `docker compose exec worker-export python -m mirrorhub.verify /export/<slug>/<export-id>` → ok.
- [ ] **E5** (P2) [test system] Copy an export, change one byte in the archive, `verify` → fails.
- [ ] **E6** (P2) Archive format `tar.zst` → export ok, importer applies it (with `zstd`).
- [ ] **E7** (P2) Set *Split parts at* small (e.g. 50 MB) → archive in parts; `verify` ok; importer applies it.
- [ ] **E8** (P2) Signed exports → signature present, importer with keyring and `require_signature = true` applies them.
- [ ] **E9** (P1) `manifest.json` → `tool_versions.mirrorhub_commit` equals the sender commit.
- [ ] **E10** (P2) Export with no changes since the last one → empty export is created, importer applies it without changing the tree.
- [ ] **E11** (P2) Drop folder during an export → the unfinished export has no `.done`; the pickup tool does not take it.
- [ ] **E12** (P2) Drop folder cleanup → leftovers without `.done` older than 24 h and empty directories removed; `.tmp` of a running export kept.
- [ ] **E13** (P2) Save and apply retention → old chains removed, the current chain stays complete.
- [ ] **E14** (P2) Clean up failed exports → leftovers removed, successful exports untouched.
- [ ] **E15** (P1) Markers: every published metadata copy has `.published` (commands in 3.1).
- [ ] **E16** (P1) Incremental since → see 3.3.
- [ ] **E17** (P2) After "Incremental since", the skipped export is marked *superseded* on the Exports page.
- [ ] **E18** (P2) Start "Incremental since" while another export of the same repository runs → error message, no second export.
- [ ] **E19** (P2) [test system] `MIRRORHUB_EXPORT_META_KEEP=3`, five exports → at most three copies plus protected bases remain; older ones can no longer be chosen for "Incremental since".
- [ ] **E20** (P2) `reconcile --dry-run` → shows what would be restored, changes nothing.
- [ ] **E21** (P1) [test system] Database loss: keep the state volume, delete the database, recreate the repositories via YAML, run `reconcile` → export history is back; the next `incr` builds on the last export, the importer applies it without `--rebase`.
- [ ] **E22** (P2) [test system] Delete one repository's `export-meta`, keep the database → `incr` refused with "run a full export".
- [ ] **E23** (P3) Second export of the same repository → faster than the first (hash cache `hashcache-<slug>.json`); note the duration.
- [ ] **E24** (P2) Disk space: temporarily set `disk_warn_percent` / `disk_critical_percent` in the settings below the current usage → one `low_disk` notification each (warning, critical), no repeat on every check; then set them back to 85/95.
- [ ] **E25** (P2, from PR #50) [test system] Save "Chains to keep" > 0 without pressing "Apply retention now" → within an hour the old chains are removed; audit entry `exports.retention` with actor `scheduler`. With 0 nothing is deleted.

- [ ] **E26** (P2) *Rehash* on the Jobs page → job `rehash` succeeds, log line `rehashed N files (… GiB) … checked against the hash cache`; a sync or export of the same repository started meanwhile waits until it finished, and so does an export of another repository (single export worker). Schedule *Rehash* monthly (`0 4 1 * *`) → shown with job `rehash` on the Schedules page and the dashboard.
- [ ] **E27** (P3) [test system] Falsify one digest in `<state>/manifests/hashcache-<slug>.json` (keep the four numbers) → rehash fails without retry, `job_failed` notification, the path in the job log; the falsified entry stays in the cache. Delete that entry from the cache → the next rehash succeeds.

#### F. Notifications

- [ ] **F1** (P1) Create a webhook channel, *Test* → receiver gets the message.
- [ ] **F2** (P1) SMTP channel, *Test* → mail arrives.
- [ ] **F3** (P1) File channel, *Test* → JSON file in `/export/_events/`.
- [ ] **F4** (P2) File channel with log mode `none`, `tail`, `full` → event file contains no log, the log tail, or the whole log.
- [ ] **F5** (P2) Trigger one rule each for `job_failed`, `job_succeeded`, `retry_exhausted`, `low_disk`, `export_published` → exactly one message each.
- [ ] **F6** (P2) `export_published` → contains slug, export ID and type (full/incr).
- [ ] **F7** (P2) Webhook target unreachable → retries, then audit entry `delivery_failed`; interface and jobs keep running normally.
- [ ] **F8** (P2) Existing SMTP/webhook channels after the update → test succeeds.
- [ ] **F9** (P2) The pickup tool transfers `_events/*.json`; the importer ignores `_events`.
- [ ] **F10** (P3) Delete a channel → its rules no longer fire, no errors in the log.

#### G. Receiver: importer

Installation

- [ ] **G1** (P1) `sha256sum -c mirrorhub-importer.pyz.sha256` → OK.
- [ ] **G2** (P1) `$MH --version` → commit equals the sender's footer.
- [ ] **G3** (P3) Run with Python < 3.12 (if available) → clear message instead of a traceback.

Applying exports

- [ ] **G4** (P1) First full into an empty tree → exit 0, `status` shows `last`.
- [ ] **G5** (P1) Full into a non-empty tree without `--rebase` → exit 5, tree unchanged.
- [ ] **G6** (P1) Incremental without an applied predecessor (chain gap) → exit 5, tree unchanged.
- [ ] **G7** (P1) Apply the same export again → nothing to do, exit 0.
- [ ] **G8** (P2) `import --dry-run` → plan printed; tree and state unchanged (`check` before/after identical).
- [ ] **G9** (P1) [test system] Tamper with a copy of an export, apply it → exit 3, tree unchanged.
- [ ] **G10** (P2) Export without `.done` in the inbox → not applied.
- [ ] **G11** (P2) Several waiting exports of one repository → `import --slug` applies them in chain order.
- [ ] **G12** (P2) `import --all`, one repository fails → the others are still applied, exit code ≠ 0.

Signature and tools

- [ ] **G13** (P2) `require_signature = true`, unsigned export → exit 4.
- [ ] **G14** (P2) Keyring with the wrong key → exit 4.
- [ ] **G15** (P3) `tar.zst` export without `zstd` in `PATH` → exit 8 with a hint.

Robustness

- [ ] **G16** (P2) [test system] Kill an import while unpacking → the next run resumes cleanly or reports exit 9 with a hint; afterwards a successful run, `check` exit 0.
- [ ] **G17** (P2) Two imports of the same repository at once → the second ends with exit 7.
- [ ] **G18** (P3) Staging inside a repository tree or on another file system → exit 2.
- [ ] **G19** (P2) File permissions in the tree → files readable by the web server (0644, directories 0755).
- [ ] **G20** (P3) File names with spaces and non-ASCII characters → applied correctly and escaped correctly in reports.

Superseded exports and versions

- [ ] **G21** (P1) Late export after "Incremental since" → see 3.3 (superseded, exit 0).
- [ ] **G22** (P2) "Incremental since" export and the late export are in the inbox together → the newer one is applied, the late one reported as superseded.
- [ ] **G23** (P2) Apply an older full explicitly with `--rebase` → applied, not skipped as superseded.
- [ ] **G24** (P2) Importer from a different commit than the sender → warning "built from different commits" in the log, import still runs.

Detection (tree check)

- [ ] **G25** (P1) Detection practical test → see 3.2.
- [ ] **G26** (P1) [test system] Change a file in the tree, then import → export is applied, exit 11; with `--drift-output DIR`, the report files are in `DIR/<slug>/`.
- [ ] **G27** (P2) `import --no-tree-check` → no check, exit 0.
- [ ] **G28** (P2) [test system] Change one byte, keep size and mtime (`touch -r`) → quick check exit 0; `check --hash` exit 11, `sha256.txt` names the file.
- [ ] **G29** (P2) [test system] Replace a file with a directory → `type.txt`; redirect a symlink → `symlink-target.txt`; truncate a file → `size.txt`; `touch` → `mtime.txt`.
- [ ] **G30** (P2) `summary.txt` → `total=` equals the sum of lines in all lists.
- [ ] **G31** (P2) `check --all` with one differing repository → all checked, exit 11, reports per repository.
- [ ] **G32** (P2) `check` after the inbox was emptied (exports removed) → works from `<state_dir>/inventories/`.
- [ ] **G33** (P3) `check` with a state file from an old importer and no inventory copy → clear message or fallback to the export in the inbox.

adopt

- [ ] **G34** (P2) `adopt --auto` → see 3.4.
- [ ] **G35** (P2) `adopt --export-id <id>` → adopts exactly this export.
- [ ] **G36** (P2) `adopt --auto --hash` → as G35, with a full content comparison.
- [ ] **G37** (P2) [test system] `adopt` on a differing tree → exit 10, no state file created.
- [ ] **G38** (P2) `adopt` with an existing state file → exit 5, file unchanged.
- [ ] **G39** (P3) `adopt` without a matching export in the inbox → clear error message.

Clients

- [ ] **G40** (P1) Client with `sources.list` pointing at the receiver mirror → `apt update` without errors, a package can be installed.
- [ ] **G41** (P2) After an incremental → `apt update` shows new package versions, no hash sum mismatch errors.

User and permissions (PR #63)

- [ ] **G42** (P2) Import timer, `check` timer, web UI and manual runs use the same user (`User=` in every unit, `sudo -u <user>` by hand) → `check --all` prints no permission warning.
- [ ] **G43** (P2) [test system] Directory of the tree owned by another user, waiting export changes it → see 3.6: exit 9, "nothing was changed", tree and state unchanged; after `chown -R` the same import applies it.
- [ ] **G44** (P3) `import --dry-run` in the situation of G43 → exit 9 with the same list, nothing changed.
- [ ] **G45** (P3) New directories created by an import → mode `drwxr-xr-x` (umask 022), readable by the web server (G19).

Repair export (#43)

- [ ] **G46** (P2) [test system] Repair round trip → see 3.7: request written by `check`, repair export, import exit 0, `check` exit 0, request removed.
- [ ] **G47** (P2) Upload a request with a wrong or missing `.sha256` file, or of another repository → refused with a clear message, nothing queued.
- [ ] **G48** (P3) [test system] *Keep the receiver's extra files* → the extra file stays, the import ends with exit 11, the new request only lists it to delete.
- [ ] **G49** (P3) An export is still pending on the same base when the repair export arrives → it is skipped as superseded, the repair export is applied.

#### H. End to end through the real diode

- [ ] **H1** (P1) Sync → export → pickup → diode → inbox → import without manual intervention.
- [ ] **H2** (P1) Pickup transfers only exports with `.done`, never half-finished ones.
- [ ] **H3** (P2) Several exports transferred at once → importer applies them in chain order.
- [ ] **H4** (P2) Export delivered twice → skipped the second time, exit 0.
- [ ] **H5** (P2) Event files from `_events/` arrive on the receiver side.
- [ ] **H6** (P2) Largest repository: measure and note the duration of export, transfer, import and `check`.
- [ ] **H7** (P3) The pickup tool cleans up the drop folder after transfer the way MirrorHub expects (no conflicts with E12).

#### I. Backup and restore

- [ ] **I1** (P1) Backup command (2.1) → file exists; `sqlite3 <file> "pragma integrity_check"` → `ok`.
- [ ] **I2** (P1) The backup and `export-meta` are stored outside the Docker host.
- [ ] **I3** (P2) [test system] Restore database and `export-meta` → interface complete; the next `incr` is applied on the receiver without `--rebase`.
- [ ] **I4** (P3) [test system] Restore only the database, without `export-meta` → `incr` refused (as E22), full needed.
- [ ] **I5** (P2) Receiver: the state directory (`state_dir`) is backed up; after a restore, `status` is as before.
- [ ] **I6** (P3) [test system] VACUUM as in 4.4 → output "vacuum ok" or `ok`, file not larger afterwards; interface, jobs and exports unchanged.

#### J. Operations and monitoring

- [ ] **J1** (P1) `systemctl list-timers mirrorhub-check.timer` → timer active, next run set.
- [ ] **J2** (P2) Exit 11 in a timer run → unit `failed`, monitoring reports it.
- [ ] **J3** (P2) Imports are automated (timer or pickup hook), exit code ≠ 0 is monitored.
- [ ] **J4** (P2) Measure the `export-meta` size of the largest repository, divide by the number of copies → set `MIRRORHUB_EXPORT_META_KEEP`.
- [ ] **J5** (P2) Receiver: free space for staging is enough for the largest export.
- [ ] **J6** (P2) Sender: disk space of `/data`, `/export` and the state volume in monitoring (in addition to `low_disk`).
- [ ] **J7** (P3) Checkmk check (#40) on the receiver: evaluates exit code 11 and `summary.txt`.
- [ ] **J8** (P3) Look at the database size and its free share now and then (commands in 4.4).
- [ ] **J9** (P3, from PR #50) [test system] Audit purge as in 4.5: `--dry-run` shows the count; the real run writes the archive, leaves only younger entries plus `audit.purge`; `--older-than-days 30` is refused; afterwards a `DELETE FROM audit_log` is still rejected ("append-only").
- [ ] **J10** (P2, 0.10.0) Receiver timer for `check` runs with `--index` (`check --all --index`); exit 12 is reported like 11.

#### K. Repository index check (0.10.0, see 3.8)

- [ ] **K1** (P1) First sync and export of every kind of repository after the upgrade (3.8, first item) → `index_check.formats` matches the kind, `references` plausible, `findings` 0; repositories with intended gaps set to `warn`.
- [ ] **K2** (P1) [test system] One package file removed on the sender, export → refused without retry, summary and job log name the file (3.8).
- [ ] **K3** (P2) [test system] *Export anyway* on the refused job → export published, `manifest.json` `index_check.mode` `warn`, `findings` 1.
- [ ] **K4** (P2) [test system] Sync of a repository with a removed package file (wget repository: file deleted after the download, or a too narrow include filter), *block*, 2 attempts → first attempt requeued ("syncing again"), second `failed`; no export queued; *Export anyway* on the sync job.
- [ ] **K5** (P2) Repository on *warn* with a known gap → sync and export `succeeded`, summary `index check (warn): …`.
- [ ] **K6** (P2) Receiver: `import` of the export from K3 → warning "published despite index check findings"; `check --index` → exit 12, `index.txt` lists the file; importer web UI shows *indices: 1 problem* and the list on the report page.
- [ ] **K7** (P3) Checkmk tree service on the receiver after K6 → WARN "Indices of … name 1 missing or different files", metric `index_findings=1`; after a clean `check --index` OK again.
- [ ] **L1** (P1) After the upgrade (revision `0013`): every repository shows *Upstream signature check* `warn`; new repositories and presets `block` (4.11).
- [ ] **L2** (P1) Per APT repository (debmirror, ftpsync, wget): sync with chained export → `manifest.json` `index_check.signatures.counts` only `ok`, each Release with the expected fingerprint; job log without `unverified`/`unsigned` lines; then set the repository to `block` (4.11).
- [ ] **L3** (P2) [test system] Repository whose key is missing from the keyring, mode `block` → sync and export refused with `unverified: … key not in the keyring (<fingerprint>)`; *Export anyway* publishes with `kinds` `unverified` 1.
- [ ] **L4** (P1) [test system] One character of an `InRelease` changed on the sender, mode `warn` → sync requeued, then `failed` with `integrity check failed; … signature: … bad signature`; no *Export anyway* on the job page; export refused the same way.
- [ ] **L5** (P2) [test system] Rollback: `<state>/signatures/<slug>.json` edited to a later date → export `failed` with `rollback: …`; *Accept the older state* on the job page → audit `repo.signature_state_reset`, next export `succeeded`.
- [ ] **L6** (P2) `max_release_age_days` 2 on a repository whose Release files change several times a day → no finding; on a frozen suite → `stale` (`warn`: in the summary).
- [ ] **L7** (P3) wget APT mirror with an index file the signed Release does not list (e.g. a filter keeps an old `binary-<arch>/Packages`) → `unlisted` finding.
- [ ] **L8** (P1) After the upgrade (revision `0014`): every repository has empty *Allowed signing keys*, job log notes "no allowed signing keys set"; per APT repository enter the fingerprints reported in L2 → note gone, export `succeeded`, audit `repo.signing_keys` (4.11).
- [ ] **L9** (P2) [test system] Repository whose *Allowed signing keys* hold only another key of the keyring → sync and export `failed` with `integrity check failed; … signature: … not allowed`, also in `warn`; no *Export anyway*.
- [ ] **Q1** (P1) After the upgrade: quarantine directory created (4.12), smoke test 9/9 (*quarantine writable*), page *Quarantine* empty.
- [ ] **Q2** (P1) [test system] One package file overwritten with the same size on the sender (`docker compose exec worker sh -c 'printf X | dd of=/data/<slug>/<pool path> bs=1 seek=100 conv=notrunc'`), sync → job requeued with `integrity check failed; … sha256: …`, file gone from `/data`, incident on the *Quarantine* page with the file and its SHA-256; next attempt downloads it again and succeeds.
- [ ] **Q3** (P2) [test system] Same, but the file is overwritten again after each download (or a test upstream serving a wrong file) → sync `failed` with "the upstream serves 1 file(s) again"; incident lists attempts 1 and 2.
- [ ] **Q4** (P2) [test system] Export after overwriting a file (no sync in between) → export `failed` with `integrity check failed`, a sync is queued (`after_integrity_failure`), that sync quarantines the file.
- [ ] **Q5** (P2) Rule `quarantine` on the file channel → event file in `_events/` with `state` `open`; *Mark investigated* → second event with `investigated`; receiver Checkmk service *MirrorHub quarantine* WARN, then OK.
- [ ] **Q6** (P3) Uploader with `quarantine = "files"` → `_quarantine/<slug>/<incident>/` on the target, `.done` last; importer `status` lists it, nothing is imported from it.

### 3.6 User and permissions (receiver, PR #63)

The importer checks before every change (import, dry run, resumed import) that its user may change every directory the import touches. If not, it stops with exit code 9, lists the directories with owner and mode, and changes nothing:

```
error: permission check failed: user mirrorhub (uid 1001) cannot change 2 directories this import needs (3 paths); nothing was changed
  /srv/mirrorhub/mirror/<slug>/pool: owner uid 54321 (no user on this host), drwxr-xr-x — delete files, add or replace files
      e.g. pool/b.deb
fix: make the importer's user own the tree, e.g. sudo chown -R mirrorhub: /srv/mirrorhub/mirror/<slug> (and the staging directory), then run the import again
```

- Fix: `sudo chown -R mirrorhub: /srv/mirrorhub/mirror/<slug>`, then run the same command again.
- Staging leftovers of a run as another user: exit code 9 with `sudo rm -rf <staging_dir>/<slug>`.
- A permission error **while installing** (rare: the tree changed after the check, ACLs, NFS server rules) leaves the tree partly updated. Fix the permissions and run **the same import again**: it resumes from the journal. Do not use `--discard-staging`. Then `check --slug <slug>`.
- `check` and `adopt` warn about directories the user cannot change (exit code unchanged), before an import needs them.
- Cost: one permission check per directory, no file is read (measured: 0.4 s of 25 s for 30 000 files; `check` about +1 %).

- [ ] Practical test [test system]: give one directory of a test repository to another user, run an import that changes it, restore:

  ```sh
  M=/srv/mirrorhub/mirror/<slug>
  sudo chown nobody $M/<directory>
  sudo -u mirrorhub $MH check --slug <slug>            # warning naming <directory>, exit 0
  sudo -u mirrorhub $MH import --slug <slug>; echo "exit $?"
  sudo chown -R mirrorhub: $M
  sudo -u mirrorhub $MH import --slug <slug>; echo "exit $?"
  ```

  Expected: if the waiting export changes files in `<directory>`, the first import ends with exit 9 and "nothing was changed"; after `chown` it applies the export (exit 0). Without a waiting export only the `check` warning shows.

### 3.7 Repair export (receiver and sender, #43)

Files missing or damaged on the receiver are repaired with a small request instead of a full export:

1. Receiver: `check` (with `reports_dir` or `--output-dir`) ends with exit 11 and writes `repair-<slug>.json` and `repair-<slug>.json.sha256` next to the report; the importer web UI offers both on the report page.
2. Carry both files to the sender.
3. Sender: *Exports* → *Repair export …* of the repository → upload both files (optionally *Keep the receiver's extra files*) → *Check request*. The page shows the files to send again, the extra files, the changes since the receiver's export and the exports the receiver will skip. *Create repair export* queues it.
4. The export travels like any other. Receiver: `import --slug <slug>` → `applied … (repair export, whole tree checked)`, exit 0; the request disappears from the report directory.

Do not import another export of the repository between steps 1 and 4 (exit 5: base mismatch); then run `check` again for a new request.

- [ ] Practical test [test system]:

  ```sh
  M=/srv/mirrorhub/mirror/<slug>
  sudo -u mirrorhub mv $M/<file> /tmp/                       # one missing file
  echo x | sudo -u mirrorhub tee -a $M/<other file> >/dev/null # one file with another size
  sudo -u mirrorhub touch $M/<dir>/extra.test                  # one extra file
  $MH check --slug <slug> --output-dir /var/lib/mirrorhub-reports; echo "exit $?"
  cat /var/lib/mirrorhub-reports/<slug>/repair-<slug>.json
  ```

  Expected: exit 11; `resend` lists the two files, `delete` the extra file. After upload, repair export and import: exit 0, `check` exit 0, the request is gone, the moved file is back with its original content.

### 3.8 Repository index check (sender and receiver, #87, #88, 0.10.0)

After a sync and before every export, the sender checks that every file the APT indices (Release, Packages, Sources, by-hash) and Arch databases (`*.db`, package signatures) name is present with its size and SHA-256 (export contract, "Repository index check"). The repository setting *Index check before publishing* is `block` after the upgrade:

- **block**: a sync that leaves an inconsistent tree is synced again while its retry policy has attempts left, then fails; no export is chained. An export is refused without retry. Summary and job log list the findings; the job page offers *Export anyway* (one export with `warn`).
- **warn**: sync and export succeed; findings in the job log, the summary and `manifest.json` (`index_check`). For repositories that are inconsistent on purpose, e.g. wget mirrors whose filter drops source packages or parts of `pool/` but keeps the indices that name them. A file with another size or SHA-256 than its index names blocks in both modes and is quarantined (4.12); `warn` covers missing files and unreadable indices.
- **off**: no index is read.

Receiver: `check --index` and `import --index` run the same check on the last applied inventory; exit 12 when the tree matches but the indices do not (an export the sender published with `warn` or *Export anyway*). Findings: `<reports>/<slug>/index.txt`, event `index_check`, importer web UI (*Check indices*, report page), Checkmk tree service.

- [ ] First run after the upgrade, per kind of repository (debmirror/ftpsync APT, Arch rsync, every wget APT mirror):

  1. Temporarily set *Index check before publishing* to **warn**, sync with a chained export.
  2. Job log of the sync: `index check:` lines (if any); job summary.
  3. `manifest.json` of the export (drop folder or `export-meta/<slug>/<id>/`):

     ```sh
     python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["index_check"], indent=1))' manifest.json
     ```

  Expected: `formats` names the repository's kind (`apt` or `arch`); `references` is in the thousands for distribution mirrors (Ubuntu: tens of thousands), not 0; `findings` 0. Set the repository back to **block**. Findings that are not real gaps (a filter, a parser error): keep **warn** and report the first lines of the job log.
- [ ] Practical test block / Export anyway [test system], with a small APT or Arch test repository:

  ```sh
  docker compose exec worker sh -c 'mv /data/<slug>/<path of one .deb or .pkg.tar.zst> /tmp/'
  ```

  Export the repository on the *Exports* page. Expected: job `failed`, attempt 1 of n (no retry), summary `repository index check found 1 problem(s): missing: …`, job log `export refused: index check (mode block)`. *Export anyway (incr)* on the job page → new job `succeeded`; `manifest.json` → `index_check.mode` `warn`, `findings` 1. Move the file back.
- [ ] Practical test receiver, with the export from the previous test:

  ```sh
  $MH import --slug <slug>; echo "exit $?"                       # warning "published despite index check findings"
  $MH check --slug <slug> --index --output-dir /var/lib/mirrorhub-reports; echo "exit $?"
  cat /var/lib/mirrorhub-reports/<slug>/index.txt
  ```

  Expected: import exit 0 with the warning; check exit 12, `index.txt` names the moved file. After the next regular export (file back on the sender) and its import: `check --index` exit 0.

### 3.9 Other open items

- [ ] Existing acceptance checks from the README (container health, proxy trust, signing keys, export chain after pickup, drop folder cleanup).
- [ ] Checkmk (#40, merged): install and test the local check on the receiver per `checkmk.md` sections 4–6; short test in `test-receiver-importer.md` section 6 (6.1, 6.2); J7.
- [ ] GitHub housekeeping: delete merged branches; enable *Settings → General → Automatically delete head branches*.
- [ ] Decide on audit log retention: how many days to keep (at least 90) and how long to keep the archives; check against retention obligations (audit, ISMS).

---

## 4. Key commands

### 4.1 Sender

| Purpose | Command |
| --- | --- |
| Container status | `docker compose ps` |
| Logs | `docker compose logs -f web` / `worker` / `worker-export` |
| Errors in the last 15 minutes | `docker compose logs --since 15m \| grep -i -E "error\|traceback\|exception"` |
| Smoke test | `MIRRORHUB_URL=https://<host>:<port> sh scripts/smoke_test.sh` |
| Database revision | see 1.1 step 5 |
| Commit of the running version | `docker compose exec web python -c "from mirrorhub import buildinfo; print(buildinfo.describe())"` |
| Database backup | `docker compose exec web python -m mirrorhub.backup <db> <target>` (see 2.1) |
| Database size / VACUUM | see 4.4 |
| Prune the audit log | see 4.5 |
| Verify an export | `docker compose exec worker-export python -m mirrorhub.verify /export/<slug>/<export-id>` |
| Restore export history from metadata | `docker compose exec web python -m mirrorhub.export.reconcile [--slug <slug>] [--dry-run]` |
| Build the importer | `make importer` |
| CA certificate | `make root-cert` |

### 4.2 Receiver

Shorthand: `MH="python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml"`

| Purpose | Command |
| --- | --- |
| Version / commit | `$MH --version` |
| Apply all waiting exports of a repo | `$MH import --slug <slug>` |
| All repos | `$MH import --all` |
| Plan only | `$MH import --slug <slug> --dry-run` |
| One export | `$MH import --export /srv/mirrorhub/inbox/<slug>/<export-id>` |
| Full over existing data | `$MH import --export <dir> --rebase` |
| Differences after import as files | `$MH import --slug <slug> --drift-output /var/lib/mirrorhub-reports` |
| Show state | `$MH status [--slug <slug>]` |
| Check the tree | `$MH check --slug <slug> \| --all [--hash] [--output-dir DIR]` (with differences also `DIR/<slug>/repair-<slug>.json` for a repair export) |
| Lost state file | `$MH adopt --slug <slug> --auto [--hash]` or `--export-id <id>` |

Report files from `--output-dir` / `--drift-output` in `DIR/<slug>/`: `missing.txt`, `extra.txt`, `type.txt`, `size.txt`, `mtime.txt`, `symlink-target.txt`, `sha256.txt` (only with `--hash`), `summary.txt`. Evaluate for example with `wc -l DIR/<slug>/*.txt` or `grep '^total=' DIR/*/summary.txt`.

### 4.3 Importer exit codes

| Code | Meaning |
| --- | --- |
| 0 | ok, nothing to do, or skipped (superseded) |
| 2 | usage or configuration |
| 3 | export verification failed |
| 4 | signature |
| 5 | chain/base does not match, or state already exists (`adopt`) |
| 6 | unsafe archive |
| 7 | repository locked (another run active) |
| 8 | tool missing (`zstd`, `gpgv`) |
| 9 | I/O error, missing permissions (see 3.6) or interrupted import |
| 10 | post-check failed / `adopt` finds differences |
| 11 | tree differs from the file list (after an import: the export was still applied) |
| 12 | `check --index` / `import --index`: the tree matches, but its indices name missing or different files (the sender published with `warn` or *Export anyway*) |

### 4.4 Database: cleanup, size and VACUUM (sender)

The database lives in the state volume at `/var/lib/mirrorhub/db/mirrorhub.sqlite3` (plus `-wal` and `-shm`).

**What is cleaned up when**

| Data | Cleanup |
| --- | --- |
| Expired sessions, login lockouts (24 h without a failed attempt) | automatically every 30 s (from PR #50; before only at start) |
| Delivered / finally failed notifications | automatically after 30 days |
| Finished jobs and their logs | Logs automatically after the job and log retention (Settings, default 30 days). The jobs themselves: from PR #50 automatically after the same period (hourly; the newest finished job per repository and type stays), before only by hand ("Clear finished" / "Delete" on the Jobs page) |
| Exports | "Apply retention now" / "Clean up failed" on the Exports page; from PR #50 the scheduler applies the "Chains to keep" rule hourly when it is above 0 |
| Deleting a repository | also removes its schedules, exports, snapshots and rules |
| Audit log | never automatically – append-only by database trigger; from PR #50 the operator can prune it by hand (4.5) |

**Why the file does not get smaller**

Deleted rows free space *inside* the file; SQLite reuses it for new data but does not return it to the file system. So the file only grows again once the free space is used up. SQLite writes the WAL file back regularly by itself. Only `VACUUM` makes the file smaller.

**Show size and free share** (works with the stack running)

```sh
docker compose exec web ls -l /var/lib/mirrorhub/db/
docker compose exec web python -c "import sqlite3; c=sqlite3.connect('file:/var/lib/mirrorhub/db/mirrorhub.sqlite3?mode=ro', uri=True); p=c.execute('pragma page_size').fetchone()[0]; n=c.execute('pragma page_count').fetchone()[0]; f=c.execute('pragma freelist_count').fetchone()[0]; print(f'{n*p/1e6:.1f} MB, of which free {f*p/1e6:.1f} MB')"
```

A `VACUUM` is only worth it when the free share is large – for example after deleting many jobs or after the first automatic job cleanup.

**Running VACUUM**

VACUUM rebuilds the file; it needs the write lock for its whole run and free space of about the size of the database. Therefore:

1. Back up as in 2.1 step 1.
2. Stop the services, run VACUUM, start again.

   From PR #50 (own command; puts temporary files next to the database instead of the small `/tmp`, checks integrity afterwards and shows the size before/after):

   ```sh
   docker compose stop worker worker-export web
   docker compose run --rm --no-deps web python -m mirrorhub.db vacuum
   docker compose up -d
   ```

   Before PR #50:

   ```sh
   docker compose stop worker worker-export web
   docker compose run --rm --no-deps -e SQLITE_TMPDIR=/var/lib/mirrorhub/db web python -c "import sqlite3; c=sqlite3.connect('/var/lib/mirrorhub/db/mirrorhub.sqlite3', isolation_level=None); c.execute('VACUUM'); c.execute('pragma wal_checkpoint(TRUNCATE)'); print(c.execute('pragma integrity_check').fetchone()[0])"
   docker compose up -d
   ```

   Expected: `vacuum ok: <before> MB -> <after> MB` or `ok`.
3. `docker compose ps` (all `healthy`) and the smoke test.

Notes:

- Without `SQLITE_TMPDIR`, the temporary files go to the container's `/tmp` (tmpfs, 256 MB); with larger databases VACUUM then fails with "database or disk is full".
- `docker compose run` runs the migrations first, as on a normal start; that is harmless.
- If VACUUM is interrupted, the old file stays valid and unchanged.

### 4.5 Pruning the audit log (sender, from PR #50)

The audit log is append-only: database triggers reject every UPDATE and DELETE, so neither the web interface nor a bug or a compromised application can remove entries. Pruning is therefore an operator task on the Docker host only; whoever has `docker` access there could change the database anyway, so this does not weaken the protection.

`python -m mirrorhub.audit purge --older-than-days N` (N at least 90) does in one transaction:

1. writes the entries to be removed to a JSON Lines archive (default `/var/lib/mirrorhub/backups/audit-archive-<UTC time>.jsonl`, mode 0600; `--archive PATH` for another file, which must not exist yet),
2. drops the delete trigger, deletes the entries, creates the trigger again,
3. records `audit.purge` (actor `cli`) with cut-off, count, id range and archive path.

If a step fails, everything is rolled back: nothing deleted, trigger in place. If the trigger is missing, the command refuses to run (then investigate, the log was not protected).

Procedure:

1. Back up as in 2.1 step 1.
2. Stop the services, check, prune, start:

   ```sh
   docker compose stop worker worker-export web
   docker compose run --rm --no-deps web python -m mirrorhub.audit purge --older-than-days 365 --dry-run
   docker compose run --rm --no-deps web python -m mirrorhub.audit purge --older-than-days 365
   docker compose up -d
   ```

   Expected: `N audit entries older than … would be deleted`, then `deleted N audit entries older than …; archive: …`.
3. Copy the archive off the host, like the database backup, and keep it as long as your retention rules require:

   ```sh
   docker compose cp web:/var/lib/mirrorhub/backups/<archive>.jsonl ~/mirrorhub-backups/
   ```

4. Optional: VACUUM (4.4) to shrink the file.

Read an archive: one JSON object per line (`id`, `ts`, `actor`, `ip`, `action`, `target_type`, `target_id`, `detail`), for example `grep '"action": "login.failure"' <archive>.jsonl | wc -l`.

### 4.6 wget repositories (sender, from PR #51)

The wget form has a switch *Download* with two modes.

**Whole directory tree** mirrors everything below *Root path* on *Host* recursively (`wget --recursive --level=inf --timestamping --no-parent`): no depth limit (before PR #51 wget stopped at depth 5, so e.g. Docker's packages under `dists/<suite>/pool/stable/amd64/` were never fetched), and later syncs only download files whose size or modification time changed. Directory listings are stored as `index.html`; each sync first deletes them (`find <target> -name index.html -delete`, visible as the first step in the job log) and fetches them again, because with `--timestamping` wget would not re-read an unchanged listing and would miss new files below it. A dry run (`--spider`) skips both. A root of `/` mirrors the whole host.

wget needs ordinary directory listings. If a server offers a file and a directory under the same name (S3 directory markers, e.g. `dists/yakkety/pool` on download.docker.com), wget logs `Cannot write to '…' (Is a directory)` and ends with exit code 3 although everything else was downloaded. Find the paths with `grep -n "Cannot write" <job log>` and exclude them with the exclude regex. Two kinds of filters narrow the tree:

- **Architectures to keep** (from migration `0009`): e.g. `amd64, i386`. MirrorHub then skips every other known architecture and shows the generated regex under the field. An architecture counts as present when its name stands between `/`, `_`, `.`, `-` or at the end of the URL: `binary-arm64/`, `pool/stable/arm64/`, `foo_1.0_arm64.deb`, `foo-1.0.aarch64.rpm`, `tool-linux-arm64.tar.gz`. Aliases are covered (`amd64` = `x86_64`, `arm64` = `aarch64`, `i386` = `i486`–`i686`, `armhf` = `armv7*`, `armel` = `armv5`/`armv6`, `ppc64el` = `ppc64le`). Never skipped: files without an architecture in the path (`Release`, `InRelease`), `all`, `noarch`, and ambiguous short names (`arm`, `x86`, `x64`, `386`). Empty field = all architectures. Known limit: a package whose *name* is an architecture followed by a separator (e.g. `arm64-tools/`) is skipped too; keep it with an include regex or add it via a second repository.
- **Include/exclude regex**: POSIX regular expressions matched against the complete URL (`wget --accept-regex` / `--reject-regex`). Every URL is checked, including the directory pages wget follows: an include regex must therefore also match the parent directories, or wget never reaches the files. For "everything except …" use the exclude regex. The exclude regex and the architecture filter are combined into one `--reject-regex`.

Example, Docker's Ubuntu repository as a plain tree (amd64 only, stable channel only):

| Field | Value |
| --- | --- |
| Host / Root path | `download.docker.com` / `/linux/ubuntu` |
| Architectures to keep | `amd64` |
| Exclude regex | `/(test\|edge\|nightly)/` |

For APT repositories, debmirror is usually the better choice (signature check, only packages listed in the indexes, old packages removed, no `index.html` files from directory listings): use the preset **Docker CE (Ubuntu)** (debmirror, `download.docker.com`, `/linux/ubuntu`, suite `noble`, component `stable`, `amd64`, diff mode `none`). Before the first sync import `https://download.docker.com/linux/ubuntu/gpg` on the *GPG keys* page, adjust the suites, and start the first sync as a dry run.

**File list** downloads only the listed files, one per line, into `/data/<slug>/`:

```text
https://download.example.org/iso/image.iso
https://keys.other-site.net/release.asc -> keys/release.asc
```

- A plain URL is stored under its URL path: `https://download.example.org/iso/image.iso` → `iso/image.iso`. With `URL -> relative/path` you choose the target path yourself.
- Files may come from different hosts. *Host* and *Root path* are still required by the form, but in this mode they only describe the repository; enter the main host.
- At most **500 files** per repository (`MAX_EXTRA_FILES` in `src/mirrorhub/security/validators.py`; the form hint follows the constant).
- Rejected by the form: an empty list, two lines with the same target path, a URL ending in `/` without `URL -> path`, a target path that is absolute or contains `..`.
- URLs: `http` and `https` only, at most 500 characters. Not allowed: query strings and fragments (`?…`, `#…`, e.g. `getfile.php?id=4711` or signed cloud links), credentials in the URL (`user:pass@host`), IPv6 addresses. Tokens in a URL would end up in the job log and the database.

How a file-list sync runs, and what follows from it:

- One `wget` call per file, one after the other; each call opens a new connection.
- The first file that fails (404, timeout) stops the job; the remaining files are not tried. The retry policy then starts the whole job again. Check the job log for the last `$ wget …` line to find the file.
- Every sync downloads all files again (`wget -O` cannot compare timestamps). For large files or long lists, schedule the sync accordingly.
- Switching a repository from *File list* to *Whole directory tree* clears the stored list; files already in `/data/<slug>/` stay.

**wget command** (tree mode, from migration `0010`): the form shows the complete command MirrorHub runs, updated while you change the fields. Tick *Edit the command by hand* to change it; the text is checked on save and then used instead of the generated options (*Architectures* and *regex filters* are ignored while it is on; untick to generate the command from the fields again, *Reset to generated command* refills the text field).

- MirrorHub keeps control of the URL (change host, root path or method instead), `--directory-prefix` (always the repository directory), `--timestamping` (every sync) and `--spider` (dry runs), and of the preceding `find … -name index.html -delete` step. `--directory-prefix=<shown value>` and `--timestamping` may stay in the text; other values are refused.
- Only long options (`--recursive`, not `-r`); values as `--wait=2` or `--wait 2`; quoting as in a shell (`'--accept-regex=\.deb$'`); a trailing `\` continues the line.
- Allowed: recursion and layout (`--recursive`, `--mirror`, `--level` 0–100 or `inf`, `--no-parent`, `--no-host-directories`, `--cut-dirs` 0–50, `--force-directories`, `--protocol-directories`, `--relative`, `--page-requisites`, `--adjust-extension`, `--trust-server-names`, `--restrict-file-names`, `--no-remove-listing`), filters (`--accept`, `--reject`, `--accept-regex`, `--reject-regex`, `--regex-type` posix/pcre, `--include-directories`, `--exclude-directories`, `--ignore-case`), network (`--tries` 1–50, `--timeout`, `--dns-timeout`, `--connect-timeout`, `--read-timeout` 1–3600, `--wait` 0–300, `--waitretry` 0–600, `--random-wait`, `--limit-rate` e.g. `2048k`, `--retry-connrefused`, `--inet4-only`, `--inet6-only`, `--prefer-family`, `--no-dns-cache`, `--no-cache`, `--no-cookies`, `--no-http-keep-alive`, `--ignore-length`, `--no-iri`, `--user-agent`) and output (`--no-verbose`, `--verbose`, `--quiet`, `--continue`). The list is `ALLOWED` in `src/mirrorhub/wgetcmd.py`.
- Refused on purpose, among others: options that run programs or read/write files outside the repository directory (`--use-askpass`, `--execute`, `--config`, `--output-document`, `--output-file`, `--append-output`, `--input-file`, `--post-file`, `--body-file`, `--load-cookies`, `--save-cookies`, `--certificate`, `--private-key`, `--ca-certificate`, `--warc-file`), options that leave the upstream host (`--span-hosts`, `--domains`), credentials and headers (`--user`, `--password`, `--header`), `--no-check-certificate`, `--background`, `--no-clobber` (conflicts with `--timestamping`), `--convert-links` (allowed until 0.11.0: rewrites the downloaded HTML files and runs wget's link conversion, which has an unfixed memory bug, CVE-2026-58472; a stored command that still contains it fails with that reason until the option is removed in the form).
- YAML: `wget_custom_args: [--recursive, --level=inf, …]` (options only, as stored); empty = generated.

In the YAML configuration there is no mode field: an empty or missing `extra_files` means the whole tree, entries mean only those files (`extra_files: [{url: …, path: …}]`, path always explicit). Tree filters: `include_regex`, `exclude_regex`, `wget_keep_arches: [amd64, i386]` (before PR #51 the two regex fields were missing from the YAML export and were cleared when a wget repository was edited in the web interface).

### 4.7 Export performance (sender)

How an export reads the data (from PR #64):

| Step | Full export | Incremental export |
| --- | --- | --- |
| Inventory | `stat` of every file, **no reading** | `stat` of every file, **no reading**; unchanged files (inode/size/mtime/ctime) take their digest from the hash cache. Only files with a new inode or ctime but the base's size and mtime are hashed, since their content decides whether they changed |
| Packing | every file read **once**: hashed while it is copied into the tar; the digests go into `files.json` and the hash cache | changed files read **once** the same way (previously hashed in the inventory and read again while packing) |
| Archive | written once, straight into the parts (no intermediate `data.tar`), each part hashed while written | same |
| Compression (`tar.zst`) | `zstd -T0` (all cores) in the same stream | same |
| Post-check (tree unchanged?) | `stat` of every file, cached digests | same |
| `MANIFEST.sha256` | uses the digests of the parts; only the small metadata files are read | same |

Data volume of a full export ≈ **1 × read + 1 × write** of the payload (before PR #64: ≈ 4 × read + 1 × write for `tar`, more with `tar.zst` and split). An incremental export reads only the changed files; its time is dominated by the two `stat` walks.

What helps, in order:

1. **Incremental exports.** Full exports only for the first transfer or after a loss (or "Incremental since" an older export, 4.1).
2. **Format `tar` for package repositories** (`.deb`, `.rpm`, ISOs are already compressed); `tar.zst` only for compressible content.
3. **No split** unless the medium needs it (FAT32: 4 GiB per file).
4. **`MIRRORHUB_INVENTORY_THREADS`** (default 8; until PR #69 `MIRRORHUB_EXPORT_WORKERS`, still read with a warning): threads inside the export process (and inside sync workers for the sync inventory), not containers, for the `stat`/hash walks. On NFS each `stat` is a network round trip; with 0.5 ms per `stat` a walk over 20 000 files took 12.7 s with 1 thread and 1.7 s with 8. On a local disk with a warm cache threads add overhead; use 1–4 there.
5. **Storage:** `/data` and `/export` on different devices if possible; a local disk for `/export` avoids sending the archive over the network twice (written here, read again by the pickup tool). On NFS: mount options, readahead and server settings in 4.8.

Measure on the host (read-only for the mirror): `python3 scripts/bench_exporter.py inventory --root /mnt/repository/ubuntu --threads 1 8 16` (cached walk per thread count) and `python3 scripts/bench_exporter.py full --root … --out <empty scratch dir> --limit-mb 20000` (pack 20 GB; prints MiB/s and read/write volume). Run them inside the worker container or on a host with Python ≥ 3.12 and the checkout.

**Rehash (best practice: monthly).** Incremental exports trust the hash cache (inode, size, mtime, ctime), like git, restic or borg. Silent disk corruption changes none of these. A *Rehash* job (Jobs page or schedule, e.g. `0 4 1 * *`) reads every file once, reports content that changed without a stat change and rebuilds the cache; README "Rehash". The receiver's counterpart is `check --all --hash`.

What a running rehash blocks (by design, decided 2026-11-26):

| | While a rehash of repository X runs |
| --- | --- |
| Sync or export of **X** | waits in the queue (one job per repository: `RepoLock`, plus the repository guard) and starts afterwards |
| Exports of **all other repositories** | wait too: the rehash runs in the single `worker-export` container, which runs one job at a time. Nothing is lost; they run one after another afterwards |
| Syncs of other repositories | unaffected (sync workers) |
| Scheduled rehash of X | skipped while one is active (the scheduler skips a schedule whose job type is already active for the repository) |

Duration: the whole tree is read once, like a full export without writing. For ~4 TB on NFS roughly 2–3 h at 10 GbE (~500 MB/s), ~10 h at 1 GbE. So:

1. Schedule the rehash in a window without scheduled exports, e.g. monthly at night after the last export of the day; measure the first run by hand (job log: duration, GiB).
2. On the Schedules page keep it away from export schedules and from syncs with "export after sync" (their chained exports would queue behind it).
3. If an export is urgent while a rehash runs: cancel the rehash (*Cancel* on the job page; the cache is only replaced at the end, the old one stays) and start it again later.

### 4.8 NFS tuning (sender and receiver)

Where NFS costs time:

| Cost | Sender | Receiver (importer) |
| --- | --- | --- |
| One network round trip per `stat`/`open`/`mkdir`/`rename` | inventory and post-check walks of every export, sync inventory | staging, installing (`rename`), post-check, tree check, `check` |
| Sequential throughput | packing reads the payload and writes the archive | reading the archive, writing the tree |
| Commits to stable storage | `fsync` of the few export files | one `syncfs` per import (PR #57) |

Walk time ≈ files × `stat` round trip ÷ threads (`MIRRORHUB_INVENTORY_THREADS` on the sender, 4.7). Packing and importing are single streams: they gain from larger transfers and readahead, not from threads.

**Client mount options** (the host's `/etc/fstab`; Compose binds the host directories, see `HOST_DATA_DIR`/`HOST_EXPORT_DIR`; for NFS named volumes the same options go into `o:` in `docker-compose.yml`):

```text
nas.example.lan:/export/mirrors  /mnt/repository  nfs4  vers=4.2,proto=tcp,hard,nconnect=8,rsize=1048576,wsize=1048576,noatime,_netdev  0  0
```

| Option | Why |
| --- | --- |
| `vers=4.2` (at least 4.1) | sessions, fewer round trips per operation, needed for `nconnect` trunking on most servers |
| `nconnect=8` | several TCP connections per mount (Linux ≥ 5.3): more throughput and room for parallel `stat` calls; up to 16 |
| `rsize=1048576,wsize=1048576` | 1 MiB per READ/WRITE (the server may cap it; check with `nfsstat -m`) |
| `hard` | never `soft`: a timeout must block, not turn into a failed or short write |
| `noatime` | no access-time updates for every file read |
| keep the attribute cache | no `noac`, `actimeo=0` or `lookupcache=none`: every `stat` would go to the server and the walks get many times slower. The checks stay correct because syncs, exports and imports run on the same NFS client and its cache sees its own changes. Another host writing into the same tree could be seen up to `acregmax` (60 s) late. |
| keep locking | no `nolock`, no `local_lock=all`: the importer's per-slug lock (`flock`) is mapped to NFS locks, so two clients exclude each other |

**Readahead** for the sequential reads (packing on the sender, archive and `--full-check` on the receiver). Since Linux 5.4 an NFS mount reads ahead only 128 KiB:

```sh
cat /sys/class/bdi/$(mountpoint -d /mnt/repository)/read_ahead_kb     # current value
echo 16384 | sudo tee /sys/class/bdi/$(mountpoint -d /mnt/repository)/read_ahead_kb
```

The value is lost on remount; set it after every mount, e.g. with a systemd unit (`$$` is a literal `$` for systemd; enable with `systemctl enable --now nfs-readahead@mnt-repository.service`, the instance name is the mount unit, `systemd-escape -p /mnt/repository`):

```ini
# /etc/systemd/system/nfs-readahead@.service – enable as nfs-readahead@mnt-repository.service
[Unit]
After=%i.mount
Requires=%i.mount
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'echo 16384 > /sys/class/bdi/$$(mountpoint -d /%I)/read_ahead_kb'
[Install]
WantedBy=%i.mount
```

**Server:**

- nfsd threads: at least 32 (`/etc/nfs.conf`, section `[nfsd]`, `threads=32`); the default of 8 is used up quickly by `nconnect` × export threads × sync workers.
- Keep the export option `sync` (default). `async` speeds up writes but the server confirms data before it is on disk: after a server crash an export already marked `.done` or an import already recorded as applied can miss data.
- File system of the export mounted with `noatime`, nanosecond timestamps (ext4, XFS, ZFS, Btrfs): the importer's post-check and tree check compare mtime in nanoseconds; a file system with coarser timestamps reports mtime differences.
- Network: 10 GbE or a dedicated link for the sender; jumbo frames (MTU 9000) only if every hop supports them.

**Check what is in effect:**

```sh
nfsstat -m                              # effective vers, rsize/wsize, nconnect, hard
nfsiostat 5 /mnt/repository             # per-operation round trip (GETATTR, LOOKUP, READ, WRITE)
mountstats /mnt/repository | less       # totals and RTT per operation since mount
```

GETATTR round trip × number of files ≈ duration of one single-threaded walk. Then measure with `scripts/bench_exporter.py` (sender, 4.7) and `scripts/bench_importer.py` (receiver, `docs/importer.md`).

### 4.9 Security keys (FIDO2, sender, from migration `0011`)

The admin can log in with a FIDO2 security key (e.g. a YubiKey) instead of, or in addition to, the password. Without a registered key nothing changes.

**Requirements**

- `MIRRORHUB_PUBLIC_ORIGIN` with `https://` and the **host name** the browser uses (e.g. `https://mirrorhub.example.lan:8443`), not an IP address. Keys are bound to that host name: after changing it, register the keys again. This includes `localhost`: a key registered while MirrorHub is opened as `https://localhost:8443` does not work under another host name later. If MirrorHub will be used from other computers, switch to the final host name first, then register the keys.
- A certificate the browser trusts. Chrome and Edge (from version 110) and Firefox (from version 140) refuse security keys on pages with a certificate warning, even after "accept the risk". Older versions, and Chrome for `localhost`, may still allow it while the address bar shows "Not secure"; do not rely on that: it lets a man in the middle with a forged certificate relay the key login, and the next browser update may refuse it (in mode "password and security key" only the reset script would get you in then). Without an own CA, trust Caddy's internal **root** certificate on every admin computer (valid for ten years; Caddy renews the server certificates below it by itself, so import the root, not the server certificate shown in the warning):

  ```sh
  docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt ./mirrorhub-root.crt
  ```

  - Chrome (any system, from version 131): open `chrome://certificate-manager` → *Local certificates* → *Custom: Installed by you* → *Trusted Certificates* → *Import*, select `mirrorhub-root.crt`, allow it for websites if asked; restart Chrome completely.
  - Windows (all browsers except Firefox): double-click → *Install certificate* → *Local machine* → *Trusted Root Certification Authorities*.
  - macOS: Keychain Access → *System* → import, then *Always trust*.
  - Debian/Ubuntu: `sudo cp mirrorhub-root.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates`; Firefox: *Settings → Privacy & Security → Certificates → View certificates → Authorities → Import* (or `security.enterprise_roots.enabled`).

  Afterwards `https://<host>:8443` must show the lock icon instead of "Not secure". Over remote desktop sessions the USB key is usually not passed through.

**Register** (*Settings → Security keys (FIDO2)*): a name and the **MirrorHub login password** (confirmation, not the key's PIN), *Register key*; then the browser's own dialog asks to touch the key and to enter its FIDO2 PIN, or to set one if the key has none yet. Register at least two keys and keep the spare in a safe place. Each key shows when it was registered and last used; *Remove* needs the password.

**Login mode** (shown once a key is registered, change needs the password):

| Mode | Login | Note |
| --- | --- | --- |
| Password **or** security key (default) | password form, or *Sign in with security key* | the key alone needs its PIN, so a lost key is not enough |
| Password **and** security key | password, then touch the key | two-factor; the password alone is not enough |

Failed key logins count towards the same lockout per (user, address) as wrong passwords and are audited (`login.key_failure`). Successful logins record the method (`password`, `security key`, `password + security key`).

**Locked out** (all keys lost or broken, or the host name changed), on the host:

```sh
scripts/reset_password.sh --security-keys-only    # remove all keys, keep the password
scripts/reset_password.sh --remove-security-keys  # new password and remove all keys
```

Both set the mode back to "password or security key".

**Key PIN** (YubiKey; the PIN belongs to the key, MirrorHub never sees it):

- *PIN known, to be changed:* `ykman fido access change-pin` (YubiKey Manager), or Yubico Authenticator → *WebAuthn (FIDO2/U2F)* → *Change PIN*. Nothing else changes; the key stays registered.
- *PIN forgotten or blocked:* there is no recovery. After 8 wrong entries in a row the key's FIDO2 function locks (a correct entry resets the counter; `ykman fido info` shows the remaining tries). Only a FIDO2 reset helps: plug the key in again, within about 5 seconds run `ykman fido reset` and touch the key (or Yubico Authenticator → *Reset*). The reset **deletes all FIDO2 credentials on the key**, for every service, not only MirrorHub (PIV, OATH and OpenPGP on the key are not affected).
- *After a reset:* log in with the password or the spare key, remove the old entry under *Settings → Security keys* and register the key again; the browser asks for a new PIN. In mode "password and security key" without a working spare key: `scripts/reset_password.sh --security-keys-only` on the host first.

### 4.11 Upstream signature check (sender, from migration `0013`)

After every sync and before every export, MirrorHub checks each APT `InRelease` (or `Release` with `Release.gpg`) in the repository tree with `gpgv` against the keyring of *Mirrors → GPG keys* (`/gnupg/trustedkeys.gpg`, the one debmirror uses), whatever tool fetched the tree. The index check then reads the Release files only from the signed text, so the chain signature → `Release` → `Packages`/`Sources` → package files is closed: a package or index changed after the upstream signed the Release is found (size after the sync, SHA-256 at the latest during the export). Arch repositories and trees without Release files are not affected.

Findings and what blocks:

| Finding | Meaning | Blocks |
| --- | --- | --- |
| `signature` | bad signature, revoked key, or no usable signature | always (also in `warn`, no *Export anyway*) |
| `rollback` | a Release dated before the newest one already accepted for the same path | always |
| `changed` | a Release file was replaced between the check and packing | always |
| `sha256`, `size` (index check) | a file differs from what its index names | always, whatever the index check mode; the sync worker quarantines the file (4.12) |
| `unverified` | key not in the keyring, keyring missing, or signed with an expired key | in `block` |
| `unsigned` | `Release` without `Release.gpg` | in `block` |
| `expired` | `Valid-Until` has passed | in `block` |
| `stale` | `Date` older than *Maximum Release age*, or more than a day ahead | in `block` |
| `unlisted` | a `Packages`/`Sources` below a signed suite that its Release does not list (nothing protects it) | in `block` |

Setting per repository (*Export* section of the form): **block** (new repositories, presets), **warn** (repositories migrated by `0013`, and YAML files without the field), **off** (no gpgv; Release files are read as before). *Maximum Release age* (days, 0 = off): only for upstreams that refresh their Release files often. Debian's `bookworm` and Ubuntu's `noble` (release pocket) keep their `Date` for months; a limit there gives a finding every run. Use it for repositories that contain only `-updates`/`-security` suites (Debian: 7, security: 2).

Introducing it on an existing installation:

1. After the upgrade every repository is on `warn`. Import the signing key of every APT upstream (*Mirrors → GPG keys*; Debian: package `debian-archive-keyring`, Ubuntu: `ubuntu-keyring`, Docker: `https://download.docker.com/linux/ubuntu/gpg`) and compare its fingerprint with the vendor's published one.
2. Sync and export each repository once. Read the job log (`signature check:`, `unverified: …`) and `index_check.signatures` in `manifest.json`:

   ```sh
   python3 -c 'import json,sys; s=json.load(open(sys.argv[1]))["index_check"].get("signatures",{}); print(json.dumps(s.get("counts")), s.get("newest_date")); [print(p, r["status"], r["fingerprints"] or r["reason"]) for p,r in s.get("releases",{}).items()]' manifest.json
   ```

3. Set *Allowed signing keys* (see below) to the fingerprints the job reported, after comparing them with the vendor's published ones.
4. When every Release is `ok`, set the repository to **block**.

Package files in `pool/` that no index references are reported as a hint (job log `unreferenced: …`, `manifest.json` `index_check.unreferenced`), never blocking: APT does not install them, but anyone fetching them by path gets an unchecked file. On a debmirror/ftpsync mirror there should be none; on wget mirrors with filters they are expected. Remove them from the upstream filter or check where they come from.

**Allowed signing keys** (from migration `0014`, *Export* section of the form, YAML `signing_keys`): the primary key fingerprints that may sign this repository's Release files, like APT's `signed-by`. Tick keys of the keyring or enter full 40-digit fingerprints (spaces allowed, short key IDs are refused). A Release counts when at least one valid signature comes from a listed key (as in APT); a Release signed only by other keys of the keyring is a `signature` finding and always blocks. Without the list, a key imported for one vendor (a small third-party repository, say) could sign a forged Debian or Ubuntu Release. With an empty list (all repositories after the upgrade) any key in the keyring is accepted and every job notes "no allowed signing keys set for this repository". Changes are audited (`repo.signing_keys`). The presets carry the vendors' current keys:

| Preset | Allowed keys |
| --- | --- |
| Debian 12 (bookworm) | bookworm archive key `B8B8 0B5B 623E AB6A D877 5C45 B7C5 D7D6 3509 47F8`, bookworm release key `4D64 FEC1 19C2 0290 67D6 E791 F8D2 585B 8783 D481`, trixie archive key `04B5 4C3C DCA7 9751 B16B C6B5 2256 29DF 75B1 88BD` (the archive signs with the key of the newest release) |
| Ubuntu 24.04 LTS (noble) | Ubuntu Archive Automatic Signing Key (2018) `F6EC B376 2474 EDA9 D21B 7022 8719 20D1 991B C93C` |
| Docker CE (Ubuntu) | `9DC8 5822 9FC7 DD38 854A E2D8 8D81 803C 0EBF CD88` |

Debian's security archive (`bookworm-security`) is signed by its own key (`05AB 9034 0C0C 5E79 7F44 A8C8 254C F3B5 AEC0 A8F0` for bookworm, `5E04 A1E3 223A 19A2 0706 E20F 9904 613D 4CCE 68C6` for trixie): add it to repositories that contain security suites. Compare every fingerprint with the vendor's page (Debian: `ftp-master.debian.org/keys.html` and the `debian-archive-keyring` package) before relying on it; the table describes the presets, not a guarantee.

Key rotation (a vendor announces a new key, or a job fails with `unverified: … key not in the keyring` or `signature: … not allowed`):

1. Check the new fingerprint against the vendor's announcement and keyring package, from a second source.
2. Import the key (*Mirrors → GPG keys*) and add its fingerprint to *Allowed signing keys* of every affected repository; keep the old one while the upstream still uses it.
3. Sync again; `index_check.signatures` shows which key signed each Release.
4. Remove the old fingerprint once no Release is signed with it any more.

Clients on the receiver side verify the mirror with the same keys: point their APT sources at the vendor's keyring with `signed-by=` (for example `/usr/share/keyrings/debian-archive-keyring.gpg`) instead of trusting every key on the system.

The rollback state is `<state>/signatures/<slug>.json` (newest accepted `Date` per Release path, written after a run nothing blocked). A rollback after a deliberate switch to a mirror that lags behind: *Accept the older state* on the page of the failed job (audit `repo.signature_state_reset`), then sync or export again.

**Going back** (per repository, *Export* section of the form or YAML; takes effect with the next job, no restart, no downgrade):

| Goal | Setting | What is lost |
| --- | --- | --- |
| Behaviour before the signature check | *Upstream signature check* `off` | gpgv, rollback and age checks; Release files are read unverified, as before `0013` |
| Record setup findings without blocking | `warn` | nothing; only `signature`, `rollback` and `changed` still block |
| Any key in the keyring may sign | *Allowed signing keys* empty | the per-repository key restriction (every job notes it) |
| A file with a wrong SHA-256 or size no longer blocks | *Index check* `off` | every index check of this repository, and with it the quarantine |

There is no setting that exports a file with a wrong digest: that is the case a manipulated package would take across the diode. Switch back as soon as the cause is found. A database downgrade (`alembic downgrade 0012`) is not needed for any of this; the settings are audited like every repository change.

When a job fails with `integrity check failed`: do not work around it. Compare the Release file with another mirror and the vendor's checksums, check the key's fingerprint, read the vendor's announcements (key rotation), switch the upstream mirror if needed and sync again. A key rotation shows as `unverified` (new key not in the keyring) or `signature` (old key revoked): import the new key after checking its fingerprint.

### 4.12 Quarantine (sender)

A file that differs from what the repository's indices name (`sha256`, `size`), a Release file with a bad signature (`signature`) or one replaced after the check (`changed`) may have been tampered with. It never stays in the mirror and is never exported:

1. After a sync, the worker hashes the new and changed files (one read of what the sync changed; the rest comes from the hash cache) and runs the signature and index checks.
2. Each such file is moved out of the mirror into an incident `HOST_QUARANTINE_DIR/<slug>/<UTC>-job<id>/` (`files.tar` with the files as `attempt<n>/<path>`, `report.json` with path, finding, size and SHA-256 found, `report.json.sha256`, `.done`) and the sync is queued again. Since the file is gone, every tool downloads it again (rsync and ftpsync compare only size and mtime).
3. If the same file is wrong again after the new download, the upstream serves it that way: the sync **fails** ("the upstream serves N file(s) again … use another mirror"), the second copy goes into the same incident.
4. An export that finds a wrong digest while packing (the export worker reads the mirror only) is refused and queues a sync, whose check quarantines the file.

Setup:

- The quarantine is its own mount (`/quarantine` in `web` and `worker`; the sync workers cannot write the drop folder). Default `HOST_EXPORT_DIR/_quarantine`, or `HOST_QUARANTINE_DIR` in `.env`. **Create it before starting Compose** (also when upgrading), owned by `PUID:PGID`:

  ```sh
  Q=$(grep '^HOST_QUARANTINE_DIR=' .env | cut -d= -f2); E=$(grep '^HOST_EXPORT_DIR=' .env | cut -d= -f2)
  sudo install -d -o 1000 -g 1000 -m 0750 "${Q:-$E/_quarantine}"
  ```

  The importer and the drop-folder housekeeping ignore `_`-prefixed directories; the pickup tool or uploader must not transfer `_quarantine/` unless wanted (below).
- *Notifications*: a rule for event **`quarantine`** on the file channel puts the report (repository, incident, files with path, finding, size, SHA-256) into `_events/`, so it reaches the receiver and Checkmk. E-mail or webhook rules for the same event alert you directly.
- Limits: `MIRRORHUB_QUARANTINE_MAX_INCIDENT_MB` (2048) and `MIRRORHUB_QUARANTINE_MAX_TOTAL_MB` (20480). Above a limit the file is still removed from the mirror, but only its report entry is kept (`stored: false`).
- Retention: `MIRRORHUB_QUARANTINE_KEEP_DAYS` (90) days after *Mark investigated*; open incidents are never removed (audit `quarantine.removed`).

Investigating (page *Quarantine*, dashboard card while incidents are open):

1. Open the incident: files, finding, size and SHA-256 found, the job. Downloads of `report.json` and `files.tar` are audited (`quarantine.download`).
2. Compare with another mirror and with the vendor's published checksums; check the Release signature and key (4.11). Treat the files as hostile: unpack `files.tar` only on an isolated system, never into a mirror.
3. A tampered file: report it to the vendor and the mirror operator, switch the upstream mirror. A stale or half-updated upstream: wait or switch the mirror.
4. *Mark investigated* with the result (audit `quarantine.investigated`, event `quarantine` with state `investigated`; the Checkmk service returns to OK).

Across the diode: by default only the report (event). The files themselves only with `quarantine = "files"` in the uploader's config (docs/uploader.md); the importer never reads, unpacks or applies anything below `_quarantine/`, `status` lists the incidents that arrived.

### 4.10 Security updates of the images (sender, receiver UI)

The containers contain programs that talk to untrusted peers: rsync, ftpsync, debmirror and wget fetch from upstream mirrors, gpgv checks their signatures, Python and Caddy serve the web UI. Their security updates come from the base images (`python:3.12-slim-bookworm`, `caddy:2-alpine`) and from Debian/Alpine packages installed at build time (each image also runs `apt-get upgrade` / `apk upgrade`).

A plain `docker compose build` does **not** take new updates: Docker reuses the locally cached base image and every cached `RUN` layer as long as the Dockerfile is unchanged, so packages stay at the version of the first build. Rebuild without the cache once a month and after security advisories for these programs:

```sh
docker compose build --pull --no-cache
docker compose pull --ignore-buildable     # services that only use an image
docker compose up -d --remove-orphans
```

`--pull` needs access to Docker Hub (README, "Image build cannot reach docker.io"); without it, `--no-cache` still installs the current Debian/Alpine updates on top of the cached base image, but Python and Caddy stay as they are.

Check what is installed:

```sh
docker compose exec worker sh -c 'rsync --version | head -1; wget --version | head -1; dpkg-query -W rsync wget gpgv debmirror'
docker compose exec web python -V
docker compose exec proxy caddy version
```

Compare with the fixed versions in the Debian security tracker (bookworm has been in Debian LTS since July 2026). The importer image (`make importer-image`) needs the same: `docker build --pull --no-cache -f Dockerfile.importer …`.

---

## 5. What to do when …

| Incident | Action | Full export needed? |
| --- | --- | --- |
| Login: "This browser or connection does not support security keys" or the browser refuses | open MirrorHub by the host name of `MIRRORHUB_PUBLIC_ORIGIN` without certificate warning (4.9) | no |
| Security key PIN forgotten or blocked | FIDO2 reset of the key (`ykman fido reset`, deletes its credentials), then register it again (4.9) | no |
| Security key lost, or all keys unusable | log in with the spare key; otherwise `scripts/reset_password.sh --security-keys-only` on the host (4.9) | no |
| Export lost in transit | Receiver: `status` shows `last`; sender: "Incremental since" with that export | no, as long as its metadata is kept |
| Pickup delivers an export twice or late | nothing; the importer skips it as applied or superseded | no |
| Sender database lost, state volume intact | restore repositories (backup or YAML import); the export history is restored from `export-meta` | no |
| Receiver state file lost, tree intact | `adopt --slug <slug> --auto` | no |
| Files deleted or damaged on the receiver | `check` writes `repair-<slug>.json` (+ `.sha256`); upload both under *Exports → Repair export*, import the repair export (3.7) | no |
| Incremental fails with "run a full export" | "Incremental since" with the receiver's last state; if that is not possible: full + `--rebase` | only if no matching copy is left |
| Import stops with "permission check failed" (exit 9, nothing changed) | `sudo chown -R <importer-user>: <mirror_root>/<slug>`, run the same import again (3.6) | no |
| "Permission denied" while installing, "the mirror tree may be partly updated" | fix the permissions, run the same import again (resumes from the journal), no `--discard-staging`; then `check` | no |
| `check` warns "cannot change N directories" | `chown -R` as above before the next import | no |
| Importer log "importer and sender were built from different commits" | rebuild the importer from the running sender checkout (`make importer`) | no |
| Sender state volume lost, backup available | restore the backup (database and `export-meta`), then as "export lost in transit" | no |
| State volume lost, no backup | full export, `--rebase` on the receiver | yes |
| Database file is large although a lot was deleted | check size and free share, then VACUUM (4.4) | no |
| Exports stay queued for hours | a rehash is running in `worker-export` (Jobs page, type `rehash`): wait, or cancel it and reschedule it into a quiet window (4.7) | no |
| Rehash job failed: "changed content without a stat change" | job log lists the paths; check the storage, delete each file and sync again, then rehash again (README "Rehash"); no full export before that | no |
| wget file-list sync fails | job log: the last `$ wget …` line names the file; fix or remove the URL, sync again (4.6) | no |
| Job failed: "integrity check failed; … signature: …" | compare the Release with another mirror and the vendor's checksums, check the key; switch the upstream mirror, sync again; never *Export anyway* (4.11) | no |
| Job failed: "… unverified: … key not in the keyring" | import the repository's (new) key after checking its fingerprint, sync again (4.11) | no |
| Job failed: "… signature: … this key is not allowed" | only keys of the keyring that are not in *Allowed signing keys* signed the Release: forged Release or a key rotation; check the fingerprint against the vendor before adding it (4.11) | no |
| Job failed: "… rollback: …" after switching the upstream mirror | *Accept the older state* on the job page, sync or export again (4.11) | no |
| Sync requeued: "integrity check failed; … sha256: …", dashboard shows an open quarantine incident | nothing to do for the mirror (the file was moved out and is downloaded again); investigate the incident (4.12) | no |
| Sync failed: "the upstream serves N file(s) again …" | switch the upstream mirror, sync again; investigate the incident (4.12) | no |
| `docker compose up` fails: "…/_quarantine: no such file or directory" | create the quarantine directory (4.12) | no |

---

## 6. Further reading

- [`acceptance-p1.md`](acceptance-p1.md) – P1 acceptance checklist (the 45 P1 tests from 3.5 with sign-off fields)
- [`importer.md`](importer.md) – importer in detail (installation, user and permissions, superseded exports, `adopt`, detection, report files)
- [`importer-ui.md`](importer-ui.md) – importer web UI; [`checkmk.md`](checkmk.md) – Checkmk monitoring of sender and importer events
- [`export-contract.md`](export-contract.md) – export format and guarantees
- README → *Testing → Acceptance checks*; README → *Backup → Database size and VACUUM* (from PR #50)
- Open: #43 remainder (`adopt --accept-drift` for a lost state file with a damaged tree)
