#!/usr/bin/env bash
# COR-310 fixture (f). Usage: f_run.sh OUT_DIR product|control FROM TO    and    f_run.sh OUT_DIR shake
# Builds the fixture daemon (arm64-report.patch: the machine reports arm64) and, for `control`, the mutant of the
# controllers (ignore-arch-fit.patch) from the checkout, each undone after its build. Then a fleet of 7 Docker
# machines (helpers/shared/fleet.sh, machine state on a tmpfs), `idle_after` 5 s, a fake metadata service, and
# f_check.py. m4 and m7 run the fixture daemon; in `control` m1 to m3 run the mutant. `shake` is seeds 0 and 1
# of `product` and of `control`; `diagnose` runs f_diagnose.py on the product. Runs where `cargo` can build the daemon. Exit 0 when every check holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t4} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.113}
export LIVE_CLONE=${LIVE_CLONE:-t4} NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:mode=700" LIVE_CPUS=4 FLEET_SIZE=7 PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO=$(git -C "$HERE" rev-parse --show-toplevel)
FLEET="$HERE/../shared/fleet.sh"
OUT=$(realpath -m "${1:?usage: f_run.sh OUT_DIR product|control|shake [FROM TO]}")
MODE=${2:?mode}
case $MODE in
shake) variants="product control" first=0 last=1 ;;
product | control) variants=$MODE first=${3:?FROM} last=${4:?TO} ;;
diagnose) variants=product first=1 last=20 ;;
*) exit 2 ;;
esac
mkdir -p "$OUT"
BIN=$HOME/nca123/rel
{
    echo "mode $MODE seeds $first..$last; $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "commit $(git -C "$REPO" rev-parse HEAD); daemon tree $(git -C "$REPO" rev-parse HEAD:daemon)"
    echo "host $(nproc) cpus, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, kernel $(uname -r), docker $(docker version --format '{{.Server.Version}}'), $(python3 --version)"
    echo "start $(uptime)"
} >"$OUT/env.txt"

build() { # PATCH NAME
    git -C "$REPO" apply "$HERE/$1" || return 1
    git -C "$REPO" diff --stat -- daemon | tail -1 >>"$OUT/env.txt"
    (cd "$REPO/daemon" && cargo build --release --locked) >"$OUT/build-$2.log" 2>&1
    local rc=$?
    git -C "$REPO" apply -R "$HERE/$1" || return 1
    [ "$rc" = 0 ] || { tail -30 "$OUT/build-$2.log"; return 1; }
    install -m 755 "$REPO/daemon/target/release/nca" "$BIN/$2"
    gzip -f "$OUT/build-$2.log"
}
build arm64-report.patch fx-arm64 || { echo "build-arm64 exit 1" >>"$OUT/env.txt"; exit 3; }
case $variants in *control*)
    build ignore-arch-fit.patch mut-ignore-arch-fit || { echo "build-control exit 1" >>"$OUT/env.txt"; exit 3; } ;;
esac
echo "product sources changed after the builds: $(git -C "$REPO" status --porcelain -- daemon sdk | wc -l)" >>"$OUT/env.txt"
for f in "$NCA_BIN" "$BIN/fx-arm64" "$BIN/mut-ignore-arch-fit"; do
    [ -f "$f" ] && echo "binary $(basename "$f") sha256 $(sha256sum "$f" | cut -d' ' -f1)" >>"$OUT/env.txt"
done

status=0
for variant in $variants; do
    dir=$OUT
    [ "$MODE" = shake ] && dir=$OUT/$variant
    mkdir -p "$dir"
    echo "$variant: fleet start $(uptime)" >>"$OUT/env.txt"
    bash "$FLEET" up "$dir/fleet.log" || { tail -20 "$LIVE_WORK/fixture.log"; echo "fleet exit 1" >>"$OUT/env.txt"; exit 3; }
    for m in m1 m2 m3 m4 m5 m6 m7; do
        c=$LIVE_PREFIX-$m
        bin=
        case $m in
        m4 | m7) bin=$BIN/fx-arm64 ;;
        m1 | m2 | m3) [ "$variant" = control ] && bin=$BIN/mut-ignore-arch-fit ;;
        esac
        if [ -n "$bin" ]; then
            docker cp "$bin" "$c:/usr/local/bin/nca.next"
            docker exec "$c" mv -f /usr/local/bin/nca.next /usr/local/bin/nca
        fi
        printf '{"metadata_url": "http://%s.30:8081", "idle_after": {"secs": 5, "nanos": 0}}\n' "$LIVE_SUBNET_PREFIX" |
            docker exec -i "$c" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
        docker exec "$c" sh -ec 'mkdir -p /etc/systemd/journald.conf.d
            printf "[Journal]\nStorage=volatile\nRuntimeMaxUse=64M\n" >/etc/systemd/journald.conf.d/cor310.conf
            systemctl restart systemd-journald; systemctl restart nca'
        docker exec "$c" sh -ec 'for i in $(seq 60); do test -S /run/nca/nca.sock && exit 0; sleep 1; done; exit 1' ||
            { echo "daemon-$m exit 1" >>"$OUT/env.txt"; exit 3; }
        echo "$variant: $m runs sha256 $(docker exec "$c" sha256sum /usr/local/bin/nca | cut -d' ' -f1)" >>"$OUT/env.txt"
    done
    cp "$HERE/imds.py" "$LIVE_WORK/signals/"
    echo '{}' >"$LIVE_WORK/signals/zones.json"
    docker exec -d "$LIVE_PREFIX-client" python3 /signals/imds.py 8081 /signals/zones.json
    python3 -B "$HERE/../COR-047/images.py" "$dir/images.json" || { echo "images exit 1" >>"$OUT/env.txt"; exit 3; }

    echo "$variant: check start $(uptime)" >>"$OUT/env.txt"
    check=("$HERE/f_check.py" --from "$first" --to "$last")
    [ "$MODE" = diagnose ] && check=("$HERE/f_diagnose.py")
    python3 -B "${check[@]}" --out "$dir" 2>&1 | tee "$dir/check.log"
    rc=${PIPESTATUS[0]}
    echo "$variant: check status $rc; end $(uptime)" >>"$OUT/env.txt"
    [ "$rc" = 0 ] || status=1
    n=$(docker exec "$LIVE_PREFIX-m1" journalctl -u nca --no-pager | grep -c 'wg could not configure')
    echo "$variant: lines 'wg could not configure' in the log of m1: $n" >>"$OUT/env.txt"
    for m in m1 m2 m3 m4 m5 m6 m7; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca --no-pager -o short-iso 2>/dev/null |
            grep -E ' (WARN|ERROR) |panic' | tail -n 100 | gzip >"$dir/journal-$m.txt.gz"
    done
    gzip -f "$dir/check.log"
    [ "$MODE" = shake ] && [ "$variant" = product ] && bash "$FLEET" clean >/dev/null 2>&1
done
exit $status
