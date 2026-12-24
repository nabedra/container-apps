#!/bin/bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/FT-026/cfgsample.sh: samples table.json without its number (the number beside), and the pods in it.
# FT-026: runs INSIDE the ingress machine's container. Samples what the proxy has loaded, about four times a second:
#   - the table the ingress uses (table.json), without its number
#   - the pods in it, every route's
# Usage: cfgsample.sh OUT_DIR      stops when OUT_DIR/stop exists.
# OUT_DIR/samples.txt: one line per sample: epoch_seconds  exit  table_sha256  table_bytes  pods_sha256  table_number
# OUT_DIR/bodies/<first 16 hex of sha256>.json and .hosts: one copy of each distinct table and pods body.
OUT=${1:?out dir}
mkdir -p "$OUT/bodies"
rm -f "$OUT/stop"
TABLE=/var/lib/nca-ingress/table.json
while [ ! -e "$OUT/stop" ]; do
    t=$(date +%s.%N)
    number=$(sed -nE 's/^\{"number":([0-9]+),.*/\1/p' "$TABLE" 2>/dev/null)
    sed -E 's/^\{"number":[0-9]+,/{/' "$TABLE" >"$OUT/cur.json" 2>/dev/null
    rc=$?
    sha=-; size=0; hsha=-
    if [ $rc -eq 0 ]; then
        sha=$(sha256sum <"$OUT/cur.json" | cut -d' ' -f1)
        size=$(stat -c %s "$OUT/cur.json")
        [ -e "$OUT/bodies/${sha:0:16}.json" ] || cp "$OUT/cur.json" "$OUT/bodies/${sha:0:16}.json"
        grep -o '"pods":\[[^]]*\]' "$OUT/cur.json" >"$OUT/cur.hosts"
        hsha=$(sha256sum <"$OUT/cur.hosts" | cut -d' ' -f1)
        [ -e "$OUT/bodies/${hsha:0:16}.hosts" ] || cp "$OUT/cur.hosts" "$OUT/bodies/${hsha:0:16}.hosts"
    fi
    echo "$t $rc $sha $size $hsha ${number:-0}" >>"$OUT/samples.txt"
    sleep 0.2
done
