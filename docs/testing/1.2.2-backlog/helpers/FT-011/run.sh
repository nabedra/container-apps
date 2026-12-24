#!/usr/bin/env bash
# FT-011. Usage: run.sh sim|live OUT_DIR, with LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE set.
#
#   sim   brings up six machines (controllers m1, m2, m4; workers m3, m5, m6) with helpers/shared/fleet.sh
#         and enrolls them, then 50 seeds in batches of 10, each observed for 100 s (20 reconcile intervals of
#         a machine, 5 s; 100 of the leader, 1 s). Remove them after with `FLEET_SIZE=6 fleet.sh clean`.
#   live  on a cluster of `live prepare && live enroll`: one app at scale 3, observed for 300 s.
#
# FT011_SEEDS and FT011_WINDOW override the counts of the sim or live part (shake-out only).
set -euo pipefail
part=${1:?usage: run.sh sim|live OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh sim|live OUT_DIR}")
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
SHARED=$HERE/../shared
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?} LIVE_CLONE=${LIVE_CLONE:?}
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export FLEET_SIZE=6 CX_TIMEOUT=2400
mkdir -p "$OUT"
case $part in
sim) seeds=${FT011_SEEDS:-50} batch=10 window=${FT011_WINDOW:-100} ;;
live) seeds=${FT011_SEEDS:-1} batch=10 window=${FT011_WINDOW:-300} ;;
*) echo "usage: run.sh sim|live OUT_DIR" >&2; exit 2 ;;
esac

{
    echo "part $part; seeds $seeds; batch $batch; window $window s"
    echo "commit $(git -C "$REPO" rev-parse HEAD)"
    echo "binary $("$NCA_BIN" --version) sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "host $(uname -r); $(nproc) CPUs; $(free -g | awk '/^Mem:/{print $2}') GB; Docker $(docker version --format '{{.Server.Version}}')"
} >"$OUT/$part-env.txt"

if [ "$part" = sim ]; then
    LOG="$OUT/sim-fleet.log" bash "$SHARED/fleet.sh" up "$OUT/sim-fleet.log"
    (
        # The fixture's own join, with six machines.
        source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
        umask 077
        nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
            python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
        join_machine m2 m1 controller --ingress
        join_machine m4 m2 controller
        join_machine m3 m2 worker
        join_machine m5 m2 worker
        join_machine m6 m2 worker
        six() {
            nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 6 or any(m["state"] != "active" for m in i))' &&
                nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
        }
        wait_until 120 "six active machines and three voters" six
    )
fi

for m in m1 m2 m3; do
    echo "$m inner Docker $(docker exec "$LIVE_PREFIX-$m" docker version --format '{{.Server.Version}}')"
done >>"$OUT/$part-env.txt"

# Precondition: the registry holds the repository and none of the seeds' digests.
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
python3 - "$port" "$seeds" >"$OUT/$part-precondition.txt" <<'EOF'
import hashlib, sys, urllib.request, urllib.error
port, seeds = sys.argv[1], int(sys.argv[2])
accept = ",".join(("application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                   "application/vnd.docker.distribution.manifest.v2+json",
                   "application/vnd.docker.distribution.manifest.list.v2+json"))
def status(ref):
    req = urllib.request.Request(f"http://{port}/v2/live/busybox/manifests/{ref}", headers={"Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
missing = sum(status("sha256:" + hashlib.sha256(f"FT-011 seed {n}".encode()).hexdigest()) == 404 for n in range(seeds))
print(f"tag stable: {status('stable')}; seeds' digests answered 404: {missing}/{seeds}")
assert status("stable") == 200 and missing == seeds
EOF
cat "$OUT/$part-precondition.txt"

echo "uptime at start: $(uptime)" | tee "$OUT/$part-uptime.txt"
set +e
bash ~/nca123/bin/live client m1 python3 -u - "$part" "$seeds" "$batch" "$window" <"$HERE/check.py" 2>&1 |
    tee "$OUT/$part-console.log"
check=${PIPESTATUS[0]}
set -e
echo "uptime at end: $(uptime)" | tee -a "$OUT/$part-uptime.txt"
cp "$LIVE_WORK"/signals/"$part"-* "$OUT/"

docker logs "$LIVE_PREFIX-registry" >"$LIVE_WORK/registry.log" 2>&1
set +e
python3 "$HERE/analyze.py" "$OUT" "$part" "$LIVE_WORK/registry.log" | tee -a "$OUT/$part-console.log"
analyze=${PIPESTATUS[0]}
set -e
# INFO: whether the overlay was set up (nothing of this check goes between machines).
echo "INFO lines of m1's daemon log about WireGuard setup failing: $(docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager 2>/dev/null |
    grep -c 'wg could not configure' || true)" | tee -a "$OUT/$part-env.txt"
{
    echo "check exit $check"
    echo "analyze exit $analyze"
} | tee "$OUT/$part-exit.txt"
[ "$check" = 0 ] && [ "$analyze" = 0 ]
