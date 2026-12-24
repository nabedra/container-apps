#!/usr/bin/env bash
# The foreign cluster of COR-202's negative control: one extra machine m5 (1 CPU, 1 GB) of the same prefix, its own single-machine cluster.
#   LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... bash m5.sh up | down
# `up` leaves the foreign admin key in $LIVE_WORK/key-foreign (mode 0600, never printed).
set -u
CT=$LIVE_PREFIX-m5
NET=$LIVE_PREFIX-net
BIN=${FOREIGN_BIN:-$HOME/nca123/rel/nca-77423c0a}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
case ${1:-} in
up)
    docker run -d --name "$CT" --hostname m5 --privileged --cgroupns=private --cpus 1 --memory 1g --network "$NET" \
        --ip "$LIVE_SUBNET_PREFIX.15" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp -v "$CT-docker:/var/lib/docker" \
        -v /lib/modules:/lib/modules:ro nca-live-machine:1 >/dev/null || exit 2
    for _ in $(seq 60); do docker exec "$CT" systemctl is-active --quiet multi-user.target 2>/dev/null && break; sleep 1; done
    docker cp "$BIN" "$CT:/usr/local/bin/nca" || exit 2
    docker exec "$CT" nca install >/dev/null || exit 2
    for _ in $(seq 60); do docker exec "$CT" test -S /run/nca/nca.sock 2>/dev/null && break; sleep 1; done
    umask 077
    PYTHONPATH="$SELF/../shared" python3 -B -c "import restore_lib as R; R.init_cluster('m5', 'cor202-other', tag='foreign'); print('foreign cluster on m5 initialised')"
    ;;
down)
    docker rm -f "$CT" >/dev/null 2>&1
    docker volume rm "$CT-docker" >/dev/null 2>&1
    rm -f "${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}/key-foreign"
    ;;
esac
