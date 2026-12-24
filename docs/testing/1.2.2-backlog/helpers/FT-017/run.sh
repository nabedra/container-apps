#!/usr/bin/env bash
# FT-017 live run. Usage: run.sh product|mutant OUT_DIR
#   The binary is NCA_BIN, or what ~/nca123/rel/CURRENT names. The mode is a label.
#   mutant: a binary built with ./control-no-journal.patch (on the laptop: ~/nca123/bin/mutant, then NCA_BIN=...;
#   on a runner: record.yml with -f patch=...). FT017_SHAKE=1: a short harness shake-out.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). A fresh five-machine cluster is made for
# every run and removed afterwards unless KEEP=1. Exit 0 when every check holds. About 20 minutes.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-ft017} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
[ -x "$PY" ] || PY=$(command -v python3)
export FT017_MODE=$MODE OUT
export NCA_BIN=${NCA_BIN:-$(cat "$HOME/nca123/rel/CURRENT")}
export NCA_BIN_USED=$NCA_BIN
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/up.log" || { rc=$?; tail -8 "$OUT/up.log"; [ "$rc" = 97 ] && echo "runner without WireGuard" >"$OUT/wireguard.txt"; exit "$rc"; }
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; uname -r; nproc; free -b | head -n 2; "$PY" --version; "$NCA_BIN" --version; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m4" docker version --format 'machine docker {{.Server.Version}}'; } >"$OUT/env.txt" 2>&1
"$PY" "$SELF/check.py" >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
# the journal of m4 (the daemon's own lines) is kept in journal.txt.gz by check.py; the machine's journal after the run:
cut -c1-900 "$OUT/run.log" | grep -E "CHECK|T0_FULL|RESTART|FREE_SUMMARY|JOURNAL_SUMMARY|HEAL|END|Traceback|Error" | tail -80
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
