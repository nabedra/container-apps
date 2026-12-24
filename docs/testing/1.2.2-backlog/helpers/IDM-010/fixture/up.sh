#!/usr/bin/env bash
# IDM-010: a fresh cluster of five Docker machines. m1 to m3 are the voters and run VOTER_BIN; m4 and m5 join as
# workers (they never vote), run the pods and run WORKER_BIN. The voters log at debug level into
# /var/log/nca-voter.log, of which only warnings, errors and the leader's line for a forwarded write are kept.
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. VOTER_BIN=.. WORKER_BIN=.. bash up.sh LOG_FILE
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=$VOTER_BIN LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2 m3 m4 m5)

ready() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=5 or any(m["state"]!="active" for m in i) or sum(m["raft_role"] in ("leader","follower") for m in i)!=3)'
}

voter_log() {
    mx "$1" mkdir -p /etc/systemd/system/nca.service.d || return 1
    mx "$1" sh -c 'cat > /etc/systemd/system/nca.service.d/voterlog.conf' <<'EOF'
[Service]
Environment=NCA_LOG=debug NO_COLOR=1
# only the daemon is signalled at a stop, so grep reads the daemon's last lines and ends at end of file
KillMode=process
ExecStart=
ExecStart=/bin/bash -c 'exec /usr/local/bin/nca daemon 2> >(exec grep --line-buffered -a -E "another controller forwarded|WARN|ERROR" >>/var/log/nca-voter.log)'
EOF
    mx "$1" systemctl daemon-reload && mx "$1" systemctl restart nca
}

echo "commit $(git rev-parse HEAD); $(uptime)" >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
umask 077
install -m 700 "$VOTER_BIN" "$WORK/nca"
install -m 700 "$WORKER_BIN" "$WORK/nca.worker"
for machine in "${MACHINES[@]}"; do
    case $machine in
    m4 | m5) bin=$WORK/nca.worker ;;
    *) bin=$WORK/nca ;;
    esac
    docker cp "$bin" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    case $machine in
    m1 | m2 | m3) voter_log "$machine" || { echo "voter log drop-in failed on $machine" >>"$OUTLOG"; exit 2; } ;;
    esac
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    echo "$machine $(mx "$machine" sha256sum /usr/local/bin/nca | cut -d' ' -f1)" >>"$OUTLOG"
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller >>"$OUTLOG" 2>&1 || { echo "join of m2 failed" >>"$OUTLOG"; exit 2; }
join_machine m3 m1 controller >>"$OUTLOG" 2>&1 || { echo "join of m3 failed" >>"$OUTLOG"; exit 2; }
join_machine m4 m1 worker >>"$OUTLOG" 2>&1 || { echo "join of m4 failed" >>"$OUTLOG"; exit 2; }
join_machine m5 m1 worker >>"$OUTLOG" 2>&1 || { echo "join of m5 failed" >>"$OUTLOG"; exit 2; }
wait_until 180 "five active machines, three voters" ready || { echo "cluster not ready" >>"$OUTLOG"; nca_on m1 machines >>"$OUTLOG"; exit 2; }
nca_on m1 machines | python3 -c 'import json,sys; print("roles", [(m["id"][-2:], m.get("raft_role")) for m in json.load(sys.stdin)["items"]])' >>"$OUTLOG"
echo "five machines active, three voters; $(uptime)" >>"$OUTLOG"
