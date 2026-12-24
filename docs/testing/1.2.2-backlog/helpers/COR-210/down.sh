#!/usr/bin/env bash
# COR-210: stop the NFS server (its kernel threads first), then `live clean`.
set -uo pipefail
PREFIX=${LIVE_PREFIX:?}
NFS=$PREFIX-nfs
if docker inspect "$NFS" >/dev/null 2>&1; then
  docker exec "$NFS" sh -c 'exportfs -ua; rpc.nfsd 0; umount /proc/fs/nfsd' || true
  docker rm -f "$NFS" >/dev/null
fi
docker volume rm "$PREFIX-nfsdata" >/dev/null 2>&1 || true
~/nca123/bin/live clean
