# Changelog

All notable changes to MirrorHub. Versions follow
[Semantic Versioning](https://semver.org/):

- **Patch** (`0.9.1`): bug fixes only.
- **Minor** (`0.10.0`, later `1.1.0`): new features, settings or database
  migrations that keep existing installations working.
- **Major** (`2.0.0`): a breaking change of a public interface: the export
  format (`format_version`, which then changes too), the importer's command
  line or exit codes, `MIRRORHUB_*` variables or the YAML configuration format.
- `1.0.0` follows once the acceptance checks (`docs/acceptance-p1.md`) have
  passed on the real hosts.

The version is shown in the page footer and by `mirrorhub-importer.pyz
--version`, always with the build commit. Compatibility between sender and
receiver is decided by the export's `format_version` and the build commit, not
by this number.

## [Unreleased]

### Security

- Upstream signature check: after every sync and before every export, every APT
  `InRelease` (or `Release` + `Release.gpg`) in the tree is verified with gpgv
  against the keyring, also for ftpsync, rsync and wget mirrors (until now only
  debmirror checked signatures). The index check reads Release files only from
  the signed text, so a package or index changed after the upstream signed it is
  found. Bad signatures, rollbacks (a Release dated before one already accepted)
  and Release files replaced after the check always block; missing keys,
  unsigned or expired Release files, Release files older than a configurable age
  and index files the signed Release does not list block in mode `block`.
  Setting *Upstream signature check* per repository, **migration `0013`**
  (existing repositories start with `warn`). *Accept the older state* on a job
  page resets the rollback state. `manifest.json` records the result in
  `index_check.signatures`. Operations handbook 4.11.
- Allowed signing keys per repository (**migration `0014`**, form field and YAML
  `signing_keys`): like APT's `signed-by`, only the listed primary key
  fingerprints may sign a repository's Release files; a Release signed only by
  other keys of the keyring is a `signature` finding and always blocks. Empty
  (all repositories after the upgrade) accepts any key and notes it in every job.
  Changes are audited (`repo.signing_keys`). The Debian, Ubuntu and Docker presets
  carry the vendors' current keys. Operations handbook 4.11 (key rotation).
- Quarantine: a file whose size or SHA-256 differs from its index, or a Release
  file with a bad signature or replaced after the check, now always blocks
  (also in index check mode `warn`; *Export anyway* does not clear it). After a
  sync the worker hashes the new and changed files, moves such files out of the
  mirror into an incident (`files.tar`, `report.json`) below the new quarantine
  mount and syncs again; if the upstream serves the same file wrong again, the
  sync fails. An export that finds a wrong digest queues a sync. Page
  *Quarantine* (report, audited downloads, *Mark investigated*), dashboard
  card, event `quarantine` (report only across the diode by default), uploader
  option `quarantine = "files"`, importer `status` lists delivered incidents,
  Checkmk service *MirrorHub quarantine*. **Upgrade: create the quarantine
  directory** (`HOST_QUARANTINE_DIR`, default `HOST_EXPORT_DIR/_quarantine`)
  before `docker compose up`; new variables `MIRRORHUB_QUARANTINE_MAX_INCIDENT_MB`,
  `_MAX_TOTAL_MB`, `_KEEP_DAYS`; smoke test now 9 checks. Operations handbook 4.12.
- Index check: package files in `pool/` that no index references are reported as
  a hint (job log, `manifest.json` `index_check.unreferenced`), never blocking.
- Receiver: the importer web UI shows the sender's upstream signature result on
  the export page; the `import_applied` event carries `release_date` (newest
  verified upstream Release); the Checkmk import service gets metric
  `release_age` with optional `release_age_warn_hours`/`release_age_crit_hours`.
- Docker images: every build installs the pending Debian/Alpine security updates
  of the base image (`apt-get upgrade`, `apk upgrade`). The upgrade steps now use
  `docker compose build --pull`; the new handbook section 4.10 explains why cached
  layers keep rsync, wget and gpgv at old versions, when to rebuild with
  `--pull --no-cache` and how to check the installed versions.
- Symlink chains: the sender's inventory and the importer checked every symlink
  target only as text, so `d/l2 -> l/..` next to `d/l -> ..` passed although it
  points above the repository root (same class as rsync CVE-2024-12088). Targets
  are now followed through the inventory's other symlinks; the sender stops the
  sync inventory or export with "symlink escapes repository through other
  symlinks", the importer refuses the export, `check` and `adopt` (exit code 3).
- wget: `--convert-links` is no longer allowed in a hand-edited wget command. It
  rewrote the downloaded HTML files after the run (useless for a package mirror)
  and runs wget's link conversion, which has an unfixed heap overflow
  (CVE-2026-58472, open in Debian bookworm and trixie). A repository whose stored
  command still contains it fails its next sync with that reason: open the
  repository, remove the option from the command and save.

### Changed

- Web: the sidebar groups the pages into *Mirrors* (Repositories, Presets, GPG
  keys), *Operations* (Jobs, Exports, Schedules, Quarantine, Storage) and
  *Administration* (Notifications, Settings, Config, Audit log). Groups collapse;
  the browser remembers them, the group of the current page is always open, and a
  collapsed group shows open quarantine incidents. Addresses are unchanged.
- Web: below 860 px a *Menu* button opens the navigation as a list (with theme
  and logout) instead of the sideways-scrolling bar.
- Web: the page *Keys* is called *GPG keys* in the navigation (it already was on
  the page itself).

### Upgrading

- Create the quarantine directory (`HOST_QUARANTINE_DIR`, default
  `HOST_EXPORT_DIR/_quarantine`) before `docker compose up`; migrations `0013` and
  `0014` put every repository on *Upstream signature check* `warn` with empty
  *Allowed signing keys*. Steps and the per-repository way back (`off`, empty key
  list, index check `off`): operations handbook 2.1 and 4.11 *Going back*.

### Development

- `scripts/vendor_htmx.sh` saves htmx only if its SHA-384 hash matches the pinned
  integrity value published by htmx; a test checks the committed file against it.
- `docs/release-checklist.md` is now the release checklist (before the release,
  release pull request, host checks, tag, before 1.0.0, known limitations) instead
  of the old importer start notes.

## [0.11.0] - 2026-12-03

Sender-side uploader, and the importer web UI reachable over HTTPS with a stored
password and optional FIDO2 security keys. No database migration (revision stays
`0012`), export `format_version` 1 unchanged, no change to existing importer
commands or exit codes. Fixes the 0.10.0 importer Docker image, which failed at
start.

Upgrade notes for the importer UI: `MIRRORHUB_IMPORTER_UI_PASSWORD` keeps working
until a password is stored with `ui-auth password`; the Docker setup in
`contrib/importer-ui/` now runs behind Caddy and needs a certificate
(docs/importer-ui.md).

### Importer (receiver)

- Fixed: the Docker image of the importer (`make importer-image`,
  `Dockerfile.importer`) lacked `mirrorhub/indexcheck`, so the 0.10.0 importer in
  the container failed at start. The build now stops when a package is missing.
- Importer UI login: `ui-auth password` (command line, or the new *Security* page)
  stores the password as a scrypt hash in `<state_dir>/ui-auth/auth.json`;
  `MIRRORHUB_IMPORTER_UI_PASSWORD` is only a fallback. Random session cookies
  (12 h idle, *Log out*), lockout after 5 failed logins in 15 minutes,
  `MIRRORHUB_IMPORTER_UI_REQUIRE_LOGIN`. Optional FIDO2 security keys (login mode
  *password or key* / *password and key*) where `cryptography` is installed (Docker
  image; `python3-cryptography` on the host) and `MIRRORHUB_IMPORTER_UI_ORIGIN` is
  set; `ui-auth status|mode|remove-key` for recovery (docs/importer-ui.md, "Access").
- docs/importer-ui-certificates.md: renew the certificate, replace the CA, change the
  host name of the importer UI.
- `contrib/importer-ui`: the web UI behind Caddy with HTTPS and a certificate of
  your own CA (or ACME), reachable from the network with a password;
  `make importer-ui-images` saves both images as one file for a receiver without
  internet (docs/importer-ui.md, "Docker instead of steps 1, 4 and 5").

### Uploader (sender)

- New pickup tool `mirrorhub-uploader.pyz` (`make uploader`, standard library
  only, config `uploader.example.toml`): uploads exports after `.done` and event
  files immediately to an FTP/FTPS server or a local directory. Waits until files
  are quiet (mtime and ctime, `settle_seconds`) and not open for writing, checks
  each file against a snapshot before and after the upload, copies files as they
  are with a size check and `.done` last; keeps per-slug order, sends aborted
  uploads again completely, optional hash check and delete/move after upload,
  archive with retention (`archive_keep_days`) (docs/uploader.md).

## [0.10.0] - 2026-12-02

Repository index check on sender and receiver. Database revision `0012`, export
`format_version` 1 (unchanged; `manifest.json` gains the optional field
`index_check`), importer exit code 12 added. New repositories and existing ones
after the upgrade use *block*: check the first syncs and exports, and set
repositories that are inconsistent on purpose (filtered wget mirrors) to *warn*.

### Export (sender)

- Repository index check before publishing (#87, #88): APT (Release, Packages, Sources,
  by-hash) and Arch (`*.db`, package signatures) indices are compared with the
  export's inventory; a missing or different file blocks the export, or only
  warns, per repository (*Index check before publishing*: block, warn, off). The
  result is in `manifest.json` (`index_check`). Database revision `0012`.
- The same check after every sync: in block mode an inconsistent tree is synced
  again while the retry policy allows, then the sync fails and nothing is
  exported. *Export anyway* on the job page publishes once despite findings.
  Refused exports fail without retry and log every finding.

### Importer (receiver)

- `check --index` and `import --index`: the repository index check against the
  last applied inventory; `index.txt` report, new event `index_check`, new exit
  code 12 (tree matches, indices do not). The pyz now bundles
  `mirrorhub/indexcheck`.
- Web UI: *also the indices* for check and import, *Check indices* per
  repository, index result in the tree column, the findings on the report page,
  `index_check` in the history.
- Warning when an imported export records index check findings.
- Checkmk: the tree service warns on findings of the newest index check (metric
  `index_findings`); import runs ending with 12 are not an importer failure.

### Web interface

- Schedules in a local time zone: *Schedules → Time zone* (IANA name, default
  UTC); cron expressions keep their local time across summer and winter time,
  next and last runs are shown in that zone (#83).
- Schedules page grouped by job type: collapsible sections for sync, export
  and rehash with count, enabled and next run; sorted by repository; the
  open/closed state is remembered per browser (#85).
- Saving a schedule returns to it instead of the top of the page: its section
  opens and the row is highlighted; after creating one, the form keeps its
  values for the next schedule (#86).

## [0.9.0] - 2026-12-01

First numbered release after 0.1.0: feature complete, acceptance tests on the
hosts still open. Database revision `0011`, export `format_version` 1.

### Sync

- debmirror, ftpsync, rsync and wget adapters on typed sync plans (#3, #4);
  ftpsync with optional `ARCH_INCLUDE`/`ARCH_EXCLUDE` (#5, #41); configuration
  errors fail without retry (#41); `patch` and `ed` for pdiffs (#33).
- wget: whole tree or file list, architecture filter, Docker CE preset (#51);
  the complete command shown and editable within an allow list (#56).
- ftpsync logs in the job log, complete rsync log per job for download (#75);
  download of the complete log of every job (#80).

### Export (sender)

- Hash cache for unchanged files (#28, #30); each payload file read once and the
  archive written once, streamed `tar → zstd → parts` (#64); incremental exports
  read changed files once (#71).
- Export metadata on the state volume, pickup may move exports (#35); export
  base from the metadata copies, "incremental since" a chosen export (#44).
- Repair exports from a receiver's repair request (#68).
- Rehash job to rebuild the hash cache and find silent changes (#72, #73).
- `MIRRORHUB_INVENTORY_THREADS` (formerly `MIRRORHUB_EXPORT_WORKERS`, still read
  with a warning) (#69).

### Importer (receiver)

- One-file importer `mirrorhub-importer.pyz` (#45); build commit shown,
  warning when sender and importer differ (#46, #59).
- Tree checks after import and `check` command, differences as files per kind
  (#47, #48); repair requests and repair-export import (#67).
- Faster first imports (#57); readable terminal logs (#58); `--log-level`
  anywhere on the command line (#52); permission check before changing the
  tree (#63).
- Web UI (`serve`) and Docker image (#62).

### Web interface

- Modern UI with dark mode (#53), phone layout (#61), dashboard with the next
  schedules (#55).
- Schedules: job type sync, export or rehash; edit page; helper that builds the
  cron expression from frequency, weekdays and time (#72, #74).
- Optional login with FIDO2 security keys (WebAuthn) (#81).

### Notifications and monitoring

- Delivery outbox with retries and a file channel for the data diode (#36).
- Checkmk local check for sender and importer events (#40).

### Security and operations

- Proxy headers trusted only from Caddy; login lockout per user and IP (#29,
  #32); web GUI review fixes, retention, VACUUM and audit purge (#50).
- Job ids never reused, logs no longer leak between jobs (#39).
- CI stack smoke test (#34); backups kept out of the checkout (#70).
- Operations handbook, acceptance checklist and receiver test plan (#49, #50,
  #65, #66); PEP 257 docstrings, checked by ruff (#76–#79).

### Upgrading from 0.1.0

Back up the database and `export-meta/` first (handbook 2.1). Migrations run on
start and bring the database to revision `0011`. Build the importer from the
same commit (`make importer`) and replace it on the receiver; the export format
is unchanged.

[0.11.0]: https://github.com/fr4kt0s/mirrorhub/releases/tag/v0.11.0
[0.10.0]: https://github.com/fr4kt0s/mirrorhub/releases/tag/v0.10.0
[0.9.0]: https://github.com/fr4kt0s/mirrorhub/releases/tag/v0.9.0
