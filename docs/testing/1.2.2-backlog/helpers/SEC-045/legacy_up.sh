#!/bin/bash
# SEC-045, runs inside a machine: the overlay of the product before 1.2 (routed VXLAN: VNI 88, UDP 4789, learning off; the
# VTEP is the network address of the block as a /32, the VXLAN MAC is 02:<a>:<b>:<c>:<d>:<prefix>; per peer a permanent FDB entry,
# a permanent neighbour and a route via the peer's VTEP). Built as git show 928c482e^:daemon/src/net/overlay.rs describes it.
#   legacy_up.sh DEV LOCAL_UNDERLAY OWN_BLOCK "BLOCK,UNDERLAY BLOCK,UNDERLAY ..." [split]
# With "split" each peer block is routed as its two halves (a /25 is more specific than the /24 route of the current overlay).
export LC_ALL=C
dev=$1; local=$2; own=$3; peers=$4; split=$5
mac() { local a b c d p; IFS=./ read -r a b c d p <<<"$1"; printf '02:%02x:%02x:%02x:%02x:%02x' "$a" "$b" "$c" "$d" "$p"; }
vtep() { echo "${1%/*}"; }
ip link add "$dev" type vxlan id 88 dstport 4789 nolearning local "$local" 2>/dev/null
ip link set "$dev" address "$(mac "$own")" mtu 1450 up
ip addr add "$(vtep "$own")/32" dev "$dev" 2>/dev/null
for p in $peers; do
  blk=${p%,*}; und=${p#*,}
  bridge fdb replace "$(mac "$blk")" dev "$dev" dst "$und" self permanent
  ip neigh replace "$(vtep "$blk")" lladdr "$(mac "$blk")" dev "$dev" nud permanent
  if [ -n "$split" ]; then
    base=$(vtep "$blk")
    ip route replace "$base/25" via "$(vtep "$blk")" dev "$dev" onlink
    ip route replace "${base%.*}.128/25" via "$(vtep "$blk")" dev "$dev" onlink
  else
    ip route replace "$blk" via "$(vtep "$blk")" dev "$dev" onlink
  fi
done
exit 0
