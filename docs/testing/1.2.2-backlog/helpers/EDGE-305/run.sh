#!/usr/bin/env bash
# EDGE-305: one run (cluster, driver, assets, analysis). The cluster is left up for a look; `up.sh clean LOG` removes it.
# Usage: LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 NCA_BIN=binary bash run.sh OUT_DIR
#   product: NCA_BIN=~/nca123/rel/nca-9aa443fe
#   control: ~/nca123/bin/mutant helpers/EDGE-305/force-mkfs.patch ~/nca123/rel/mut-EDGE-305 9aa443fe; NCA_BIN=~/nca123/rel/mut-EDGE-305
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$(realpath -m "${1:?usage: run.sh OUT_DIR}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE NCA_BIN
WORK=$HOME/nca123/live-$LIVE_PREFIX
mkdir -p "$OUT"
rm -f "$OUT"/*
{ echo "uptime at start: $(uptime)"; echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"; } >"$OUT/run.txt"
bash "$SELF/up.sh" up "$OUT/up.log" >/dev/null || { echo "up failed"; tail -5 "$OUT/up.log"; exit 2; }
cp "$WORK/loops.tsv" "$OUT/loops.tsv"
python3 -I "$SELF/drive.py" "$OUT" --tag "${TAG:-product}" >"$OUT/drive.log" 2>&1
echo "driver exit $?" >>"$OUT/run.txt"
sleep 3
# assets
gzip -c "$WORK/exec.trace" >"$OUT/exec.trace.gz"
gzip -c "$OUT/drive.log" >"$OUT/drive.log.gz" && rm "$OUT/drive.log"
for m in m1 m2; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
        grep -E "volume|mount|format|device|mkfs|blkid|disk" | gzip -c >"$OUT/journal-$m.txt.gz"
done
nums=$(cut -f2 "$WORK/loops.tsv" | sed 's#/dev/##' | paste -sd'|')
sudo dmesg 2>/dev/null | grep -E "($nums)\b|EXT4-fs \(($nums)\)|XFS \(($nums)\)" | tail -80 >"$OUT/dmesg-loops.txt"
sudo losetup -nO NAME,BACK-FILE | grep "$WORK/img" >"$OUT/losetup-mine.txt"
{ echo "uptime at end: $(uptime)"; } >>"$OUT/run.txt"
python3 -I "$SELF/analyse.py" "$OUT" "$WORK/loops.tsv" "$WORK/exec.trace" "$WORK/img/known.sha256" >"$OUT/checks.txt" 2>&1
tail -3 "$OUT/checks.txt"
