#!/usr/bin/env bash
# A snapshot of every machine of the cluster. Needs FIX_PREFIX and FIX_SUBNET.
#
#   observe.sh OUTDIR [--since UNIX_SECONDS]
#
# Per machine: mN.facts.txt (cluster.sh residue: units, data directories, containers, networks, nft
# tables; the binary's SHA-256; the daemon's pid and restarts), mN.listening.txt (ss -lntu),
# mN.containers.json (docker inspect), mN.nca.log (the journal of nca) and mN.audit.log (its audit
# lines). Also events.json (every committed event, when the cluster answers), the websites' call logs
# (NAME.calls.jsonl) and taken.txt (time and load). Run it before and after and compare.
set -euo pipefail
SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${FIX_PREFIX:?set FIX_PREFIX}" "${FIX_SUBNET:?set FIX_SUBNET}"
WORK=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX}
out=${1:?usage: observe.sh OUTDIR [--since UNIX_SECONDS]}
since=0
[ "${2:-}" != --since ] || since=${3%.*}
mkdir -p "$out"
{ date -u +%FT%TZ; uptime; } >"$out/taken.txt"

for m in $(docker ps -a --format '{{.Names}}' | sed -n "s/^$FIX_PREFIX-\(m[0-9]*\)$/\1/p" | sort -V); do
    c=$FIX_PREFIX-$m
    if [ "$(docker inspect -f '{{.State.Running}}' "$c")" != true ]; then
        echo "not running" >"$out/$m.facts.txt"
        continue
    fi
    {
        bash "$SHARED/cluster.sh" residue "$m"
        timeout 30 docker exec "$c" sh -c '[ ! -x /usr/local/bin/nca ] || sha256sum /usr/local/bin/nca
            echo "pid $(systemctl show nca -P MainPID) restarts $(systemctl show nca -P NRestarts)"'
    } >"$out/$m.facts.txt" </dev/null || true
    bash "$SHARED/cluster.sh" listening "$m" >"$out/$m.listening.txt" </dev/null || true
    timeout 60 docker exec "$c" sh -c 'ids=$(docker ps -aq --no-trunc); [ -z "$ids" ] && echo "[]" || docker inspect $ids' \
        >"$out/$m.containers.json" 2>/dev/null || true
    timeout 120 docker exec "$c" journalctl -u nca --since "@$since" -o short-iso-precise --no-pager \
        >"$out/$m.nca.log" 2>&1 || true
    grep -F 'audit action=' "$out/$m.nca.log" >"$out/$m.audit.log" || true
done

if [ -s "$WORK/api_key" ]; then
    (
        eval "$(bash "$SHARED/cluster.sh" env)"
        python3 -c 'import json, sys
sys.path.insert(0, sys.argv[1])
from clients import Direct
print(json.dumps(Direct.from_env().events(), indent=1))' "$SHARED" >"$out/events.json"
    ) || echo "events: no answer from the cluster"
fi
for web in "$WORK"/web/*/; do
    [ ! -f "$web/calls.jsonl" ] || cp "$web/calls.jsonl" "$out/$(basename "$web").calls.jsonl"
done
ls "$out"
