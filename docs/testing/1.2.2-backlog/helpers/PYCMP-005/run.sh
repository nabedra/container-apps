#!/usr/bin/env bash
# PYCMP-005: the SDK on Python 3.10 to 3.14. Stages, run one after the other (never in parallel):
#   build      wheel from `git archive HEAD sdk/python`, its sha256, the sha256 of the package files of the commit
#   venvs      a fresh venv per version (3.10 refuses), `pip install --no-index <wheel>`, probe.py ident from an empty directory
#   suite      the old live suite (sdk/python/tests/live, a copy outside the clone) on 3.13, and inventory.py
#   certs LBL  the certificates of the machines and their Authority Key Identifier (LBL = before | after)
#   ctx        the TLS context the SDK uses for a real connection, per version, and strict status() per controller
#   e2e        e2e.py on 3.11, 3.12, 3.13, 3.14 in turn, then compare.py (the pass rule)
#   negctl     the scripted HTTPS endpoint without an Authority Key Identifier, on every version, and the mutant on 3.13
#   restart    restart the daemon of m4 and wait until the cluster is whole (then: certs after, ctx_after)
#   ctx_after  strict status() against each controller on 3.13 and 3.14 after the restart
#   clean      remove the work directory (venvs, wheel, copies) and the cluster
# Needs the live cluster (`live prepare && live enroll` with the prefix below), python3.10 to 3.13 in ~/.local/bin,
# python3 = 3.14 with `cryptography`, openssl, and network for pip (PyPI) only in `build` (build, setuptools, wheel).
# Usage: bash run.sh STAGE [ARG]...      Logs: ../../evidence/assets/PYCMP-005/
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycmp005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t15}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
W=${P5WORK:-$HOME/nca123/p5work}
OUT=$HERE/../../evidence/assets/PYCMP-005
S=$LIVE_SUBNET_PREFIX
declare -A PY=([3.10]="$HOME/.local/bin/python3.10" [3.11]="$HOME/.local/bin/python3.11" [3.12]="$HOME/.local/bin/python3.12"
               [3.13]="$HOME/.local/bin/python3.13" [3.14]=/usr/bin/python3)
VERSIONS="3.11 3.12 3.13 3.14"
mkdir -p "$OUT" "$W"

stamp() { { echo "$(date -u +%FT%TZ) $1: $(uptime | sed 's/.*load average/load average/')"; } >>"$OUT/uptime.txt"; }
redact() { python3 "$HERE/redact.py"; }
live_env() {  # the client's environment; the key is read here and goes only into the child's environment
    export NCA_ENDPOINT=https://$S.1${1:-2}:7400 NCA_API_KEY=$(cat "$LIVE_WORK/api_key") NCA_FIXTURE_IMAGE=$S.29:5000/live/busybox:stable
}
vpy() { echo "$W/venv-$1/bin/python"; }

