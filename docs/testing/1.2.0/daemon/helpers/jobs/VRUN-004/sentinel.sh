#!/usr/bin/env bash
# A local stand-in for the cloud instance metadata service (169.254.169.254) inside each fixture machine.
#   sentinel.sh install|remove|log|probe MACHINE...
# The service is a busybox httpd in its own network namespace (inner Docker container `vrun4-imds`, no
# network of its own) joined to the machine by a veth pair. The machine routes 169.254.169.254/32 to it, so a
# pod's packet to the address is forwarded (the daemon's nft `forward` chain decides, exactly as it does for a
# real metadata service that lives off the machine). Run it with LIVE_PREFIX and LIVE_SUBNET_PREFIX set.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
source <(sed 's/\r$//' "$root/scripts/live/lib.sh")
LOG=${LOG:-/dev/null}
IMDS=169.254.169.254
BUSYBOX=${BUSYBOX:-$LIVE_SUBNET_PREFIX.29:5000/live/busybox:stable}

install_one() {
    local m=$1 body
    body="SENTINEL-METADATA-$(ctr "$m")-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
    mx "$m" sh -ec "
        docker rm -f vrun4-imds >/dev/null 2>&1 || true
        mkdir -p /tmp/vrun4-imds/latest/meta-data
        printf '%s\n' '$body' >/tmp/vrun4-imds/latest/meta-data/instance-id
        printf '%s\n' '$body' >/tmp/vrun4-imds/index.html
        docker run -d --name vrun4-imds --network none -v /tmp/vrun4-imds:/www:ro $BUSYBOX \
            httpd -f -vv -p 80 -h /www >/dev/null
        pid=\$(docker inspect -f '{{.State.Pid}}' vrun4-imds)
        ip link del vimds0 2>/dev/null || true
        ip link add vimds0 type veth peer name vimds1 netns \$pid
        ip addr add 192.0.2.1/30 dev vimds0
        ip link set vimds0 up
        nsenter -t \$pid -n ip addr add 192.0.2.2/30 dev vimds1
        nsenter -t \$pid -n ip link set vimds1 up
        nsenter -t \$pid -n ip link set lo up
        nsenter -t \$pid -n ip addr add $IMDS/32 dev lo
        nsenter -t \$pid -n ip route add default via 192.0.2.1
        ip route replace $IMDS/32 via 192.0.2.2
    "
    printf '%s %s\n' "$m" "$body"
}

remove_one() {
    local m=$1
    mx "$m" sh -c "docker rm -f vrun4-imds >/dev/null 2>&1; ip route del $IMDS/32 2>/dev/null; ip link del vimds0 2>/dev/null; rm -rf /tmp/vrun4-imds; true"
}

cmd=${1:?install|remove|log|probe}
shift
for m in "$@"; do
    case $cmd in
        install) install_one "$m" ;;
        remove) remove_one "$m" ;;
        log) mx "$m" docker logs vrun4-imds 2>&1 ;;
        probe) mx "$m" curl -sS -m 3 "http://$IMDS/latest/meta-data/instance-id" ;;
        *) echo "unknown command $cmd" >&2; exit 2 ;;
    esac
done
