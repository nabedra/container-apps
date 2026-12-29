#!/bin/bash
# Runs only on the fresh instance provisioned by scripts/aws/check.
set -euo pipefail
cd /opt/nca
export AWS_DEFAULT_REGION=us-east-1 DEBIAN_FRONTEND=noninteractive
result=machine
step=packages
finish() {
    set +e
    [[ ! -s run.txt ]] || aws s3 cp --quiet run.txt "$AT/run.txt" || result=machine
    jq -n --arg result "$result" --arg why "$step" --argjson seconds "$SECONDS" \
        '{result:$result,why:$why,seconds:$seconds}' | aws s3 cp --quiet - "$AT/done.json"
}
trap finish EXIT
apt-get -y -q install docker.io python3 util-linux xfsprogs e2fsprogs iproute2 nftables zstd openssl
command -v docker || apt-get -y -q install docker-cli
systemctl start docker
step=modules
modprobe -a kvm_intel xfs loop tun bridge br_netfilter nf_tables || {
    apt-get -y -q install "linux-modules-extra-$(uname -r)"
    modprobe -a kvm_intel xfs loop tun bridge br_netfilter nf_tables
}
udevadm settle
[[ -c /dev/kvm && -c /dev/net/tun ]]
{
    echo "$REF"
    uname -mr
    systemctl --version | head -n 1
    docker version --format '{{.Server.Version}}'
    echo "vCPUs $(nproc)"
    grep MemTotal /proc/meminfo
    grep -m1 'model name' /proc/cpuinfo
} > run.txt
step=download
mkdir stage
aws s3 cp --quiet "${BINARIES#stage=}" stage.tar
echo "$ARCHIVE_HASH  stage.tar" | sha256sum -c -
tar --no-same-owner -xf stage.tar -C stage
chmod 755 stage/{cloud-hypervisor,ch-remote,nca,vbox001}
(cd stage && sha256sum nca vbox001 tools.ext4 cloud-hypervisor vmlinux hello-world.tar) >> run.txt
step=images
zstdcat stage/images.tar.zst | docker load
addr=127.0.0.1:5010
repo=$addr/wp1/base
docker run --pull=never -d -p "$addr:5000" registry:2.8.3 >/dev/null
curl -fs --retry 10 --retry-connrefused "http://$addr/v2/" >/dev/null
docker tag ghcr.io/nabedra/nca-sandbox:wp7-local "$repo:default"
docker push "$repo:default" >push.log
pin=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' push.log | tail -n 1)
[[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
echo "default digest $pin" >> run.txt
step=sign
here=docs/testing/1.3.0/daemon/helpers/VBOX-001
mkdir -p work/{good,bin,ready/data}
echo "$repo" > work/repository
echo "$repo@$pin" > work/image
# Use VBOX-024's signing and TLS steps. No git checkout or tampered releases on the instance.
sed -e 's/^root=.*/root=$PWD/' \
    "$here/../VBOX-024/prepare.sh" | sed '/^cp good\/release.json\*/,/^openssl req -x509/{ /^openssl req -x509/!d; }; /^git -C/,$d' > sign.sh
bash sign.sh work stage stage/nca stage/vbox001
(cd work && sha256sum host good/nca-sandbox-x86_64.tar.zst) >> run.txt
step=filesystem
ln -s "$(command -v mkfs.xfs)" work/formatter
# Keep the formatter invisible to the controller until the private release is declared.
for tool in /usr/sbin/*; do
    [[ ${tool##*/} == mkfs.xfs ]] || ln -s "$tool" work/bin/
done
truncate -s 210G work/ready/volume
mkfs.xfs -q -m reflink=1 work/ready/volume
mount -t xfs -o loop,nodev,nosuid work/ready/volume work/ready/data
df -B1 --output=size,avail work/ready/data >> run.txt
step=control
docker create --name control busybox:latest /bin/sh >/dev/null
printf 'slow\n' > cold
docker cp cold control:/cold
docker export control > cold.tar
python3 -I -B "$here/registry.py" &
registry=$!
for _ in {1..100}; do test -s work/control || sleep .1; done
test -s work/control
step=measurement
result=failed
aws s3 cp --quiet run.txt "$AT/ready.txt"
env -i HOME=/root PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    unshare --net bash "$here/launch.sh" >> run.txt
kill "$registry"
umount work/ready/data
result=passed
step=complete
