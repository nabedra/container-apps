#!/bin/sh
# SEC-205: the boot sweep of a new pod, second version (used by `check.py boot`): the same as boot.sh, with no process started to read
# the clock (the shell's own `read` of /proc/uptime), fewer targets, and the exit status of nc kept. busybox nc prints nothing when a
# connection is refused, so a TCP attempt that fails (status not 0) within 0.95 s is "refused" (a reset or an ICMP error; this script
# cannot tell which: the matrix probes do), one that fails later is "none". Rounds at 0, 5, 10, 20, 40, 80, 160, 320 and 640 ms.
# Line in /tmp/boot.tsv: "ROUND PROTO IP PORT START END OUTCOME STATUS" (uptime seconds); first line "start UPTIME".
[ -f /opt/boot.txt ] || exit 0
read -r U0 _ < /proc/uptime
echo "start $U0" >> /tmp/boot.tsv
probe() {
  read -r s _ < /proc/uptime
  if [ "$2" = tcp ]; then out=$(echo "GET /boot HTTP/1.0" | nc -w 1 "$3" "$4" 2>&1); rc=$?
  else out=$(echo "boot-$1" | nc -u -w 1 "$3" "$4" 2>&1); rc=$?; fi
  read -r e _ < /proc/uptime
  case "$out" in
    *"R "*) o=ok ;;
    *) if [ "$rc" != 0 ] && [ "$2" = tcp ]; then o=failed; else o=none; fi ;;
  esac
  echo "$1 $2 $3 $4 $s $e $o $rc" >> /tmp/boot.tsv
}
r=0
for d in 0 0.005 0.005 0.01 0.02 0.04 0.08 0.16 0.32; do
  [ "$d" = 0 ] || sleep "$d"
  while read -r proto ip port; do probe "$r" "$proto" "$ip" "$port" & done < /opt/boot.txt
  r=$((r + 1))
done
wait
read -r D _ < /proc/uptime
echo "done $D" >> /tmp/boot.tsv
