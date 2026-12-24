#!/usr/bin/env bash
# VING-001: three one-machine clusters as containers on one machine (1.2.5, the product, the control).
# minutes: 45
# build: ref 5deee38c
# build: control docs/testing/1.2.6/daemon/helpers/VING-001/control-segment.patch
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
export COUNT=2000 ONLY=h1/plain,h1tls/plain,h2/get,/path-0,head-size-63k,head-size-65k,head-size-257k,head-lines-70k,pod-bighdr-200000,under-,trailer-forged,trailers-forged,h2c-,crlf-after,lf-after,fail-close-GET,h2/pod-chunked,slow/t-crlf
# The reference is 1.2.5 as it was finished, the commit release/1.2.6 was cut from.
sudo apt-get install -y -q python3-hpack >/dev/null
bash "$here/run.sh" "$RECORD_OUT" "$NCA_BIN" "$NCA_BIN_ref" "$NCA_BIN_control" "${COUNT:-100000}"
