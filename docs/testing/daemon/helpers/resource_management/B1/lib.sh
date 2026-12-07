#!/usr/bin/env bash
# Shared helpers for the wave B1 live checks (COR-090, COR-086, RES-007, RES-018, CON-009).
# Source after: LIVE_PREFIX=bbt-del LIVE_SUBNET_PREFIX=172.31.247, cluster provisioned with
# scripts/live/run.sh --provision (LIVE_KEEP=1).
set -uo pipefail
ROOT=${ROOT:-$HOME/wt/bbt-delete}
WORK=$ROOT/target/live
OUT=${OUT:-$WORK/b1}
mkdir -p "$OUT"
LOG=$OUT/driver.log
source "$ROOT/scripts/live/lib.sh"
VOL=/var/lib/nca/volumes
say() { printf '%s %s\n' "$(date -u +%H:%M:%S.%N | cut -c1-12)" "$*" | tee -a "$OUT/trace.log"; }
load() { say "uptime: $(uptime | sed 's/.*load average/load average/')"; }
# apply FILE [extra args]: apply a blueprint file from the host on m1
apply() { local f=$1; shift; mx m1 sh -c 'cat > /tmp/b1.json' <"$f" && nca_on m1 blueprint apply /tmp/b1.json "$@" >>"$LOG"; }
apply_on() { local m=$1 f=$2; shift 2; mx "$m" sh -c 'cat > /tmp/b1.json' <"$f" && nca_on "$m" blueprint apply /tmp/b1.json "$@" >>"$LOG"; }
# running containers of APP on every machine: "machine id alloc generation"
containers_of() {
	local app=$1 m
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		mx "$m" docker ps -a --no-trunc --filter label=nca.alloc --format '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.Status}}' 2>/dev/null |
			awk -v m="$m" -v a="^$app/" '$2 ~ a { print m, $1, $2, $3, $4 }'
	done
}
wait_n() { # SECONDS APP POD N : N running containers
	local end=$((SECONDS + $1))
	while [ $SECONDS -lt $end ]; do
		[ "$(pod_containers "$2" "$3" | grep -c .)" -eq "$4" ] && return 0
		sleep 1
	done
	return 1
}
ts() { date +%s.%N; }
