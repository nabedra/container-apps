#!/usr/bin/env bash
# FT-010: a fresh cluster of THREE Docker machines (m1 `nca setup`, m2 and m3 joined as controllers: 3 voters),
# the fixture registry at <subnet>.29:5000, a flag server (busybox httpd, <subnet>.28) for the process that exits
# at start, the two failing registries of gate.py (<subnet>.27, port 5000 registry error, port 5001 login), and
# the three local images whose digests the apps name. The fixture's own `live enroll` makes four machines with a
# worker and uses 1.1 commands, so this script sources the same fixture functions; no shared file changes.
# Usage: LIVE_PREFIX=nca-pp-t15 LIVE_SUBNET_PREFIX=172.31.124 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean      removes the machines, client, registries, servers, network and local images.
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
APPS=(ft010 ft010err ft010auth)
FLAG_IP=$LIVE_SUBNET_PREFIX.28
GATE_IP=$LIVE_SUBNET_PREFIX.27

if [ "${2:-}" = clean ]; then
    docker rm -f -v "$(ctr flag)" "$(ctr gate)" "$(ctr scratch)" >/dev/null 2>&1
    for app in "${APPS[@]}"; do docker image rm "$LIVE_PREFIX-$app:1" >/dev/null 2>&1; done
    docker rm -f -v "$(ctr registry)" >/dev/null 2>&1
    clean
    exit 0
fi

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}
fail() { echo "$*" >>"$OUTLOG"; echo "up.sh: $*" >&2; exit 2; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; fail "live prepare failed"; }
test -x "$NCA_BIN" || fail "no binary"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    # The two failing registries are plain HTTP, like the fixture registry.
    docker_config=$(mx "$machine" cat /etc/docker/daemon.json </dev/null |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"] += sys.argv[1:]; print(json.dumps(c))' \
            "$GATE_IP:5000" "$GATE_IP:5001")
    printf '%s\n' "$docker_config" | mx "$machine" sh -ec 'cat >/etc/docker/daemon.json'
    mx "$machine" systemctl restart docker
    wait_until 90 "inner Docker on $machine" inner_docker_up "$machine" || fail "no Docker on $machine"
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
done
# The output of `nca setup` holds the admin key: it goes only to the key file, never to a log.
rc=0
out=$(MX_TIMEOUT=240 mx m1 nca setup </dev/null 2>&1) || rc=$?
grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' <<<"$out" | head -1 >"$KEY_FILE"
printf 'nca setup on m1: exit %s\n' "$rc" >>"$OUTLOG"
redact <<<"$out" >>"$OUTLOG"
[ "$rc" -eq 0 ] && [ -s "$KEY_FILE" ] || fail "nca setup failed or printed no key"
join_machine m2 m1 controller </dev/null
join_machine m3 m1 controller </dev/null
wait_until 180 "three active machines, three voters" three_active || fail "machines not active"
echo "three machines active, three voters; $(uptime)" >>"$OUTLOG"

# The flag server: GET /go answers 404 until a file `go` exists in /srv.
docker run -d --name "$(ctr flag)" --network "$LIVE_NET" --ip "$FLAG_IP" busybox:stable sh -c 'mkdir -p /srv; exec httpd -f -v -p 80 -h /srv' >>"$LOG" 2>&1 ||
    fail "flag server did not start"

# The failing registries. The login's password is made here and kept in the work folder only.
GATE=$WORK/gate
mkdir -p "$GATE"
openssl rand -hex 16 >"$GATE/password"
cp "$SELF/gate.py" "$GATE/gate.py"
docker run -d --name "$(ctr gate)" --network "$LIVE_NET" --ip "$GATE_IP" -v "$GATE:/state" "$CLIENT_IMAGE" \
    python3 -u /state/gate.py "$REGISTRY" >>"$LOG" 2>&1 || fail "gate did not start"

# The images the apps name by digest, built from the local busybox (nothing pulled), one per app so that no
# app can find another's image on a machine. None is loaded into a machine.
port=$(docker port "$(ctr registry)" 5000/tcp | head -1)
docker run -d --name "$(ctr scratch)" -p 127.0.0.1::5000 registry:2.8.3 >>"$LOG" || fail "no scratch registry"
scratch=$(docker port "$(ctr scratch)" 5000/tcp | head -1)
wait_until 30 "scratch registry" curl -fsS "http://$scratch/v2/" || fail "no scratch registry"
: >"$WORK/digests"
for app in "${APPS[@]}"; do
    build=$WORK/image-$app
    mkdir -p "$build"
    cat >"$build/Dockerfile" <<EOF
FROM busybox:stable
RUN mkdir -p /www && echo ok > /www/health && echo $app > /www/name
CMD ["httpd", "-f", "-p", "8080", "-h", "/www"]
EOF
    docker build --pull=false --provenance=false --sbom=false -q -t "$LIVE_PREFIX-$app:1" "$build" >>"$LOG" 2>&1 ||
        fail "image build failed"
    # ft010 is pushed only to a registry that no machine knows, to learn its digest; the fixture registry
    # gets it at the end of the absence. The others are in the fixture registry from the start, behind the gate.
    case $app in ft010) to=$scratch ;; *) to=$port ;; esac
    docker tag "$LIVE_PREFIX-$app:1" "$to/live/$app:late"
    digest=$(docker push "$to/live/$app:late" 2>&1 | grep -oE 'digest: sha256:[0-9a-f]{64}' | head -1 | cut -d' ' -f2)
    docker image rm "$to/live/$app:late" >/dev/null 2>&1
    [ -n "$digest" ] || fail "no digest for $app"
    echo "$app $digest" >>"$WORK/digests"
done
docker rm -f -v "$(ctr scratch)" >/dev/null 2>&1
sed 's/^/image /' "$WORK/digests" >>"$OUTLOG"
