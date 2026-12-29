#!/bin/bash
set -euo pipefail
here=$(realpath "$(dirname "$0")")
ip link set lo up
ip addr add 10.90.23.1/32 dev lo
ip addr add 10.90.24.1/32 dev lo
ip netns add vbox001
ip netns del vbox001
[[ $(findmnt -no PROPAGATION /run/netns) == shared ]]
cd work
umask 077
export PATH="$PWD/bin:/usr/bin:/bin" SSL_CERT_FILE="$PWD/ca.crt"
! command -v mkfs.xfs
# The controller sees its private bridge. systemd sees /run/netns from the outer mount namespace.
unshare --mount --propagation unchanged bash -euc '
    mount --make-rprivate /sys
    mount -t sysfs sysfs /sys
    exec python3 -I -B -u "$1/check.py"
' bash "$here"
