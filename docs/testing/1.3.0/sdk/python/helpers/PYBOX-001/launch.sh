#!/bin/bash
set -euo pipefail
here=$(realpath "$(dirname "$0")")
cd work
umask 077
export PATH="$PWD/bin:/usr/bin:/bin" SSL_CERT_FILE="$PWD/ca.crt" ORIGIN=pybox-origin
! command -v mkfs.xfs
ip link set lo up
ip addr add 10.90.23.1/32 dev lo
ip addr add 10.90.24.1/32 dev lo
# Like VBOX-006, terminate every public-looking address inside an
# isolated namespace, with no route to EC2 or the outside world.
ip netns add "$ORIGIN"
ip -n "$ORIGIN" link set lo up
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
ip link add outside type veth peer name origin netns "$ORIGIN"
ip addr add 10.95.0.1/24 dev outside
ip link set outside up
ip -n "$ORIGIN" addr add 10.95.0.2/24 dev origin
ip -n "$ORIGIN" link set origin up
for addr in 11.55.0.1 10.0.5.20; do
    ip -n "$ORIGIN" addr add "$addr/32" dev lo
    ip route add "$addr/32" via 10.95.0.2
done
sysctl -qw net.ipv4.ip_forward=1
printf '127.0.0.1 localhost\n11.55.0.1 github.com api.github.com api.anthropic.com registry.npmjs.org\n' > hosts
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=fixture \
    -keyout origin.key -out origin.csr 2>/dev/null
printf '%s\n' 'subjectAltName=DNS:github.com,DNS:api.github.com,DNS:api.anthropic.com,DNS:registry.npmjs.org' \
    'basicConstraints=critical,CA:FALSE' 'extendedKeyUsage=serverAuth' >origin.ext
openssl x509 -req -in origin.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 1 \
    -extfile origin.ext -out origin.crt 2>/dev/null
unshare --mount --propagation unchanged bash -euc '
    mount --make-rprivate /sys
    mount -t sysfs sysfs /sys
    mount --make-private /
    mount --bind "$PWD/hosts" /etc/hosts
    exec /opt/pw/bin/python -I -B -u "$1/check.py"
' bash "$here"
