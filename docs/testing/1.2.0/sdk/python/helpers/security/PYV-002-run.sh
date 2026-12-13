#!/usr/bin/env bash
# PYV-002 runner. Everything runs in WSL/Linux with Docker. Run from the repository root.
#   PYV-002-run.sh venvs      fresh venvs with the candidate wheel for each Python in $PYTHONS
#   PYV-002-run.sh loopback   the earlier loopback mode (PYV-002-PYV-003.py PYV-002), once per Python
#   PYV-002-run.sh matrix     the certificate and transport matrix in containers with a modified system trust
#   PYV-002-run.sh controls   the two negative controls (patched copies of the installed package)
#   PYV-002-run.sh live       the live identity comparison (needs the live.sh fixture of $LIVE_PREFIX)
# Environment: WHEEL, OUT (results directory), WORK (scratch), LIVE_PREFIX, LIVE_SUBNET_PREFIX.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
WHEEL=${WHEEL:-$HOME/nca120p/bin/nabedra_container_apps-1.2.0-py3-none-any.whl}
WORK=${WORK:-$HOME/p302tmp}
OUT=${OUT:-$ROOT/docs/testing/1.2.0/sdk/python/evidence/security/assets/PYV-002}
CERTS=${CERTS:-$WORK/certs}
PYTHONS=${PYTHONS:-"3.11 3.14"}
LIVE_PREFIX=${LIVE_PREFIX:-nca-p302}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.206}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_WORK=${LIVE_WORK:-/tmp/$LIVE_PREFIX}
mkdir -p "$OUT" "$WORK"

interpreter() { command -v "python$1" || echo "$HOME/.local/bin/python$1"; }

venvs() {
    local v
    for v in $PYTHONS; do
        rm -rf "$WORK/venv$v"
        "$(interpreter "$v")" -m venv "$WORK/venv$v"
        "$WORK/venv$v/bin/python" -I -m pip --disable-pip-version-check install --no-index --no-deps "$WHEEL" >/dev/null
        "$WORK/venv$v/bin/python" -I -c 'import sys, ssl, nabedra_container_apps as s; print(sys.version.split()[0], ssl.OPENSSL_VERSION, s.__version__, s.__file__)'
    done
}

certs() {
    rm -rf "$CERTS"
    python3 "$HERE/PYV-002-certs.py" "$CERTS" >"$OUT/certificates.json"
}

loopback() {
    local v
    for v in $PYTHONS; do
        "$WORK/venv$v/bin/python" -I "$HERE/PYV-002-PYV-003.py" PYV-002 "$WHEEL" | sed "s/^/{\"python_series\": \"$v\"} /" >"$OUT/loopback-py$v.jsonl"
    done
}

