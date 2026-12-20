#!/bin/sh
# SEC-205: the boot sweep of a new pod, started by the container command before the server (`sh /opt/boot.sh & exec python3 ...`),
# so its first instruction is the shell's, which runs at the container's StartedAt. /opt/boot.txt: one target per line,
# "tcp|udp IP PORT". Ten rounds (after 0, 5, 10, 20, 40, 80, 160, 320, 640 ms and 1.5 s from the first instruction) of one
# attempt per target, each attempt in its own process with a 1 s limit. One line per attempt in /tmp/boot.tsv:
# "ROUND PROTO IP PORT START END OUTCOME" with START and END taken from /proc/uptime (seconds, 10 ms steps), outcome ok
# (the answer line "R ..." came back), reset (connection refused), unreach, or none (nothing came back within 1 s).
# The first line is "start UPTIME": the uptime at the first command of this script.
[ -f /opt/boot.txt ] || exit 0
up() { cut -d' ' -f1 /proc/uptime; }
echo "start $(up)" >> /tmp/boot.tsv
probe() {
  s=$(up)
  if [ "$2" = tcp ]; then out=$(echo "GET /boot HTTP/1.0" | nc -w 1 "$3" "$4" 2>&1)
  else out=$(echo "boot-$1" | nc -u -w 1 "$3" "$4" 2>&1); fi
  e=$(up)
  case "$out" in
    *"R "*) o=ok ;;
    *efused*) o=reset ;;
    *"No route"*|*nreach*) o=unreach ;;
    *) o=none ;;
  esac
  echo "$1 $2 $3 $4 $s $e $o" >> /tmp/boot.tsv
}
r=0
for d in 0 0.005 0.005 0.01 0.02 0.04 0.08 0.16 0.32 0.86; do
  [ "$d" = 0 ] || sleep "$d"
  while read -r proto ip port; do probe "$r" "$proto" "$ip" "$port" & done < /opt/boot.txt
  r=$((r + 1))
done
wait
echo "done $(up)" >> /tmp/boot.tsv
