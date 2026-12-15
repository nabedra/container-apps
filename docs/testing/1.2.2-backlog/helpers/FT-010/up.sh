#!/usr/bin/env bash
# FT-010: a fresh cluster of THREE Docker machines (m1 init, m2 and m3 joined as controllers: 3 voters), the
# fixture registry at <subnet>.29:5000, a flag server (busybox httpd, <subnet>.28) for the crash-loop app,
# and the local image the digest is computed from. The fixture's own `live enroll` makes four machines with a
# worker, so this script sources the same fixture functions and joins three controllers; no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-ft010 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t13 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes the machines, client, registry, flag server, network and local image.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2 m3)
APP_IMAGE=$LIVE_PREFIX-app:1
FLAG_IP=$LIVE_SUBNET_PREFIX.28

if [ "${2:-}" = clean ]; then
    docker rm -f "$(ctr flag)" >/dev/null 2>&1
    docker image rm "$APP_IMAGE" >/dev/null 2>&1
    clean
    exit 0
fi

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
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
wait_until 180 "three active machines, three voters" three_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "three machines active, three voters; $(uptime)" >>"$OUTLOG"

# The flag server: GET /go answers 404 until a file `go` exists in /srv (the crash-loop part flips it).
docker run -d --name "$(ctr flag)" --network "$LIVE_NET" --ip "$FLAG_IP" busybox:stable sh -c 'mkdir -p /srv; exec httpd -f -v -p 80 -h /srv' >>"$LOG" 2>&1 ||
    { echo "flag server did not start" >>"$OUTLOG"; exit 2; }

# The image the deployment names by digest. It exists only on this host (built from the local busybox, nothing
# pulled) and is never loaded into a machine or pushed to the fixture registry by this script.
BUILD=$WORK/app-image
mkdir -p "$BUILD"
cat >"$BUILD/Dockerfile" <<'EOF'
FROM busybox:stable
RUN mkdir -p /www && echo ok > /www/health
CMD ["httpd", "-f", "-p", "8080", "-h", "/www"]
EOF
docker build --pull=false --provenance=false --sbom=false -q -t "$APP_IMAGE" "$BUILD" >>"$LOG" 2>&1 ||
    { echo "image build failed" >>"$OUTLOG"; exit 2; }
echo "image $APP_IMAGE id $(docker image inspect "$APP_IMAGE" --format '{{.Id}}')" >>"$OUTLOG"
