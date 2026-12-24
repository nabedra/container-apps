# Sourced by the aws.sh of the older records that 1.2.6 reruns (VCERT-001..004, COR-079..084,
# FT-026..028). Runs from the root of the commit on a test machine (scripts/aws/check).
set -uo pipefail
ROOT=$PWD
OLD=$ROOT/docs/testing/1.2.2-backlog/helpers
COMMON=$ROOT/docs/testing/1.2.6/daemon/helpers/shared/older-a
export LIVE_CLONE=int MX_TIMEOUT=300
bad=0

# verdict SENTENCE STATUS DETAIL: one result line; any status but 0 fails the record.
verdict() {
    if [ "$2" = 0 ]; then printf 'PASS %s: %s\n' "$1" "${3:-}"; else printf 'FAIL %s: %s\n' "$1" "${3:-}"; bad=1; fi
}
has() { grep -qE -- "$1" "$2" 2>/dev/null; echo $?; }
finish() { exit "$bad"; }

# cluster PREFIX SUBNET: names the Docker machines and puts the live fixture in place.
cluster() {
    export LIVE_PREFIX=$1 LIVE_SUBNET_PREFIX=$2 LIVE_WORK=$HOME/nca123/live-$1
    mkdir -p "$LIVE_WORK" "$HOME/nca123/bin"
    rm -f "$HOME/nca123/bin/live"
    install -m 755 "$COMMON/live" "$HOME/nca123/bin/live"
}

# adapted SCRIPT: a copy next to SCRIPT (its relative paths keep working) that uses `nca setup`
# where SCRIPT calls `nca install` (with its wait for the socket) and `nca init`.
adapted() {
    local copy=${1%.sh}.aws.sh
    sed -E -e '/nca install >/,+1d' -e 's/(nca --json|nca_on m1) init --name/\1 setup --name/' \
        -e 's/timeout 120 docker exec/timeout 300 docker exec/' "$1" >"$copy"
    if grep -qE 'nca install|init --name' "$copy"; then echo "could not adapt $1" >&2; return 1; fi
    printf '%s\n' "$copy"
}

# round OUT BINARY ENROLL CMD...: a fresh cluster of BINARY, enrolled by ENROLL (a script, or `live`),
# then CMD, then the cluster is removed.
round() {
    local out=$1 enroll=$3
    export NCA_BIN=$2
    shift 3
    mkdir -p "$out"
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" prepare >"$out/prepare.log" 2>&1 || { tail -n 20 "$out/prepare.log"; return 1; }
    if [ "$enroll" = live ]; then
        timeout 900 "$HOME/nca123/bin/live" enroll >"$out/enroll.log" 2>&1
    else
        timeout 900 bash "$enroll" >"$out/enroll.log" 2>&1
    fi || { tail -n 20 "$out/enroll.log"; "$HOME/nca123/bin/live" clean; return 1; }
    "$@"
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
}

# A control's steps are meant to fail: keep scripts/run/check.sh from reading them as the record's.
as_control() {
    find "$1" -name '*.txt' -exec sed -i -E 's/^([A-Za-z0-9_.-]+) exit ([0-9]+)$/\1 ended with \2/' {} +
}

# lines FILE: the old check's own result lines.
lines() { grep -aE '(PASS|FAIL|^ok  |RESULT)' "$1" 2>/dev/null | cut -c1-400 | head -n 120; }

# rows RESULTS_JSON RECORD: the observations of one VCERT record (and of the setup); fails on a
# failed one, and when the record has none that passed.
rows() {
    python3 - "$1" "$2" <<'PY'
import json, sys
obs = json.load(open(sys.argv[1]))["observations"]
mine = [o for o in obs if o["record"] in (sys.argv[2], "SETUP")]
for o in mine:
    word = {"pass": "PASS", "fail": "FAIL"}.get(o["verdict"], "INFO")
    print(word, o["record"], o["name"], "|", str(o["observed"])[:300])
ok = any(o["record"] == sys.argv[2] and o["verdict"] == "pass" for o in mine)
sys.exit(0 if ok and not any(o["verdict"] == "fail" for o in mine) else 1)
PY
}

# fixed_tests RUST_TEST...: the record's tests of the repository suites, built on this machine.
fixed_tests() {
    local log=$RECORD_OUT/fixed-tests.log
    (
        set -e
        export DEBIAN_FRONTEND=noninteractive
        sudo apt-get install -y -q build-essential pkg-config cmake clang >/dev/null
        command -v cargo >/dev/null || [ -x "$HOME/.cargo/bin/cargo" ] ||
            curl -fsSL https://sh.rustup.rs | sh -s -- -y -q --default-toolchain none --profile minimal
        export PATH=$HOME/.cargo/bin:$PATH
        rustup toolchain install 1.94.1 --profile minimal
        cd daemon
        timeout 1500 cargo test --locked --features integration-faults --test v3_certificates -- "$@"
    ) >"$log" 2>&1
    local status=$?
    grep -aE '^test |test result' "$log"
    [ $status = 0 ] || tail -n 30 "$log"
    verdict "fixed test v3_certificates $*" "$status" "$(grep -a 'test result' "$log" | tail -n 1)"
    PYTHONPATH=sdk/python/src timeout 300 python3 -m unittest discover -s sdk/python/tests -p test_certificates.py \
        >"$RECORD_OUT/sdk-tests.log" 2>&1
    verdict "fixed test sdk test_certificates.py" "$?" "$(tail -n 3 "$RECORD_OUT/sdk-tests.log" | tr '\n' ' ')"
}
