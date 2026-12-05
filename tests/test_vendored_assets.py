"""The vendored htmx file matches the version and hash pinned in scripts/vendor_htmx.sh."""

import base64
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "vendor_htmx.sh"
HTMX = ROOT / "src" / "mirrorhub" / "web" / "static" / "htmx.min.js"


def _pinned(name: str) -> str:
    match = re.search(rf'^{name}="([^"]+)"$', SCRIPT.read_text(), re.MULTILINE)
    assert match, f"{name} missing in {SCRIPT.name}"
    return match.group(1)


def test_htmx_matches_the_pinned_hash() -> None:
    digest = base64.b64encode(hashlib.sha384(HTMX.read_bytes()).digest()).decode()
    assert digest == _pinned("EXPECTED_SHA384"), (
        "src/mirrorhub/web/static/htmx.min.js differs from the hash in "
        "scripts/vendor_htmx.sh; update it only with that script"
    )


def test_htmx_is_the_pinned_version() -> None:
    assert f'version:"{_pinned("VERSION")}"' in HTMX.read_text()
