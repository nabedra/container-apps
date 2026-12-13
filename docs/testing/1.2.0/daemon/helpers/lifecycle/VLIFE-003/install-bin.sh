#!/usr/bin/env bash
# Replace only the named fixture machines, retaining their current Raft state.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$here/../../shared/live.sh"
[[ $LIVE_PREFIX == nca-v3check && $LIVE_SUBNET_PREFIX == 172.31.238 ]]

binary=$1
shift
test -x "$binary"
test $# -gt 0

quorum() {
    nca_on m2 cluster status | python3 -c '
import json,sys
s=json.load(sys.stdin)
sys.exit(not s["quorum_available"] or len(s["voter_ids"]) != 3)
'
}

for machine; do
    case $machine in m1|m2|m3|m4|m5|m6) ;; *) exit 2 ;; esac
done

wait_until 45 'three-voter quorum before installing candidate' quorum
for machine; do
    docker cp "$binary" "$(ctr "$machine"):/usr/local/bin/nca.vlife003"
    mx "$machine" mv -f /usr/local/bin/nca.vlife003 /usr/local/bin/nca
    mx "$machine" systemctl restart nca
    wait_until 60 "$machine candidate has a local API socket" mx "$machine" test -S /run/nca/nca.sock
    wait_until 45 "three-voter quorum after installing candidate on $machine" quorum
    mx "$machine" sha256sum /usr/local/bin/nca
done
