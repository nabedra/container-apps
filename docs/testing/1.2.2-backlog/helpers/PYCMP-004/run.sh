#!/usr/bin/env bash
# PYCMP-004: the SDK wheel alone in a new venv, on Linux (WSL, 3.11 to 3.14) and on Windows (portable CPython 3.11 to 3.14).
# Stages, run one after the other (never in parallel):
#   build        the product wheel from `git archive HEAD sdk/python`, and the control wheel (same tree, `import requests` added
#                at the top of _units.py), each with `python -m build --no-isolation --wheel`
#   venvs        one new venv per Python version for each wheel (venv-V, cvenv-V), `pip install --no-index --no-deps WHEEL`
#   envs         envcheck.py in every venv (pip list, pip check, METADATA)
#   e2e          the suite inside the product venvs, with the sys.modules recorder (insuite.py), then state of the cluster
#   tidy         removes what an interrupted run left in the cluster (tidy.py)
#   control      the same command in the control venvs (it must fail at once)
#   relay start|stop   the TCP relay for the Windows run (127.0.0.1:RELAY_PORT in WSL -> the controller m2)
#   kit WINDIR   copies the wheels and the scripts to the Windows work folder (WINDIR is the folder as WSL sees it)
#   fromwin WINDIR   copies the masked export of the Windows run into evidence/assets
#   compare      compare8.py over the 8 environments (and the control)
#   clean        removes the work directory, the relay and the cluster
# Needs the cluster (`live prepare && live enroll` with the prefix below), python3.11 to 3.13 in ~/.local/bin, python3 = 3.14,
# and network for pip only in `build` (build, setuptools, wheel).
# Usage: bash run.sh STAGE [ARG]...      Logs: ../../evidence/assets/PYCMP-004/
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
H5=$HERE/../PYCMP-005
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycmp004} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t15}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
W=${P4WORK:-$HOME/nca123/p4work}
OUT=$HERE/../../evidence/assets/PYCMP-004
S=$LIVE_SUBNET_PREFIX
RELAY_PORT=${RELAY_PORT:-38412}
declare -A PY=([3.11]="$HOME/.local/bin/python3.11" [3.12]="$HOME/.local/bin/python3.12"
               [3.13]="$HOME/.local/bin/python3.13" [3.14]=/usr/bin/python3)
VERSIONS="3.11 3.12 3.13 3.14"
mkdir -p "$OUT/control" "$W"

stamp() { echo "$(date -u +%FT%TZ) $1: $(uptime | sed 's/.*load average/load average/')" >>"$OUT/uptime.txt"; }
live_env() {  # the key goes only into the environment of the child processes
    export NCA_ENDPOINT=https://$S.12:7400 NCA_API_KEY=$(cat "$LIVE_WORK/api_key") NCA_FIXTURE_IMAGE=$S.29:5000/live/busybox:stable
}
vpy() { echo "$W/$1/bin/python"; }

