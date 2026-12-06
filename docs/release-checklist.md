# Release checklist

Steps for every MirrorHub release. Versioning rules (patch, minor, major) and the
changes per version are in [CHANGELOG.md](../CHANGELOG.md); host procedures in
[operations-handbook.md](operations-handbook.md).

## 1. Before the release

- [ ] Every pull request meant for this version is merged; both CI jobs (`check`,
      `stack`) are green on `master`.
- [ ] `## [Unreleased]` in `CHANGELOG.md` lists every user-visible change.
- [ ] Choose the version from the rules in `CHANGELOG.md`. A changed public
      interface needs a major version: export format (`format_version`), importer
      command line or exit codes, `MIRRORHUB_*` variables, YAML format.
- [ ] Note whether the release adds a database migration (new revision) and whether
      receivers need a new importer.
- [ ] Dependencies: review `uv.lock` for updates and known vulnerabilities; base
      images and operating-system packages are not pinned by the lockfile.
- [ ] Vendored htmx unchanged, or updated only with `scripts/vendor_htmx.sh` and a
      new `EXPECTED_SHA384` taken from htmx's published integrity value
      (`tests/test_vendored_assets.py` checks the committed file).

## 2. Release pull request

Branch `release/X.Y.Z`:

- [ ] Version in `src/mirrorhub/__init__.py` and `pyproject.toml`; refresh `uv.lock`
      (`uv lock`).
- [ ] `README.md`, section *Release status*: version and state.
- [ ] `CHANGELOG.md`: `## [Unreleased]` becomes `## [X.Y.Z] - YYYY-MM-DD` with a short
      summary (migration revision, `format_version`, importer changes) and upgrade
      notes for sender and receiver; add a new empty `## [Unreleased]` above it.
- [ ] CI green; merge after the owner approves.

## 3. Build and check on the hosts

Sender:

- [ ] Back up the database and `export-meta/` outside the checkout and the state
      volume (handbook 2.1).
- [ ] `git switch master && git pull --ff-only`, `docker compose build --pull --no-cache`,
      `docker compose up -d`.
- [ ] `MIRRORHUB_URL=https://<host>:8443 sh scripts/smoke_test.sh`: 9/9.
- [ ] Database revision as stated in the changelog (handbook 1.1); page footer shows
      the new version and commit.

Receiver:

- [ ] `make importer` (and `make uploader`, `make importer-ui-images` where used) on
      the sender from the same checkout; carry the files with their `.sha256`.
- [ ] `sha256sum -c`, then `python3 mirrorhub-importer.pyz --version` shows the same
      commit as the sender footer.
- [ ] One import and `check --all` without differences or permission warnings.

Both:

- [ ] The handbook checklist items that cover this release's changes
      (`docs/operations-handbook.md`, section 3 *Pending tests*).

## 4. After the release

- [ ] Tag the merge commit: `git tag -a vX.Y.Z -m "MirrorHub X.Y.Z" <commit>` and
      `git push origin vX.Y.Z`.
- [ ] Record which version runs on which host.

## 5. Before 1.0.0 (production)

- [ ] `docs/acceptance-p1.md` signed off on the real sender and receiver.
- [ ] The known limitations below are accepted or resolved.
- [ ] Security boundary unchanged: CSP, CSRF, login lockout, proxy trust; no secrets
      in the repository.

## Known limitations

Check these before starting large or production mirrors:

- **wget file list:** files are fetched one by one, the first failing file stops the
  job, and every sync downloads all files again.
- **wget tree:** an upstream root of `/` mirrors the whole host; the architecture
  filter also skips directories whose names merely contain an architecture
  (`arm64-tools/`).
- **wget command field:** a hand-edited command does not follow later changes to the
  generated options; untick and edit again to pick them up.
- **Arch mirrors:** old packages in the pool are never deleted.
- **ftpsync logs:** only rsync error files named `.error` or `.error.log` are copied
  into the job log.