# The matrix runs inside a container of the matching Python image so that the process defaults really
# have a certificate store, with only the "process-default CA" added to it. Offline: no network.
matrix() { # MATRIX_VARIANT=name reruns one variant only
    local v image MATRIX_ARGS=${MATRIX_VARIANT:+--variant $MATRIX_VARIANT}
    [ -d "$CERTS" ] || certs
    for v in $PYTHONS; do
        case $v in 3.11) image=python:3.11-slim-bookworm ;; 3.14) image=python:3.14-slim-trixie ;; *) return 1 ;; esac
        docker run --rm --pull=never --network none -e "MATRIX_ARGS=$MATRIX_ARGS" -v "$WHEEL":/w/"$(basename "$WHEEL")":ro -v "$HERE":/h:ro \
            -v "$CERTS":/certs:ro --name "$LIVE_PREFIX-matrix-$v" "$image" sh -ec '
                cp /certs/system-ca.pem /usr/local/share/ca-certificates/p302-system-ca.crt
                update-ca-certificates >/dev/null 2>&1
                python -m venv /tmp/venv
                /tmp/venv/bin/python -I -m pip --disable-pip-version-check install --no-index --no-deps /w/*.whl >/dev/null
                /tmp/venv/bin/python -s -P /h/PYV-002-matrix.py /certs --wheel /w/*.whl $MATRIX_ARGS
            ' >"$OUT/matrix${MATRIX_VARIANT:+-$MATRIX_VARIANT-rerun}-py$v.jsonl" || echo "matrix py$v exit $?" >&2
    done
}

nofallback() { # the from_env no-fallback check alone (it was added after the first matrix run)
    local v
    [ -d "$CERTS" ] || certs
    for v in $PYTHONS; do
        "$WORK/venv$v/bin/python" -s -P "$HERE/PYV-002-matrix.py" "$CERTS" --variant baseline --only no-fallback \
            --wheel "$WHEEL" >"$OUT/nofallback-py$v.jsonl" || echo "nofallback py$v exit $?" >&2
    done
}

controls() {
    local v control
    [ -d "$CERTS" ] || certs
    for v in $PYTHONS; do
        python3 "$HERE/PYV-002-controls.py" "$WORK/venv$v/lib/python$v/site-packages/nabedra_container_apps" "$WORK/ctl$v" >"$WORK/ctl$v.out"
        for control in san v3; do
            "$WORK/venv$v/bin/python" -s -P "$HERE/PYV-002-matrix.py" "$CERTS" --control $control --sdk-path "$WORK/ctl$v/$control" \
                --wheel "$WHEEL" >"$OUT/control-$control-py$v.jsonl" || echo "control $control py$v exit $?" >&2
        done
    done
    cp "$WORK/ctl${PYTHONS%% *}.out" "$OUT/controls-patch.diff"
}

job_image() { # PYTHON_SERIES BASE_IMAGE -> registry reference of the job image
    local v=$1 base=$2 ctx="$WORK/jobctx$1" push ref tag
    rm -rf "$ctx"
    mkdir -p "$ctx"
    cp "$WHEEL" "$HERE/PYV-002-job.py" "$ctx/"
    printf 'FROM %s\nCOPY *.whl /tmp/\nRUN pip install --no-index --no-deps /tmp/*.whl && rm /tmp/*.whl\nCOPY PYV-002-job.py /job.py\n' "$base" >"$ctx/Dockerfile"
    tag=live/p302-sdkjob${v//./}:1
    push=$(sed 's@/live/.*@@' "$LIVE_WORK/registry-push-ref")
    docker build -q -t "$push/$tag" "$ctx" >/dev/null
    docker push -q "$push/$tag" >/dev/null
    printf '%s/%s\n' "$LIVE_SUBNET_PREFIX.29:5000" "$tag"
}

live() {
    local v image base
    for v in $PYTHONS; do
        case $v in 3.11) base=python:3.11-slim-bookworm ;; 3.14) base=python:3.14-slim-trixie ;; esac
        image=$(job_image "$v" "$base")
        "$WORK/venv$v/bin/python" -s -P "$HERE/PYV-002-live.py" "$image" >"$OUT/live-py$v.jsonl"
    done
}

# The live 1.1.0 daemon: one disposable machine container, its own network (run after live.sh clean).
V2=$LIVE_PREFIX-v2
V2_NET=$LIVE_PREFIX-net
V2_IP=$LIVE_SUBNET_PREFIX.41
NCA_V1=${NCA_V1:-$HOME/nca120p/bin/nca-1.1}

v2up() {
    local deadline
    docker network inspect "$V2_NET" >/dev/null 2>&1 ||
        docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$LIVE_SUBNET_PREFIX.1" "$V2_NET" >/dev/null
    docker run -d --name "$V2" --hostname v2 --privileged --cgroupns=private --cpus 2 --memory 3g \
        --network "$V2_NET" --ip "$V2_IP" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
        -v "$V2-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro nca-live-machine:1 >/dev/null
    deadline=$((SECONDS + 90))
    until docker exec "$V2" systemctl is-active --quiet multi-user.target; do
        [ $SECONDS -lt $deadline ] || { echo "systemd did not boot in $V2" >&2; return 1; }
        sleep 2
    done
    until docker exec "$V2" docker version >/dev/null 2>&1; do
        [ $SECONDS -lt $deadline ] || { echo "inner docker did not start in $V2" >&2; return 1; }
        sleep 2
    done
    docker save busybox:stable | docker exec -i "$V2" docker load >/dev/null
    docker cp "$NCA_V1" "$V2:/usr/local/bin/nca"
    docker exec "$V2" nca install >/dev/null
    until docker exec "$V2" test -S /run/nca/nca.sock; do
        [ $SECONDS -lt $deadline ] || { echo "no NCA socket in $V2" >&2; return 1; }
        sleep 2
    done
    umask 077
    docker exec "$V2" nca --json init --name "$V2" --advertise "$V2_IP:7400" | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_key"])' >"$WORK/v2.key"
    docker exec "$V2" nca version
}

# One ordinary app so that the 1.1 cluster has a nonzero revision and app list to compare (1.1 declaration format).
v2seed() {
    printf '%s' '{"id": "p302-keep", "pod_spec": {"image": "busybox:stable", "port": 8080, "cpu": 0.25, "memory": 268435456, "max_cpu": null, "max_memory": null, "env": {}, "command": ["sleep", "3600"], "health": null, "metrics_port": null}, "scale": 1, "routes": [], "volumes": {}, "labels": {}, "handlers": []}' |
        docker exec -i "$V2" nca --json app deploy -f - >"$OUT/v2-seed-deploy.json"
    sleep 20
    docker exec "$V2" nca --json apps >"$OUT/v2-apps-before.json"
}

v2down() {
    docker rm -fv "$V2" >/dev/null 2>&1 || true
    docker volume rm "$V2-docker" >/dev/null 2>&1 || true
    docker network rm "$V2_NET" >/dev/null 2>&1 || true
    sudo -n nft delete table ip p302 >/dev/null 2>&1 || true
    rm -f "$WORK/v2.key"
}

v2run() {
    local v
    sudo -n nft delete table ip p302 >/dev/null 2>&1 || true
    sudo -n nft add table ip p302
    sudo -n nft add chain ip p302 out '{ type filter hook output priority 0; }'
    sudo -n nft add rule ip p302 out ip daddr "$V2_IP" tcp dport 7400 counter
    sudo -n nft add rule ip p302 out ip daddr "$V2_IP" tcp dport 7400 tcp flags '& (syn | ack) == syn' counter
    for v in $PYTHONS; do
        PYV_NFT_TABLE=p302 "$WORK/venv$v/bin/python" -s -P "$HERE/PYV-002-v2.py" "$V2" "https://$V2_IP:7400" "$WORK/v2.key" \
            >"$OUT/v2-py$v.jsonl" || echo "v2 py$v exit $?" >&2
    done
    sudo -n nft list table ip p302 >"$OUT/v2-nft-counters.txt"
}

"$@"
