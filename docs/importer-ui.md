# Importer web UI

A small web interface for the receiver importer. It offers everything the command
line does (`import`, `check`, `adopt`, `status` with all options) and shows the
output live. It is part of `mirrorhub-importer.pyz` (standard library only) and
needs no installation beyond Python 3.12.

## Setup step by step

The examples use the receiver paths of this installation (inbox
`/mnt/repository/export`, mirror trees below `/mnt/import/mirrorhub/data`); adjust
them to yours.

### 1. Build the importer file

On the sender host, in the deployed checkout:

```sh
git pull && make importer          # dist/mirrorhub-importer.pyz + .sha256
```

Carry both files to the receiver, then check them there:

```sh
sha256sum -c mirrorhub-importer.pyz.sha256
python3 mirrorhub-importer.pyz --version    # 0.9.0 (<commit>), same as the sender footer
install -D -m 0644 mirrorhub-importer.pyz /opt/mirrorhub/mirrorhub-importer.pyz
```

The web UI is part of this file; nothing else is installed (Python ≥ 3.12, plus
`zstd` for `tar.zst` exports and `gpgv` for signatures).

### 2. Configure `importer.toml`

```toml
export_dir   = "/mnt/repository/export"        # inbox (read only for the importer)
mirror_root  = "/mnt/import/mirrorhub/data"    # one tree per repository: <mirror_root>/<slug>
state_dir    = "/mnt/import/mirrorhub/state"   # receiver state, locks, UI runs; its own directory
events_dir   = "/var/lib/mirrorhub-importer/events"    # history in the UI, Checkmk
reports_dir  = "/var/lib/mirrorhub-importer/reports"   # difference lists in the UI
# events_keep_days = 30
# keyring = "/etc/mirrorhub/trustedkeys.gpg"
# require_signature = false
```

