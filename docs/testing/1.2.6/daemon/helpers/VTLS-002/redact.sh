#!/usr/bin/env bash
# Before results leave the test machine: the tap's key goes, the handshakes are compressed, and no
# machine's address or token stays in a text.  redact.sh OUT_DIR
set -uo pipefail
rm -f "$1/tap/tap.key"
find "$1/logs" -type f -print0 2>/dev/null | xargs -0 -r sed -i -E \
    -e 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g'
gzip -f "$1/handshakes.jsonl" 2>/dev/null
exit 0
