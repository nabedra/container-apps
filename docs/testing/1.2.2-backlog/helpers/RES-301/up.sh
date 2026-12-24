#!/usr/bin/env bash
# RES-301: the cluster. m1 is the one controller (it runs workloads), m2, m3 and m4 are workers; m3 carries the label
# res301=shrink. Every machine has 2 CPUs, 3 GiB of memory and a tmpfs of 100 GiB at /var/lib/nca, whose size is the
# disk the daemon measures (a tmpfs, because its size can be changed while its files are in use; see expectations.md).
# Every daemon talks to its Docker through proxy.py. An NFSv4 server for the shared volumes runs at <subnet>.40.
# It sources the fixture's functions and replaces only the machine list and how a machine is started.
#
#   LIVE_PREFIX=nca-bl-x LIVE_SUBNET_PREFIX=172.31.N NCA_BIN=binary bash up.sh up LOG_FILE
#   ... bash up.sh clean
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t5} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.114}
export NCA_BIN=${NCA_BIN:-$(cat "$HOME/nca123/rel/CURRENT")} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4)
NFS=$LIVE_PREFIX-nfs

start_machines() {
    local m mods=()
    docker network inspect "$LIVE_NET" >/dev/null 2>&1 ||
        docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$GATEWAY" "$LIVE_NET" >>"$LOG" 2>&1 || return 1
    [ -d /lib/modules ] && mods=(-v /lib/modules:/lib/modules:ro)
    for m in "${MACHINES[@]}"; do
        docker run -d --name "$(ctr "$m")" --hostname "$m" \
            --privileged --cgroupns=private --cpus 2 --memory 3g \
            --network "$LIVE_NET" --ip "$(ip_of "$m")" \
            --tmpfs /run --tmpfs /run/lock --tmpfs /tmp --tmpfs "/var/lib/nca:size=100g,mode=0700" \
            -v "$(ctr "$m")-docker:/var/lib/docker" "${mods[@]}" "$LIVE_IMAGE" >>"$LOG" 2>&1 || return 1
        wait_until 45 "systemd boot on $m" mx "$m" systemctl is-active --quiet multi-user.target || return 1
    done
}

nfs_up() {
    docker volume create "$LIVE_PREFIX-nfsdata" >/dev/null || return 1
    docker run -d --name "$NFS" --privileged --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.40" \
        -v "$LIVE_PREFIX-nfsdata:/export" debian:trixie-slim sleep infinity >/dev/null || return 1
    docker exec "$NFS" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-kernel-server >/dev/null' || return 1
    docker exec "$NFS" sh -ec 'mkdir -p /var/lib/nfs/rpc_pipefs /proc/fs/nfsd; mountpoint -q /proc/fs/nfsd || mount -t nfsd nfsd /proc/fs/nfsd
echo "/export *(rw,fsid=0,no_subtree_check,no_root_squash,insecure,sync)" > /etc/exports
exportfs -ra; rpc.nfsd -N 3 -V 4 8; rpc.mountd -N 3 -V 4 --no-udp; exportfs -v' || return 1
}

nfs_down() {
    docker exec "$NFS" sh -c 'exportfs -ua; rpc.nfsd 0' >/dev/null 2>&1
    docker rm -f -v "$NFS" >/dev/null 2>&1
    docker volume rm "$LIVE_PREFIX-nfsdata" >/dev/null 2>&1
}

case ${1:-} in
clean)
    # Only loop devices whose backing file is one of this check's images.
    for m in "${MACHINES[@]}"; do
        docker exec "$(ctr "$m")" sh -c 'for f in /var/lib/nca/res301-*.img; do [ -e "$f" ] || continue; for d in $(losetup -j "$f" -O NAME -n); do umount "$d" 2>/dev/null; losetup -d "$d"; done; done' >/dev/null 2>&1
    done
    for m in "${MACHINES[@]}"; do docker rm -f -v "$(ctr "$m")" >/dev/null 2>&1; done
    nfs_down
    docker rm -f -v "$(ctr registry)" >/dev/null 2>&1
    clean
    rm -rf "$LIVE_WORK"
    ;;
