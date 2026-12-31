#!/bin/bash
# bash run.sh BUILD MODE OUT, on a throwaway machine. BUILD comes from build.sh.
#   count          the check                              rehearse        the same, and it judges nothing
#   control        the negative control                   quick           rehearse, with the update started by hand
#   control-quick  the control, its first part by hand
#   mix, rare, lost  ../VUPD-007/mix.py, rare.py and lost.py
set -euo pipefail
umask 077
here=$(realpath "$(dirname "$0")")
build=$(realpath "$1")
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
case $MODE-${CASE:-} in count- | rehearse- | control- | lost-daily)
    patch -s "$shared/cluster.sh" "$model/cluster.patch"
    sed 's/left >= 300 \&\& left <= 1020/left >= 480 \&\& left <= 1020/' "$model/first.sh" >"$FIRST"
    grep -q 'left >= 480 ' "$FIRST"
    ;;
esac
case $MODE in mix | rare | lost)
    check=$here/../VUPD-007/$MODE.py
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
sign 1.2.12 1.2.12
sign 1.3.1 1.3.1
if [[ $MODE == control* ]]; then
    mkdir -p before-1119 # the list as it was, for the same file
    cp 1.3.1/nca-linux-amd64 before-1119/
    sign before-1119 1.3.1 --updates-from 1.3.0
    sign control 1.3.1
fi
uname -mr
echo "docker $(docker version --format '{{.Server.Version}}'), $(nproc) CPUs"

cleanup() {
    set +e
    for n in 1 2 3 4 5; do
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
while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 2; done
if ! bash "$shared/cluster.sh" up --controllers 3 --workers 2 --binary "$build/1.2.12/nca-linux-amd64" \
    --serve "$build/1.2.12" >"$FIX_WORK/setup.log" 2>&1; then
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
for n in 1 2 3 4 5; do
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
