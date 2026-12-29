#!/usr/bin/env bash
# One machine in a container with real mounts: loop devices as the disks and an NFSv4 server. kit.py runs it.
#   machine.sh up NAME BINARY WORK DISKS     machine.sh down NAME WORK
# Everything is called nca-vol-NAME-..., with a free network of its own in 172.29.0.0/16. Needs sudo (losetup, modprobe)
# and the image nca-live-machine:1 of scripts/live. The disks appear in the machine as /dev/disk/by-id/kit_vol-NAME-N, as
# far as WORK/kit/disks lists them, so a disk is "attached" and "detached" by editing that file and running /kit/udev.
set -euo pipefail
action=$1 name=$2; P=nca-vol-$name
down() { # WORK
  # The folders go before their server does: a process that waits for a server that is gone can't even be killed for 10 minutes.
  timeout 20 docker exec $P-nfs iptables -F INPUT >/dev/null 2>&1 || true
  timeout 60 docker exec $P-m1 sh -c 'systemctl stop nca; docker ps -q | xargs -r docker kill; umount -a -f -t nfs4,nfs' >/dev/null 2>&1 || true
  timeout 60 docker stop -t 25 $P-m1 >/dev/null 2>&1 || true
  timeout 60 docker rm -f -v $P-m1 >/dev/null 2>&1 || true
  docker rm -f -v $P-nfs >/dev/null 2>&1 || true
  docker volume rm $P-docker $P-export >/dev/null 2>&1 || true
  docker network rm $P-net >/dev/null 2>&1 || true
  sudo losetup -a | { grep -F "$1/disk-" || true; } | cut -d: -f1 | xargs -r -n1 sudo losetup -d
  rm -f "$1"/disk-*.img
  ! docker ps -aq --filter "name=^$P-" | grep -q . || echo "$P is not gone: docker rm -f -v $P-m1; docker volume rm $P-docker; docker network rm $P-net"
}
[ "$action" != down ] || { down "$3"; exit 0; }
binary=$3 work=$4 disks=$5
down "$work"
docker image inspect nca-live-machine:1 >/dev/null
docker build -q -t nca-vol-machine:1 - >/dev/null <<'D'
FROM nca-live-machine:1
RUN apt-get update -qq && apt-get install -y -qq nfs-common e2fsprogs python3 >/dev/null
RUN printf '[Unit]\nBefore=nca.service docker.service\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/kit/udev\n[Install]\nWantedBy=multi-user.target\n' >/etc/systemd/system/kit-disks.service && systemctl enable kit-disks.service
D
docker build -q -t nca-vol-nfs:1 - >/dev/null <<'D'
FROM debian:trixie-slim
RUN apt-get update -qq && apt-get install -y -qq nfs-kernel-server iptables procps >/dev/null
CMD ["sleep", "infinity"]
D
sudo modprobe -a nfsd nfs nfsv4
start=$(printf %s "$name" | cksum | cut -d' ' -f1)
for i in $(seq 0 249); do n=$(((start + i) % 250))
  docker network create --subnet "172.29.$n.0/24" "$P-net" >/dev/null 2>&1 && break; done
docker network inspect "$P-net" >/dev/null
ip=172.29.$n
mkdir -p "$work/kit"; : >"$work/kit/disks"; : >"$work/loops"
here=$(cd "$(dirname "$0")" && pwd); cp "$here/inside.py" "$work/kit/"
cat >"$work/kit/udev" <<'U'
#!/bin/sh
# The links of the attached disks, from /kit/disks: "ID /dev/loopN".
mkdir -p /dev/disk/by-id; rm -f /dev/disk/by-id/kit_*
while read -r id dev; do
  [ -b "$dev" ] || mknod -m 660 "$dev" b 7 "${dev#/dev/loop}"
  ln -s "$dev" "/dev/disk/by-id/kit_$id"
done </kit/disks
U
chmod +x "$work/kit/udev"
for d in $(seq 1 "$disks"); do
  truncate -s 256M "$work/disk-$d.img"
  echo "vol-$name-$d $(sudo losetup -f --show "$work/disk-$d.img")" >>"$work/loops"
done
docker run -d --name $P-nfs --privileged --network $P-net --ip $ip.40 -v $P-export:/export nca-vol-nfs:1 >/dev/null
docker exec $P-nfs sh -c 'echo "/export *(rw,fsid=0,no_subtree_check,no_root_squash,insecure,sync)" >/etc/exports
  mountpoint -q /proc/fs/nfsd || mount -t nfsd nfsd /proc/fs/nfsd; exportfs -ra; rpc.nfsd -N 3 -V 4 -G 10 -L 10 8; rpc.mountd -N 3 -V 4 --no-udp'
docker run -d --name $P-m1 --hostname m1 --privileged --cgroupns=private --cpus 4 --memory 6g --network $P-net --ip $ip.11 \
  --tmpfs /run --tmpfs /run/lock --tmpfs /tmp -v $P-docker:/var/lib/docker -v /lib/modules:/lib/modules:ro -v "$work/kit:/kit:ro" nca-vol-machine:1 >/dev/null
for _ in $(seq 90); do docker exec $P-m1 docker version >/dev/null 2>&1 && break; sleep 1; done
docker cp -q "$binary" $P-m1:/usr/local/bin/nca
docker save busybox:stable | docker exec -i $P-m1 docker load >/dev/null
docker exec -i $P-m1 nca setup </dev/null 2>&1 | sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<key>/g' | tail -2 >"$work/setup.txt"
echo "$ip"