build() {
    stamp "build start"
    rm -rf "$W/src" "$W/dist" "$W/neutral"; mkdir -p "$W/src" "$W/dist" "$W/neutral"
    git -C "$REPO" archive HEAD sdk/python | tar -x -C "$W/src"
    {
        echo "commit $(git -C "$REPO" rev-parse HEAD)"
        echo "sdk/python tree $(git -C "$REPO" rev-parse HEAD:sdk/python)"
        echo "git status of sdk/python and daemon: $(git -C "$REPO" status --porcelain -- sdk daemon aws-handler | wc -l) lines"
    } >"$OUT/commit.txt"
    if [ ! -x "$W/tools/bin/python" ]; then
        "${PY[3.11]}" -m venv "$W/tools" && "$W/tools/bin/python" -m pip install -q --disable-pip-version-check build setuptools wheel
    fi
    "$W/tools/bin/python" -m pip list --format=freeze --disable-pip-version-check >"$OUT/build-tools.txt"
    "$W/tools/bin/python" -m build --no-isolation --wheel --outdir "$W/dist" "$W/src/sdk/python" >"$OUT/build.log" 2>&1
    echo "build exit $?" | tee -a "$OUT/commit.txt"
    ( cd "$W/dist" && sha256sum ./*.whl ) | tee -a "$OUT/commit.txt"
    python3 - "$W" <<'EOF'
import hashlib, json, sys
from pathlib import Path
w = Path(sys.argv[1])
pkg = w / "src/sdk/python/src"
files = {p.relative_to(pkg).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(pkg.rglob("nabedra_container_apps/**/*.py"))}
(w / "git.json").write_text(json.dumps(files))
print(f"{len(files)} package .py files of the commit; sha256 over names and bytes:",
      hashlib.sha256("".join(f"{n}\0{h}\0" for n, h in files.items()).encode()).hexdigest())
EOF
    stamp "build end"
}

venvs() {
    stamp "venvs start"
    local wheel; wheel=$(ls "$W"/dist/*.whl)
    for v in 3.10 $VERSIONS; do
        rm -rf "$W/venv-$v"
        "${PY[$v]}" -m venv "$W/venv-$v" || { echo "venv $v failed"; continue; }
        "$W/venv-$v/bin/python" --version >"$OUT/python-$v.txt" 2>&1
        "$W/venv-$v/bin/python" -c "import ssl,sys;print(sys.version.split()[0], ssl.OPENSSL_VERSION, sys.executable)" >>"$OUT/python-$v.txt"
        "$W/venv-$v/bin/python" -m pip --version >>"$OUT/python-$v.txt" 2>&1
        {
            echo "\$ pip install --no-index --disable-pip-version-check $(basename "$wheel")   (python $v)"
            "$W/venv-$v/bin/python" -m pip install --no-index --disable-pip-version-check "$wheel"
            echo "pip exit code $?"
        } >"$OUT/pip-install-$v.log" 2>&1
        tail -3 "$OUT/pip-install-$v.log"
        if [ "$v" = 3.10 ]; then
            { "$W/venv-3.10/bin/python" -m pip list --disable-pip-version-check; "$W/venv-3.10/bin/python" -I -c "import nabedra_container_apps" 2>&1 | tail -1; } >"$OUT/after-refusal-3.10.txt"
            cat "$OUT/after-refusal-3.10.txt"
        else
            ( cd "$W/neutral" && "$W/venv-$v/bin/python" -I -B "$HERE/probe.py" ident "$wheel" "$W/git.json" ) >"$OUT/ident-$v.json"
            python3 -c "import json,sys;d=json.load(open('$OUT/ident-$v.json'));print('$v', {k:d[k] for k in ('python','package_dir','in_site_packages','version','metadata_version','py_files','equal_wheel','equal_git','sys_path_has_clone','has_py_typed')})"
        fi
    done
    stamp "venvs end"
}

suite() {
    stamp "suite start"
    live_env 2
    rm -rf "$W/suite"; mkdir -p "$W/suite"; cp -r "$W/src/sdk/python/tests" "$W/suite/tests"
    export NCA_LIVE_IMAGE=$NCA_FIXTURE_IMAGE NCA_LIVE_PREFIX=p5old
    ( cd "$W/suite" && timeout 900 "$(vpy 3.13)" -I -B "$HERE/inventory.py" "$W/suite/tests/live" ) 2>&1 | redact >"$OUT/suite-inventory.txt"
    ( cd "$W/suite" && timeout 900 "$(vpy 3.13)" -I -B -m unittest discover -v -s tests/live -t . ) 2>&1 | redact >"$OUT/suite-3.13.log"
    echo "unittest exit ${PIPESTATUS[0]}" >>"$OUT/suite-3.13.log"
    tail -25 "$OUT/suite-3.13.log"
    stamp "suite end"
}

certs() {
    stamp "certs $1 start"
    live_env 2
    python3 "$HERE/certs.py" --label "$1" --out "$OUT" --ips "m1=$S.11,m2=$S.12,m4=$S.14,m3=$S.13" 2>&1 | redact | tee "$OUT/certs-$1.log"
    stamp "certs $1 end"
}

ctx() {
    stamp "ctx start"
    live_env 2
    for v in $VERSIONS; do
        "$(vpy $v)" -I -B "$HERE/probe.py" ctx 2>&1 | redact >"$OUT/ctx-$v.json"
        python3 -c "import json;d=json.load(open('$OUT/ctx-$v.json'));print('$v',{k:d[k] for k in ('python','status_type','context_is_transport_ctx','verify_flags_at_connect','VERIFY_X509_STRICT_set','flags_named','verify_mode','check_hostname','contrast_bare_context_flags','contrast_default_context_flags')})"
    done
    for v in 3.13 3.14; do
        for m in 1 2 4; do
            live_env $m
            "$(vpy $v)" -I -B "$HERE/probe.py" ctx 2>&1 | redact >"$OUT/ctx-$v-m$m.json"
            python3 -c "import json;d=json.load(open('$OUT/ctx-$v-m$m.json'));print('$v m$m',d['status_type'],'strict',d['VERIFY_X509_STRICT_set'])"
        done
    done
    stamp "ctx end"
}

e2e() {
    stamp "e2e start"
    live_env 2
    export PYCMP5_EXPECTED="$HERE/../PYCOR-012/expected.txt" PYCMP5_WORK="$W/e2e-scratch"
    mkdir -p "$PYCMP5_WORK"
    for v in $VERSIONS; do
        stamp "e2e $v start"
        "$(vpy $v)" -I -B "$HERE/probe.py" state 2>&1 | redact >"$OUT/state-before-$v.json"
        ( cd "$W/neutral" && timeout 1500 "$(vpy $v)" -I -B "$HERE/e2e.py" --out "$OUT/e2e-$v.json" ) 2>&1 | redact >"$OUT/e2e-$v.log"
        echo "e2e $v exit ${PIPESTATUS[0]}"
        "$(vpy $v)" -I -B "$HERE/probe.py" state 2>&1 | redact >"$OUT/state-after-$v.json"
        grep -E "^(CHECK .* FAIL|COVERAGE|SUMMARY)" "$OUT/e2e-$v.log" | cut -c1-400
        stamp "e2e $v end"
    done
    rm -rf "$PYCMP5_WORK"
    python3 "$HERE/compare.py" "$OUT" | tee "$OUT/compare.log"
    stamp "e2e end"
}

negctl() {
    stamp "negctl start"
    python3 "$HERE/negctl.py" --work "$W/negctl" --out "$OUT" --probe "$HERE/probe.py" \
        $(for v in $VERSIONS; do printf -- '--python %s=%s ' "$v" "$(vpy $v)"; done) --mutant-python "3.13=$(vpy 3.13)" 2>&1 | tee "$OUT/negctl.log"
    stamp "negctl end"
}

restart() {
    stamp "restart start"
    docker exec "$LIVE_PREFIX-m4" systemctl restart nca
    sleep 5
    for i in $(seq 1 40); do
        if ~/nca123/bin/live cli m1 machines 2>/dev/null | python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items)!=4 or any(m["state"]!="active" for m in items))'; then
            echo "cluster whole again after about $((5 + i * 3)) s"; break
        fi
        sleep 3
    done
    ~/nca123/bin/live cli m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters", len(d["voter_ids"]), "quorum", d["quorum_available"], "machines", d["machine_count"])'
    stamp "restart end"
}

ctx_after() {  # strict status() against each controller on 3.13 and 3.14, after the restart
    stamp "ctx after restart start"
    for v in 3.13 3.14; do
        for m in 1 2 4; do
            live_env $m
            "$(vpy $v)" -I -B "$HERE/probe.py" ctx 2>&1 | redact >"$OUT/ctx-after-restart-$v-m$m.json"
            python3 -c "import json;d=json.load(open('$OUT/ctx-after-restart-$v-m$m.json'));print('after restart $v m$m',d['status_type'],'strict',d['VERIFY_X509_STRICT_set'],d['verify_flags_at_connect'])"
        done
    done
    stamp "ctx after restart end"
}

clean() {
    rm -rf "$W"
    ~/nca123/bin/live clean
    echo "left with the prefix: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
}

stage=${1:-}; shift || true
case $stage in
    build|venvs|suite|ctx|e2e|negctl|restart|ctx_after|clean) "$stage" "$@" ;;
    certs) certs "$@" ;;
    *) echo "usage: run.sh build|venvs|suite|certs before|ctx|e2e|negctl|restart|certs after|clean"; exit 2 ;;
esac
