#!/usr/bin/env bash
# COR-307. Usage: run.sh OUT_DIR [product|shake|emptiest|zonefirst|nozone]    and    run.sh OUT_DIR clean
# `product` is the whole record; `shake` is one seed of each phase; the other three are the negative controls,
# with NCA_BIN naming the daemon built with the matching *.patch. Makes a fleet of Docker machines
# (helpers/shared/fleet.sh, machine state on a tmpfs), a fake metadata service that gives the zones and the image
# the fillers cannot pull, then runs check.py and analyze.py. The fleet is left up; `clean` removes it.
# PHASES (of live,n3,z31,z6,sz,n7) and RANGE (the seeds of n3 and n7, FIRST-LAST) split a `product` run into parts
# that run at the same time, each on its own host. Exit 0 when every check of the part holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor307} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.238}
export LIVE_CLONE=${LIVE_CLONE:-t8} NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=700" PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|shake|emptiest|zonefirst|nozone|clean]}")
MODE=${2:-product}
mkdir -p "$OUT"
case $MODE in
clean) FLEET_SIZE=7 bash "$FLEET" clean; exit ;;
product | shake)
    PHASES=${PHASES:-live,n3,z31,z6,sz,n7}
    case ",$PHASES," in *,n7,*) FLEET_SIZE=7 ;; *,z6,* | *,sz,*) FLEET_SIZE=6 ;; *,z31,*) FLEET_SIZE=4 ;; *) FLEET_SIZE=3 ;; esac
    export FLEET_SIZE ;;
emptiest) export FLEET_SIZE=6 ;;
zonefirst | nozone) export FLEET_SIZE=4 ;;
*) exit 2 ;;
esac
{
    echo "mode $MODE; phases ${PHASES:-of the mode}; seeds of n3, n7 ${RANGE:-all}; $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "check commit $(git -C "$HERE" rev-parse HEAD); uncommitted files under helpers/COR-307: $(git -C "$HERE" status --porcelain -- "$HERE" | wc -l)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"

# A counted run starts at a 1-minute load below 12, waiting up to 30 minutes.
for _ in $(seq 60); do
    awk '{exit !($1 < 12)}' /proc/loadavg && break
    sleep 30
done
echo "start of the fleet $(uptime)" >>"$OUT/env.txt"

bash "$FLEET" up "$OUT/fleet.log" || { echo "fleet exit 1" >>"$OUT/env.txt"; exit 3; }
SUB=$LIVE_SUBNET_PREFIX
ALL=$(seq -f 'm%g' "$FLEET_SIZE")
for m in $ALL; do
    printf '{"metadata_url": "http://%s.30:8081"}\n' "$SUB" |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
    # The journal in memory and bounded: thousands of pods come and go.
    docker exec "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/systemd/journald.conf.d
        printf "[Journal]\nStorage=volatile\nRuntimeMaxUse=64M\nRateLimitIntervalSec=0\n" >/etc/systemd/journald.conf.d/cor307.conf
        systemctl restart systemd-journald; systemctl restart nca'
done
cp "$HERE/imds.py" "$LIVE_WORK/signals/"
echo '{}' >"$LIVE_WORK/signals/zones.json"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081 /signals/zones.json

# The fillers' image: it resolves, and no machine can pull it, because its own layer is gone from the registry.
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp | head -1)
ghost=$port/live/cor307-ghost:1
printf 'FROM busybox:stable\nRUN echo %s >/cor307\n' "$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')" |
    docker build -q -t "$ghost" - >>"$OUT/fleet.log" 2>&1
docker push "$ghost" >>"$OUT/fleet.log" 2>&1
docker image rm "$ghost" >/dev/null
layer=$(python3 -B - "$port" <<'PY'
import json, sys, urllib.request
accept = ", ".join("application/vnd." + t for t in (
    "oci.image.index.v1+json", "oci.image.manifest.v1+json", "docker.distribution.manifest.list.v2+json",
    "docker.distribution.manifest.v2+json"))
def get(ref):
    url = f"http://{sys.argv[1]}/v2/live/cor307-ghost/manifests/{ref}"
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": accept})))
m = get("1")
if "manifests" in m:
    m = get([x for x in m["manifests"] if x.get("platform", {}).get("architecture") == "amd64"][0]["digest"])
print(m["layers"][-1]["digest"].split(":")[1])
PY
)
[ ${#layer} = 64 ] || { echo "ghost exit 1" >>"$OUT/env.txt"; exit 3; }
docker exec "$LIVE_PREFIX-registry" rm -rf "/var/lib/registry/docker/registry/v2/blobs/sha256/${layer:0:2}/$layer"

echo "check start $(uptime)" >>"$OUT/env.txt"
python3 -B "$HERE/check.py" --out "$OUT" --mode "$MODE" \
    ${PHASES:+--phases "$PHASES"} ${RANGE:+--range "$RANGE"} 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; echo "check end $(uptime)"; } >>"$OUT/env.txt"
python3 -B "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/checks.txt"
arc=${PIPESTATUS[0]}
echo "analyze exit $arc" >>"$OUT/env.txt"
for m in $ALL; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
        grep -E ' (WARN|ERROR) |panic' | tail -n 150 | gzip >"$OUT/journal-$m.txt.gz"
done
echo "end $(uptime)" >>"$OUT/env.txt"
[ "$rc" = 0 ] && [ "$arc" = 0 ]
