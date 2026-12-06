# AGENTS.md

Instructions for AI coding agents working on this repository. Humans: see
[README.md](README.md) and [docs/](docs/) instead.

## What MirrorHub is

MirrorHub builds offline package mirrors (APT via ftpsync/debmirror, rsync, wget
trees) on a **sender** host and exports them as manifest-checked (optionally GPG-signed) packages
into a drop folder. A one-way data diode carries the packages to an air-gapped
**receiver**, where the importer applies them to a mirror tree. Nothing ever
flows back automatically; a repair request travels by removable media.

Parts and where they run:

| Part | Runs on | Code | Constraints |
|---|---|---|---|
| Web UI, scheduler, API | sender, container `web` | `src/mirrorhub/web`, `services`, `security` | FastAPI, Jinja2, htmx, SQLite via SQLModel |
| Sync workers | sender, containers `worker` (n replicas) | `worker`, `worker/builders`, `sync/adapters`, `queue` | DB-backed queue, one job per repository at a time |
| Export worker | sender, container `worker-export` | `export`, `indexcheck` | single process; exports, rehash |
| Uploader | sender, next to the drop folder | `uploader` → `dist/mirrorhub-uploader.pyz` | **standard library only** |
| Importer (CLI and web UI) | receiver, offline | `importer`, `verify.py`, `indexcheck`, `security/fido2.py` → `dist/mirrorhub-importer.pyz` | **standard library only** (`cryptography` optional, only for FIDO2 in the UI) |
| Checkmk local check | receiver/monitoring host | `contrib/checkmk/mirrorhub_events.py` | **Python 3.9 compatible**, standard library only |

The importer, uploader and Checkmk check must not import FastAPI, SQLModel,
pydantic or anything outside the standard library; `scripts/build_importer.py`
and `scripts/build_uploader.py` package only the listed modules.

## Repository map

- `src/mirrorhub/` – application package (see table above); `models.py` (SQLModel
  tables), `settings.py` (`MIRRORHUB_*` environment), `db.py`, `audit.py`
- `migrations/versions/` – Alembic migrations `NNNN_<name>.py`
- `tests/` – pytest; `conftest.py` provides an isolated environment, a fresh DB and
  a logged-in client (`admin`, `csrf_token` fixtures)
- `scripts/` – `check.sh` (local gates), build scripts, smoke test, benchmarks,
  `reset_password.sh`
- `docs/` – export contract, importer, importer UI, uploader, Checkmk, operations
  handbook, acceptance checklist, quick start
- `caddy/`, `docker-compose.yml`, `Dockerfile*` – the sender stack behind Caddy
- `contrib/` – optional pieces (Checkmk check, importer UI compose setup)
- `CHANGELOG.md` – release notes and versioning rules

## Setup and checks

Python **3.12** exactly (`requires-python = ">=3.12,<3.13"`).

```sh
python -m pip install uv
python -m uv sync --locked          # dev environment in .venv from uv.lock
sh scripts/check.sh                 # compile, ruff check, ruff format --check, mypy, pytest, compose config
```

Single gates: `.venv/bin/python -m ruff check .`, `.venv/bin/python -m ruff format .`
(run on the **whole repository**, CI checks every file), `.venv/bin/python -m mypy`,
`.venv/bin/python -m pytest tests/test_x.py`.

Other targets: `make importer`, `make uploader`, `make importer-image`,
`docker compose build && docker compose up -d`, then
`MIRRORHUB_URL=https://localhost:8443 sh scripts/smoke_test.sh`.

CI (`.github/workflows/check.yml`) runs on every pull request and on master:
job `check` (the gates above, importer build, importer image, Compose and
Caddyfile validation) and job `stack` (builds and starts the full stack, smoke
test, migration revision, build commit, proxy trust). Both must be green.

## Code conventions

- Code, comments, docstrings, docs, commit messages and PR texts in **English**.
- ruff with `E F W I B UP S C4 SIM RUF D`, line length 100. Every public module,
  class and function in `src/`, `scripts/` and `contrib/` needs a PEP 257
  docstring with an imperative summary line.