up)
    OUT="$(realpath -m "${2:?usage: up.sh up LOG_FILE}")"
    if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then echo "network $LIVE_NET exists" | tee "$OUT"; exit 2; fi
    {
        echo "uptime $(uptime)"
        echo "commit $(git rev-parse HEAD); binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "kernel $(uname -r); docker $(docker version --format '{{.Server.Version}}'); $(python3 --version); CPUs $(nproc); C: free $(df -BG --output=avail /mnt/c | tail -1)"
    } >"$OUT"
    prepare >>"$OUT" 2>&1 || { tail -5 "$OUT"; exit 2; }
    pids=()
    for m in "${MACHINES[@]}"; do
        docker exec "$(ctr "$m")" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-minimal libpython3-stdlib nfs-common e2fsprogs >/dev/null && which python3 mount.nfs4 mkfs.ext4 losetup' >>"$OUT" 2>&1 &
        pids+=($!)
    done
    for p in "${pids[@]}"; do wait "$p" || exit 2; done
    nfs_up >>"$OUT" 2>&1 || { tail -5 "$OUT"; exit 2; }
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        c=$(ctr "$machine")
        docker exec "$c" mkdir -p /usr/local/lib/res301
        docker cp "$SELF/proxy.py" "$c:/usr/local/lib/res301/proxy.py"
        printf '[Unit]\nDescription=RES-301 docker socket proxy\nBefore=nca.service\n[Service]\nExecStart=/usr/bin/python3 -I /usr/local/lib/res301/proxy.py\nRestart=always\n[Install]\nWantedBy=multi-user.target\n' |
            docker exec -i "$c" sh -ec 'cat > /etc/systemd/system/res301-proxy.service; systemctl daemon-reload; systemctl enable --now res301-proxy.service' >>"$OUT" 2>&1 || exit 2
        docker cp "$WORK/nca" "$c:/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG" || exit 2
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
        mx "$machine" python3 -I -c 'import json,os
p="/etc/nca/config.json"
c=json.load(open(p)) if os.path.exists(p) else {}
c["docker_socket"]="/run/res301/docker.sock"
os.makedirs("/etc/nca",exist_ok=True)
json.dump(c,open(p,"w"))' || exit 2
        mx "$machine" systemctl restart nca || exit 2
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    PYTHONPATH="$SELF/../shared" python3 -B - "$OUT" <<'PY'
import os, sys, time
import restore_lib as R
def say(t):
    line = time.strftime("%H:%M:%S ", time.gmtime()) + t
    open(sys.argv[1], "a").write(line + "\n"); print(line, flush=True)
key = R.init_cluster("m1", os.environ["LIVE_PREFIX"], "main")
say("init m1 ok")
for m in ("m2", "m3", "m4"):
    rc, body, took = R.join(m, "m1", "worker", labels={"res301": "shrink"} if m == "m3" else None)
    say(f"join {m} worker rc={rc} {took:.1f}s")
    if rc:
        sys.exit(2)
api = R.Api(R.ip("m1"), key)
ok = R.wait_until("4 machines active", lambda: R.machines_active(api, 4), 150)
say(f"4 active machines: {bool(ok)}")
sys.exit(0 if ok else 2)
PY
    rc=$?
    for m in "${MACHINES[@]}"; do
        echo "$m nca sha256 $(docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca | cut -c1-16) $(docker exec "$LIVE_PREFIX-$m" nca --version) limits $(docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "$LIVE_PREFIX-$m") config $(docker exec "$LIVE_PREFIX-$m" cat /etc/nca/config.json 2>/dev/null | grep -o 'res301/docker.sock' | head -1) requests-through-proxy $(docker exec "$LIVE_PREFIX-$m" sh -c 'ss -xl 2>/dev/null | grep -c res301' || true)" >>"$OUT"
    done
    echo "up done rc=$rc uptime $(uptime)" >>"$OUT"
    exit $rc
    ;;
*)
    echo "usage: up.sh up LOG_FILE | clean" >&2
    exit 2
    ;;
esac
