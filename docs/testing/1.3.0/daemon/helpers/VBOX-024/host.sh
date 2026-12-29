#!/bin/bash
# Called by run.sh in a private network namespace. The Unix sockets for Docker
# and systemd remain on the host. A fresh data volume belongs to each case.
set -euo pipefail
cd "$1"
case=$2
home=$PWD/$case-host
id=sb_$(openssl rand -hex 6)
unit=nca-sandbox@$id.service
export PATH="$home/bin:/usr/sbin:/usr/bin:/sbin:/bin" SSL_CERT_FILE="$PWD/ca.crt"
mkdir -p "$home/bin" "$home/data"
cp formatter "$home/formatter"
cleanup() {
    if [ -n "${server:-}" ]; then kill "$server" 2>/dev/null || true; fi
    if systemctl is-active --quiet "$unit"; then systemctl stop "$unit"; fi
    if mountpoint -q "$home/data/sandboxes"; then umount "$home/data/sandboxes"; fi
    if mountpoint -q "$home/data"; then umount "$home/data"; fi
}
trap cleanup EXIT
release=good
if [[ $case == xfs || $case == ext4 ]]; then
    truncate -s 12G "$home/volume"
    if [[ $case == xfs ]]; then ./formatter -q -m reflink=1 "$home/volume"; else mkfs.ext4 -q -F "$home/volume"; fi
    mount -t "$case" -o loop,nodev,nosuid "$home/volume" "$home/data"
else
    release=$case
fi
echo "case $case, host $(findmnt -no FSTYPE --target "$home/data")"
ip link set lo up
ip addr add 10.90.24.1/32 dev lo
python3 -u - "$release" <<'PY' >"$home/access" 2>&1 &
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import ssl,sys
class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(fmt % args)
httpd=ThreadingHTTPServer(("10.90.24.1",8443),partial(Handler,directory=sys.argv[1]))
ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("server.crt","server.key")
httpd.socket=ctx.wrap_socket(httpd.socket,server_side=True)
print("ready")
httpd.serve_forever()
PY
server=$!
for i in {1..100}; do if grep -q '^ready' "$home/access"; then break; fi; sleep .05; done
grep -q '^ready' "$home/access"
set +e
timeout 300 ./host "$home" "$case" "$id" https://10.90.24.1:8443 >"$home/results" 2>&1
rc=$?
set -e
cat "$home/access"
grep -E '^(sandbox fact|signed image|source |running |pid1=|/dev/|[[:xdigit:]]{64} |touch:|writable=|rejected before)|sandbox installation failed|panicked at|Result::unwrap' "$home/results" || true
if [[ -d $home/data/sandboxes ]]; then
    echo "sandbox filesystem $(findmnt -no FSTYPE --target "$home/data/sandboxes")"
    [[ $(findmnt -no FSTYPE --target "$home/data/sandboxes") == xfs ]]
    if [[ $case == ext4 ]]; then test -f "$home/data/sandboxes.xfs"; else test ! -f "$home/data/sandboxes.xfs"; fi
fi
if [[ $rc != 0 ]]; then
    journalctl -u "$unit" -n 10 -o cat --no-pager
    exit "$rc"
fi
grep -q 'GET /release.json.sig .*200' "$home/access"
count=$(grep -c 'GET /nca-sandbox-x86_64.tar.zst .*200' "$home/access" || true)
if [[ $case == untrusted ]]; then
    [[ $count == 0 ]]
    grep -q 'signature of release.json did not verify' "$home/results"
else
    [[ $count == 1 ]]
    if [[ $case == corrupt ]]; then
        grep -q 'SHA-256 of nca-sandbox-x86_64.tar.zst is not the one' "$home/results"
    else
        python3 - "$home/data/sandbox-runtime/1.3.0" "$home/results" <<'PY'
from pathlib import Path
import json,sys,hashlib
manifest=json.loads(Path("manifest.json").read_text())["sandbox"]
for name,sha in manifest["files"].items():
    assert hashlib.sha256((Path(sys.argv[1])/name).read_bytes()).hexdigest()==sha
assert "signed image "+manifest["image"] in Path(sys.argv[2]).read_text()
print("all five installed hashes and signed digest matched")
PY
    fi
fi
