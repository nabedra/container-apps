#!/usr/bin/env bash
# Two ingress processes under systemd: which arrangement keeps the ports open. Root, a host with systemd.
#   units.sh OUT TOY
# A: one socket unit, and each process a service of its own that shares it (`Sockets=`).
# B: one service; the old process starts the new one and names it with MAINPID.
set -uo pipefail
out=$1 toy=$2 n=nca-128c
mkdir -p "$out"
exec > >(tee "$out/units.log") 2>&1
step() { echo "== $(date +%T.%3N) $*"; }
units=/run/systemd/system
cleanup() {
  systemctl stop "$n-i@*" $n-i.socket $n-b.service $n-pod.service 2>/dev/null
  systemctl kill -s KILL $n-b.service 2>/dev/null
  rm -f $units/$n-i@.service $units/$n-i.socket $units/$n-b.service; systemctl daemon-reload
  systemctl reset-failed 2>/dev/null
  rm -rf /run/$n
}
trap cleanup EXIT
install -m 755 "$toy" /usr/local/bin/$n-toy
systemctl --version | head -1
mkdir -p /run/$n; chmod 777 /run/$n
systemd-run -q --unit=$n-pod /usr/local/bin/$n-toy pod 127.0.0.1:18090
cat >$units/$n-i.socket <<E
[Socket]
ListenStream=18480
ListenStream=18443
BindIPv6Only=both
ReusePort=yes
Backlog=65535
NoDelay=yes
Service=$n-i@first.service
E
cat >$units/$n-i@.service <<E
[Unit]
Requires=$n-i.socket
After=$n-i.socket
StartLimitIntervalSec=0
[Service]
Type=notify
Sockets=$n-i.socket
ExecStart=/usr/local/bin/$n-toy ingress %i /run/$n/%i.sock
Restart=on-failure
RestartSec=100ms
TimeoutStopSec=10
DynamicUser=yes
CapabilityBoundingSet=
AmbientCapabilities=
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectProc=invisible
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallArchitectures=native
ReadWritePaths=/run/$n
UMask=0000
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
Alias=$n-i.service
E
systemctl daemon-reload

# 300 new connections a second to :18480, and one that stays open the whole time.
cat >/run/$n/load.py <<'E'
import resource; resource.setrlimit(resource.RLIMIT_NOFILE, (60000, 60000))
import collections, http.client, socket, sys, threading, time
seconds, got, errors, slow = float(sys.argv[1]), collections.Counter(), [], 0
def one(at):
    global slow
    t = time.time()
    try:
        c = http.client.HTTPConnection("127.0.0.1", 18480, timeout=15)
        c.request("POST", "/", body=b"x", headers={"Connection": "close"})
        r = c.getresponse(); r.read(); got[f"{r.status} {r.getheader('X-Served-By')}"] += 1; c.close()
    except Exception as e:
        errors.append(f"{at:.2f}: {e!r}")
    slow = max(slow, time.time() - t)
def stay():
    s = socket.create_connection(("127.0.0.1", 18480)); began = time.time()
    s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
    head = s.recv(4096); who = head.split(b"X-Served-By: ")[1].split(b"\r\n")[0].decode() if b"X-Served-By" in head else head[:60]
    s.settimeout(15)
    while time.time() < began + seconds:
        try:
            s.sendall(b"ping")
            if s.recv(16) != b"ping": raise OSError("closed")
        except OSError as e:
            print(f"   the open connection to {who} was cut after {time.time() - began:.1f} s: {e}"); return
        time.sleep(0.1)
    print(f"   the open connection to {who} lived the whole time")
began, ts = time.time(), [threading.Thread(target=stay)]
ts[0].start()
i = 0
while (at := i / 300) < seconds:
    time.sleep(max(0, began + at - time.time())); t = threading.Thread(target=one, args=(at,)); t.start(); ts.append(t); i += 1
for t in ts: t.join()
print(f"   {i} new connections: {dict(got)}, {len(errors)} failed, slowest {slow * 1000:.0f} ms", *errors[:3])
E
load() { python3 /run/$n/load.py "$1" & loading=$!; sleep 1; }
ask() { curl -s --unix-socket "/run/$n/$1.sock" "http://x/$2"; }
state() { systemctl list-units --all --no-legend --plain "$n-i@*" $n-i.socket | awk '{print "  ", $1, $3, $4}'; }

