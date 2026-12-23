#!/usr/bin/env bash
# COR-305, one run: five bare machines, a fake metadata service on four of them, then check.py.
#   run.sh BINARY [product|control]
# Docker names nca-o9-*, subnet 172.31.170 (FIX_SUBNET). Results in ~/nca127/live-nca-o9/result-MODE.
# Removes its containers, volumes and networks at the end; the image nca-o9-machine:1 stays for the control.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SHARED=$HERE/../shared
binary=$(realpath "${1:?usage: run.sh BINARY [product|control]}")
mode=${2:-product}
export FIX_PREFIX=nca-o9 FIX_SUBNET=${FIX_SUBNET:-172.31.170} PYTHONDONTWRITEBYTECODE=1
export LIVE_BASE_IMAGE=nca-o9-machine:1
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
OUT=$FIX_WORK/result-$mode

free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
echo "C: ${free} GB free"
[ "$free" -ge 35 ] || { echo "below 35 GB free on C:"; exit 3; }
"$HOME/nca127/bin/quiet" wait
for _ in $(seq 30); do
    n=$("$HOME/nca127/bin/clusters")
    [ "$n" -ge 8 ] || break
    echo "$n clusters up, waiting"
    sleep 60
done
echo "clusters up: $("$HOME/nca127/bin/clusters"); $(uptime)"
sha256sum "$binary"

if ! docker image inspect "$LIVE_BASE_IMAGE" >/dev/null 2>&1; then
    printf '%s\n' 'FROM nca-live-machine:1' \
        'RUN apt-get update && apt-get install -y --no-install-recommends python3 && apt-get clean && rm -rf /var/lib/apt/lists/*' |
        docker build -q -t "$LIVE_BASE_IMAGE" -
fi

rm -rf "$OUT"
trap 'bash "$SHARED/cluster.sh" down' EXIT
bash "$SHARED/cluster.sh" machines 5 --binary "$binary"

declare -A FLAVOUR=([m1]=hetzner [m2]=aws [m3]=gcp [m4]=azure)
for m in m1 m2 m3 m4 m5; do
    c=$FIX_PREFIX-$m
    printf '{"metadata_url": "http://169.254.169.254", "idle_after": {"secs": 30, "nanos": 0}}\n' |
        docker exec -i "$c" sh -ec 'mkdir -p /etc/nca /var/lib/nca-live; chmod 700 /etc/nca
            cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
    flavour=${FLAVOUR[$m]:-}
    [ -n "$flavour" ] || continue
    docker cp "$HERE/imds.py" "$c:/srv/imds.py"
    # The metadata service lives in a network namespace of its own behind a veth pair, so that its port
    # 80 does not collide with the ingress proxy of an ingress machine.
    docker exec "$c" bash -ec '
        ip netns add imdsns
        ip link add imh type veth peer name imp
        ip link set imp netns imdsns
        ip addr add 169.254.100.1/30 dev imh
        ip link set imh up
        ip -n imdsns link set lo up
        ip -n imdsns addr add 169.254.169.254/32 dev lo
        ip -n imdsns addr add 169.254.100.2/30 dev imp
        ip -n imdsns link set imp up
        ip route add 169.254.169.254/32 via 169.254.100.2
        systemd-run --quiet --unit=cor305-imds ip netns exec imdsns python3 /srv/imds.py "$0" /var/lib/nca-live/imds.jsonl
        for _ in $(seq 50); do ip netns exec imdsns ss -ltn | grep -q ":80 " && exit 0; sleep 0.2; done
        echo "the fake did not start"; exit 1' "$flavour"
    echo "$m: fake $flavour listening at 169.254.169.254:80"
done

python3 -I "$HERE/check.py" --mode "$mode" --out "$OUT"
