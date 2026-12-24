#!/usr/bin/env bash
# COR-309. Usage: run.sh OUT_DIR [product|shake|control]    and    run.sh OUT_DIR clean
# `product` is the whole record (20 seeds, about 95 minutes, two parts under the shared timing lock); `shake` is seed 1
# with one further period, uncounted; `control` is block (a) for seeds 1 to 4, with NCA_BIN naming the daemon built
# with every-tick.patch. Makes 3 controllers and 4 workers (helpers/shared/fleet.sh, machine state on a tmpfs), a fake
# metadata service that gives instance ids and zones, sets `idle_after` to 60 s on every machine, then runs check.py
# and analyze.py. The fleet is left up; `clean` removes it. Seven machines, more than an hour and times that are
# bounds: not for a GitHub runner. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor309} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235}
export LIVE_CLONE=${LIVE_CLONE:-t5} NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=700" PYTHONDONTWRITEBYTECODE=1 FLEET_SIZE=7
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: run.sh OUT_DIR [product|shake|control|clean]}")
MODE=${2:-product}
case $MODE in
clean)
    bash "$FLEET" clean
    exit
    ;;
product | shake | control) ;;
*) exit 2 ;;
esac
mkdir -p "$OUT"
free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
[ "$free" -ge 25 ] || { echo "C: has ${free} GB free: nothing is started below 25" >&2; exit 4; }
{
    echo "mode $MODE; $(date -u +%Y-%m-%dT%H:%M:%SZ); C: ${free} GB free"
    echo "check commit $(git -C "$HERE" rev-parse HEAD); uncommitted files under helpers/COR-309: $(git -C "$HERE" status --porcelain -- "$HERE" | wc -l)"
    echo "binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"

bash "$FLEET" up "$OUT/fleet.log" || { echo "fleet exit 1" >>"$OUT/env.txt"; exit 3; }
ALL=$(seq -f 'm%g' "$FLEET_SIZE")
for m in $ALL; do
    printf '{"metadata_url": "http://%s.30:8081", "idle_after": {"secs": 60, "nanos": 0}}\n' "$LIVE_SUBNET_PREFIX" |
        docker exec -i "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
    docker exec "$LIVE_PREFIX-$m" sh -ec 'mkdir -p /etc/systemd/journald.conf.d
        printf "[Journal]\nStorage=volatile\nRuntimeMaxUse=64M\n" >/etc/systemd/journald.conf.d/cor309.conf
        systemctl restart systemd-journald'
done
cp "$HERE/imds.py" "$LIVE_WORK/signals/"
# The fake metadata service: the zone of each machine, by the last part of its address.
echo '{"11": "zone-a", "12": "zone-a", "13": "zone-a", "14": "zone-a", "15": "zone-b", "16": "zone-c", "17": "zone-d"}' \
    >"$LIVE_WORK/signals/zones.json"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081 /signals/zones.json
sleep 2
for m in $ALL; do docker exec "$LIVE_PREFIX-$m" systemctl restart nca; done

echo "check start $(uptime)" >>"$OUT/env.txt"
python3 -B "$HERE/check.py" --out "$OUT" --mode "$MODE" 2>&1 | tee "$OUT/check.log"
rc=${PIPESTATUS[0]}
{ echo "check exit $rc"; echo "check end $(uptime)"; } >>"$OUT/env.txt"
python3 -B "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/checks.txt"
arc=${PIPESTATUS[0]}
echo "analyze exit $arc" >>"$OUT/env.txt"
for m in $ALL; do
    docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
        grep -E ' (WARN|ERROR) |panic' | tail -n 100 | gzip >"$OUT/journal-$m.txt.gz"
done
echo "end $(uptime); C: $(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9) GB free" >>"$OUT/env.txt"
[ "$rc" = 0 ] && [ "$arc" = 0 ]
