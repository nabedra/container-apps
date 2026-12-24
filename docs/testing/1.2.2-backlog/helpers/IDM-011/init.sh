#!/usr/bin/env bash
# IDM-011 step 2: `nca init` on m1 at a chosen second, so that the leader's cron pass (which ticks at the start of the term and then
# every 30 s) falls K seconds after every full minute. The term start is read from the daemon log of m1 ("became leader"); when
# K is outside [LO, HI] the machine is reset (`nca uninstall --purge`, same configuration, `nca install`) and init is tried again
# with a corrected second. Only when K is right do m2, m3 and m4 join. The init output holds the admin key: only the key file gets it.
# Usage: LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. NCA_BIN=.. bash init.sh LOG_FILE [K=7.6] [LO=7.0] [HI=8.3]
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: init.sh LOG_FILE}")"
K=${2:-7.6}; LO=${3:-7.0}; HI=${4:-8.3}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:?} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
umask 077
leader_start() { # epoch seconds (float) of the last "became leader" line of m1
    mx m1 journalctl -u nca -o short-unix --no-pager | grep 'became leader' | tail -1 | cut -d' ' -f1
}
X=$(python3 -c "print(($K - 2.0) % 30)")   # first guess: the term starts about 2 s after init is typed
for attempt in 1 2 3 4 5 6 7 8; do
    python3 - "$X" <<'PY'
import sys, time
x = float(sys.argv[1])
now = time.time()
t = now - (now % 30) + x
if t < now + 1.0:
    t += 30
time.sleep(t - now)
PY
    t_init=$(date +%s.%N)
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    sleep 1
    ls=$(leader_start)
    k=$(python3 -c "print(round(float('$ls') % 30, 3))")
    echo "attempt $attempt: init typed at second $(python3 -c "print(round(float('$t_init') % 30, 3))") of its half minute, term start $ls, pass phase K = $k s (wanted $K, accepted $LO to $HI); $(uptime)" | tee -a "$OUTLOG"
    if python3 -c "import sys; k=float('$k'); sys.exit(0 if $LO <= k <= $HI else 1)"; then
        break
    fi
    # reset m1 and correct the second
    X=$(python3 -c "print(($X + ($K - float('$k'))) % 30)")
    mx m1 nca uninstall --purge >>"$LOG" 2>&1
    printf '{"cron_interval": {"secs": 30, "nanos": 0}}\n' |
        mx m1 sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat > /etc/nca/config.json; chmod 600 /etc/nca/config.json'
    mx m1 nca install >>"$LOG"
    wait_until 60 "NCA socket on m1" mx m1 test -S /run/nca/nca.sock || exit 2
    rm -f "$KEY_FILE"
    if [ "$attempt" = 8 ]; then echo "no phase found" | tee -a "$OUTLOG"; exit 3; fi
done
[ -s "$KEY_FILE" ] || { echo "init gave no key" | tee -a "$OUTLOG"; exit 2; }
nca_on m1 cluster status >"$WORK/initial-cluster.json"
join_machine m2 m1 controller --ingress
join_machine m3 m2 worker
join_machine m4 m2 controller
wait_until 120 "four active machines" active || { echo "machines not active" | tee -a "$OUTLOG"; exit 2; }
ls2=$(leader_start)
echo "four machines active; leader term start now $ls2 (K = $(python3 -c "print(round(float('$ls2') % 30, 3))")); $(uptime)" | tee -a "$OUTLOG"
