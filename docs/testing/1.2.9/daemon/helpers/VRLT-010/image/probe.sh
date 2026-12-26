#!/bin/bash
# An isolated first boot, with the test instance role and no installer authority.
set -euo pipefail
exec >/dev/null 2>&1
shutdown -h +8
trap 'echo "NCA-IMAGE-FAILED-$LINENO" >/dev/console' ERR
for path in /root/.aws /root/.config/nca /etc/systemd/system/nca.service /var/lib/nca-installation.json \
            /var/lib/nca /var/lib/nca-prepared /run/nca-image.tgz /home/ubuntu/.aws; do
    test ! -e "$path"
done
grep -Eq '^[0-9a-f]{32}$' /etc/machine-id
test "$(readlink -f /var/lib/cloud/instance)" = "/var/lib/cloud/instances/$(cloud-init query instance_id)"
test "$(find /var/lib/cloud/instances -mindepth 1 -maxdepth 1 -type d | wc -l)" = 1
test -z "$(find /var/log -name '*nca*' -type f -size +0c)"
test "$(command -v nca)" = /usr/local/bin/nca
echo '@NCA@  /usr/local/bin/nca' | sha256sum --check
nca version | grep -Eq '(^|[[:space:]])v?1\.2\.9([[:space:]]|$)'
grep -aqF '@HELPER@' /usr/local/bin/nca
python3 -c 'import boto3, sys; assert sys.version_info >= (3, 11)'
command -v curl openssl nft ip
modprobe br_netfilter
modprobe wireguard
for i in {1..90}; do
    if systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service || \
       systemctl is-active --quiet amazon-ssm-agent.service; then break; fi
    sleep 2
done
systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service amazon-ssm-agent.service
systemctl is-active --quiet nca-builtin.service
docker info
if ! result=$(docker pull '@HELPER@' 2>&1); then
    case "$result" in
        *'tls:'*|*'x509:'*) reason=TLS ;;
        *'connection refused'*) reason=REFUSED ;;
        *'timeout'*|*'deadline exceeded'*) reason=TIMEOUT ;;
        *'not found'*|*'404'*) reason=MISSING ;;
        *'digest mismatch'*|*'checksum'*) reason=DIGEST ;;
        *'no space left'*) reason=DISK ;;
        *) reason=OTHER ;;
    esac
    echo "NCA-IMAGE-FAILED-$LINENO-PULL-$reason" >/dev/console
    exit 1
fi
docker image inspect --format '{{json .RepoDigests}}' '@HELPER@' | grep -F '@HELPER@'
echo 'NCA-IMAGE-PROBE-@BUNDLE@' >/dev/console