step "A1. the first starts, with systemd's sockets, without root or a capability"
systemctl start $n-i@first; state; ss -ltnpH "sport = :18480"
grep -E '^(Uid|CapEff|NoNewPrivs|Seccomp):' /proc/"$(systemctl show -P MainPID $n-i@first)"/status | xargs
step "A2. an update: the second starts beside it, then the first is told to finish"
load 6; systemctl start $n-i@second; ask first drain; sleep 2; state; wait $loading
step "A3. kill -9 of the second while the first finishes; the first has an open connection"
systemctl start $n-i@third; python3 /run/$n/load.py 7 & holding=$!; sleep 1.5
systemctl start $n-i@fourth; ask second drain; ask third drain; sleep 0.5
echo "   killed $(systemctl show -P MainPID $n-i@fourth)"; systemctl kill -s KILL --kill-whom=main $n-i@fourth; wait $holding; state
step "A4. kill -9 again and again: 5 times in 3 s"
load 6; for _ in 1 2 3 4 5; do systemctl kill -s KILL --kill-whom=main $n-i@fourth; sleep 0.6; done; wait $loading
step "A5. a person types systemctl restart"
load 6; systemctl restart $n-i@fourth; echo "   restart took until $(date +%T.%3N)"; wait $loading
step "A6. a new version that never becomes ready"
mkdir -p $units/$n-i@bad.service.d; printf '[Service]\nExecStart=\nExecStart=/bin/false\nRestart=no\n' >$units/$n-i@bad.service.d/x.conf; systemctl daemon-reload
load 3; systemctl start $n-i@bad; wait $loading; rm -r $units/$n-i@bad.service.d; systemctl daemon-reload
step "A7. stop of the last service: who answers?"
load 4; systemctl stop $n-i@fourth; sleep 0.5; state; wait $loading; state
step "A8. daemon-reexec of systemd itself"
load 4; systemctl daemon-reexec; wait $loading
step "A8b. the name without a number follows the process that serves"
systemctl enable -q --runtime $n-i@first; load 6
systemctl start $n-i@sixth; systemctl disable -q --runtime $n-i@first; systemctl enable -q --runtime $n-i@sixth
sed -i "s/^Service=.*/Service=$n-i@sixth.service/" $units/$n-i.socket; systemctl daemon-reload
ask first drain; sleep 0.5; echo "   $n-i is $(systemctl show -P Id $n-i), first $(systemctl is-active $n-i@first)"
systemctl restart $n-i; echo "   after systemctl restart $n-i: first $(systemctl is-active $n-i@first), sixth $(systemctl is-active $n-i@sixth)"
wait $loading; systemctl disable -q --runtime $n-i@sixth
step "A9. memory and processes are counted for each"
systemctl show -P MemoryCurrent -P TasksCurrent $n-i@first
systemctl stop "$n-i@*" $n-i.socket; state

step "B. one service, the old process starts the new one"
cat >/run/$n/b.py <<'E'
import os, signal, socket, sys, threading, time
def notify(text):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); s.sendto(text.encode(), os.environ["NOTIFY_SOCKET"]); s.close()
name = sys.argv[1]; l = socket.socket(fileno=int(os.environ.get("FD", 3))); os.set_inheritable(l.fileno(), True)
taking = True
def serve(c):
    try:
        while (d := c.recv(4096)):
            up = b"Upgrade" in d
            c.sendall(b"HTTP/1.1 " + (b"101 S" if up else b"200 OK\r\nContent-Length: 0") + b"\r\nX-Served-By: " + name.encode() + b"\r\n\r\n")
            while up and (d := c.recv(4096)): c.sendall(d)
            if b"close" in d: break
    except OSError: pass
    c.close()
def replace(*_):
    global taking
    env = dict(os.environ, FD=str(l.fileno()))
    # Through a shell that ends at once: the new one is then a child of systemd, which sees its end.
    pid = os.posix_spawn("/bin/sh", ["sh", "-c", '"$0" "$@" &', sys.executable, __file__, name + "+"], env)
    os.waitpid(pid, 0); time.sleep(0.5); taking = False
signal.signal(signal.SIGUSR1, lambda *_: threading.Thread(target=replace).start())
notify(f"READY=1\nMAINPID={os.getpid()}")
l.settimeout(0.2)
while taking:
    try: c, _ = l.accept()
    except TimeoutError: continue
    c.settimeout(None); threading.Thread(target=serve, args=(c,), daemon=True).start()
time.sleep(3600)
E
cat >$units/$n-b.service <<E
[Unit]
StartLimitIntervalSec=0
[Service]
Type=notify
NotifyAccess=all
Sockets=$n-i.socket
ExecStart=/usr/bin/python3 /run/$n/b.py one
Restart=always
RestartSec=100ms
KillMode=${KILLMODE:-control-group}
TimeoutStopSec=5
E
sed -i "s/^ListenStream=18443$//; s/^Service=.*/Service=$n-b.service/" $units/$n-i.socket
for mode in control-group process; do
  sed -i "s/^KillMode=.*/KillMode=$mode/" $units/$n-b.service; systemctl daemon-reload
  systemctl start $n-i.socket $n-b.service
  step "B, KillMode=$mode: the old hands over, then the new one is killed with -9"
  load 8; old=$(systemctl show -P MainPID $n-b); kill -USR1 "$old"; sleep 1.5
  echo "   main process $old -> $(systemctl show -P MainPID $n-b)"
  systemctl kill -s KILL --kill-whom=main $n-b; sleep 1
  echo "   after the kill: main $(systemctl show -P MainPID $n-b), the old one $(kill -0 "$old" 2>/dev/null && echo lives || echo is gone)"; wait $loading
  step "B, KillMode=$mode: then a person types systemctl restart"
  load 4; systemctl restart $n-b; echo "   the old one $(kill -0 "$old" 2>/dev/null && echo lives || echo is gone), processes left: $(systemctl show -P TasksCurrent $n-b)"; wait $loading
  systemctl kill -s KILL $n-b; systemctl stop $n-b.service $n-i.socket
done
step done
