#!/usr/bin/env bash
# The recommended units, with the stand-in for the ingress. Root, a host with systemd.
#   final.sh OUT TOY
# x.socket holds the ports. x@N.service is one process. x.service is the switch: started again, it starts process
# N+1, waits until it serves and tells the others to finish.
set -uo pipefail
out=$1 toy=$2 n=nca-128c-x
mkdir -p "$out"
exec > >(tee "$out/final.log") 2>&1
step() { echo "== $(date +%T.%3N) $*"; }
units=/run/systemd/system
cleanup() {
  systemctl stop $n.service "$n@*" $n.socket $n-pod 2>/dev/null
  rm -f $units/$n.service $units/$n@.service $units/$n.socket; systemctl daemon-reload; systemctl reset-failed "$n*" 2>/dev/null
  rm -rf /run/$n /run/$n.next /var/lib/private/$n /var/lib/$n /usr/local/bin/$n-toy /usr/local/bin/$n-switch
}
cleanup; trap cleanup EXIT
install -m 755 "$toy" /usr/local/bin/$n-toy
systemd-run -q --unit=$n-pod /usr/local/bin/$n-toy pod 127.0.0.1:18090
cat >/usr/local/bin/$n-switch <<E
#!/bin/bash
# What \`nca ingress --switch\` will do, as root.
set -e
exec 9>/run/$n.next; flock 9
now=\$(cat /run/$n/serving 2>/dev/null || echo 0); next=\$((now + 1))
if ! systemctl start $n@\$next; then systemctl stop $n@\$next; exit 1; fi
echo \$next >/run/$n/.serving; mv /run/$n/.serving /run/$n/serving
for s in /run/$n/*.sock; do
  [ "\$s" = "/run/$n/\$next.sock" ] || curl -s --max-time 5 --unix-socket "\$s" http://x/drain >/dev/null || rm -f "\$s"
done
E
chmod 755 /usr/local/bin/$n-switch
cat >$units/$n.socket <<E
[Socket]
ListenStream=18480
ListenStream=18443
BindIPv6Only=both
ReusePort=yes
Backlog=65535
NoDelay=yes
Service=$n.service
[Install]
WantedBy=sockets.target
E
cat >$units/$n.service <<E
[Unit]
Wants=$n.socket
After=$n.socket
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/$n-switch
[Install]
WantedBy=multi-user.target
E
cat >$units/$n@.service <<E
[Unit]
Requires=$n.socket
After=$n.socket
StartLimitIntervalSec=0
[Service]
Type=notify
Sockets=$n.socket
# A process that was told to finish and died is not started again.
ExecStart=/bin/sh -c 's=\$\$(cat /run/$n/serving 2>/dev/null || echo 0); [ %i -ge "\$\$s" ] || { systemd-notify --ready; exit 0; }; exec /usr/local/bin/$n-toy ingress %i /run/$n/%i.sock'
NotifyAccess=all
Restart=on-failure
RestartSec=100ms
TimeoutStartSec=30
TimeoutStopSec=10
User=$n
DynamicUser=yes
RuntimeDirectory=$n
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
StateDirectory=$n
StateDirectoryMode=0700
CapabilityBoundingSet=
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
PrivateTmp=yes
ProtectClock=yes
ProtectHostname=yes
ProtectKernelLogs=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectProc=invisible
ProcSubset=pid
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallFilter=~@privileged @resources
SystemCallArchitectures=native
InaccessiblePaths=-/etc/nca -/var/lib/nca -/run/nca -/run/docker.sock -/var/lib/docker
LimitNOFILE=1048576
E
systemctl daemon-reload
load() { python3 /run/$n.load.py "$1" & loading=$!; sleep 1; }
state() { systemctl list-units --all --no-legend --plain "$n@*" $n.service $n.socket | awk '{print "  ", $1, $3, $4}'; }
sed -n "/^cat >\/run\/\$n\/load.py/,/^E\$/p" "$(dirname "$0")/units.sh" | sed '1d;$d' >/run/$n.load.py
step "1. start"; systemctl start $n.socket $n; state
p=$(systemctl show -P MainPID $n@1); grep -E '^(Uid|CapEff|CapBnd):' /proc/$p/status | xargs; ls -ld /run/$n /var/lib/private/$n; ls /run/$n
systemd-analyze security $n@1 --no-pager | tail -1
step "2. a person types systemctl restart $n, twice, with a connection that stays"
load 8; systemctl restart $n; sleep 1.5; systemctl restart $n; sleep 0.5; state; wait $loading
step "3. kill -9 of the one that serves (3 times) and of one that finishes"
load 8; systemctl restart $n; sleep 0.5; s=$(cat /run/$n/serving)
for _ in 1 2 3; do systemctl kill -s KILL --kill-whom=main $n@$s; sleep 0.7; done
systemctl kill -s KILL --kill-whom=main $n@$((s - 1)); sleep 0.7; state; wait $loading
step "4. the new version does not come up"
mv /usr/local/bin/$n-toy /usr/local/bin/$n-toy.good; printf '#!/bin/sh\nexit 3\n' >/usr/local/bin/$n-toy; chmod 755 /usr/local/bin/$n-toy
load 5; timeout 60 systemctl restart $n; echo "   the switch answered $?"; wait $loading; state
mv /usr/local/bin/$n-toy.good /usr/local/bin/$n-toy
load 3; systemctl restart $n; echo "   the next one answered $?"; wait $loading
step "5. every process is stopped and a connection comes"
systemctl stop $n "$n@*"; load 3; wait $loading; state
rm -f /run/$n.load.py
step done
