#!/usr/bin/env bash
# PYCOR-029. Stages (run from anywhere in WSL; python3 = 3.14):
#   scripted   the 8 scripted environments and the two equalities on the SDK of this clone      -> assets/PYCOR-029/scripted/
#   control    the same check on a copy of the SDK whose Cluster.from_env falls back to a default endpoint -> assets/PYCOR-029/control/
#   build      the wheel (git archive HEAD sdk/python), and the job image pushed to the fixture registry (needs LIVE_* below)
#   live       the live part, through `live client` (needs the cluster of `live prepare` and `live enroll`)
#   clean      the cluster, the images, the mutant copy
#   export LIVE_PREFIX=nca-bl-pycor029 LIVE_SUBNET_PREFIX=172.31.249 LIVE_CLONE=t14 before build, live and clean.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-029"
cd "$REPO"
stage=${1:-}
shift || true

scripted() {
    mkdir -p "$OUT/scripted"
    {
        echo "commit $(git rev-parse HEAD); sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
        python3 --version; openssl version; strace -V | head -1
    } | tee "$OUT/scripted/run.log"
    python3 "$HERE/check_scripted.py" --out "$OUT/scripted" 2>&1 | tee -a "$OUT/scripted/run.log"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/scripted/run.log"
}

control() {
    mkdir -p "$OUT/control"
    TMP="$(mktemp -d /tmp/nca-bl-pycor029.XXXXXX)"
    cp -rL sdk/python/src "$TMP/src"
    find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 - "$TMP/src/nabedra_container_apps/cluster.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '            if value is None or not value.strip():\n                raise ValidationError(f"{name} is not set", path=name)\n'
new = ('            if name == "NCA_ENDPOINT" and (value is None or not value.strip()):\n'
       '                value = "https://127.0.0.1:7400"  # mutant: a default endpoint when NCA_ENDPOINT is missing\n') + old
assert text.count(old) == 1
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
    {
        echo "== negative control: Cluster.from_env falls back to a default endpoint when NCA_ENDPOINT is missing =="
        diff -u sdk/python/src/nabedra_container_apps/cluster.py "$TMP/src/nabedra_container_apps/cluster.py"
        echo "uptime $(uptime)"
    } | tee "$OUT/control/run.log"
    NCA_SDK_SRC="$TMP/src" python3 "$HERE/check_scripted.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
    rm -rf "$TMP"
    git status --short sdk daemon | tee -a "$OUT/control/run.log"
    echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
}

live_env() {
    : "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}" "${LIVE_CLONE:?}"
    export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
    export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
    LIVE=$HOME/nca123/bin/live
}

up() {
    live_env
    mkdir -p "$OUT/live"
    {
        echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
    } | tee "$OUT/live/up.log"
    "$LIVE" prepare >>"$OUT/live/up.log" 2>&1 || { tail -5 "$OUT/live/up.log"; exit 2; }
    "$LIVE" enroll >>"$OUT/live/up.log" 2>&1 || { tail -5 "$OUT/live/up.log"; exit 2; }
    "$LIVE" cli m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print({k: d.get(k) for k in ("voter_ids","machine_count","quorum_available")})' | tee -a "$OUT/live/up.log"
    docker exec "$LIVE_PREFIX-m1" nca --version 2>&1 | tee -a "$OUT/live/up.log"
}

build() {
    live_env
    W="$HOME/nca123/$LIVE_CLONE/.run/pycor029-build"
    rm -rf "$W"; mkdir -p "$W/src" "$W/ctx"
    git archive HEAD sdk/python | tar -x -C "$W/src"
    python3 -m pip wheel --no-build-isolation --no-deps --disable-pip-version-check -q -w "$W/ctx" "$W/src/sdk/python" || exit 2
    cp "$HERE/job.py" "$W/ctx/job.py"
    printf 'FROM python:3.11-slim-bookworm\nCOPY *.whl /w/\nRUN pip install --no-index --no-deps --disable-pip-version-check -q /w/*.whl && rm -rf /w\nCOPY job.py /job.py\n' >"$W/ctx/Dockerfile"
    docker build -q -t nca-bl-pycor029-job:1 "$W/ctx" >/dev/null || exit 2
    port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
    docker tag nca-bl-pycor029-job:1 "$port/live/pycor029-job:1"
    docker push -q "$port/live/pycor029-job:1" >/dev/null || exit 2
    mkdir -p "$OUT/live"
    {
        echo "wheel $(basename "$W"/ctx/*.whl) sha256 $(sha256sum "$W"/ctx/*.whl | cut -d' ' -f1)"
        echo "image nca-bl-pycor029-job:1 id $(docker image inspect -f '{{.Id}}' nca-bl-pycor029-job:1); pushed as <subnet>.29:5000/live/pycor029-job:1"
        echo "sdk package tree sha256 $(cd "$W/src/sdk/python/src/nabedra_container_apps" && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
    } | tee "$OUT/live/build.log"
}

live() {
    live_env
    mkdir -p "$OUT/live"
    {
        echo "uptime start $(uptime)"
        "$LIVE" client m2 python3 - <"$HERE/live.py"
        echo "exit code $?"
        echo "uptime end $(uptime)"
    } 2>&1 | tee "$OUT/live/live.log"
}

clean() {
    live_env
    "$LIVE" clean
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX" "$HOME/nca123/$LIVE_CLONE/.run/pycor029-build"
    port_ref=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '/live/pycor029-job:1$|^nca-bl-pycor029-job:1$')
    [ -n "$port_ref" ] && docker image rm $port_ref >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -a --format '{{.Names}}' | grep -c "$LIVE_PREFIX"), networks $(docker network ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), volumes $(docker volume ls --format '{{.Name}}' | grep -c "$LIVE_PREFIX"), images $(docker images --format '{{.Repository}}' | grep -c "pycor029")"
}

case $stage in
    scripted|control|up|build|live|clean) "$stage" ;;
    *) echo "usage: run.sh scripted|control|up|build|live|clean"; exit 2 ;;
esac
