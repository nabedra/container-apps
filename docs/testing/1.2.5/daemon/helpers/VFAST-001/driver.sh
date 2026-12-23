#!/usr/bin/env bash
# The final round of VSTART-001 and VFAST-001 on the laptop: hold it, run each build once, release.
# Usage (from WSL, in the clone): driver.sh OUT_DIR
#   a  the commit that ships: VSTART-001 = VFAST-001 part (1), then VFAST-001 part (2)
#   c  VSTART-001's control, 1.2.3: part (1) only
#   v  VFAST-001's control, 1.2.4: parts (1) and (2)
set -uo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../.." && pwd)
FINAL=$ROOT/docs/testing/1.2.4/daemon/helpers/VSTART-001/final
R=$(mkdir -p "$1" && realpath "$1")
REL=$HOME/nca127/rel
QUIET=$HOME/nca127/bin/quiet
say() { echo "$(date -u +%FT%TZ) $*"; }
refresher=
finish() {
	[ -n "$refresher" ] && kill "$refresher" 2>/dev/null
	"$QUIET" off
	touch "$HOME/nca127/reports/f-st.done"
	say "quiet off, done file written"
}
trap finish EXIT

compilers() { ps -eo pid=,comm= | awk '$2 ~ /^(cargo|cargo-clippy|cargo-fmt|rustc|clippy-driver|rustfmt|lld|ld)$/'; }
foreign() { docker ps --format '{{.Names}}' | grep -v '^nca-ts-' || true; }
load_ok() { awk '{exit !($1<8)}' /proc/loadavg; }
state() {
	date -u +%FT%TZ
	uptime
	echo "compile_processes $(compilers | wc -l)"
	pgrep -af 'cargo|rustc' | cut -c1-160
	echo "docker_ps:"
	docker ps --format '{{.Names}}'
	echo "docker_stats_of_others:"
	local others
	others=$(foreign)
	[ -z "$others" ] || docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' $others
}
record() {
	state
	echo "top_processes:"
	ps -eo pcpu,etime,comm --sort=-pcpu | head -12
	df -BG /mnt/c | tail -1
}
# Every 5 s: load and compile processes; at each counted start and end, the whole state.
sample() {
	local out=$1 samples=$2 log mark seen=" "
	while :; do
		printf '%s load %s compile %s others %s\n' "$(date -u +%T)" "$(cut -d' ' -f1 /proc/loadavg)" \
			"$(compilers | wc -l)" "$(foreign | wc -l)" >>"$samples"
		for log in "$out/run.log" "$out/part2/run.log"; do
			for mark in starts ends; do
				case $seen in *" $log:$mark "*) continue ;; esac
				if grep -q "counted part $mark" "$log" 2>/dev/null; then
					{ echo "== counted part $mark: ${log#"$out"/}"; state; } >>"$samples.marks"
					seen="$seen$log:$mark "
				fi
			done
		done
		sleep 5
	done
}
part() { # NAME BINARY CADDY_IMAGE PART2(yes|no)
	local name=$1 binary=$2 caddy=$3 two=$4 t0 waited last=-60 sampler status after=""
	"$QUIET" on >/dev/null
	t0=$(date +%s)
	while :; do
		waited=$(($(date +%s) - t0))
		if [ -z "$(compilers)" ] && load_ok; then break; fi
		if [ $waited -ge 1800 ]; then break; fi
		if [ $((waited - last)) -ge 60 ]; then
			last=$waited
			say "part $name waits ${waited}s: load $(cut -d' ' -f1 /proc/loadavg) compile $(compilers | wc -l) others $(foreign | wc -l)"
			"$QUIET" on >/dev/null
		fi
		sleep 15
	done
	record >"$R/$name-pre.txt" 2>&1
	say "part $name waited $(($(date +%s) - t0))s: load $(cut -d' ' -f1 /proc/loadavg) compile $(compilers | wc -l)"
	mkdir -p "$R/$name/part2"
	sample "$R/$name" "$R/$name-during.txt" &
	sampler=$!
	say "part $name starts with $binary"
	status=0
	[ "$two" = yes ] && after=$SELF/part2.py
	CADDY_IMAGE=$caddy VSTART_QUIET=/bin/true VSTART_WORK=$HOME/nca127/work-f-st \
		VSTART_MEASURE=$SELF/part1.py VSTART_AFTER=$after \
		bash "$FINAL/run.sh" "$name" "$binary" "$R/$name" >"$R/$name.log" 2>&1 </dev/null || status=$?
	sleep 6
	kill "$sampler" 2>/dev/null
	wait "$sampler" 2>/dev/null
	say "part $name run.sh exit $status; $(grep -E '^after_exit' "$R/$name/provenance.txt" 2>/dev/null)"
}

[ -e "$R/a" ] && { say "output of a run exists in $R"; trap - EXIT; exit 1; }
"$QUIET" on
while sleep 600; do "$QUIET" on >/dev/null; done &
refresher=$!
part a "$REL/nca-125-6b8e39dc" caddy:2.11.3 yes
part c "$REL/nca-main-e7db1b6f" caddy:2.10.2 no
part v "$REL/nca-124-573ac3c5" caddy:2.11.3 yes
