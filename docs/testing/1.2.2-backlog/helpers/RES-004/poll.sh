#!/bin/sh
# RES-004: runs INSIDE machine m1 or m2 (docker exec -d <machine> sh /tmp/res004-poll.sh BLOCK_PREFIX PEER_PUBLIC_KEY).
# Every cycle (0.1 s sleep plus the cost of the commands) one line in /tmp/res004-poll.log:
#   <epoch seconds> R=<IPv4 routes, all tables, mentioning the block> W=<WireGuard allowed-ips lines in the block>
#   K=<WireGuard peers with the leaving machine's public key> N=<neighbour entries, any state, in the block>
#   F=<bridge forwarding entries that are not permanent> T=<nftables ruleset lines mentioning the block>
# until /tmp/res004-poll.stop exists. BLOCK_PREFIX is like "100.64.2." (the /24 block of the machine that leaves).
B=$1
KEY=$2
OUT=/tmp/res004-poll.log
: > $OUT
rm -f /tmp/res004-poll.stop
while [ ! -e /tmp/res004-poll.stop ]; do
  t=$(date +%s.%N)
  r=$(ip -4 route show table all | grep -c "$B")
  a=$(wg show nca-wg allowed-ips 2>/dev/null | grep -c "$B")
  k=$(wg show nca-wg peers 2>/dev/null | grep -cF "$KEY")
  n=$(ip -4 neigh show nud all | grep -c "$B")
  f=$(bridge fdb show 2>/dev/null | grep -v permanent | grep -vc "^33:33\|^01:00:5e")
  x=$(nft list ruleset 2>/dev/null | grep -c "$B")
  echo "$t R=$r W=$a K=$k N=$n F=$f T=$x" >> $OUT
  sleep 0.1
done