- mypy `strict` over `src` and `tests`; no new `type: ignore` without a reason.
- Tests for every behaviour change; keep tests fast and independent of the network.
- Dependencies: `requirements.txt` is a hashed export of `uv.lock` used by the
  Docker build. A new dependency needs `pyproject.toml`, `uv lock` and
  `uv export --frozen --no-dev --no-emit-project --format requirements-txt -o requirements.txt`
  (`make lock`). Prefer the standard library; never add one to the importer,
  uploader or Checkmk check.
- Web UI: the Content-Security-Policy allows only `'self'` – no inline `<script>`,
  no inline event handlers, no inline `style` attributes; put code in
  `web/static/*.js` and styles in `web/static/app.css`. htmx is vendored
  (`scripts/vendor_htmx.sh`), no CDNs.
- State-changing requests need the CSRF token (form field `csrf_token` or the
  `X-CSRF-Token` header that `base.html` sets for htmx). Log security-relevant
  actions to the audit log (`services/audit.py`); the audit table is append-only.
- Keep the dark and light themes and the phone layout (below 860 px) working.
- Navigation: a new page gets an entry in one group of `NAV_GROUPS` in
  `web/deps.py` (or `NAV_TOP` for top level); its URL does not depend on the group.
  A note for an entry that needs attention goes into `nav_hints()` (keep it cheap,
  it runs on every full page). Update the README table "Navigation" and handbook A14.

## Database and migrations

- Every schema change is an Alembic migration with the next number
  (`revision = "NNNN"`, `down_revision` = the previous one) and a docstring header
  like the existing ones. Never edit a migration that has been merged.
- Migrations must keep existing installations working (add columns with defaults,
  copy data in the migration). Provide a downgrade where possible.
- Stored timestamps are naive UTC.

## Public interfaces (breaking changes need a major version)

- Export format (`docs/export-contract.md`, `format_version` in `manifest.json`)
- Importer command line, options and exit codes (`docs/importer.md`)
- `MIRRORHUB_*` environment variables (keep old names readable with a deprecation
  warning when renaming)
- YAML configuration import/export format

Do not change these silently. If a task needs it, say so in the PR.

## Docs and changelog

- Add an entry under `## [Unreleased]` in `CHANGELOG.md` for every user-visible
  change, grouped like the existing releases.
- Update the docs that describe the changed behaviour: README section, the
  operations handbook (`docs/operations-handbook.md`, including checklist items),
  `docs/importer.md`, `docs/importer-ui.md`, `docs/uploader.md`, `docs/checkmk.md`.
- Docs describe the software, not a particular installation: no host names,
  internal paths, addresses or credentials. The repository is public.

## Git and pull requests

- Branch from the current `master` (`feat/…`, `fix/…`, `docs/…`, `ci/…`,
  `chore/…`). Never push to `master`, never force-push a branch someone else
  works on.
- Commit messages: short imperative subject with an area prefix
  (`web:`, `importer:`, `export:`, `worker:`, `docs:`, `ci:` …), body explaining why.
- Open a pull request against `master` with a description of what changed, why,
  how it was tested and whether a migration is included.
- **Merge only after the repository owner approves**, and only with both CI jobs
  green. Do not merge your own pull request without that approval.
- **No AI attribution** in commits or pull requests: no `Co-Authored-By` lines
  for AI tools, no session links, no "Generated with …" footers.
- Never commit secrets: `.env`, keys, passwords, database files, backups
  (see `.gitignore`).

## Security boundary

The sender is reachable from the network; the receiver is air-gapped. Do not add
anything that sends data from the receiver side, weakens the export signature or
manifest checks, relaxes the CSP, the CSRF checks, the login lockout or the proxy
trust (`FORWARDED_ALLOW_IPS`), or runs shell commands built from user input
(see `wgetcmd.ALLOWED` for how user-editable commands are checked).
