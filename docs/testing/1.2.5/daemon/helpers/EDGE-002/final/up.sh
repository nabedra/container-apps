#!/usr/bin/env bash
# EDGE-002, final round: a fresh cluster of EXACTLY TWO machine containers on the 1.2.5 fixture: m1 runs
# `nca setup`, m2 joins as a controller (default) or as a worker (EDGE002_ROLE=worker).
# A copy of docs/testing/1.2.2-backlog/helpers/EDGE-002/up.sh; EXPECTED.md says what changed.
# Usage: FIX_PREFIX=... FIX_SUBNET=... NCA_BIN=binary [EDGE002_ROLE=controller|worker] bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes everything with the prefix.
set -uo pipefail
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHARED=$SELF/../../shared
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
ROLE=${EDGE002_ROLE:-controller}
cl() { bash "$SHARED/cluster.sh" "$@"; }
at() { date -u +%H:%M:%S.%3N; }

if [ "${2:-}" = clean ]; then
    cl down >>"$OUTLOG" 2>&1
    exit
fi

two_active() {
    cl cli m1 machines 2>/dev/null |
        python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=2 or any(m["state"]!="active" for m in i))' 2>/dev/null
}

{
    echo "commit $(git -C "$SELF" rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); second machine role $ROLE"
    uptime
} >"$OUTLOG"
cl machines 2 --binary "$NCA_BIN" >>"$OUTLOG" 2>&1 || exit 2
echo "$(at) nca setup on m1" >>"$OUTLOG"
cl setup m1 -- --name "$FIX_PREFIX" --advertise "$FIX_SUBNET.11:7400" </dev/null >>"$OUTLOG" 2>&1 || exit 2
[ -s "$FIX_WORK/api_key" ] || { echo "setup gave no key" >>"$OUTLOG"; exit 2; }
echo "$(at) nca join on m2 ($ROLE)" >>"$OUTLOG"
cl join m2 --role "$ROLE" </dev/null >>"$OUTLOG" 2>&1 || { echo "join failed" >>"$OUTLOG"; exit 2; }
echo "$(at) nca join returned" >>"$OUTLOG"
active=no
for _ in $(seq 40); do
    two_active && { active=yes; break; }
    sleep 3
done
[ "$active" = yes ] || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "$(at) two machines active (m2 as $ROLE); $(uptime)" >>"$OUTLOG"
cl mx m1 nca machines </dev/null >>"$OUTLOG" 2>&1
echo "$(at) up.sh done" >>"$OUTLOG"
