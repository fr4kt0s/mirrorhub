# MirrorHub quick start: from the sender login to the finished import

The shortest path through one repository: update the sender, create and sync a
repository, export it, carry the export through the diode, import it on the
receiver and check the result. Details, first-time installation and every option:
[operations handbook](operations-handbook.md), [README](../README.md),
[importer](importer.md), [export contract](export-contract.md).

Placeholders: `<host>` sender host, `<port>` `HTTPS_PORT`, `<slug>` repository
slug, `<export-id>` e.g. `20261202T213000Z-full`, `<checkout>` the directory of
the MirrorHub checkout on the sender (where `docker-compose.yml` lies).

## 0. Choose the version

Production: `master` (or a release tag). To test a pull request before it is
merged, use its branch; for the repository index check and release 0.10.0 that is
**PR #88, branch `feat/index-check-2`** (it contains PR #87).

```sh
cd <checkout>
git status                                    # no local changes expected
git fetch origin
git switch feat/index-check-2 2>/dev/null || git switch -c feat/index-check-2 --track origin/feat/index-check-2
git pull                                      # newest commits of the branch
git log --oneline -5                          # what you are about to run
git rev-parse --short=12 HEAD                 # compare with the footer later
```

Without the branch name: `git fetch origin pull/88/head:pr-88 && git switch pr-88`.

After the merge, back to `master`:

```sh
git switch master && git pull
```

The branch adds database migration `0012`. Going back to an older `master`
before the merge means going back to the database backup from step 1.2.

## 1. Sender

### 1.1 Log in to the host

```sh
ssh <admin>@<host>
cd <checkout>
```

### 1.2 Back up, update, start

```sh
D=$(date +%Y%m%d)
docker compose exec web python -m mirrorhub.backup /var/lib/mirrorhub/db/mirrorhub.sqlite3 /var/lib/mirrorhub/backups/mirrorhub-$D.sqlite3
mkdir -p ~/mirrorhub-backups
docker compose cp web:/var/lib/mirrorhub/backups/mirrorhub-$D.sqlite3 ~/mirrorhub-backups/
docker compose cp web:/var/lib/mirrorhub/export-meta ~/mirrorhub-backups/export-meta-$D

# new variables in .env.example? Lines with "<" are missing in .env (defaults apply)
diff <(grep -o '^[A-Z_]*=' .env.example | sort) <(grep -o '^[A-Z_]*=' .env | sort)

docker compose build
docker compose up -d --remove-orphans
docker compose ps                             # all healthy, init-volumes "exited (0)"
```

Check the database revision (0.10.0: `0012`) and the running commit:

```sh
docker compose exec web python -c "import sqlite3; print(sqlite3.connect('/var/lib/mirrorhub/db/mirrorhub.sqlite3').execute('select version_num from alembic_version').fetchone()[0])"
docker compose exec web python -c "from mirrorhub import buildinfo; print(buildinfo.describe())"
MIRRORHUB_URL=https://<host>:<port> sh scripts/smoke_test.sh     # 8/8
```

### 1.3 Log in to the web interface

Open `https://<host>:<port>` (exactly `MIRRORHUB_PUBLIC_ORIGIN`) and log in as
`admin`. The footer shows version and commit; it must match `git rev-parse` above.

### 1.4 Keys and repository

1. **Keys**: upload the archive key of the upstream (e.g. the Ubuntu or Debian
   archive keyring), or import a keyring package.
2. **Presets** → *Clone into new repository* (Ubuntu, Debian, Arch, …), or
   **Repositories** → *New repository*. Set suites, components and architectures.
3. Section *Export*: mode `incremental`, format, optionally *Queue an export after a
   successful sync*. *Index check before publishing*:
   - `block` (default): an inconsistent tree is synced again, then the sync fails;
     no export is published.
   - `warn`: for repositories with intended gaps, e.g. wget mirrors whose filter
     drops files the indices name (source packages, parts of `pool/`).
   - `off`: indices are not read.

   For the first run of each kind of repository, use `warn` and look at the result
   (1.6), then switch to `block`.

### 1.5 Sync

**Jobs** → *Start a sync* → *Start sync* next to the repository (or *Dry run*
first). The job page shows the live log; at the end of a sync the index check
writes `index check: …` lines if it finds something.

- `succeeded` → go on.
- `queued`, attempt 2, summary `repository index check found …` → the sync left
  an inconsistent tree and runs again (block mode).
- `failed` with that summary → all attempts used. Fix the cause (filter,
  upstream) and sync again, or publish anyway: *Export anyway* on the job page.

### 1.6 Export

