#!/usr/bin/env bash
# IDM-011 step 3 (used when init.sh's leader is not the one whose pass phase was wanted, for example after an election while the
# controllers joined): kill -9 the daemon of the current leader at a chosen second of a half minute. systemd restarts it 2 s later as
# a follower; the other two voters elect a leader about 1 to 2 s after the kill (election timeout 1 to 2 s). The new leader's cron pass
# then ticks at the second its term started, in every half minute. The term start is read from the daemons' logs ("became leader");
# the kill is repeated at a corrected second until the pass phase K is inside [LO, HI] seconds after a full minute.
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. NCA_BIN=.. bash retune.sh LOG_FILE [K=7.6] [LO=7.0] [HI=8.1]
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: retune.sh LOG_FILE}")"
K=${2:-7.6}; LO=${3:-7.0}; HI=${4:-8.1}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
newest_leader() { # "<epoch> <machine>" of the newest "became leader" line of m1, m2, m4
    for m in m1 m2 m4; do
        mx $m journalctl -u nca -o short-unix --no-pager | grep 'became leader' | tail -1 | cut -d' ' -f1 | sed "s/\$/ $m/"
    done | sort -n | tail -1
}
leader_machine() {
    local id
    id=$(nca_on m1 cluster status | python3 "$HERE/lj.py" get leader_id)
    echo "m$((10#${id: -4}))"
}
D=1.5
n=0
sumd=0
for attempt in $(seq 1 14); do
    lm=$(leader_machine)
    X=$(python3 -c "print(($K - $D) % 30)")
    python3 - "$X" <<'PY'
import sys, time
x = float(sys.argv[1]); now = time.time()
t = now - (now % 30) + x
if t < now + 1.0:
    t += 30
time.sleep(t - now)
PY
    t_kill=$(date +%s.%N)
    mx "$lm" systemctl kill -s KILL --kill-whom=main nca
    sleep 6
    read -r ts who < <(newest_leader)
    k=$(python3 -c "print(round(float('$ts') % 30, 3))")
    d_obs=$(python3 -c "print(round(float('$ts') - float('$t_kill'), 3))")
    echo "attempt $attempt: killed the daemon of leader $lm at second $(python3 -c "print(round(float('$t_kill') % 30, 3))"); new leader $who term start $ts = ${d_obs} s after the kill; pass phase K = $k s (wanted $K, accepted $LO to $HI); $(uptime)" | tee -a "$OUTLOG"
    n=$((n + 1)); sumd=$(python3 -c "print($sumd + $d_obs)"); D=$(python3 -c "print(round($sumd / $n, 3))")
    wait_until 120 "four active machines" active
    sleep 4
    if python3 -c "import sys; k=float('$k'); sys.exit(0 if $LO <= k <= $HI else 1)"; then
        ldr=$(leader_machine)
        # keep it only if the leader stayed put for 10 s
        sleep 10
        if [ "$(leader_machine)" = "$ldr" ] && [ "$(newest_leader)" = "$ts $who" ]; then
            echo "settled: leader $ldr, term start $ts, K = $k; $(uptime)" | tee -a "$OUTLOG"
            exit 0
        fi
        echo "leader moved again within 10 s; going on" | tee -a "$OUTLOG"
    fi
done
echo "no phase found" | tee -a "$OUTLOG"
exit 3
