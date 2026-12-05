#!/bin/sh
# Download the pinned htmx build into the app's static dir and check it against the
# expected hash before saving it. Run on a machine with internet, then commit the file.
# The running app never contacts a CDN.
#
# EXPECTED_SHA384 is the subresource-integrity hash htmx publishes for this version
# (htmx README / docs, "integrity=sha384-..."). Take a new value from there, not from
# the file you just downloaded. tests/test_vendored_assets.py checks the committed file
# against the same value.
set -eu

VERSION="2.0.4"
EXPECTED_SHA384="HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+"
DEST="$(dirname "$0")/../src/mirrorhub/web/static/htmx.min.js"
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

curl -fsSL "https://unpkg.com/htmx.org@${VERSION}/dist/htmx.min.js" -o "$TMP"
ACTUAL_SHA384="$(openssl dgst -sha384 -binary "$TMP" | openssl base64 -A)"

if [ "$ACTUAL_SHA384" != "$EXPECTED_SHA384" ]; then
    echo "htmx ${VERSION}: hash mismatch, file not saved" >&2
    echo "  expected sha384-${EXPECTED_SHA384}" >&2
    echo "  got      sha384-${ACTUAL_SHA384}" >&2
    exit 1
fi

mv "$TMP" "$DEST"
chmod 0644 "$DEST"
trap - EXIT
echo "Saved htmx ${VERSION} to ${DEST} (sha384-${ACTUAL_SHA384})"
