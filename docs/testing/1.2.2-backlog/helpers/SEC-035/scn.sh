#!/bin/bash
# Runs inside a machine container. One start of the daemon under observation.
#   scn.sh LABEL PRE [UMASK] [WIDEN]   PRE: none | stale | mode0666   UMASK: 0000 for a daemon with umask 0
#   WIDEN=1: strace delays the chmod of the socket by 4 s, and ordinary users try to connect while the socket exists
# 1. stops the daemon gracefully (SIGTERM to the daemon, not to strace); 2. makes the state PRE in /run/nca;
# 3. starts watchers (lstat sampler, inotify on /run/nca*); 4. starts the daemon under strace through a systemd
# drop-in (the unit's own RuntimeDirectory, user, umask and environment apply); 5. waits until the socket answers.
# Files: /root/s35/LABEL.* (strace, samp.jsonl, inot.txt, pre.txt, post.txt).
set -u
L=$1; PRE=$2; UM=${3:-}; WIDEN=${4:-}
W=/root/s35; D=/etc/systemd/system/nca.service.d
mkdir -p $W $D
stop_daemon() {
  pid=$(systemctl show nca -p MainPID --value)
  if [ -f $D/trace.conf ] && [ "$pid" != 0 ]; then
    child=$(pgrep -P "$pid" -x nca | head -1)
    [ -n "$child" ] && kill -TERM "$child"
    for i in $(seq 300); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
  fi
  systemctl stop nca
  rm -f $D/trace.conf
  systemctl daemon-reload
}
echo "# $(date +%s.%N) stop"
stop_daemon
{
  echo "# after stop"; ls -la /run/nca 2>&1; stat -c '%U:%G %a %F %n' /run/nca /run/nca/nca.sock 2>&1
} > $W/$L.stopped.txt
case $PRE in
  stale|mode0666)
    mkdir -p /run/nca
    if [ "$PRE" = stale ]; then chmod 0700 /run/nca; else chmod 0755 /run/nca; fi
    python3 - <<'PY'
import socket
s = socket.socket(socket.AF_UNIX); s.bind("/run/nca/nca.sock"); s.close()
PY
    [ "$PRE" = mode0666 ] && chmod 0666 /run/nca/nca.sock
    ;;
esac
{ echo "# before start ($PRE)"; stat -c '%U:%G %a %F %n' /run/nca /run/nca/nca.sock 2>&1; } > $W/$L.pre.txt
python3 $W/sampler.py $W/$L.samp.jsonl /run/nca /run/nca/nca.sock >/dev/null 2>&1 &
SP=$!
inotifywait -m -r -q --include '^/run/nca' -e create,delete,attrib,moved_to,moved_from,modify,close_write,delete_self \
  --timefmt %s --format '%T %e %w%f' -o $W/$L.inot.txt /run >/dev/null 2>&1 &
IP=$!
sleep 1
INJ=""; [ -n "$WIDEN" ] && INJ="-e inject=chmod:delay_enter=4s:when=3"
{
  echo "[Service]"
  echo "Restart=no"
  [ -n "$UM" ] && echo "UMask=$UM"
  echo "ExecStart="
  echo "ExecStart=/usr/bin/strace -f -ttt -y -s 300 $INJ -e trace=execve,bind,listen,chmod,fchmod,fchmodat,fchmodat2,chown,fchown,fchownat,lchown,umask,mkdir,mkdirat,unlink,unlinkat,rename,renameat,renameat2,link,linkat,symlink,symlinkat,mknod,mknodat -o $W/$L.strace /usr/local/bin/nca daemon"
} > $D/trace.conf
systemctl daemon-reload
echo "# $(date +%s.%N) start"
systemctl start nca
if [ -n "$WIDEN" ]; then
  w=$W/$L.window.txt; : > $w
  for i in $(seq 1000); do [ -S /run/nca/nca.sock ] && break; sleep 0.005; done
  for k in 1 2 3; do
    echo "# $(date +%s.%N) stat: $(stat -c '%a %U:%G %F' /run/nca /run/nca/nca.sock 2>&1 | tr '\n' ' ')" >> $w
    for u in s35user s35dock; do
      echo "# $u: $(runuser -u $u -- python3 -c "import socket;s=socket.socket(socket.AF_UNIX);s.settimeout(3);s.connect('/run/nca/nca.sock');print('CONNECTED')" 2>&1 | tail -1)" >> $w
    done
    sleep 0.3
  done
fi
ok=0
for i in $(seq 240); do
  if nca --json status >/dev/null 2>&1; then ok=1; break; fi
  sleep 0.5
done
echo "# $(date +%s.%N) socket answers: $ok"
sleep 2
kill $SP $IP 2>/dev/null
sleep 0.5
{
  echo "# after start"; stat -c '%U:%G %a %F %n' /run/nca /run/nca/nca.sock 2>&1
  echo "# ls -la /run/nca"; ls -la /run/nca 2>&1
  echo "# unit"; systemctl show nca -p MainPID -p ExecStart -p UMask -p RuntimeDirectoryMode | cut -c1-300
  pid=$(pgrep -x -f '/usr/local/bin/nca daemon' | head -1)
  echo "# daemon pid $pid"; grep -i '^Umask' /proc/$pid/status; grep -E '^(Uid|Gid)' /proc/$pid/status
  echo "# listening sockets"; ss -xlnp 2>/dev/null | grep nca.sock
} > $W/$L.post.txt
echo "# done answers=$ok"
