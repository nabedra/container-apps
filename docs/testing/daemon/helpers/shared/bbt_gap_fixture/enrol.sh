#!/usr/bin/env bash
# enrol cluster A: init m1; join m2 (ingress), m3, and optional extra members from "$1" (e.g. "m4 m5")
source "$HOME/wt/bbt-gap-live/.agent/common.sh"
out=$(nca_on m1 init --name gapA --advertise $(ip_of m1):7400) || { echo init failed; exit 1; }
echo "$out" | head -c 300; echo
join=$(nca_on m1 token create --scope join --ttl 3h --max-uses 6 | TK)
for m in m2 m3 $1; do
  fl=""; [ $m = m2 ] && fl="--ingress"
  printf '%s' "$join" | nca_on $m join --peer $(ip_of m1):7400 --token-stdin $fl --advertise $(ip_of $m):7400 >/dev/null || echo "join $m failed"
done
n=$(echo m1 m2 m3 $1 | wc -w)
for i in $(seq 1 60); do c=$(nca_on m1 machines list | J "sum(1 for i in d['items'] if i.get('status')=='Active' or i.get('state')=='Active')" 2>/dev/null); [ "$c" = "$n" ] && break; sleep 3; done
nca_on m1 machines list | J "[(i['id'][:8],i.get('state'),i.get('status'),i.get('voter'),i.get('role')) for i in d['items']]"
