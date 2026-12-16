#!/bin/sh
# SEC-019 retry stage: fails the next N applications of the policy table (`nft -f -` whose text has the line
# `table inet nca`), without applying them; everything else goes to the real nft. Logs every call.
LOG=/tmp/nftwrap.log
now=$(date +%s.%N)
if [ "$1" = "-f" ] && [ "$2" = "-" ]; then
  cat > /tmp/nftwrap.in.$$
  if grep -qx 'table inet nca' /tmp/nftwrap.in.$$; then kind=policy; else kind=other; fi
  n=0; [ -f /run/sec019-fail ] && n=$(cat /run/sec019-fail)
  if [ "$kind" = policy ] && [ "$n" -gt 0 ]; then
    echo $((n-1)) > /run/sec019-fail
    echo "$now $kind FAIL" >> $LOG
    echo "Error: injected failure (SEC-019 test)" >&2
    rm -f /tmp/nftwrap.in.$$
    exit 1
  fi
  echo "$now $kind PASS" >> $LOG
  /usr/sbin/nft -f - < /tmp/nftwrap.in.$$
  rc=$?
  rm -f /tmp/nftwrap.in.$$
  exit $rc
fi
exec /usr/sbin/nft "$@"
