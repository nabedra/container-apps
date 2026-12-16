#!/usr/bin/env bash
# SEC-047: a fresh cluster of NINE Docker machines. m1 (init), m2, m3: controllers, all three voters. m4 to m9: workers.
# The fixture's own `live enroll` makes four, so this sources the fixture, replaces its machine list and address function
# (the fixture knows m1 to m7 only) and enrols the machines itself; no shared file changes.
#
#   m4 = W   the worker that is revoked
#   m5 = H   the healthy worker, the control
#   m6 = Rc  a receiver that reaches the voters all the time
#   m7 = Ri1 receiver cut off from all voters, left alone
#   m8 = Ri2 receiver cut off from all voters, its daemon restarted before its authorization expires
#   m9 = Ri3 receiver cut off from all voters, its daemon's wall clock stepped back before its authorization expires
#
# Usage: LIVE_PREFIX=nca-bl-sec047 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t7 [NCA_BIN=binary] bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5 m6 m7 m8 m9)
HERE_LIVE=$HERE
PY_IMAGE=${PY_IMAGE:-python:3.11-slim-bookworm}
ip_of() { printf '%s.1%s' "$LIVE_SUBNET_PREFIX" "${1#m}"; }
start_client() { :; } # no SDK client container: every call goes through the CLI on a machine

if [ "${1:-}" = --clean ]; then
    if [ -f "$WORK/py-ref" ]; then docker image rm "$(cat "$WORK/py-ref")" >/dev/null 2>&1 || true; fi
    clean
    rm -rf "$WORK"
    exit 0
fi
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")"

nine_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=9 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "$(uptime)"
} >"$OUTLOG"
docker image inspect "$PY_IMAGE" >/dev/null 2>&1 || { echo "missing image $PY_IMAGE" >>"$OUTLOG"; exit 2; }
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
# The pods of the check run this image: through the fixture registry, which every machine reaches at $REGISTRY.
port=$(docker port "$(ctr registry)" 5000/tcp)
py_ref=$port/live/py:3.11
docker tag "$PY_IMAGE" "$py_ref" && docker push "$py_ref" >>"$OUTLOG" 2>&1 || { echo "push of $PY_IMAGE failed" >>"$OUTLOG"; exit 2; }
printf '%s\n' "$py_ref" >"$WORK/py-ref"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
for m in m4 m5 m6 m7 m8 m9; do join_machine "$m" m1 worker; done
wait_until 240 "nine active machines" nine_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "nine machines active; $(uptime)" >>"$OUTLOG"
# The workers pull the image of the pods now, so the first deploy does not wait for it.
for m in m4 m5 m6 m7 m8 m9; do mx "$m" docker pull "$REGISTRY/live/py:3.11" >>"$LOG" 2>&1 || echo "pull failed on $m" >>"$OUTLOG"; done
echo "up; $(uptime)" >>"$OUTLOG"
