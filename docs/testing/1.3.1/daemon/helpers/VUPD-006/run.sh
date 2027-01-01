#!/bin/bash
# bash run.sh BUILD MODE OUT, on a throwaway machine. BUILD comes from build.sh.
#   count          the check                              rehearse        the same, and it judges nothing
#   control        the negative control                   quick           rehearse, with the update started by hand
#   control-quick  the control, its first part by hand
#   mix, rare, lost  ../VUPD-007/mix.py, rare.py and lost.py
#   gone           VUPD-008 of 1.3.2
set -euo pipefail
umask 077
here=$(realpath "$(dirname "$0")")
build=$(realpath "$1")
read -r FROM TARGET <"$build/VERSIONS"
export FROM TARGET
export MODE=$2 RECORD_OUT=$3
mkdir -p "$RECORD_OUT"
RECORD_OUT=$(realpath "$RECORD_OUT")
cd "$(git -C "$here" rev-parse --show-toplevel)"
root=$PWD
model=$root/docs/testing/1.3.0/daemon/helpers/VBOX-022
export FIX_PREFIX=nca-vupd006 FIX_SUBNET=172.31.206 FIX_WORK="$build/live-$MODE" FIRST="$build/live-$MODE/first.sh"
export LIVE_CPUS=4 LIVE_MEMORY=5g LIVE_DATA_PATH=/var/lib/nca BUILD=$build
mkdir "$FIX_WORK"

# The update fixture of 1.2.4. With `first.sh` of VBOX-022 the first cluster is one whose daily check comes soon, here
# 8 to 17 minutes away, because more is made before it.
cp -r docs/testing/1.2.4/daemon/helpers/shared "$FIX_WORK/shared"
shared="$FIX_WORK/shared/final"
sed -i "s|^ROOT=.*|ROOT=$root|" "$shared/common.sh"
check=$here/check.py
case $MODE-${CASE:-} in count- | rehearse- | control- | lost-daily | gone-daily)
    patch -s "$shared/cluster.sh" "$model/cluster.patch"
    sed 's/left >= 300 \&\& left <= 1020/left >= 480 \&\& left <= 1020/' "$model/first.sh" >"$FIRST"
    grep -q 'left >= 480 ' "$FIRST"
    ;;
esac
if [ "$MODE" = gone ]; then
    # Machine 6 is there from the start and joins when a lost controller is replaced. AUTO: the workers that may become one.
    export SPARE=1
    case $CASE in none | outside) AUTO=m5 ;; kills) AUTO="m4 m5" ;; esac
    export AUTO=${AUTO:-}
    sed -i 's/seq $((CONTROLLERS + WORKERS))); do MACHINES/seq $((CONTROLLERS + WORKERS + ${SPARE:-0}))); do MACHINES/
        s/^\( *\)\(MX_TIMEOUT=240 join_machine .*\)/\1case " ${AUTO:-} " in *" m$i "*) role=auto ;; esac\n\1\2/' "$shared/cluster.sh"
    grep -q 'SPARE:-0' "$shared/cluster.sh"
    grep -q 'role=auto' "$shared/cluster.sh"
fi
case $MODE in mix | rare | lost | gone)
    check=$here/../VUPD-007/$MODE.py
    [ "$MODE" != gone ] || check=$root/docs/testing/1.3.2/daemon/helpers/VUPD-008/lost.py
    # Machine 5, a worker, is an ingress machine too. The patch above has changed that line and gives one of its own.
    [ "${CASE:-}" = daily ] ||
        sed -i 's/\[ "m$i" != "$ingress" \] || flags=(--ingress)/case m$i in "$ingress" | m5) flags=(--ingress) ;; esac/' "$shared/cluster.sh"
    grep -qE '(\| m5|m1 \| "\$ingress")\) flags' "$shared/cluster.sh"
    ;;
esac

cd "$build"
function sign() { # DIR VERSION [WORDS...]
    local dir=$1 version=$2
    shift 2
    python3 -I "$root/scripts/release/sign_release.py" "$dir" --version "$version" --key local.key --trusted local.pem "$@" >/dev/null
    echo "$dir offers $(jq -c '[.version, .updates_from]' "$dir/release.json")"
}
# UPDATES_FROM: the list of a target that the real list doesn't name.
real=(${UPDATES_FROM:+--updates-from $UPDATES_FROM})
sign "$FROM" "$FROM"
sign "$TARGET" "$TARGET" "${real[@]}"
if [[ $MODE == control* ]]; then
    mkdir -p before-1119 # the list as it was, for the same file
    cp "$TARGET/nca-linux-amd64" before-1119/
    sign before-1119 "$TARGET" --updates-from 1.3.0
    sign control "$TARGET" "${real[@]}"
