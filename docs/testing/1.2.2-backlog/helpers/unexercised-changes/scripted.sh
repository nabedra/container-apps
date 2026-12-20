#!/usr/bin/env bash
# Part A, the scripted checks (no cluster), each once, with the SDK of this clone (python3 = 3.14), logs in the asset folder.
# Usage: bash scripted.sh LANE     LANE = slow (PYFT-002, needs sudo for one nftables rule) | rest (all the others, in turn)
# Each check is the existing check.py of its record, called with its own --out in this record's asset folder; the
# controls of the old records are not run. NCA_SDK_SRC may name another SDK tree (the one before #387).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
H="$UC_REPO/docs/testing/1.2.2-backlog/helpers"
SDKTAG=${SDKTAG:-merged}
A="$UC_OUT/scripted-$SDKTAG"
mkdir -p "$A"
cd "$UC_REPO"
export PYTHONDONTWRITEBYTECODE=1

head_line() {  # head_line ID
    echo "id $1  sdk=$SDKTAG  src=${NCA_SDK_SRC:-$UC_REPO/sdk/python/src}  commit $(git rev-parse --short HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version | cut -d' ' -f1-2)"
    echo "uptime $(uptime)"
}

run() {  # run ID OUTDIR_NAME -- command...
    local id=$1; shift
    mkdir -p "$A/$id"
    { head_line "$id"; "$@"; echo "exit code $?"; echo "uptime $(uptime)"; } >"$A/$id/run.log" 2>&1
    echo "$id: $(grep -E '^exit code' "$A/$id/run.log") ; $(tail -n 4 "$A/$id/run.log" | head -n 2 | tr '\n' '|' | cut -c1-200)"
}

case ${1:-} in
slow)
    export NCA_BLACKHOLE=127.0.0.77
    TABLE=nca_bl_chk
    cleanup() { sudo nft delete table ip $TABLE 2>/dev/null; }
    trap cleanup EXIT
    cleanup
    sudo nft add table ip $TABLE && sudo nft add chain ip $TABLE out '{ type filter hook output priority 0; policy accept; }' && sudo nft add rule ip $TABLE out ip daddr $NCA_BLACKHOLE drop || exit 2
    run PYFT-002 python3 "$H/PYFT-002/check.py" --out "$A/PYFT-002"
    ;;
rest)
    run PYSEC-009 python3 "$H/PYSEC-009/check.py" --out "$A/PYSEC-009"
    run PYEDGE-008 python3 -I -B "$H/PYEDGE-008/check.py" --out "$A/PYEDGE-008"
    run PYEDGE-007 python3 "$H/PYEDGE-007/check.py" --out "$A/PYEDGE-007"
    run PYFT-011 python3 "$H/PYFT-011/check.py" --out "$A/PYFT-011"
    run PYFT-006 python3 "$H/PYFT-006/check.py" --out "$A/PYFT-006"
    run PYCOR-016 python3 "$H/PYCOR-016/check.py" --out "$A/PYCOR-016"
    run PYFT-003 python3 "$H/PYFT-003/check.py" --out "$A/PYFT-003"
    ;;
*) echo "usage: scripted.sh slow|rest" >&2; exit 2 ;;
esac
git status --short sdk daemon aws-handler
echo "lane ${1:-} done $(date -u +%T)"
