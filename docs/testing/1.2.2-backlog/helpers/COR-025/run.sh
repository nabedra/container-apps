#!/usr/bin/env bash
# Usage: run.sh <product nca binary> <mutant nca binary> <output dir>   (run from the clone root, which holds docs/api/v3.md)
# Env: LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE as for ~/nca123/bin/live (RULES.md). Run from the clone root.
#
# Brings a cluster of 4 Docker machines up with the product binary, gives it 23 items of every listable kind
# (fixtures.py), then runs check.py once: enumeration, counts, reads, reads through small pages, local commands, the same reads as text, streams,
# broken streams, the negative control (reads, pages and local again, with the mutant, on the same cluster in the
# same state) and, last, the state-changing commands on disposable objects (this destroys machine 3).
set -euo pipefail
bin=$(realpath "$1") mut=$(realpath "$2") out=$3
here=$(cd "$(dirname "$0")" && pwd)
work=$HOME/nca123/live-$LIVE_PREFIX/run
export NCA_BIN=$bin
sha256sum "$bin" "$mut"
uptime
~/nca123/bin/live prepare
~/nca123/bin/live enroll
rm -rf "$work"
mkdir -p "$work" "$out"
python3 -I "$here/fixtures.py" --bin "$bin" --work "$work" 2>&1 | tee "$out/fixtures.log"
uptime
python3 -I "$here/check.py" --bin "$bin" --control-bin "$mut" --work "$work" --out "$out" \
    --doc docs/api/v3.md --phases enumerate,counts,reads,pages,local,text,streams,breaks,control,state 2>&1 | tee "$out/check.log"
uptime
