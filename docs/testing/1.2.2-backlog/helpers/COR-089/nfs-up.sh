#!/usr/bin/env bash
# COR-089: an NFSv4 server for the cluster's shared volumes, and the NFS client on its machines.
# Usage (cluster prepared, LIVE_PREFIX and LIVE_SUBNET_PREFIX set): nfs-up.sh
# Needs the WSL kernel modules (`sudo modprobe nfsd; sudo modprobe nfs; sudo modprobe nfsv4`; one name per
# call, as a second name would be read as a module parameter). The server is one privileged Debian container
# on the cluster's network at <subnet>.40 exporting a Docker volume as /export (fsid=0, NFSv4 only), because
# nfsd cannot export an overlay file system. The machines get nfs-common (the daemon calls
# `mount -t nfs4 -o hard,noatime host:/path`) and e2fsprogs (mkfs.ext4) from Debian.
set -euxo pipefail
PREFIX=${LIVE_PREFIX:?}
SUBNET=${LIVE_SUBNET_PREFIX:?}
NFS=$PREFIX-nfs
docker rm -f "$NFS" 2>/dev/null || true
docker volume create "$PREFIX-nfsdata"
docker run -d --name "$NFS" --privileged --network "$PREFIX-net" --ip "$SUBNET.40" -v "$PREFIX-nfsdata:/export" debian:trixie-slim sleep infinity
docker exec "$NFS" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-kernel-server >/dev/null'
docker exec "$NFS" sh -ec 'mkdir -p /var/lib/nfs/rpc_pipefs /proc/fs/nfsd; mountpoint -q /proc/fs/nfsd || mount -t nfsd nfsd /proc/fs/nfsd
echo "/export *(rw,fsid=0,no_subtree_check,no_root_squash,insecure,sync)" > /etc/exports
exportfs -ra; rpc.nfsd -N 3 -V 4 8; rpc.mountd -N 3 -V 4 --no-udp; exportfs -v'
for m in m1 m2 m3 m4; do
  docker exec "$PREFIX-$m" sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nfs-common e2fsprogs >/dev/null && which mount.nfs mkfs.ext4' &
done
wait
# a plain mount from inside a machine, as the daemon does it
docker exec "$PREFIX-m1" sh -ec "mkdir -p /mnt/t && mount -t nfs4 -o hard,noatime $SUBNET.40:/ /mnt/t && echo hello > /mnt/t/probe && mount | grep /mnt/t; umount /mnt/t; rmdir /mnt/t"
docker exec "$NFS" rm -f /export/probe
