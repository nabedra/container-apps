#!/usr/bin/env bash
# COR-310. Usage: run.sh OUT_DIR [product|shake|control [FIRST COUNT]]    and    run.sh OUT_DIR clean
# `product` is fixtures (a) to (e) and the random phase, COUNT seeds from FIRST (default: 1 to 20); `shake` is seed 0
# of each part; `control` is fixture (a) alone, with NCA_BIN naming the daemon built with per-machine.patch. Makes a fleet of Docker machines (helpers/shared/fleet.sh, 4 CPUs
# each, machine state on a tmpfs), a fake metadata service that gives the zones, sets `idle_after` to 5 s on every
# machine, then runs check.py and analyze.py. The fleet is left up; `clean` removes it. Seven machines and, for all
# 20 seeds, about an hour: on a GitHub runner the seeds are split over two runs. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor310} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.234}
export LIVE_CLONE=${LIVE_CLONE:-t4} NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=700" LIVE_CPUS=4 PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|shake|control|clean]}")
MODE=${2:-product}
FIRST=${3:-1} COUNT=${4:-20}
loops() { sudo losetup -a | grep -F '/var/lib/nca/cor310-' | cut -d: -f1; }
case $MODE in
clean)
    for d in $(loops); do sudo losetup -d "$d"; done
    FLEET_SIZE=7 bash "$FLEET" clean
    exit
    ;;
product) export FLEET_SIZE=7; args=(--first "$FIRST" --seeds "$COUNT") ;;
shake) export FLEET_SIZE=7; args=(--first 0 --seeds 1) ;;
control) export FLEET_SIZE=6; args=(--parts a --first "$FIRST" --seeds "$COUNT") ;;
*) exit 2 ;;
esac
mkdir -p "$OUT"
# The laptop's disk floor; a runner has no /mnt/c.
free=none
if [ -d /mnt/c ]; then
    free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
    [ "$free" -ge 40 ] || { echo "C: has ${free} GB free, floor 40" >&2; exit 4; }
fi
{
    echo "mode $MODE, args ${args[*]}; $(date -u +%Y-%m-%dT%H:%M:%SZ); C: ${free} GB free"
    echo "check commit $(git -C "$HERE" rev-parse HEAD); uncommitted files under helpers/COR-310: $(git -C "$HERE" status --porcelain -- "$HERE" | wc -l)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"

# A counted run starts at a 1-minute load below 12, waiting up to 30 minutes.
if [ "$MODE" != shake ]; then
    for _ in $(seq 60); do
        awk '{exit !($1 < 12)}' /proc/loadavg && break
        sleep 30
    done
fi
echo "start of the fleet $(uptime)" >>"$OUT/env.txt"

bash "$FLEET" up "$OUT/fleet.log" || { echo "fleet exit 1" >>"$OUT/env.txt"; exit 3; }
ALL=$(seq -f 'm%g' "$FLEET_SIZE")
for m in $ALL; do
    printf '{"metadata_url": "http://%s.30:8081", "idle_after": {"secs": 5, "nanos": 0}}\n' "$LIVE_SUBNET_PREFIX" |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
    docker exec "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/systemd/journald.conf.d
        printf "[Journal]\nStorage=volatile\nRuntimeMaxUse=64M\n" >/etc/systemd/journald.conf.d/cor310.conf
        systemctl restart systemd-journald; systemctl restart nca'
done
cp "$HERE/imds.py" "$LIVE_WORK/signals/"
echo '{}' >"$LIVE_WORK/signals/zones.json"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081 /signals/zones.json

echo "check start $(uptime)" >>"$OUT/env.txt"
python3 -B "$HERE/check.py" --out "$OUT" "${args[@]}" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; echo "check end $(uptime)"; } >>"$OUT/env.txt"
python3 -B "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/checks.txt"
arc=${PIPESTATUS[0]}
echo "analyze exit $arc" >>"$OUT/env.txt"
n=$(docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -c 'wg could not configure')
echo "lines 'wg could not configure' in the log of m1: $n" >>"$OUT/env.txt"
for m in $ALL; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
        grep -E ' (WARN|ERROR) |panic' | tail -n 100 | gzip >"$OUT/journal-$m.txt.gz"
done
for d in $(loops); do sudo losetup -d "$d"; done
echo "loop devices left: $(loops | wc -l)" >>"$OUT/env.txt"
echo "end $(uptime)" >>"$OUT/env.txt"
[ "$rc" = 0 ] && [ "$arc" = 0 ]