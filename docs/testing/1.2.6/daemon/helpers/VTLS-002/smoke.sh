#!/usr/bin/env bash
# Every step the scenario takes on a cluster, once, each with its time. Called by run.sh when VTLS002_SMOKE
# is set; FIX_* and ACME_* are set.  smoke.sh TAP_ADDRESS OUT_DIR
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
bad=0
step() {
    local began=$SECONDS out rc=0
    out=$("$@" 2>&1) || rc=$?
    printf '%s step %s: exit %s after %s s: %s\n' "$(date -u +%T)" "${*: -2}" "$rc" "$((SECONDS - began))" "$(tail -c 200 <<<"$out")"
    [ "$rc" = 0 ] || bad=1
}
c() { python3 "$here/cluster.py" "$@"; }

step docker exec "$FIX_PREFIX-m2" curl -sS --cacert /etc/nca-acme-root.pem "https://$1:14100/dir"
step docker exec "$FIX_PREFIX-m2" getent hosts a.nca.test
leader=$(c leader)
echo "leader: $leader"
other=m3
[ "$leader" != m3 ] || other=m2
step c kill-leader "$leader"
sleep 8
echo "leader after the kill: $(c leader)"
step c start-daemon "$leader"
step c daemon-back "$leader"
step c off "$other"
sleep 10
echo "leader with $other off: $(c leader)"
step c on "$other"
step c daemon-back "$other"
step docker exec "$FIX_PREFIX-$other" getent hosts a.nca.test
sleep 10
python3 -I - "$2/handshakes.jsonl" <<'PY'
import collections, json, sys
n = collections.Counter()
for line in open(sys.argv[1]):
    h = json.loads(line)
    n[(h["machine"], h["domain"], "ok" if h["ok"] else h.get("error", "?")[:60])] += 1
for key, count in sorted(n.items()):
    print(count, *key)
PY
exit "$bad"
