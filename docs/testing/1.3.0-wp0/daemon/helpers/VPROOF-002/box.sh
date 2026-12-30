#!/bin/bash
# Called by the repository runner's user data, only on the disposable EC2 host.
set -euo pipefail
cd /opt/nca
export AWS_DEFAULT_REGION=us-east-1 DEBIAN_FRONTEND=noninteractive
result=machine
step=packages
finish() {
    set +e
    if [[ -n ${monitor:-} ]]; then kill "$monitor" 2>/dev/null; fi
    for file in host.json proof.jsonl proof.log; do
        [[ ! -f $file ]] || aws s3 cp --quiet "$file" "$AT/$file" || result=machine
    done
    jq -n --arg result "$result" --arg why "$step" --argjson seconds "$SECONDS" \
        '{result: $result, why: $why, seconds: $seconds}' | aws s3 cp --quiet - "$AT/done.json"
}
trap finish EXIT
apt-get -y -q install python3 util-linux xfsprogs
step=modules
modprobe -a kvm_intel xfs loop || {
    apt-get -y -q install "linux-modules-extra-$(uname -r)"
    modprobe -a kvm_intel xfs loop
}
udevadm settle
step=hardware
python3 - <<'PY' >host.json
import fcntl, json, os, shutil
with open("/dev/kvm", "rb+", buffering=0) as device:
    api = fcntl.ioctl(device, 0xAE00)
cpu = dict(line.split(":", 1) for line in open("/proc/cpuinfo") if ":" in line)
cpu = {k.strip(): v.strip() for k, v in cpu.items()}
print(json.dumps(dict(kvm_api=api, vmx="vmx" in cpu["flags"].split(),
                      cpu=cpu["model name"], kernel=os.uname().release,
                      free_disk=shutil.disk_usage(".").free,
                      free_shm=shutil.disk_usage("/dev/shm").free)))
PY
jq -e '.kvm_api == 12 and .vmx and .free_disk >= 21474836480 and .free_shm >= 2147483648' host.json
aws s3 cp --quiet host.json "$AT/host.json"
step=stage
mkdir stage
aws s3 cp --quiet "${BINARIES#stage=}" stage.tgz
echo "$ARCHIVE_HASH  stage.tgz" | sha256sum -c -
tar --no-same-owner -xzf stage.tgz -C stage
chmod 755 stage stage/cloud-hypervisor stage/ch-remote
chmod 644 stage/vmlinux stage/rootfs.ext4 stage/SHA256SUMS
step=probe
export SUDO_UID=$(id -u ubuntu) SUDO_GID=$(id -g ubuntu)
(
    while sleep 120; do
        nice -n 19 aws s3 cp --quiet proof.jsonl "$AT/progress.jsonl" || :
    done
) &
monitor=$!
read -ra jobs <<< "$RECORD_COMMAND"
result=failed
bash run.sh "$PWD/stage" "${jobs[@]}" >proof.jsonl 2>proof.log
result=passed
step=complete
