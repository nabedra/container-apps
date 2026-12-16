#!/bin/bash
# FT-026: runs INSIDE the ingress machine's container. Samples what the proxy has loaded, about four times a second:
#   - the proxy's whole loaded configuration, read from its admin endpoint (GET http://127.0.0.1:2019/config/)
#   - the upstream hosts file the daemon writes for the proxy's resolver (the ready pods of each route), without its
#     comment lines and without the serial sentinel line (127.0.0.1 v<serial>...), which change on every write
# Usage: cfgsample.sh OUT_DIR      stops when OUT_DIR/stop exists.
# OUT_DIR/samples.txt: one line per sample: epoch_seconds  curl_exit  config_sha256  config_bytes  hosts_sha256
# OUT_DIR/bodies/<first 16 hex of sha256>.json and .hosts: one copy of each distinct configuration and hosts body.
OUT=${1:?out dir}
mkdir -p "$OUT/bodies"
rm -f "$OUT/stop"
HOSTS=/var/lib/nca/caddy/upstreams/hosts
while [ ! -e "$OUT/stop" ]; do
    t=$(date +%s.%N)
    curl -s -m 2 http://127.0.0.1:2019/config/ -o "$OUT/cur.json"
    rc=$?
    sha=-; size=0
    if [ $rc -eq 0 ]; then
        sha=$(sha256sum <"$OUT/cur.json" | cut -d' ' -f1)
        size=$(stat -c %s "$OUT/cur.json")
        [ -e "$OUT/bodies/${sha:0:16}.json" ] || cp "$OUT/cur.json" "$OUT/bodies/${sha:0:16}.json"
    fi
    grep -v '^#\|^127\.0\.0\.1 v[0-9]' "$HOSTS" >"$OUT/cur.hosts" 2>/dev/null
    hsha=$(sha256sum <"$OUT/cur.hosts" | cut -d' ' -f1)
    [ -e "$OUT/bodies/${hsha:0:16}.hosts" ] || cp "$OUT/cur.hosts" "$OUT/bodies/${hsha:0:16}.hosts"
    echo "$t $rc $sha $size $hsha" >>"$OUT/samples.txt"
    sleep 0.2
done
