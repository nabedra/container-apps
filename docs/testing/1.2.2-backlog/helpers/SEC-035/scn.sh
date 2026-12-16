#!/bin/bash
# Runs inside a machine container. One start of the daemon under observation.
#   scn.sh LABEL PRE [UMASK] [HOLD] [K] [MODE]
#     PRE:   none | stale | mode0666     the state of /run/nca before the start (MODE hand: always no directory at all)
#     UMASK: 0000 for a daemon with umask 0 (default: the umask of the unit, 0022)
#     HOLD:  none | chmod | bind   strace holds back, by 4 s, the third chmod (the socket's: "chmod" mode) or the K-th bind (the
#            Unix socket's: "bind" mode, held when it has returned) while ordinary users probe the socket three times
#     K:     index of the Unix socket's bind among the daemon's binds (read from the strace of the plain start of the same machine)
#     MODE:  unit (default; through a systemd drop-in, so the unit's RuntimeDirectory, user, umask and environment apply)
#            hand (the daemon started from this shell with the unit stopped and /run/nca missing: `nca daemon` under strace)
# 1. stops the daemon gracefully (SIGTERM to the daemon, not to strace); 2. makes the state PRE in /run/nca; 3. starts
# watchers (lstat sampler, inotify on /run/nca*); 4. starts the daemon under strace; 5. waits until the socket answers.
# Files: /root/s35/LABEL.* (strace, samp.jsonl, inot.txt, pre.txt, post.txt, window.txt, hand.out).
set -u
L=$1; PRE=$2; UM=${3:-}; HOLD=${4:-none}; K=${5:-}; MODE=${6:-unit}
W=/root/s35; D=/etc/systemd/system/nca.service.d
mkdir -p $W $D
stop_daemon() {
  pid=$(systemctl show nca -p MainPID --value)
  if [ -f $D/trace.conf ] && [ "$pid" != 0 ]; then
    child=$(pgrep -P "$pid" -x nca | head -1)
    [ -n "$child" ] && kill -TERM "$child"
    for i in $(seq 300); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
  fi
  hp=$(cat $W/hand.pid 2>/dev/null)
  if [ -n "$hp" ] && kill -0 "$hp" 2>/dev/null; then
    child=$(pgrep -P "$hp" -x nca | head -1)
    [ -n "$child" ] && kill -TERM "$child"
    for i in $(seq 300); do kill -0 "$hp" 2>/dev/null || break; sleep 0.2; done
  fi
  systemctl stop nca
  rm -f $D/trace.conf
  systemctl daemon-reload
}
echo "# $(date +%s.%N) stop"
stop_daemon
if [ "$MODE" = hand ]; then rm -rf /run/nca; fi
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
{ echo "# before start ($PRE, $MODE)"; stat -c '%U:%G %a %F %n' /run/nca /run/nca/nca.sock 2>&1; } > $W/$L.pre.txt
python3 $W/sampler.py $W/$L.samp.jsonl /run/nca /run/nca/nca.sock >/dev/null 2>&1 &
SP=$!
inotifywait -m -r -q --include '^/run/nca' -e create,delete,attrib,moved_to,moved_from,modify,close_write,delete_self \
  --timefmt %s --format '%T %e %w%f' -o $W/$L.inot.txt /run >/dev/null 2>&1 &
IP=$!
sleep 1
INJ=""
case $HOLD in
  chmod) INJ="-e inject=chmod:delay_enter=4s:when=3" ;;
  bind) INJ="-e inject=bind:delay_exit=4s:when=$K" ;;
esac
TRACE="/usr/bin/strace -f -ttt -y -s 300 $INJ -e trace=execve,bind,listen,chmod,fchmod,fchmodat,fchmodat2,chown,fchown,fchownat,lchown,umask,mkdir,mkdirat,unlink,unlinkat,rename,renameat,renameat2,link,linkat,symlink,symlinkat,mknod,mknodat -o $W/$L.strace /usr/local/bin/nca daemon"
if [ "$MODE" = hand ]; then
  echo "# $(date +%s.%N) start (by hand)"
  UMV=${UM:-0022}
  setsid nohup bash -c "umask $UMV; echo \$\$ > $W/hand.pid; exec $TRACE" </dev/null >$W/$L.hand.out 2>&1 &
  sleep 0.2
else
  {
    echo "[Service]"
    echo "Restart=no"
    [ -n "$UM" ] && echo "UMask=$UM"
    echo "ExecStart="
    echo "ExecStart=$TRACE"
  } > $D/trace.conf
  systemctl daemon-reload
  echo "# $(date +%s.%N) start"
  systemctl start nca
fi
if [ "$HOLD" != none ]; then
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
