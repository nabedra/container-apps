#!/bin/bash
# Only a pristine, never-booted Canonical disk is snapshotted. Builder credentials,
# machine identity, SSH keys, userdata and cloud-init logs remain on its own root.
set -euo pipefail
umask 022
exec >/dev/null 2>&1
shutdown -h +18
trap 'echo "NCA-IMAGE-FAILED-$LINENO" >/dev/console' ERR
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
apt-get -qq -o Acquire::Retries=3 update
apt-get -qq -y --no-install-recommends -o DPkg::Lock::Timeout=120 install python3-boto3
python3 - <<'PY'
import boto3
import hashlib
from pathlib import Path
body = boto3.client("s3", region_name="us-east-1").get_object(Bucket="@BUCKET@", Key="@KEY@")["Body"].read()
if hashlib.sha256(body).hexdigest() != "@BUNDLE@":
    raise ValueError()
Path("/run/nca-image.tgz").write_bytes(body)
PY

root=/mnt/pristine
mkdir "$root"
# Exactly one second disk. Never mount, alter or record the builder's boot disk.
boot_disk=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)")
mapfile -t disks < <(lsblk -ndo NAME,TYPE | awk -v boot="$boot_disk" '$2=="disk" && $1 != boot {print $1}')
test "${#disks[@]}" -eq 1
disk=/dev/"${disks[0]}"
test -b "${disk}p1"
mount "${disk}p1" "$root"
grep -q '^VERSION_ID="24.04"' "$root/etc/os-release"
test ! -e "$root/var/lib/cloud/instance"
test ! -e "$root/var/lib/nca"
for fs in dev sys proc; do mount --bind "/$fs" "$root/$fs"; done
mv "$root/etc/resolv.conf" "$root/etc/resolv.conf.stock"
cp -L /etc/resolv.conf "$root/etc/resolv.conf"
test ! -e "$root/usr/sbin/policy-rc.d"
printf '#!/bin/sh\nexit 101\n' > "$root/usr/sbin/policy-rc.d"
chmod 755 "$root/usr/sbin/policy-rc.d"
chroot "$root" /bin/bash -eu <<'OFFLINE'
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
apt=(apt-get -qy -o Acquire::Retries=3 --no-install-recommends)
"${apt[@]}" update
"${apt[@]}" install docker.io nftables iproute2 kmod python3-boto3 openssl ca-certificates curl
for modules in /lib/modules/*; do
    kernel=${modules##*/}
    if ! modinfo -k "$kernel" br_netfilter || ! modinfo -k "$kernel" wireguard; then
        "${apt[@]}" install "linux-modules-extra-$kernel"
    fi
done
apt-get clean
rm -f /etc/resolv.conf /usr/sbin/policy-rc.d
mv /etc/resolv.conf.stock /etc/resolv.conf
rm -f /var/lib/dbus/machine-id /var/lib/systemd/random-seed
echo uninitialized >/etc/machine-id
ln -s /etc/machine-id /var/lib/dbus/machine-id
find /var/log -type f -exec truncate -s 0 {} +
test -z "$(find /etc/ssh -name 'ssh_host_*')"
for path in /root/.aws /root/.config/nca /etc/systemd/system/nca.service /var/lib/nca-installation.json /var/lib/nca; do
    test ! -e "$path"
done
OFFLINE
for fs in proc sys dev; do umount "$root/$fs"; done
dest="$root/opt/nca-image"
mkdir -p "$dest"
tar -xzf /run/nca-image.tgz --no-same-owner -C "$dest"
install -m 755 "$dest/nca" "$root/usr/local/bin/nca"
rm "$dest/nca"
chmod -R a+rX "$dest"
cat > "$root/etc/systemd/system/nca-builtin.service" <<'UNIT'
[Unit]
Description=Read-only loopback registry for the pinned NCA AWS job
Before=docker.service
[Service]
User=nobody
ExecStart=/usr/bin/python3 -B /opt/nca-image/registry.py
Restart=always
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
[Install]
WantedBy=multi-user.target
UNIT
systemctl --root="$root" enable docker.service nca-builtin.service
sync
umount "$root"
sync
echo "NCA-IMAGE-OFFLINE-@BUNDLE@" >/dev/console
