#!/usr/bin/env bash
# EDGE-305: runs analyse.py again on the saved assets of a run (the analysis is a function of facts.jsonl, loops.tsv and the
# trace), for example after analyse.py was extended. Usage: bash reanalyse.sh ASSET_DIR   (ASSET_DIR holds run.sh's output;
# ../known.sha256 next to it holds the SHA-256 of known.bin)
set -eu
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D="$(realpath "${1:?usage: reanalyse.sh ASSET_DIR}")"
T=$(mktemp)
zcat "$D/exec.trace.gz" >"$T"
python3 -I "$SELF/analyse.py" "$D" "$D/loops.tsv" "$T" "$D/../known.sha256" >"$D/checks.txt"
rm -f "$T"
tail -1 "$D/checks.txt"
