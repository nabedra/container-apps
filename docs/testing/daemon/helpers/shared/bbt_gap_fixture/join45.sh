#!/usr/bin/env bash
source "$HOME/wt/bbt-gap-live/.agent/common.sh"
join=$(nca_on m1 token create --scope join --ttl 3h --max-uses 4 </dev/null | TK)
for m in m4 m5; do
  printf '%s' "$join" | nca_on $m join --peer $(ip_of m1):7400 --token-stdin --advertise $(ip_of $m):7400 >/dev/null || echo "join $m failed"
done
for i in $(seq 1 60); do c=$(nca_on m1 machines list </dev/null | J "sum(1 for i in d['items'] if i.get('status')=='ready')" 2>/dev/null); [ "$c" = "5" ] && break; sleep 3; done
nca_on m1 machines list </dev/null | J "[(i['id'][-2:],i.get('state'),i.get('status'),i.get('voter')) for i in d['items']]"
nca_on m1 cluster status </dev/null | J "(d['machines'],d['voters'])"
