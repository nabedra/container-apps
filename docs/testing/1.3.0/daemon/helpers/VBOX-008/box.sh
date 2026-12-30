#!/bin/bash
# Invoked by the bounded runner on a fresh instance, with no public ingress.
set -euo pipefail
umask 077
cd /opt/nca
export AWS_DEFAULT_REGION=us-east-1 DEBIAN_FRONTEND=noninteractive
result=machine
step=packages
finish() {
    set +e
    [[ $ROLE == main ]] || return 0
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
ip netns add vbox008
ip netns del vbox008
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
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
chmod 755 stage/{cloud-hypervisor,ch-remote,nca,vbox008}
(cd stage && sha256sum nca vbox008 tools.ext4 cloud-hypervisor vmlinux) >> run.txt
step=images
zstdcat stage/images.tar.zst | docker load
addr=127.0.0.1:5010
repo=$addr/wp1/base
docker run --pull=never -d -p "$addr:5000" registry:2.8.3 >/dev/null
curl -fs --retry 10 --retry-connrefused "http://$addr/v2/" >/dev/null
docker tag vbox023-python:da3428a54 "$repo:default"
docker push "$repo:default" >push.log
pin=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' push.log | tail -n 1)
[[ $pin =~ ^sha256:[0-9a-f]{64}$ ]]
echo "default digest $pin" >> run.txt
here=docs/testing/1.3.0/daemon/helpers/VBOX-008
mkdir -p work/{good,bin,ready/data}
echo "$repo" > work/repository
echo "$repo@$pin" > work/image
if [[ $ROLE == peer ]]; then
    step=filesystem
    mkdir -p work/{worker,second}/data
    for home in worker second; do
        truncate -s 30G "work/$home/volume"
        mkfs.xfs -q -m reflink=1 "work/$home/volume"
        mount -t xfs -o loop,nodev,nosuid "work/$home/volume" "work/$home/data"
    done
    touch work/available
    exit 0
fi
step=sign
read -r _ a b <<<"$MACHINES"
export MAIN=$(ip route get "$a" | awk '/src/{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
[[ $MAIN =~ ^[0-9.]+$ ]]
sed -e 's/^root=.*/root=$PWD/' -e "s/10\.90\.24\.1/$MAIN/g" \
    "$here/../VBOX-024/prepare.sh" | sed '/^cp good\/release.json\*/,/^openssl req -x509/{ /^openssl req -x509/!d; }; /^git -C/,$d' > sign.sh
bash sign.sh work stage stage/nca stage/vbox008
(cd work && sha256sum host good/nca-sandbox-x86_64.tar.zst) >> run.txt
truncate -s 30G work/ready/volume
mkfs.xfs -q -m reflink=1 work/ready/volume
mount -t xfs -o loop,nodev,nosuid work/ready/volume work/ready/data
# Reserve the first machine for the controller. Only the peers see mkfs.xfs.
for tool in /usr/sbin/*; do
    [[ ${tool##*/} == mkfs.xfs ]] || ln -s "$tool" work/bin/
done
step=cluster
result=failed
python3 -I -B -u "$here/check.py" "$a" "$b" >>run.txt
result=passed
step=complete
