#!/bin/bash
# Called in the check's private network. Do not mount the worker's XFS
# filesystem in a private mount namespace: WSL systemd must see it too.
set -euo pipefail
case=$1
home=$2
export PATH="$PWD/bin:/usr/sbin:/usr/bin:/sbin:/bin"
case "$case" in
    xfs) export PATH=/usr/sbin:/usr/bin; ! command -v mkfs.xfs; command -v mkfs.ext4 ;;
    ext4) export PATH="$PWD/bin:/usr/bin"; ! command -v mkfs.ext4; command -v mkfs.xfs ;;
    kernel)
        echo 6.7.12 > "$home/osrelease"
        mount --bind "$home/osrelease" /proc/sys/kernel/osrelease
        grep -qx 6.7.12 /proc/sys/kernel/osrelease ;;
    kvm)
        mount --bind /proc/version /dev/kvm
        mount -o remount,bind,ro /dev/kvm
        if (exec 3<>/dev/kvm); then exit 1; fi ;;
    arch)
        # Substitute only the raw x86_64 string passed into architecture(&str)
        # by this x86_64 Linux debug binary. Never override a capability result.
        symbol=$(nm ./host | awk '/5facts12architecture17h/{print $3}')
        test -n "$symbol"
        echo "break *'$symbol'" >"$home/arch.gdb"
        cat >>"$home/arch.gdb" <<'GDB'
commands
silent
if $rdx == 6 && *(unsigned int*)$rsi == 0x5f363878 && *(unsigned short*)($rsi + 4) == 0x3436
    set $rsi = (void*)&VBOX017_ARM
    set $rdx = 7
end
continue
end
run
GDB
        export DEBUGINFOD_URLS=""
        exec gdb -nx --batch --return-child-result -ex "set language c" -x "$home/arch.gdb" --args ./host "$home" controller ;;
    join|cpu|memory|disk) exec taskset -c "$CPUS" ./host "$home" "$case" ;;
    *) exit 2 ;;
esac
exec ./host "$home" controller