`events_dir` and `reports_dir` are optional, but without them the UI shows no
history, no tree status and only the difference lists of checks started from the
UI itself. All keys: [reference](#configuration-keys-importertoml) below.

Moving an existing state directory (for example from `/mnt/import` to
`/mnt/import/mirrorhub/state`): while no import runs, move `*.json`, `*.lock` and
`inventories/` to the new directory and change `state_dir`.

### 3. Directories and permissions

The user that runs the UI runs every command from it, so it needs the same rights
as the import timer: read the inbox, write `mirror_root`, `state_dir`,
`events_dir` and `reports_dir`. Run both as the same user (on NFS with the same
uid), for example `mirrorhub`:

```sh
install -d -o mirrorhub -g mirrorhub /var/lib/mirrorhub-importer
sudo -u mirrorhub python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml status
```

A tree copied from another system keeps its foreign owner; give it to this user
first (`sudo chown -R mirrorhub: <mirror_root>/<slug>`), otherwise imports stop at
the permission check (exit code 9) and *Check* shows a warning. Details:
[importer.md](importer.md), "User and permissions".

### 4. Start by hand and test

```sh
sudo -u mirrorhub python3 /opt/mirrorhub/mirrorhub-importer.pyz \
  --config /etc/mirrorhub/importer.toml serve
# MirrorHub importer UI on http://127.0.0.1:8080/ (config …, no login, mode password-or-key, 0 key(s); security keys off: …)
```

From your workstation: `ssh -L 8080:127.0.0.1:8080 receiver`, then open
`http://localhost:8080/`. Check: the repositories appear, *Show status* prints the
state, *Dry run* on a repository plans without changing anything.

`--listen HOST:PORT` (or `MIRRORHUB_IMPORTER_UI_LISTEN`) changes the address.

### 5. Run it permanently (systemd)

`/etc/systemd/system/mirrorhub-importer-ui.service`:

```ini
[Unit]
Description=MirrorHub importer web UI
After=network-online.target remote-fs.target
Wants=network-online.target

[Service]
User=mirrorhub
Group=mirrorhub
Environment=MIRRORHUB_IMPORTER_CONFIG=/etc/mirrorhub/importer.toml
# optional: password, other address, host names (file mode 0600)
EnvironmentFile=-/etc/mirrorhub/importer-ui.env
ExecStart=/usr/bin/python3 /opt/mirrorhub/mirrorhub-importer.pyz serve
Restart=on-failure
UMask=0022

[Install]
WantedBy=multi-user.target
```

```sh
systemctl daemon-reload && systemctl enable --now mirrorhub-importer-ui
journalctl -u mirrorhub-importer-ui -f
```

Stopping the service while a run is active cancels that run; an interrupted
import continues from its journal on the next import.

Keep the import timer for regular imports (the UI has no scheduler); give it the
same `importer.toml`, so its runs show up in the UI's history and reports.

### 6. Access from other hosts (optional)

Set the password first (as user `mirrorhub`), see [Access](#access):

```sh
sudo -u mirrorhub python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml ui-auth password
```

`/etc/mirrorhub/importer-ui.env` (`chmod 600`):

```sh
MIRRORHUB_IMPORTER_UI_LISTEN=0.0.0.0:8080
MIRRORHUB_IMPORTER_UI_REQUIRE_LOGIN=1
MIRRORHUB_IMPORTER_UI_HOSTS=importer.example.org
# with a TLS proxy in front, for security keys:
# MIRRORHUB_IMPORTER_UI_ORIGIN=https://importer.example.org:8443
```

The UI speaks plain HTTP: put a TLS reverse proxy in front of it (or keep using
the SSH tunnel), otherwise the password crosses the network unencrypted. Limit the
port with the firewall. A tested proxy setup for this variant is open
([issue #93](https://github.com/fr4kt0s/mirrorhub/issues/93)); the Docker variant
below includes one.

### Docker instead of steps 1, 4 and 5

`contrib/importer-ui/` runs the UI in a container and Caddy in front of it with
HTTPS and a certificate of your own CA. The UI is reachable only through Caddy;
login with a password and optionally FIDO2 security keys ([Access](#access)).

**1. Images.** `make importer-image` builds `mirrorhub-importer` (the `.pyz` from
`make importer` plus `zstd` and `gpgv`, user 10001, `serve` on port 8080). The build
needs internet (base image, Debian packages), the receiver usually has none: build
both images on the sender side and carry them as one file:

```sh
make importer-ui-images       # dist/importer-ui-images.tar.gz (+ .sha256): mirrorhub-importer, caddy:2-alpine
```

On the receiver, after the diode:

```sh
sha256sum -c importer-ui-images.tar.gz.sha256
docker load -i importer-ui-images.tar.gz
```

The files of `contrib/importer-ui/` (`compose.yml`, `Caddyfile`, `.env.example`)
go along with them, e.g. as a copy of the checkout's directory.

**2. Certificate from your CA.** Key and request on the receiver (the key stays
there):

```sh
sudo mkdir -p /etc/mirrorhub/tls && cd /etc/mirrorhub/tls
sudo openssl req -new -newkey rsa:3072 -nodes \
  -keyout importer-ui.key -out importer-ui.csr \
  -subj "/CN=importer.example.org" \
  -addext "subjectAltName=DNS:importer.example.org"
```

Let your CA sign `importer-ui.csr` as a TLS server certificate. Put the signed
certificate **and** the intermediate CA certificates (not the root) into
`importer-ui.crt`, server certificate first:

```sh
cat server.crt intermediate.crt | sudo tee importer-ui.crt >/dev/null
sudo chown root:root importer-ui.key importer-ui.crt
sudo chmod 600 importer-ui.key && sudo chmod 644 importer-ui.crt
openssl x509 -in importer-ui.crt -noout -subject -ext subjectAltName -enddate
```

Caddy runs as root inside its container without capabilities, so the key must
belong to root. If your CA speaks ACME (step-ca, AD CS with an ACME gateway),
Caddy can request and renew the certificate itself: see the comment in
`contrib/importer-ui/Caddyfile`. Clients must trust your root CA (as for every
other internal service).

**3. Settings.** `contrib/importer-ui/.env`:

```sh
cp contrib/importer-ui/.env.example contrib/importer-ui/.env
chmod 600 contrib/importer-ui/.env
```

| Variable | Meaning |
| --- | --- |
| `IMPORTER_UI_HOSTNAME` | host name in the browser, must be in the certificate |
| `IMPORTER_UI_PASSWORD` | leave empty: set the password as a hash with `ui-auth password` (step 4); a plain-text fallback only |
| `IMPORTER_UI_HTTPS_PORT` | published HTTPS port (default 8443; 443 also works) |
| `IMPORTER_UI_BIND` | host address to listen on (default `0.0.0.0` = all) |
| `IMPORTER_UI_TLS_DIR` | directory with `importer-ui.crt` and `importer-ui.key` (default `/etc/mirrorhub/tls`) |
| `IMPORTER_UI_USER` | owner of mirror tree and state directory on the host, `uid:gid` (also on NFS) |

In `contrib/importer-ui/compose.yml`, adjust the volumes: mount the host
directories **at the same paths** inside the container, so `importer.toml` works
unchanged for the CLI on the host and in the container (inbox read-only; mirror
tree, state, events and report directories writable).

**4. Password, start and test.**

```sh
docker compose -f contrib/importer-ui/compose.yml run --rm importer-ui ui-auth password
docker compose -f contrib/importer-ui/compose.yml up -d
docker compose -f contrib/importer-ui/compose.yml ps         # both healthy
curl -sS --cacert /path/to/root-ca.crt https://importer.example.org:8443/health
```

Then open `https://importer.example.org:8443/` and log in with the password.
*Security* → register a security key (and a spare), optionally mode *password and
security key*.
Limit the port with the firewall to the admin network, e.g.
`ufw allow from 10.0.0.0/24 to any port 8443 proto tcp`.

Renewed certificate (files replaced): `docker compose -f contrib/importer-ui/compose.yml restart proxy`.

Any CLI command also runs in the container, for example
`docker compose -f contrib/importer-ui/compose.yml run --rm importer-ui import --all`.

Errors:

- *Host not allowed*: the browser address is not `IMPORTER_UI_HOSTNAME`.
- Pages load, but every button answers *403*: the browser address and the Host
  header differ (another proxy in front of Caddy that rewrites the Host header).
- Caddy does not start (`docker compose … logs proxy`): certificate or key missing,
  not readable for root, or the key does not match the certificate
  (`openssl x509 -in importer-ui.crt -noout -pubkey | sha256sum` and
  `openssl pkey -in importer-ui.key -pubout | sha256sum` must agree).

Renewing the certificate, replacing your CA, changing the host name:
[importer-ui-certificates.md](importer-ui-certificates.md).

## Pages

- **Repositories**: every repository in the inbox or with a receiver state, with
  - *Last import*: the applied export (link to its page) and when; a failed import
    in red with its error until the next success;
  - *Tree*: result of the newest tree check (after an import, `check`, `adopt`):
    *matches* or the number of differences per kind, quick or SHA-256 and how long
    ago, when the last SHA-256 check ran, link to the report; below it the newest
    index check (*indices ok* or *indices: N problems*);
  - *Pending*: exports in the inbox not applied or superseded yet (links);
  - buttons *Import*, *Dry run*, *Check*, *Check SHA-256*, *Check indices*; link to
    the history.
- **History**: imports, failures, superseded exports, tree and index checks and every import
  run (also timer and shell runs, *trigger* `cli`, and runs from the UI, `ui`),
  newest first, per repository or all. Needs `events_dir` in `importer.toml`.
- **Report** (per repository): the newest difference lists — missing, extra, type,
  size, mtime, symlink target, sha256 — with the export and the time of the
  check, each list downloadable as text. With differences: the **repair request**
  (`repair-<slug>.json` and its `.sha256`) for download, to carry to the sender
  (see [importer.md](importer.md), "Repairing the tree"). After an index check
  (*Check indices*, or *also the indices* in the check and import forms): the
  findings of `index.txt` with download; a repair request cannot fix them, the
  sender has to sync and export again.
- **Export** (per export in the inbox): status (pending, applied, superseded),
  mode, base export and whether it fits the receiver state, creation time, file,
  payload and deletion counts, archive size and parts, signature present, sender
  commit, the sender's upstream signature check (Release files per result, newest
  verified Release date; the receiver does not verify upstream signatures). Buttons: *Import this export* and *Dry run* when it fits; for a full
  export over an existing state *Plan rebase (dry run)*.
- **Import**, **Check tree**, **Adopt**, **Status** forms with the CLI options.
- **Runs**: command line, live output (readable log lines, progress every 10 s),
  duration, exit code and meaning; *Cancel* (SIGTERM; an interrupted import
  continues from its journal on the next import).

### Rebase only after a plan

A full export over an existing tree (`--rebase`) deletes every path that is not
in its `files.json`. The UI offers it only on the export's page: *Plan rebase*
runs the import as a dry run with `--rebase`; its page lists every change
(`A`/`C`/`D` lines) and the counts, and offers *Apply rebase (N deletions)*. That
button works for an hour and only for the same export. `--discard-staging` stays
in the import form behind a confirmation.

A full export that is already applied cannot be applied again (the importer skips
applied exports). To repair a tree, use the repair request on the report page
instead of a full export.

### Where the data comes from

| Shown | Source |
|---|---|
| runs of the UI and their output | `<state_dir>/ui-runs/<n>.json` and `<n>.log` (last 200 kept, last 50 shown); kept across restarts |
| history, last import, failures, tree status | event files in `events_dir` |
| difference lists, `index.txt` | `reports_dir` if set in `importer.toml` (then timer runs write them too), else `<state_dir>/reports`, written by checks and imports started from the UI |
| pending exports, export details | the inbox (`manifest.json`, archive sizes); verified only when imported |

## Access

There are no user accounts: one password for the UI, optionally FIDO2 security
keys.

### Password

```sh
python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml ui-auth password
# Docker:
docker compose -f contrib/importer-ui/compose.yml run --rm importer-ui ui-auth password
```

asks twice (at least 12 characters) and stores a scrypt hash in
`<state_dir>/ui-auth/auth.json` (mode 0600; run it as the user the UI runs as). The
*Security* page of the UI changes it as well (current password required); a change
there logs out every session, a change on the command line takes effect at the next
login (restart the UI to end open sessions). `ui-auth password --stdin` reads it
from the first line of stdin, for scripts.

`MIRRORHUB_IMPORTER_UI_PASSWORD` (plain text) still works and is used only while no
hash is stored. Neither set: no login, which is only acceptable on 127.0.0.1;
listening elsewhere prints a warning, and with `MIRRORHUB_IMPORTER_UI_REQUIRE_LOGIN=1`
(set in the Docker compose file) the UI refuses to start.

Sessions: a random cookie per login (`HttpOnly`, `SameSite=Strict`, `Secure` when
`MIRRORHUB_IMPORTER_UI_ORIGIN` is https), ends after 12 hours without a request, at
*Log out* or when the UI restarts. After 5 failed logins (password or key) within
15 minutes no login is possible for 15 minutes, for every client (behind a proxy all
clients share one address). Logins, failures and changes are logged to stderr
(`journalctl -u mirrorhub-importer-ui`, `docker compose … logs importer-ui`) as
`ui auth …`.

### Security keys (FIDO2)

Register a key (e.g. a YubiKey) on the *Security* page, then log in with it instead
of, or in addition to, the password. Requirements:

- **The Python package `cryptography`.** The Docker image has it. The `.pyz` itself is
  standard library only; on a host with `python3-cryptography` installed (Debian/
  Ubuntu package) it uses that, otherwise the *Security* page says keys are not
  available and only the password works.
- **`MIRRORHUB_IMPORTER_UI_ORIGIN`**: the address exactly as the browser shows it,
  e.g. `https://importer.example.org:8443` (the compose file sets it from
  `IMPORTER_UI_HOSTNAME` and `IMPORTER_UI_HTTPS_PORT`). A host name, not an IP
  address; https (http only for `localhost`).
- **HTTPS with a certificate the browser trusts** (your CA, see
  [importer-ui-certificates.md](importer-ui-certificates.md)). Browsers refuse
  security keys on pages with a certificate warning.

Keys are bound to the **host name** of the origin, not to the certificate: a new
certificate or a new CA keeps every key working; a new host name does not (remove and
register the keys again).

**Register**: name and the UI password (confirmation, not the key's PIN), *Register
key*; the browser asks to touch the key and to enter its FIDO2 PIN (or to set one).
Register a second key and keep it as a spare. *Remove* needs the password.

| Login mode | Login | Note |
| --- | --- | --- |
| password **or** security key (default) | password form, or *Sign in with security key* | the key alone needs its PIN |
| password **and** security key | password, then touch the key | two factors; the password alone is not enough |

Locked out (key lost, `cryptography` missing after an update, host name changed), on
the host:

```sh
MH="python3 /opt/mirrorhub/mirrorhub-importer.pyz --config /etc/mirrorhub/importer.toml"
$MH ui-auth status                       # password, mode, keys with their ids
$MH ui-auth mode password-or-key         # password alone logs in again
$MH ui-auth remove-key --id <id>         # or --all
```

In mode *password and security key*, a UI that cannot check keys refuses every
login instead of falling back to the password, and names this command.

### Protection against other web pages

Because a click starts an import, the UI also protects itself against other web
pages open in the same browser: every form carries a token, posts from another
origin are refused, and requests for unknown host names are refused (DNS
rebinding). The host name of `MIRRORHUB_IMPORTER_UI_ORIGIN` is allowed
automatically.

## Reference

### Environment variables

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `MIRRORHUB_IMPORTER_CONFIG` | every command, `serve` | — (Docker image: `/config/importer.toml`) | path of `importer.toml` when `--config` is not given |
| `MIRRORHUB_IMPORTER_UI_LISTEN` | `serve` | `127.0.0.1:8080` (Docker image: `0.0.0.0:8080`) | address and port, `HOST:PORT`; `--listen` wins |
| `MIRRORHUB_IMPORTER_UI_PASSWORD` | `serve` | unset | plain-text password, used only while `ui-auth password` has stored no hash ([Access](#access)) |
| `MIRRORHUB_IMPORTER_UI_REQUIRE_LOGIN` | `serve` | unset | `1`: refuse to start without a password (Docker compose file) |
| `MIRRORHUB_IMPORTER_UI_ORIGIN` | `serve` | unset = no security keys | the UI's address as the browser shows it, `https://host[:port]`; needed for security keys, sets the `Secure` cookie flag |
| `MIRRORHUB_IMPORTER_UI_HOSTS` | `serve` | unset | extra host names allowed in the browser address, comma-separated (`localhost` and IP addresses are always allowed) |
| `MIRRORHUB_IMPORTER_TRIGGER` | event files | `cli` | `trigger` field of events; the UI sets `ui` for its runs. Not set by hand. |
| `NO_COLOR`, `TERM=dumb` | text log lines | — | no colours in `--log-format text` |
| `MIRRORHUB_COMMIT` | `make importer-image`, `scripts/build_importer.py` | from git | commit shown by `--version` and the UI when the build has no git checkout (the Docker build) |

### Configuration keys (`importer.toml`)

Relative paths are relative to the directory of `importer.toml`.

| Key | Required | Default | Meaning |
|---|---|---|---|
| `export_dir` | yes | — | inbox: `<export_dir>/<slug>/<export-id>/`; only read |
| `mirror_root` | yes | — | mirror trees: `<mirror_root>/<slug>/` |
| `state_dir` | yes | — | receiver state (`<slug>.json`), locks, `inventories/`, UI runs (`ui-runs/`), default reports (`reports/`); not inside a mirror tree, best its own directory |
| `staging_dir` | no | `<mirror_root>/.mirrorhub-import` | temporary extraction; must be on the same file system as `mirror_root` |
| `keyring` | no | — | keyring for `gpgv` (signed exports) |
| `require_signature` | no | `false` | refuse unsigned exports |
| `events_dir` | no | off | event files: UI history and tree status, Checkmk ([checkmk.md](checkmk.md)) |
| `events_keep_days` | no | `30` | delete event files older than this many days (`0` keeps all) |
| `reports_dir` | no | off (UI runs: `<state_dir>/reports`) | difference lists of every `check` and import tree check, also from timer runs; shown on the report pages |

### `ui-auth` commands

| Command | Effect |
| --- | --- |
| `ui-auth status` | file, password (stored or not), login mode, keys with id and dates |
| `ui-auth password [--stdin]` | set the password (asked twice, or one line from stdin) |
| `ui-auth mode password-or-key\|password-and-key` | login mode; *and* needs a registered key |
| `ui-auth remove-key --id ID \| --all` | remove keys; without keys the mode returns to *or* |

Run them as the user the UI runs as (owner of `state_dir`), in Docker with
`docker compose -f contrib/importer-ui/compose.yml run --rm importer-ui ui-auth …`.

### `serve` options

| Option | Meaning |
|---|---|
| `--listen HOST:PORT` | address (default from `MIRRORHUB_IMPORTER_UI_LISTEN`, else `127.0.0.1:8080`) |
| `--config FILE` | `importer.toml` (or `MIRRORHUB_IMPORTER_CONFIG`) |
| `--log-level`, `--log-format` | as for every command; the UI's own request log goes to stderr |

## Limits

- Up to 4 MB of output per run are shown (the oldest lines are dropped).
- A run that was active when the UI stopped is shown with exit code −1 (result
  unknown); the importer's own state, journal and event files tell what happened.
- No scheduling: keep the systemd timer for regular imports and checks
  (`docs/importer.md`).
