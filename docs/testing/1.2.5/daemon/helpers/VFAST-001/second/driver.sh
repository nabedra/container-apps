#!/usr/bin/env bash
# The second and last run of VSTART-001 and VFAST-001 on the laptop: wait until it is quiet, hold it, run each
# build once, release. Copy of ../driver.sh; EXPECTED.md beside this file lists what differs.
# Usage (from WSL, in the clone): driver.sh OUT_DIR
#   a  the commit that ships: VSTART-001 = VFAST-001 part (1), then VFAST-001 part (2)
#   c  VSTART-001's control, 1.2.3: part (1) only
#   v  VFAST-001's control, 1.2.4: parts (1) and (2)
# TRIAL=1 driver.sh OUT_DIR: part a only, 1 warm-up and 2 repetitions, short waits, no done file, the hold stays.
set -uo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../../.." && pwd)
FINAL=$ROOT/docs/testing/1.2.4/daemon/helpers/VSTART-001/final
R=$(mkdir -p "$1" && realpath "$1")
REL=$HOME/nca127/rel
QUIET=$HOME/nca127/bin/quiet
TRIAL=${TRIAL:-}
export PYTHONDONTWRITEBYTECODE=1 QUIET_WAITS=$R/quiet-waits.jsonl
counts=()
first_limit=7200
if [ -n "$TRIAL" ]; then
	counts=(1 2)
	first_limit=1
	export QUIET_NEED=10 QUIET_LIMIT_COUNTED=60
fi
say() { echo "$(date -u +%FT%TZ) $*"; }
refresher=
sampler=
finish() {
	[ -n "$sampler" ] && kill "$sampler" 2>/dev/null
	[ -n "$refresher" ] && kill "$refresher" 2>/dev/null
	if [ -z "$TRIAL" ]; then
		"$QUIET" off
		touch "$HOME/nca127/reports/f-st2.done"
		say "quiet off, done file written"
	fi
}
trap finish EXIT

compilers() { ps -eo pid=,comm= | awk '$2 ~ /^(cargo|cargo-clippy|cargo-fmt|rustc|clippy-driver|rustfmt|lld|ld|java)$/'; }
load_ok() { awk '{exit !($1<8)}' /proc/loadavg; }
record() {
	date -u +%FT%TZ
	uptime
	echo "docker_ps:"
	docker ps --format '{{.Names}}'
	echo "docker_stats:"
	docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}'
	df -BG /mnt/c | tail -1
}
part() { # NAME BINARY CADDY_IMAGE PART2(yes|no)
	local name=$1 binary=$2 caddy=$3 two=$4 t0 status after=""
	"$QUIET" on >/dev/null
	if [ "$name" = a ]; then
		python3 "$SELF/quiet_wait.py" wait "$first_limit" "before the first cluster" "$QUIET_WAITS" ||
			say "not quiet after ${first_limit}s: running anyway"
	else
		t0=$(date +%s)
		while :; do
			if [ -z "$(compilers)" ] && load_ok; then break; fi
			[ $(($(date +%s) - t0)) -ge 1800 ] && break
			sleep 15
		done
		say "part $name waited $(($(date +%s) - t0))s before its cluster: load $(cut -d' ' -f1 /proc/loadavg)"
	fi
	record >"$R/$name-pre.txt" 2>&1
	mkdir -p "$R/$name/part2"
	python3 "$SELF/quiet_wait.py" sample "$R/$name-during.jsonl" &
	sampler=$!
	say "part $name starts with $binary"
	status=0
	[ "$two" = yes ] && after=$SELF/part2.py
	CADDY_IMAGE=$caddy VSTART_QUIET=/bin/true VSTART_WORK=$HOME/nca127/work-f-st2 \
		VSTART_MEASURE=$SELF/part1.py VSTART_AFTER=$after \
		bash "$FINAL/run.sh" "$name" "$binary" "$R/$name" "${counts[@]}" >"$R/$name.log" 2>&1 </dev/null || status=$?
	sleep 6
	kill "$sampler" 2>/dev/null
	wait "$sampler" 2>/dev/null
	sampler=
	record >"$R/$name-post.txt" 2>&1
	say "part $name run.sh exit $status; $(grep -E '^after_exit' "$R/$name/provenance.txt" 2>/dev/null)"
}

[ -e "$R/a" ] && { say "output of a run exists in $R"; trap - EXIT; exit 1; }
free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
[ "$free" -ge 35 ] || { say "only ${free}G free on C:"; trap - EXIT; exit 1; }
docker network inspect $(docker network ls -q) -f '{{.Name}} {{range .IPAM.Config}}{{.Subnet}}{{end}}' |
	grep -F ' 172.31.236.' && { say "subnet 172.31.236.0/24 is taken"; trap - EXIT; exit 1; }
"$QUIET" on
while sleep 600; do "$QUIET" on; done >/dev/null 2>&1 </dev/null &
refresher=$!
part a "$REL/nca-125-6b8e39dc" caddy:2.11.3 yes
if [ -z "$TRIAL" ]; then
	part c "$REL/nca-main-e7db1b6f" caddy:2.10.2 no
	part v "$REL/nca-124-573ac3c5" caddy:2.11.3 yes
fi
say "all parts over"
