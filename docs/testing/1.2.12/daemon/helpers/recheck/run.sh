#!/usr/bin/env bash
# The checks of six older records on another build, on Docker machines of this computer.
#
#   run.sh ID BINARY OUT [CONTROL]    ID: VROLL-001 VROLL-002 VSC-002 VNET-003 COR-081 COR-082; OUT: a new directory
#
# Every check is the one of its record, run from a work copy. The copy differs in names (nca-older-*), in taking
# images that are here instead of pulling them, and in a load limit of 8. What a record says and what
# its check judges stay as they are. CONTROL is for COR-081: a build with every-allocated.patch of 1.2.6. Not run
# here: the control builds of VROLL-001, VROLL-002 and COR-082, and k3s beside VROLL-002, whose image is not on this
# computer. VSC-002 shows its two "deterministic" sentences live (vsc002.py).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
id=${1:?the record} binary=$(realpath "${2:?the nca binary}") out=${3:?a new directory} control=${4:+$(realpath "$4")}
mkdir -p "$(dirname "$out")"
mkdir "$out"
out=$(realpath "$out")
testing=$root/docs/testing
copy=$testing/recheck-work
name=nca-older-$(tr -d - <<<"${id,,}")
export PYTHONDONTWRITEBYTECODE=1

leave() {
    local code=$?
    set +e
    docker ps -aq --filter "name=^/$name" | xargs -r docker rm -f -v >/dev/null 2>&1 || true
    docker volume ls -q | { grep "^$name" || true; } | xargs -r docker volume rm >/dev/null 2>&1 || true
    docker network ls --format '{{.Name}}' | { grep "^$name" || true; } | xargs -r docker network rm >/dev/null 2>&1 || true
    docker image rm "$name-app:1" "$name-machine:1" >/dev/null 2>&1 || true
    rm -rf "$copy" "$testing/older-a-work" "$root/older-a-work"
    [ -z "${home:-}" ] || sudo rm -rf "$home"
    cat /proc/loadavg >>"$out/environment.txt"
    exit "$code"
}
trap leave EXIT

# take FROM...: the helpers of the record in the work copy, at the depth from which they find the repository.
take() { mkdir -p "$copy/daemon/helpers" && cp -a "$@" "$copy/daemon/helpers/"; }
# change FILE FROM TO: one line of the copy, which has to be there.
change() {
    grep -qF -- "$2" "$1" || { echo "$1 has no line with: $2" >&2; exit 2; }
    python3 - "$@" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path, encoding="utf-8").read()
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
}

version=$("$binary" --version)
{
    echo "$id $version"
    sha256sum "$binary" | cut -d' ' -f1
    [ -z "$control" ] || echo "control $(sha256sum "$control" | cut -d' ' -f1)"
    git -C "$root" rev-parse HEAD
    uname -r
    nproc
} >"$out/environment.txt"
rm -rf "$copy"

# One timed check at a time on this computer, and none while it is busy.
exec 8>"${TMPDIR:-/tmp}/nca-timed.lock"
flock 8
until awk '$1 < 8 { ok = 1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
cat /proc/loadavg >>"$out/environment.txt"

case $id in
VROLL-001)
    take "$testing/1.2.6-rollouts/daemon/helpers/VROLL-001"
    script=$copy/daemon/helpers/VROLL-001/run.sh
    change "$script" "P=nca-128r" "P=$name"
    change "$script" "watchers=()" "MACHINES=(m1 m2 m3) watchers=()"
    bash "$script" "$binary" "$out/product" "${version#nca }"
    ;;
VROLL-002)
    take "$testing/1.2.6-rollouts/daemon/helpers/VROLL-002"
    script=$copy/daemon/helpers/VROLL-002/run.sh
    change "$script" "P=nca-128r" "P=$name"
    change "$script" "docker pull -q python:3.11-slim-bookworm" "docker image inspect python:3.11-slim-bookworm"
    change "$script" "vroll-app:1" "$name-app:1"
    env -u CASES -u STABLE -u WINDOW -u DEPLOYS -u STEPS PARTS="main cut" \
        bash "$script" "$binary" "$out/product" product
    ;;
VSC-002)
    take "$testing/1.2.11/daemon/helpers/VSC-002"
    cp "$here/vsc002.py" "$copy/daemon/helpers/VSC-002/"
    script=$copy/daemon/helpers/VSC-002/run.sh
    change "$script" 'LIVE_PREFIX=nca-vsc002-$$' "LIVE_PREFIX=$name"
    change "$script" '"$here/check.py"' '"$here/vsc002.py"'
    bash "$script" "$binary" "$out/product"
    ;;
VNET-003)
    take "$testing/1.2.6/daemon/helpers/VNET-003" "$testing/1.2.6/daemon/helpers/shared"
    script=$copy/daemon/helpers/VNET-003/aws.sh
    change "$script" "LIVE_PREFIX=nca-vnet003" "LIVE_PREFIX=$name"
    docker tag nca-live-machine:1 "$name-machine:1" # the script removes this name at its end
    NCA_BIN=$binary RECORD_OUT=$out/product bash "$script"
    ;;
COR-081 | COR-082)
    # The fixture of these two lives in the home directory. They get one of their own.
    home=$(mktemp -d)
    export DOCKER_CONFIG=${DOCKER_CONFIG:-$HOME/.docker} HOME=$home NCA_BIN=$binary
    mkdir -p "$HOME/nca123"
    ln -s "$root" "$HOME/nca123/int"
    cd "$root"
    # shellcheck source=/dev/null
    . docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
    set +eu # as the scripts it was written for
    p=$out/product
    if [ "$id" = COR-081 ]; then
        change "$OLD/COR-081/run.py" "LOAD_LIMIT = 14.0" "LOAD_LIMIT = 8.0"
        cluster "$name" 172.31.244
        round "$p" "$binary" "$OLD/COR-079/enroll.sh" bash "$OLD/COR-081/run.sh" "$p"
        verdict "the run completed" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
        verdict "every check of analyze.py" "$(has '^analyze exit 0$' "$p/uptime.txt")" ""
        if [ -n "$control" ]; then
            c=$out/control
            round "$c" "$control" "$OLD/COR-079/enroll.sh" bash "$OLD/COR-081/run.sh" "$c"
            as_control "$c"
            verdict "control: forwarding to every allocated pod fails the first toggle" \
                "$(has '^FAIL m1: no request sent 5 s or more after a change' "$c/analyze.log")" \
                "$(grep -a '^FAIL outside' "$c/analyze.log" | cut -c1-200)"
            verdict "control: the run itself completed" "$(has '^run ended with 0$' "$c/uptime.txt")" ""
        fi
    else
        cluster "$name" 172.31.253
        round "$p" "$binary" "$OLD/COR-082/enroll.sh" bash "$OLD/COR-082/run.sh" "$p"
        verdict "3 updates, every check of run.py" "$(has '^run exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/run.log")"
    fi
    finish
    ;;
*) echo "no such record here: $id" >&2; exit 2 ;;
esac
