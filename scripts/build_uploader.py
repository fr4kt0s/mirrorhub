"""Build the sender-side uploader as one runnable file: mirrorhub-uploader.pyz.

Like the importer (scripts/build_importer.py), the archive holds only what it needs
(mirrorhub/__init__.py, verify.py, buildinfo.py, mirrorhub/uploader/*.py), runs with
the Python standard library alone and is reproducible:

    python3 scripts/build_uploader.py [--output dist/mirrorhub-uploader.pyz]
    python3 mirrorhub-uploader.pyz --config uploader.toml run

A .sha256 file is written next to it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import zipapp
from pathlib import Path

from build_importer import FIXED_MTIME, _commit, _sha256

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "mirrorhub"
DEFAULT_OUTPUT = ROOT / "dist" / "mirrorhub-uploader.pyz"

ENTRY_POINT = '''"""Entry point of mirrorhub-uploader.pyz."""

import sys

if sys.version_info < (3, 11):
    sys.exit("mirrorhub-uploader needs Python 3.11 or newer, found " + sys.version.split()[0])

from mirrorhub.uploader.cli import main

sys.exit(main())
'''


def build(output: Path) -> Path:
    """Write the archive and its .sha256 file; returns the archive path."""
    with tempfile.TemporaryDirectory() as temporary:
        stage = Path(temporary) / "stage"
        package = stage / "mirrorhub"
        (package / "uploader").mkdir(parents=True)
        for name in ("__init__.py", "verify.py", "buildinfo.py"):
            shutil.copyfile(SOURCE / name, package / name)
        commit = _commit()
        if commit is not None:
            (package / "_build.py").write_text(
                f'"""Written by scripts/build_uploader.py."""\n\nCOMMIT = {commit!r}\n',
                encoding="utf-8",
            )
        for path in sorted((SOURCE / "uploader").glob("*.py")):
            shutil.copyfile(path, package / "uploader" / path.name)
        (stage / "__main__.py").write_text(ENTRY_POINT, encoding="utf-8")

        for path in [*stage.rglob("*"), stage]:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
            os.utime(path, (FIXED_MTIME, FIXED_MTIME))

        output.parent.mkdir(parents=True, exist_ok=True)
        partial = output.with_name(f".{output.name}.tmp")
        zipapp.create_archive(
            stage, partial, interpreter="/usr/bin/env python3", compressed=True
        )
        os.chmod(partial, 0o755)  # noqa: S103 - the archive is meant to be executable
        os.replace(partial, output)

    output.with_name(f"{output.name}.sha256").write_text(
        f"{_sha256(output)}  {output.name}\n", encoding="ascii"
    )
    return output


def main(argv: list[str] | None = None) -> int:
    """Build the uploader zipapp and its .sha256 file; return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="archive path")
    arguments = parser.parse_args(argv)
    output = build(arguments.output.resolve())
    print(f"built {output} ({output.stat().st_size} bytes)")
    print(output.with_name(f"{output.name}.sha256").read_text(encoding="ascii").strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
