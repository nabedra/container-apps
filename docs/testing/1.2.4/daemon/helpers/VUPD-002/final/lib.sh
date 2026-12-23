# shellcheck shell=bash
# Shared by the run scripts of VUPD-002. They record; analyze.py compares with EXPECTED.md.
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CLONE=$(cd "$H/../../../../../../.." && pwd)
S=$CLONE/docs/testing/1.2.4/daemon/helpers/shared/final
R=${REL_DIR:-$HOME/nca127/rel/f-u2}
SHIPPED=${SHIPPED:-$HOME/nca127/rel/nca-125-6b8e39dc}
RES=${RES:-$CLONE/.run/results}

# cluster PREFIX SUBNET: the cluster the fixture calls act on from here on.
cluster() {
    export FIX_PREFIX=$1 FIX_SUBNET=$2
    WORK=$HOME/nca127/live-$FIX_PREFIX
}

fx() { bash "$S/cluster.sh" "$@"; }
src() { bash "$S/source.sh" "$@"; }
accesslog() { echo "$WORK/src/source/access.log"; }

# mark NAME: one line in $OUT/marks.jsonl with the time and the load.
mark() {
    printf '{"t": %s, "mark": "%s", "load": "%s"}\n' "$(date +%s.%3N)" "$1" "$(cut -d' ' -f1-3 /proc/loadavg)" \
        >>"$OUT/marks.jsonl"
    echo "$(date +%T) == $1 ($(uptime))"
}

# Before a counted part: wait for a 1-minute load below 8, at most 30 minutes.
wait_load() {
    local i
    for i in $(seq 60); do
        awk '{exit !($1 < 8)}' /proc/loadavg && return 0
        sleep 30
    done
    mark "load-still-high-after-30-min"
}

# record_facts LABEL: one JSON line per machine (m1..m3) in $OUT/facts.jsonl.
record_facts() {
    local m line
    for m in m1 m2 m3; do
        line=$(timeout 60 docker exec "$FIX_PREFIX-$m" sh -c '
            pid=$(systemctl show nca -P MainPID)
            i=$(sha256sum /usr/local/bin/nca | cut -d" " -f1)
            e=none
            [ "$pid" = 0 ] || e=$(sha256sum "/proc/$pid/exe" | cut -d" " -f1)
            echo "$i $e $pid $(systemctl show nca -P ActiveState)"' </dev/null) || line="none none 0 unknown"
        # shellcheck disable=SC2086
        printf '{"t": %s, "label": "%s", "m": "%s", "installed": "%s", "running": "%s", "pid": %s, "active": "%s"}\n' \
            "$(date +%s.%3N)" "$1" "$m" $line >>"$OUT/facts.jsonl"
    done
}

# all_run SHA: whether the last facts of all three machines run that binary.
all_run() {
    tail -n 3 "$OUT/facts.jsonl" | python3 -I -c '
import json, sys
rows = [json.loads(l) for l in sys.stdin]
sys.exit(not (len(rows) == 3 and all(r["installed"] == r["running"] == sys.argv[1] and r["active"] == "active" for r in rows)))' "$1"
}

# wait_all_run SHA SECONDS LABEL: polls every 5 s; marks LABEL-installed or LABEL-not-installed.
wait_all_run() {
    local end=$((SECONDS + $2))
    while :; do
        record_facts "$3"
        if all_run "$1"; then
            mark "$3-installed"
            return 0
        fi
        [ "$SECONDS" -lt "$end" ] || break
        sleep 5
    done
    mark "$3-not-installed"
    return 1
}

sha_of() { sha256sum "$1" | cut -d' ' -f1; }

# requests PATH: how many requests for that path the source has got.
requests() { grep -c "\"phase\": \"start\".*\"path\": \"$1\"" "$(accesslog)" || true; }

endpoints_args() {
    local i
    for i in 11 12 13; do printf -- '--endpoint https://%s.%s:7400 ' "$FIX_SUBNET" "$i"; done
}

# collect: the source's access log and the client outputs of the cluster into $OUT.
collect() {
    [ ! -f "$(accesslog)" ] || cp "$(accesslog)" "$OUT/access.log"
    cp "$WORK"/out/*.jsonl "$WORK"/out/*.summary.json "$OUT/" 2>/dev/null || true
    cp "$WORK/machines.tsv" "$OUT/" 2>/dev/null || true
}
