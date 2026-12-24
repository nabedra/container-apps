#!/usr/bin/env bash
# COR-210: turn a `live prepare && live enroll` cluster into the check's cluster: three machines (m3
# leaves, so m1, m2 and m4 are all controllers), the images, an NFSv4 server for the shared volume and
# the commit recorder (audit.sql) on each controller. Needs LIVE_PREFIX and LIVE_SUBNET_PREFIX.
# The NFS kernel modules must already be loaded on the host; this script loads none.
set -euo pipefail
PREFIX=${LIVE_PREFIX:?}
SUBNET=${LIVE_SUBNET_PREFIX:?}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
NFS=$PREFIX-nfs
grep -qw nfsd /proc/filesystems

docker exec "$PREFIX-m3" nca machine leave
for _ in $(seq 60); do
  n=$(docker exec "$PREFIX-m1" nca --json machines | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["items"]))')
  [ "$n" = 3 ] && break
  sleep 2
done
[ "$n" = 3 ]
docker stop "$PREFIX-m3" >/dev/null

registry=$(docker port "$PREFIX-registry" 5000/tcp | head -1)
for tag in v1 v2; do
  for kind in app:srv seed:seed; do
    ref=$registry/live/${kind%:*}:$tag
    docker build -q --builder default --load --build-arg APP_VERSION=$tag -t "$ref" "$HERE/${kind#*:}"
    docker push -q "$ref"
    docker image rm "$ref" >/dev/null
  done
done

docker volume create "$PREFIX-nfsdata" >/dev/null
docker run -d --name "$NFS" --privileged --network "$PREFIX-net" --ip "$SUBNET.40" \
  -v "$PREFIX-nfsdata:/export" debian:trixie-slim sleep infinity >/dev/null
docker exec "$NFS" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-kernel-server >/dev/null'
docker exec "$NFS" sh -ec 'mkdir -p /var/lib/nfs/rpc_pipefs /proc/fs/nfsd; mountpoint -q /proc/fs/nfsd || mount -t nfsd nfsd /proc/fs/nfsd
echo "/export *(rw,fsid=0,no_subtree_check,no_root_squash,insecure,sync)" > /etc/exports
exportfs -ra; rpc.nfsd -N 3 -V 4 8; rpc.mountd -N 3 -V 4 --no-udp'
for m in m1 m2 m4; do
  docker exec "$PREFIX-$m" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-common >/dev/null && command -v mount.nfs4' &
done
for job in $(jobs -p); do wait "$job"; done

for m in m1 m2 m4; do
  docker exec -i "$PREFIX-$m" sqlite3 /var/lib/nca/state.db < "$HERE/audit.sql" >/dev/null
done
echo "cluster ready: 3 machines, images, NFS server, commit recorder"