**Exports** → *Incremental export* (the first export of a repository is always
full) or *Full export*. With *Queue an export after a successful sync* this
happens on its own after 1.5.

- `succeeded`: the export lies in the drop folder,
  `HOST_EXPORT_DIR/<slug>/<export-id>/` with `.done` (default
  `/mnt/repository/export`).
- `failed` with `repository index check found …`: nothing was published; the job
  log lists every missing or differing file. *Export anyway* publishes once with
  the findings in `manifest.json`.

Verify the export and look at the index check result:

```sh
docker compose exec worker-export python -m mirrorhub.verify /export/<slug>/<export-id>
docker compose exec worker-export python -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["index_check"], indent=1))' /export/<slug>/<export-id>/manifest.json
```

Expected: `formats` `["apt"]` or `["arch"]`, `references` in the thousands for
distribution mirrors, `findings` 0.

### 1.7 Build the importer

Only when the importer changed (new version or commit), from the same checkout:

```sh
make importer
ls dist/                    # mirrorhub-importer.pyz and mirrorhub-importer.pyz.sha256
```

## 2. Through the diode

The pickup tool takes complete export directories (with `.done`) from the drop
folder and places them in the receiver's inbox as `<export_dir>/<slug>/<export-id>/`.
Carry `dist/mirrorhub-importer.pyz` and its `.sha256` the same way when they
changed.

For a test without the diode, copy by hand; `.done` last, the importer ignores
directories without it:

```sh
E=/mnt/repository/export/<slug>/<export-id>
rsync -a --exclude .done $E/ <receiver>:/srv/mirrorhub/inbox/<slug>/<export-id>/
rsync -a $E/.done <receiver>:/srv/mirrorhub/inbox/<slug>/<export-id>/
```

## 3. Receiver

### 3.1 Log in and install the importer

```sh
ssh <admin>@<receiver>
cd /opt/mirrorhub
sudo cp /path/from/diode/mirrorhub-importer.pyz* .     # when a new one arrived
sha256sum -c mirrorhub-importer.pyz.sha256             # OK
python3 mirrorhub-importer.pyz --version               # commit = sender footer
```

Shorthand for the rest (run every importer command as the same user, here
`mirrorhub`):

```sh
MH="sudo -u mirrorhub python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml"
```

First installation (directories, user, `importer.toml`): handbook 1.2.

### 3.2 Import

```sh
$MH status                                   # state per repository
$MH import --slug <slug> --dry-run           # plan only (first pending export)
$MH import --slug <slug> --index; echo "exit $?"
$MH status --slug <slug>
```

`--index` checks after the import that every file the repository's indices name
is in the tree. `import --all --index` does every repository in the inbox.

### 3.3 Check

```sh
$MH check --slug <slug> --index --output-dir /var/lib/mirrorhub-reports; echo "exit $?"
$MH check --all --index                      # every repository
$MH check --slug <slug> --hash               # also SHA-256 of every file (slow, occasionally)
```

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | ok, or nothing to do | – |
| 11 | tree differs from the last export | lists in `/var/lib/mirrorhub-reports/<slug>/`; carry `repair-<slug>.json` + `.sha256` to the sender: *Exports* → *Repair export* |
| 12 | tree is complete, but its indices name missing or different files | `index.txt` in the report directory; the sender published an inconsistent repository (`warn` or *Export anyway*): sync and export again on the sender |
| 3, 4 | verification or signature failed | export damaged or not signed as required; transfer again |
| 5 | wrong base or gap in the chain | import the missing export first, or *Incremental since* on the sender |
| 7 | another run holds the lock | wait |
| 9 | I/O or permissions | handbook 3.6 (`chown -R mirrorhub: …`) |

All codes: [importer.md](importer.md#exit-codes).

### 3.4 Web UI (optional)

```sh
$MH serve --listen 127.0.0.1:8080            # or the systemd unit from importer-ui.md
```

Per repository: *Import*, *Dry run*, *Check*, *Check SHA-256*, *Check indices*;
the report page shows difference lists, index findings and the repair request.

### 3.5 Automate

Import and check timers (handbook 1.2 step 6) with these commands:

```sh
python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml import --all --index
python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml check --all --index --output-dir /var/lib/mirrorhub-reports
```

Monitor exit codes 11 and 12 (Checkmk: [checkmk.md](checkmk.md)).

## 4. Done when

- Sender: sync and export `succeeded`, `index_check.findings` 0 in `manifest.json`.
- Receiver: `import` exit 0, `check --index` exit 0, `status` shows the new export
  as the last applied one, clients install from the mirror (`apt update`,
  `pacman -Sy`).
