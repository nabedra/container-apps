#!/bin/sh
# The program of every attempt of job "lg". Attempt 1 writes lines prefixed A and exits 1,
# attempt 2 writes lines prefixed B and exits 0.
# Which attempt it is comes from the product and not from the declaration: the machine names the
# container's hostname after the attempt, "<job>.<run>-<attempt>" (daemon/src/machine/reconciler.rs
# `hostname: fit_name(&rec.instance.name(), ...)`), so "lg.r-0123456789abcdef-2" is attempt 2.
case "$(hostname)" in
  *-1) P=A; rc=1 ;;
  *-2) P=B; rc=0 ;;
  *) echo "unexpected hostname $(hostname)" >&2; exit 3 ;;
esac
k=1
while [ "$k" -le 2000 ]; do
  printf '%s out %04d\n' "$P" "$k"
  if [ $((k % 200)) -eq 0 ]; then printf '%s err %02d\n' "$P" $((k / 200)) >&2; fi
  if [ $((k % 10)) -eq 0 ]; then usleep 50000; fi
  k=$((k + 1))
done
# attempt 1 stays alive for 8 s after its last line, so it can be read while it is the latest attempt
[ "$rc" = 1 ] && sleep 8
exit $rc
