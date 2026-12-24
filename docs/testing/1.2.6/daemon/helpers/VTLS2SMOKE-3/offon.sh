#!/usr/bin/env bash
# The off-and-on part of the smoke, three times, with the times of the machine's way back.  offon.sh OUT_DIR
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=$1
say() { printf '%s %s\n' "$(date -u +%T)" "$*"; }
c() { python3 "$here/cluster.py" "$@"; }
listened() { docker exec "$FIX_PREFIX-$1" sh -c "date -u -d \"\$(systemctl show $2 -P ActiveEnterTimestamp --timestamp=us+utc | cut -d' ' -f2-)\" +%s.%N" 2>/dev/null; }

# Every machine serves both domains.
for _ in $(seq 120); do
    python3 -I - "$out/handshakes.jsonl" <<'PY' && break
import json, sys, time
good = set()
for line in open(sys.argv[1]):
    try:
        h = json.loads(line)
    except ValueError:
        continue
    if h["ok"] and h["t"] > time.time() - 3:
        good.add((h["machine"], h["domain"]))
sys.exit(0 if len(good) == 6 else 1)
PY
    sleep 1
done
say "all machines serve"
sleep 5

for cycle in 1 2 3; do
    other=m3
    [ "$(c leader)" != m3 ] || other=m2
    off_at=$(date +%s.%N)
    c off "$other" && say "cycle $cycle: switched off $other"
    sleep 15
    started=$(date +%s.%N)
    c on "$other"
    back=$(c daemon-back "$other")
    sleep 12
    s80=$(listened "$other" nca-ingress-80.socket)
    s443=$(listened "$other" nca-ingress-443.socket)
    python3 -I - "$out/handshakes.jsonl" "$cycle" "$other" "$off_at" "$started" "$back" "${s80:-0}" "${s443:-0}" <<'PY'
import collections, json, sys
path, cycle, machine = sys.argv[1:4]
off, started, back, s80, s443 = map(float, sys.argv[4:9])
rows = []
for line in open(path):
    try:
        rows.append(json.loads(line))
    except ValueError:
        pass
kind = lambda h: h.get("error", "?").split(":")[0]
mine = [h for h in rows if h["machine"] == machine]
done = lambda h: h.get("done", h["t"])
ok = [done(h) for h in mine if h["ok"] and h["t"] >= started]
at = lambda t: "never" if not t else "start%+.3f s" % (t - started)
print("cycle %s, %s: machine started %.3f" % (cycle, machine, started))
print("  socket 80 listened %s, socket 443 listened %s" % (at(s80), at(s443)))
print("  nca active %s; first successful handshake %s" % (at(back), at(min(ok) if ok else 0)))
after = [h for h in mine if back < done(h) <= back + 12]
bad = [h for h in after if not h["ok"]]
print("  AFTER nca active: %d connections, not successful: %d %s" % (len(after), len(bad), dict(collections.Counter(map(kind, bad)))))
for h in bad[:20]:
    print("    began %s ended %s %s %s" % (at(h["t"]), at(done(h)), h["domain"], h.get("error", "")[:90]))
before = [h for h in mine if started <= done(h) <= back and not h["ok"]]
last = max(map(done, before), default=0)
print("  between start and nca active, not successful: %d %s, the last at %s" % (len(before), dict(collections.Counter(map(kind, before))), at(last)))
others = [h for h in rows if h["machine"] != machine and h["t"] >= off and not h["ok"]]
print("  other machines since the switch-off, not successful: %d %s" % (len(others), dict(collections.Counter(map(kind, others)))))
PY
    say "cycle $cycle: journal of nca-ingress* and nca's start on $other (seconds since 1970; machine started $started, nca active $back)"
    docker exec "$FIX_PREFIX-$other" journalctl -o short-unix --no-pager --since "@${started%.*}" -u 'nca-ingress*' | cut -c1-220
    docker exec "$FIX_PREFIX-$other" journalctl -o short-unix --no-pager --since "@${started%.*}" -u nca.service |
        grep -E 'systemd\[1\]' | cut -c1-200
    sleep 5
done
exit 0
