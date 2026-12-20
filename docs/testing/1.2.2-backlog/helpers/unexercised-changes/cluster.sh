#!/usr/bin/env bash
# Usage: cluster.sh up | down.  Four machines on the binary named in env.sh; the admin certificate also names
# $UC_HOSTNAME (PYEDGE-001's enroll.sh, the fixture's enroll with --admin-san). `down` removes the cluster and the hosts line.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
SUB=$LIVE_SUBNET_PREFIX
LIVE=$HOME/nca123/bin/live
case ${1:-} in
up)
    {
        echo "commit $(git -C "$UC_REPO" rev-parse HEAD)"
        echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
    } | tee "$UC_OUT/cluster-up.log"
    if docker network ls -q | while read n; do docker network inspect "$n" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'; done | tr ' ' '\n' | grep -q "^$SUB\."; then
        echo "subnet $SUB is in use"; exit 2
    fi
    (
        export LIVE_WORK=$UC_WORK ADMIN_SAN=$UC_HOSTNAME
        ENROLL="$UC_REPO/docs/testing/1.2.2-backlog/helpers/PYEDGE-001/enroll.sh"
        source "$UC_REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
        source "$ENROLL"
        set +eu +o pipefail
        prepare 2>&1 | tail -2
        enroll_san 2>&1 | tail -3
    )
    "$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "revision", s["revision"])' | tee -a "$UC_OUT/cluster-up.log"
    "$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]' | tee -a "$UC_OUT/cluster-up.log"
    ;;
down)
    sudo sed -i "/^$SUB\.12 $UC_HOSTNAME\$/d" /etc/hosts
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$UC_WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l); work folder $(test -e "$UC_WORK" && echo present || echo removed); hosts line $(grep -c " $UC_HOSTNAME\$" /etc/hosts)"
    echo "uptime $(uptime)"
    ;;
*) echo "usage: cluster.sh up|down" >&2; exit 2 ;;
esac
