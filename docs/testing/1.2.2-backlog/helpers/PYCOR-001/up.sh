#!/usr/bin/env bash
# PYCOR-001: the cluster of the check with the daemon of every machine logging at debug level.
# `live prepare` makes the machine containers; before `live enroll` (whose `nca install` starts the daemon) each machine gets a
# systemd drop-in for nca.service with NCA_LOG=debug (the daemon reads it in cli/mod.rs `init_tracing`; the fixture has no
# other way to set the daemon's environment) and LogRateLimitIntervalSec=0 (so that journald drops none of the debug lines).
# Usage: LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_CLONE=... NCA_BIN=... bash up.sh LOG_DIR
set -eu
LOGDIR=${1:?usage: up.sh LOG_DIR}
mkdir -p "$LOGDIR"
~/nca123/bin/live prepare >"$LOGDIR/prepare.log" 2>&1 || { tail -5 "$LOGDIR/prepare.log"; echo "prepare failed" >&2; exit 2; }
for m in m1 m2 m3 m4; do
    docker exec -i "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/systemd/system/nca.service.d && cat >/etc/systemd/system/nca.service.d/debug.conf' <<'EOF'
[Service]
Environment=NCA_LOG=debug
LogRateLimitIntervalSec=0
EOF
done
~/nca123/bin/live enroll >"$LOGDIR/enroll.log" 2>&1 || { tail -5 "$LOGDIR/enroll.log"; echo "enroll failed" >&2; exit 2; }
for m in m1 m2 m3 m4; do
    printf '%s: %s\n' "$m" "$(docker exec "$LIVE_PREFIX-$m" systemctl show nca -p Environment -p LogRateLimitIntervalUSec | tr '\n' ' ')"
done
