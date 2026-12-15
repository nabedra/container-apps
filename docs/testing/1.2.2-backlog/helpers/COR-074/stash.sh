#!/usr/bin/env bash
# Usage: stash.sh RUN_DIR NAME   Copies the record of one run into evidence/assets/COR-074/NAME: small files as they are,
# the large ones gzipped (raw.json, the captures, the query logs). Undo with `gunzip` to run analyze.py on it again.
set -euo pipefail
src=$(realpath "$1"); name=$2
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
dst=$HERE/../../evidence/assets/COR-074/$name
mkdir -p "$dst"
for f in run.log analyze.log uptime.txt phases.tsv changes.tsv lags.tsv events-vs-polls.tsv checks.json; do
  [ -f "$src/$f" ] && cp "$src/$f" "$dst/"
done
for f in "$src"/raw.json "$src"/dns-m*.txt "$src"/upstream-m*.txt "$src"/qry_*.jsonl; do
  [ -f "$f" ] && gzip -9 -c "$f" >"$dst/$(basename "$f").gz"
done
[ -f "$src/queries.jsonl.gz" ] && cp "$src/queries.jsonl.gz" "$dst/"
du -sh "$dst"