build() {
    stamp "build start"
    rm -rf "$W/src" "$W/src-ctl" "$W/dist" "$W/dist-ctl"; mkdir -p "$W/src" "$W/dist" "$W/dist-ctl"
    git -C "$REPO" archive HEAD sdk/python | tar -x -C "$W/src"
    cp -rL "$W/src" "$W/src-ctl"
    {
        echo "commit $(git -C "$REPO" rev-parse HEAD)"
        echo "sdk/python tree $(git -C "$REPO" rev-parse HEAD:sdk/python)"
        echo "git status of sdk/python, daemon and aws-handler: $(git -C "$REPO" status --porcelain -- sdk daemon aws-handler | wc -l) lines"
        echo "e2e.py sha256 $(sha256sum "$H5/e2e.py" | cut -d' ' -f1)  (helpers/PYCMP-005/e2e.py, git blob $(git -C "$REPO" rev-parse HEAD:docs/testing/1.2.2-backlog/helpers/PYCMP-005/e2e.py))"
        echo "pyproject: $(grep -n '^dependencies' "$W/src/sdk/python/pyproject.toml")"
    } >"$OUT/commit.txt"
    if [ ! -x "$W/tools/bin/python" ]; then
        "${PY[3.11]}" -m venv "$W/tools" && "$W/tools/bin/python" -m pip install -q --disable-pip-version-check build setuptools wheel
    fi
    "$W/tools/bin/python" -m pip list --format=freeze --disable-pip-version-check >"$OUT/build-tools.txt"
    "$W/tools/bin/python" -m build --no-isolation --wheel --outdir "$W/dist" "$W/src/sdk/python" >"$OUT/build.log" 2>&1
    echo "build exit $?" | tee -a "$OUT/commit.txt"
    # the control: one line, `import requests`, in _units.py (imported by the package's __init__ at import time)
    python3 - "$W/src-ctl/sdk/python/src/nabedra_container_apps/_units.py" <<'EOF' | tee -a "$OUT/commit.txt"
import sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
needle = "from .errors import ValidationError\n"
assert s.count(needle) == 1
open(p, "w", encoding="utf-8", newline="\n").write(s.replace(needle, "import requests  # control: not stdlib\n" + needle))
print("control mutation: one line `import requests` added to sdk/python/src/nabedra_container_apps/_units.py before `from .errors import ValidationError`")
EOF
    "$W/tools/bin/python" -m build --no-isolation --wheel --outdir "$W/dist-ctl" "$W/src-ctl/sdk/python" >"$OUT/build-control.log" 2>&1
    echo "control build exit $?" | tee -a "$OUT/commit.txt"
    ( cd "$W/dist" && sha256sum ./*.whl ) | sed 's/^/product wheel sha256 /' | tee -a "$OUT/commit.txt"
    ( cd "$W/dist-ctl" && sha256sum ./*.whl ) | sed 's/^/control wheel sha256 /' | tee -a "$OUT/commit.txt"
    diff <(cd "$W/src/sdk/python" && find src -type f | sort | xargs sha256sum) <(cd "$W/src-ctl/sdk/python" && find src -type f | sort | xargs sha256sum) | sed 's/^/source diff product vs control: /' | tee -a "$OUT/commit.txt" | cut -c1-120
    python3 - "$W/dist"/*.whl <<'EOF' | tee "$OUT/wheel-contents.txt"
import sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
for n in z.namelist():
    print(n)
print("--- METADATA")
print(z.read([n for n in z.namelist() if n.endswith("METADATA")][0]).decode().split("\n\n")[0])
print("--- WHEEL")
print(z.read([n for n in z.namelist() if n.endswith("/WHEEL")][0]).decode())
EOF
    stamp "build end"
}

venvs() {
    stamp "venvs start"
    for v in $VERSIONS; do
        for kind in product control; do
            local dir=venv-$v wheel dest=$OUT; wheel=$(ls "$W"/dist/*.whl)
            [ $kind = control ] && { dir=cvenv-$v; wheel=$(ls "$W"/dist-ctl/*.whl); dest=$OUT/control; }
            rm -rf "$W/$dir"
            "${PY[$v]}" -m venv "$W/$dir" || { echo "venv $dir failed"; continue; }
            "$W/$dir/bin/python" -c "import ssl,sys;print(sys.version.split()[0], ssl.OPENSSL_VERSION, sys.executable)" >"$dest/python-linux-$v.txt" 2>&1
            "$W/$dir/bin/python" -m pip --version >>"$dest/python-linux-$v.txt" 2>&1
            {
                echo "\$ python -I -m pip install --no-index --no-deps --disable-pip-version-check $(basename "$wheel")   (linux $v, $kind wheel)"
                "$W/$dir/bin/python" -I -m pip install --no-index --no-deps --disable-pip-version-check "$wheel"
                echo "pip exit code $?"
            } >"$dest/pip-install-linux-$v.log" 2>&1
            echo "$kind $v: $(tail -1 "$dest/pip-install-linux-$v.log")"
        done
    done
    stamp "venvs end"
}

envs() {
    for v in $VERSIONS; do
        for kind in product control; do
            local dir=venv-$v wheel dest=$OUT; wheel=$(ls "$W"/dist/*.whl)
            [ $kind = control ] && { dir=cvenv-$v; wheel=$(ls "$W"/dist-ctl/*.whl); dest=$OUT/control; }
            ( cd "$W" && "$W/$dir/bin/python" -I -B -X utf8 "$HERE/envcheck.py" --wheel "$wheel" --out "$dest/env-linux-$v.json" --text "$dest/envtext-linux-$v.txt" ) | cut -c1-400
        done
    done
}

e2e() {  # e2e [VERSION...]; with P4RERUN=1 the files go to a folder `rerun` (a failed part, run again once)
    local versions=${*:-$VERSIONS} dest=$OUT
    [ -n "${P4RERUN:-}" ] && { dest=$dest/rerun; mkdir -p "$dest"; }
    stamp "e2e start${P4RERUN:+ (rerun)}"
    live_env
    export PYCMP5_EXPECTED="$HERE/../PYCOR-012/expected.txt" PYCMP5_WORK="$W/e2e-scratch"
    mkdir -p "$PYCMP5_WORK" "$W/neutral"
    for v in $versions; do
        stamp "e2e linux $v start${P4RERUN:+ (rerun)}"
        "$(vpy venv-$v)" -I -B "$H5/probe.py" state >"$dest/state-before-linux-$v.json" 2>&1
        ( cd "$W/neutral" && timeout 1500 "$(vpy venv-$v)" -I -B -X utf8 "$HERE/insuite.py" --e2e "$H5/e2e.py" --out "$dest/e2e-linux-$v.json" \
              --modules "$dest/modules-linux-$v.json" --log "$dest/e2e-linux-$v.log" --label "linux-$v" )
        echo "e2e linux $v exit $?"
        "$(vpy venv-$v)" -I -B "$H5/probe.py" state >"$dest/state-after-linux-$v.json" 2>&1
        grep -E "^(CHECK .* FAIL|COVERAGE|SUMMARY|RECORDER|STATIC|CLASSIFIER)" "$dest/e2e-linux-$v.log" | cut -c1-300
        stamp "e2e linux $v end${P4RERUN:+ (rerun)}"
    done
    rm -rf "$PYCMP5_WORK"
    stamp "e2e end${P4RERUN:+ (rerun)}"
}

control() {
    stamp "control linux start"
    live_env
    export PYCMP5_EXPECTED="$HERE/../PYCOR-012/expected.txt" PYCMP5_WORK="$W/e2e-scratch"
    mkdir -p "$PYCMP5_WORK" "$W/neutral"
    for v in $VERSIONS; do
        ( cd "$W/neutral" && timeout 600 "$(vpy cvenv-$v)" -I -B -X utf8 "$HERE/insuite.py" --e2e "$H5/e2e.py" --out "$OUT/control/e2e-linux-$v.json" \
              --modules "$OUT/control/modules-linux-$v.json" --log "$OUT/control/e2e-linux-$v.log" --label "control-linux-$v" )
        echo "control linux $v exit $?"
        tail -4 "$OUT/control/e2e-linux-$v.log" | cut -c1-200
    done
    rm -rf "$PYCMP5_WORK"
    stamp "control linux end"
}

tidy() {  # removes what an interrupted e2e.py run left in the cluster (uses the Linux 3.14 venv and the m2 endpoint)
    live_env
    "$(vpy venv-3.14)" -I -B "$HERE/tidy.py"
    "$(vpy venv-3.14)" -I -B "$H5/probe.py" state
}

relay() {
    case ${1:-} in
        start) nohup python3 "$HERE/relay.py" "$RELAY_PORT" "$S.12" 7400 --seconds 10800 >"$W/relay.log" 2>&1 &
               echo $! >"$W/relay.pid"; sleep 1; cat "$W/relay.log" ;;
        stop)  [ -f "$W/relay.pid" ] && kill "$(cat "$W/relay.pid")" 2>/dev/null; sleep 1; tail -3 "$W/relay.log"; cp "$W/relay.log" "$OUT/relay.log" ;;
        *) echo "relay start|stop"; return 2 ;;
    esac
}

kit() {  # $1 = the Windows work folder as WSL sees it
    local dir=$1/kit; rm -rf "$dir"; mkdir -p "$dir"
    cp "$W"/dist/*.whl "$dir/"; mkdir -p "$dir/control"; cp "$W"/dist-ctl/*.whl "$dir/control/"
    cp "$HERE/insuite.py" "$HERE/envcheck.py" "$HERE/route.py" "$H5/e2e.py" "$HERE/../PYCOR-012/expected.txt" "$dir/"
    ( cd "$dir" && sha256sum ./*.whl ./control/*.whl )
}

fromwin() {  # $1 = the Windows work folder as WSL sees it; the export folder is already masked by windows.ps1
    cp -r "$1"/export/. "$OUT/"
    ls "$OUT" | wc -l
}

compare() {
    python3 "$HERE/compare8.py" "$OUT" | tee "$OUT/compare.log"
    python3 "$HERE/compare8.py" "$OUT/control" --control | tee "$OUT/control/compare.log"
}

clean() {
    rm -rf "$W"
    ~/nca123/bin/live clean
    echo "left with the prefix: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
}

stage=${1:-}; shift || true
case $stage in
    build|venvs|envs|e2e|control|tidy|relay|kit|fromwin|compare|clean) "$stage" "$@" ;;
    *) echo "usage: run.sh build|venvs|envs|e2e|control|relay start|stop|kit WINDIR|fromwin WINDIR|compare|clean"; exit 2 ;;
esac
