#!/usr/bin/env bash
# SEC-020, an extra probe that is NOT part of the check fixed in EXPECTED.md: written after the product and
# control runs, from reading `docker_user_plan` (daemon/src/net/mod.rs:1064) and the purge loops
# (daemon/src/install.rs:458, daemon/src/machine/leave.rs:129).
#
# The question: what happens to an operator's OWN rule whose text is the one nca writes,
# `-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT`? docs/api/v3.md ("Listening ports") tells an operator whose last
# rule in that chain drops everything to add exactly this accept before the drop.
#
# Expected from the record ("never removes, ... reorders or rewrites rules it does not own"): the operator's
# rule keeps its place and its handle through `nca join`, the daemon's 15 s repair and `uninstall --purge`.
#
#   bash same_line_probe.sh BINARY [OUT_DIR]
set -uo pipefail
binary=$1
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$(cd "$H/../../shared" && pwd)
ROOT=$(cd "$H/../../../../../../.." && pwd)
out=${2:?output directory}
export FIX_PREFIX=${FIX_PREFIX:-nca-o8} FIX_SUBNET=${FIX_SUBNET:-172.31.169} PYTHONDONTWRITEBYTECODE=1
mkdir -p "$out"

~/nca127/bin/quiet wait
waited=0
while [ "$(~/nca127/bin/clusters)" -ge 9 ] && [ "$waited" -lt 30 ]; do
    sleep 60
    waited=$((waited + 1))
done
echo "clusters before: $(~/nca127/bin/clusters) (waited $waited min); $(uptime)"
trap 'bash "$S/cluster.sh" down' EXIT
bash "$S/cluster.sh" machines 2 --binary "$binary" || exit 3
eval "$(bash "$S/cluster.sh" env)"

m() { local machine=$1; shift; docker exec "$FIX_PREFIX-$machine" "$@"; }
say() { printf '%s %s\n' "$(date +%T.%1N)" "$*"; }
chain() { # machine, label: the rules in order, and their nft handles
    say "[$1] $2"
    m "$1" iptables -w 5 -S DOCKER-USER | sed 's/^/    /'
    say "[$1] handles: $(m "$1" nft -a list chain ip filter DOCKER-USER 2>/dev/null |
        sed -n 's/^\t\t.*# handle \([0-9]*\)$/\1/p' | tr '\n' ' ')"
}
OWN=(-i nca-wg -o nca0 -j ACCEPT)

say "binary $(m m1 sha256sum /usr/local/bin/nca | cut -d' ' -f1); $(m m1 nca version); $(uptime)"
bash "$S/cluster.sh" setup m1 || exit 4

say "=== A. the operator's accept is there before nca join, followed by another operator rule"
m m2 iptables -w 5 -I DOCKER-USER 1 "${OWN[@]}"
m m2 iptables -w 5 -I DOCKER-USER 2 -s 203.0.113.0/24 -j DROP
chain m2 "before nca join"
bash "$S/cluster.sh" join m2 --role controller || exit 5
sleep 20
chain m2 "20 s after nca join"

say "=== B. the documented accept, added on a running cluster before the operator's last drop"
ids=$(python3 - "$ROOT" "$FIX_SUBNET" "$FIX_WORK/api_key" <<'PY'
import sys
sys.path.insert(0, sys.argv[1] + "/sdk/python/src")
from nabedra_container_apps import App, Cluster
subnet = sys.argv[2]
cl = Cluster(f"https://{subnet}.11:7400", api_key=open(sys.argv[3]).read().strip())
cmd = ["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p 8080 -h /www"]
cl.deploy(App("pp", image=f"{subnet}.29:5000/live/busybox:stable", command=cmd, scale=2, reserved_cpu=0.1,
              reserved_memory="32Mi")).wait_ready(timeout="300s")
PY
)
sleep 3
pod1=$(m m1 docker ps --filter name=nca-pp- --format '{{.Names}}' | head -1)
pod2=$(m m2 docker ps --filter name=nca-pp- --format '{{.Names}}' | head -1)
# Final round: the commit that ships gives a pod its network itself; the address is in the label `nca.ip`.
ip1=$(m m1 docker inspect -f '{{with index .Config.Labels "nca.ip"}}{{.}}{{else}}{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}{{end}}' "$pod1")
say "pod on m1: $pod1 $ip1; pod on m2: $pod2"
try() { if m m2 docker exec "$pod2" wget -q -T 1 -O /dev/null "http://$ip1:8080/" 2>/dev/null; then echo open; else echo blocked; fi; }
say "pod m2 -> pod m1 before any operator rule on m1: $(try) $(try)"
m m1 iptables -w 5 -I DOCKER-USER 1 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
m m1 iptables -w 5 -I DOCKER-USER 2 -j DROP
sleep 20
chain m1 "20 s after the operator's drop-all"
say "pod m2 -> pod m1 with the operator's drop-all: $(try) $(try)"
m m1 iptables -w 5 -I DOCKER-USER 1 "${OWN[@]}"
t0=$(date +%s.%N)
chain m1 "the operator adds the documented accept at position 1"
for i in $(seq 1 25); do
    r=$(try)
    n=$(m m1 iptables -w 5 -S DOCKER-USER | grep -cx -- '-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT')
    first=$(m m1 iptables -w 5 -S DOCKER-USER | sed -n 2p)
    say "+$(echo "$(date +%s.%N) - $t0" | bc | cut -c1-5) s: pod m2 -> pod m1 $r; accept lines $n; first rule: $first"
    sleep 1
done
chain m1 "after the daemon's repair pass"
say "daemon log lines about DOCKER-USER: $(m m1 journalctl -u nca --no-pager 2>/dev/null | grep -c DOCKER-USER)"

say "=== C. uninstall --purge on m2, with the operator's accept there again"
m m2 iptables -w 5 -I DOCKER-USER 1 "${OWN[@]}"
chain m2 "before nca uninstall --purge (the operator's accept inserted again at position 1)"
m m2 nca uninstall --purge | grep -i docker-user
chain m2 "after nca uninstall --purge"
say "end; $(uptime)"
