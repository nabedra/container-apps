#!/usr/bin/env bash
# The smoke run of VTLS-002: each thing the check does or reads, once, on a running cluster, printed and
# not judged. Called by run.sh when VTLS002_SMOKE is set, with ACME_LIFETIME short.  smoke.sh OUT_DIR
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=$1
bad=0
say() { printf '%s %s\n' "$(date -u +%T)" "$*"; }
c() { python3 "$here/cluster.py" "$@"; }
control() { printf '%s' "$1" >"$out/control.new" && mv "$out/control.new" "$out/control.json"; }
count() { grep -c "\"op\": \"$1\"" "$out/authority.jsonl" 2>/dev/null || true; }
# await OP N SECONDS: until the authority's log holds more than N lines of OP.
await() {
    local end=$((SECONDS + $3))
    until [ "$(count "$1")" -gt "$2" ]; do
        [ "$SECONDS" -lt "$end" ] || { say "NOT SEEN within $3 s: $1 number $(($2 + 1))"; bad=1; return 1; }
        sleep 0.2
    done
    say "seen: $1 number $(($2 + 1))"
}
serving() {
    python3 -I - "$out/handshakes.jsonl" "$1" <<'PY'
import collections, json, sys, time
since = time.time() - float(sys.argv[2])
n, serials = collections.Counter(), collections.defaultdict(set)
for line in open(sys.argv[1]):
    h = json.loads(line)
    if h["t"] >= since:
        n[(h["machine"], h["domain"], "ok" if h["ok"] else h.get("error", "?")[:70])] += 1
        if h["ok"]:
            serials[h["domain"]].add(format(h["serial"], "x")[:8])
for key, count in sorted(n.items()):
    print("  ", count, *key)
print("   serials presented:", {d: sorted(s) for d, s in serials.items()})
PY
}

await cert 1 120
sleep 5
say "handshakes of the last 3 s"
serving 3
who=$(c leader)
say "leader: $who"

say "hold the next renewal's finalize"
control '{"ari": true, "hold_finalize": true, "drop": false}'
if await finalize_held 0 $((ACME_LIFETIME + 60)); then
    who=$(c leader)
    c kill-leader "$who" && say "killed the leader $who"
    control '{"ari": true, "hold_finalize": false, "drop": true}'
    for _ in $(seq 60); do
        other=$(c leader)
        [ -n "$other" ] && [ "$other" != "$who" ] && break
        sleep 1
    done
    say "leader now: $other"
    c start-daemon "$who" && say "daemon of $who back at $(c daemon-back "$who")"
    sleep 1
    control '{"ari": true, "hold_finalize": false, "drop": false}'
    await cert 3 "$ACME_LIFETIME"
else
    control '{"ari": true}'
fi

other=m3
[ "$(c leader)" != m3 ] || other=m2
c off "$other" && say "switched off $other"
sleep 15
say "leader with $other off: $(c leader)"
c on "$other"
say "daemon of $other back at $(c daemon-back "$other")"
sleep 12
say "handshakes of the last 3 s"
serving 3

control '{"ari": false}'
say "ARI off"
have=$(count cert)
await cert "$((have + 1))" $((ACME_LIFETIME * 2))
await ari_off 0 30

say "the authority's log, without the plain requests"
grep -v '"op": "request"' "$out/authority.jsonl" | cut -c1-330
say "handshakes of the whole run"
serving 100000
exit "$bad"
