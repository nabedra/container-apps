#!/bin/sh
# Written by nca, which has Docker run its pods through it. Docker's runtime makes a container
# (`create`) and runs its program (`start`) in two steps: a pod gets its network between them, so
# nothing it sends can come before its guard. Everything else goes to the runtime as it is.
PATH=$PATH:/usr/sbin:/usr/bin:/sbin:/bin
bundle='' log=/dev/null pidfile='' root='' last='' ends=''
for arg; do
    case $last in
    --bundle) bundle=$arg ;;
    --log) log=$arg ;;
    --pid-file) pidfile=$arg ;;
    --root) root=$arg ;;
    *) [ "$arg" != delete ] || ends=1 ;;
    esac
    last=$arg
done
# On disk and not in the bundle, which is in memory: the pod can write to them.
files=@PODS@/$last
if [ -n "$ends" ]; then
    @RUNTIME@ "$@" && rm -rf "$files"
    exit
fi
[ -n "$bundle" ] || exec @RUNTIME@ "$@"
net=$(sed -n 's/.*"@ANNOTATION@":"\([^"]*\)".*/\1/p' "$bundle/config.json")
[ -n "$net" ] || exec @RUNTIME@ "$@"
read -r device address gateway mac fingerprint host <<E
$net
E

# Docker shows the caller the error it finds in the log.
fail() {
    [ -z "$pid" ] || @RUNTIME@ ${root:+--root "$root"} delete --force "$last"
    rm -rf "$files"
    printf '{"level":"error","msg":"@FAILED@ %s: %s"}\n' "$1" "$(tr '"\\\n\t' "'/  " <"$bundle/error")" >>"$log"
    exit 1
}

# What Docker writes for a container on one of its networks, but the pod asks nca's resolver itself.
files() (
    umask 022
    mkdir -p "$files" && echo "$host" >"$files/hostname" || exit
    printf '127.0.0.1\tlocalhost\n%s\t%s\n' "${address%/*}" "$host" >"$files/hosts" || exit
    {
        echo "nameserver $gateway"
        while read -r word rest; do
            case $word in search | options) echo "$word $rest" ;; esac
        done </etc/resolv.conf
        echo 'options ndots:0'
    } >"$files/resolv.conf" || exit
    for file in hostname hosts resolv.conf; do
        # At the end of the mounts, and not over one of the user's or of Docker's.
        printf '/"destination":"\\/etc\\/%s"/!s|],"annotations":{|,{"destination":"/etc/%s","type":"bind","source":"%s","options":["rbind","rprivate"]}&|\n' \
            "$file" "$file" "$files/$file"
    done >"$bundle/edit"
    # `grep` copies the one line the file is, and fails where there was no such end.
    sed -f "$bundle/edit" "$bundle/config.json" >"$bundle/edited" &&
        grep '\],"annotations":{' "$bundle/edited" >"$bundle/config.json"
)
pid=''
files 2>"$bundle/error" || fail 'cannot write its hosts and resolv.conf'

@RUNTIME@ "$@" || {
    code=$?
    rm -rf "$files"
    exit $code
}
# The runtime gave the container our output: from here on it is the pod's.
exec </dev/null >/dev/null 2>"$bundle/error"
read -r pid <"$pidfile" || [ -n "$pid" ] || fail 'has no process'

# Left by an earlier start: the kernel removes an ended container's interface a moment later.
[ ! -e "/sys/class/net/$device" ] || ip link del "$device" || :
ip -batch - <<E || fail 'cannot get an interface'
link add $device mtu @MTU@ type veth peer name eth0 mtu @MTU@ address $mac netns $pid
link set $device master @BRIDGE@ up
E
# The three that take a while, each on its own part of the kernel's state, at the same time.
guard() {
    read -r index <"/sys/class/net/$device/ifindex" && nft -f - <<E
@GUARD@
E
}
# The resolver Docker gives a container: some programs have its address in their settings.
resolver() {
    nsenter --net="/proc/$pid/ns/net" nft -f - <<E
table ip nca_dns {
    # What lets the answers in would let the pod's neighbours at its localhost.
    chain in {
        type filter hook prerouting priority raw;
        iifname eth0 ip daddr 127.0.0.0/8 drop
    }
    chain out {
        type nat hook output priority -100;
        ip daddr 127.0.0.11 meta l4proto { tcp, udp } th dport 53 dnat to $gateway
    }
    chain post {
        type nat hook postrouting priority 100;
        ip saddr 127.0.0.0/8 ip daddr $gateway masquerade
    }
}
E
}
guard &
guard=$!
resolver &
resolver=$!
nsenter --net="/proc/$pid/ns/net" /bin/sh <<E || fail 'cannot get an address'
echo 1 >/proc/sys/net/ipv6/conf/eth0/disable_ipv6
echo 1 >/proc/sys/net/ipv4/conf/eth0/route_localnet
echo 1 >/proc/sys/net/ipv4/conf/eth0/arp_notify
exec ip -batch - <<F
link set lo up
addr add $address brd + dev eth0
link set eth0 up
route add default via $gateway
F
E
wait $guard || fail 'cannot be bound to its address'
wait $resolver || fail 'cannot get a resolver'