fi
uname -mr
echo "docker $(docker version --format '{{.Server.Version}}'), $(nproc) CPUs"

cleanup() {
    set +e
    if [ -n "${probe:-}" ]; then
        kill "$probe"
        cp "$PROBE" "$RECORD_OUT/probe.tsv"
        awk 'NR > 1 {n++; if ($2 > m) m = $2; if ($2 >= 1) s++} END {printf "probe: %d syncs on the runner, the slowest %.3f s, %d of 1 s or more\n", n, m, s}' "$PROBE"
    fi
    for n in 1 2 3 4 5 ${SPARE:+6}; do
        docker exec "$FIX_PREFIX-m$n" journalctl --no-pager -o short-precise -u nca 2>/dev/null |
            tail -c 6000000 >"$RECORD_OUT/m$n.journal.txt"
    done
    cp "$FIX_WORK/setup.log" "$FIX_WORK/fixture.log" "$RECORD_OUT/" 2>/dev/null
    cp "$FIX_WORK/first.log" "$RECORD_OUT/" 2>/dev/null
    cp "$FIX_WORK/src/source/access.log" "$RECORD_OUT/source.log" 2>/dev/null
    docker rm -f "$FIX_PREFIX-usage" >/dev/null 2>&1
    bash "$shared/cluster.sh" down >/dev/null
}
trap cleanup EXIT
# The probe of 1.3.2: the runner's own disk, where the machines keep their data. It only measures.
export PROBE=$FIX_WORK/probe.tsv
disk=$(docker info -f '{{.DockerRootDir}}')/nca-probe
sudo -n mkdir -p "$disk"
sudo -n chown "$(id -u)" "$disk"
sudo -n chmod 711 "$(dirname "$disk")"
echo "probe on $(df --output=source,target "$disk" | tail -n 1)"
python3 -I "$root/docs/testing/1.3.2/daemon/helpers/VUPD-008/probe.py" "$disk" "$PROBE" &
probe=$!
sleep 1
kill -0 "$probe"
while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 2; done
if ! bash "$shared/cluster.sh" up --controllers 3 --workers 2 --binary "$build/$FROM/nca-linux-amd64" \
    --serve "$build/$FROM" >"$FIX_WORK/setup.log" 2>&1; then
    tail -n 30 "$FIX_WORK/setup.log"
    exit 3
fi
grep '^up ' "$FIX_WORK/setup.log" | tail -n 1
grep 'daily check in' "$FIX_WORK/first.log" 2>/dev/null || true

# A second image: a server that can answer 500.
image="$(docker port "$FIX_PREFIX-registry" 5000/tcp)/live/python:slim"
docker tag python:3.11-slim-bookworm "$image"
docker push -q "$image" >/dev/null
docker image rm "$image" >/dev/null
pids=()
for n in 1 2 3 4 5 ${SPARE:+6}; do
    docker exec "$FIX_PREFIX-m$n" docker pull -q "$FIX_SUBNET.29:5000/live/python:slim" >/dev/null &
    pids+=($!)
done
for pid in "${pids[@]}"; do wait "$pid"; done
# The receiver of the usage records, the one of VUSE-001.
mkdir "$FIX_WORK/usage"
docker run -d --name "$FIX_PREFIX-usage" --network "$FIX_PREFIX-net" --ip "$FIX_SUBNET.41" --user "$(id -u):$(id -g)" \
    -e PYTHONDONTWRITEBYTECODE=1 -v "$root/sdk/python/src:/sdk:ro" -v "$FIX_WORK/usage:/data" \
    -v "$FIX_WORK/pki/server.crt:/pki/srv.crt:ro" -v "$FIX_WORK/pki/server.key:/pki/srv.key:ro" \
    -v "$root/docs/testing/1.2.5/daemon/helpers/VUSE-001/final/receiver.py:/receiver.py:ro" \
    python:3.11-slim-bookworm python -u /receiver.py >/dev/null
for ((i = 0; ; i++)); do
    if curl -sk -o /dev/null -X POST --max-time 2 "https://$FIX_SUBNET.41:8443/"; then break; fi
    if ((i == 40)); then docker logs "$FIX_PREFIX-usage" | tail -n 20; exit 3; fi
    sleep .5
done
rm -f "$FIX_WORK/usage/batches.ndjson"
bash "$shared/source.sh" rate 8000000
export PYTHONDONTWRITEBYTECODE=1
python3 -u "$check" "$shared"
