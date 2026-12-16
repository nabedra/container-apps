#!/bin/bash
# Back to the unit as installed: graceful stop of the traced daemon, drop-in removed, normal start.
set -u
W=/root/s35; D=/etc/systemd/system/nca.service.d
pid=$(systemctl show nca -p MainPID --value)
if [ -f $D/trace.conf ] && [ "$pid" != 0 ]; then
  child=$(pgrep -P "$pid" -x nca | head -1)
  [ -n "$child" ] && kill -TERM "$child"
  for i in $(seq 300); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
fi
systemctl stop nca
rm -f $D/trace.conf; rmdir $D 2>/dev/null
systemctl daemon-reload
systemctl start nca
for i in $(seq 240); do nca --json status >/dev/null 2>&1 && break; sleep 0.5; done
echo "# normal unit again: $(systemctl show nca -p ExecStart | cut -c1-120)"
