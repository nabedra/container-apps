#!/usr/bin/env bash
# Third run of VSTART-001: hold the laptop, one part each, release.
cd ~/nca127/t-start || exit 1
H=docs/testing/1.2.4/daemon/helpers/VSTART-001
R=.run
say() { echo "$(date -u +%FT%TZ) $*"; }
finish() { ~/nca127/bin/quiet off; touch ~/nca127/reports/t-start3.done; say "quiet off, done file written"; }
trap finish EXIT

compilers() { pgrep -af 'cargo|rustc|sccache|clippy-driver'; }
others() { docker ps --format '{{.Names}}' | grep -E '^nca-(u|sf|w|f5|tf|st)'; }
foreign() { docker ps --format '{{.Names}}' | grep -E '^nca-bl-'; }
load_ok() { awk '{exit !($1<8)}' /proc/loadavg; }
state() {
	date -u +%FT%TZ
	uptime
	echo "compile_processes $(compilers | wc -l)"
	compilers | cut -c1-160
	echo "docker_ps:"
	docker ps --format '{{.Names}}'
}
record() {
	state
	echo "docker_stats:"
	docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' | grep -v ' 0B / 0B'
	echo "top_processes:"
	ps -eo pcpu,etime,comm --sort=-pcpu | head -10
	echo "checks_of_other_sessions:"
	pgrep -af 'check\.py|nca123' | cut -c1-200
	df -BG /mnt/c | tail -1
}
sample() {
	local log=$1 out=$2 started=0 ended=0
	while :; do
		printf '%s load %s compile %s foreign %s\n' "$(date -u +%T)" "$(cut -d' ' -f1 /proc/loadavg)" "$(compilers | wc -l)" "$(foreign | wc -l)" >>"$out"
		if [ $started = 0 ] && grep -q 'counted part starts' "$log"; then { echo "== at counted start"; state; } >>"$out.marks"; started=1; fi
		if [ $ended = 0 ] && grep -q 'counted part ends' "$log"; then { echo "== at counted end"; state; } >>"$out.marks"; ended=1; fi
		sleep 5
	done
}
part() {
	local name=$1 binary=$2 tag=r3$1 t0 waited sampler status last=0
	t0=$(date +%s)
	while :; do
		waited=$(( $(date +%s) - t0 ))
		if [ -z "$(compilers)" ] && [ -z "$(others)" ] && load_ok && { [ -z "$(foreign)" ] || [ $waited -ge 900 ]; }; then break; fi
		if [ $waited -ge 1800 ]; then break; fi
		if [ $(( waited - last )) -ge 60 ] || [ $waited = 0 ]; then
			last=$waited
			say "part $name waits ${waited}s: load $(cut -d' ' -f1 /proc/loadavg) compile $(compilers | wc -l) others '$(others | tr '\n' ' ')' foreign $(foreign | wc -l)"
			compilers | cut -c1-160
		fi
		sleep 15
	done
	record >"$R/$tag-pre.txt"
	say "part $name waited $(( $(date +%s) - t0 ))s; foreign containers up: $(foreign | tr '\n' ' ')"
	if [ -n "$(compilers)" ] || [ -n "$(others)" ]; then say "part $name: a compiler or another container of this run is still there after 30 min; giving up"; exit 1; fi
	load_ok || say "part $name: load still 8 or more after 30 min, running anyway"
	: >"$R/$tag.log"
	sample "$R/$tag.log" "$R/$tag-during.txt" &
	sampler=$!
	say "part $name starts with $binary"
	status=0
	VSTART_QUIET=/bin/true bash $H/run.sh "$name" "$binary" "$R/$tag" >"$R/$tag.log" 2>&1 </dev/null || status=$?
	sleep 6
	kill $sampler 2>/dev/null
	say "part $name run.sh exit $status"
}

[ -e $R/r3a ] || [ -e $R/r3c ] && { say "output of a third run exists"; trap - EXIT; exit 1; }
[ "$(tail -n 1 $HOME/nca127/reports/build-da12b62c.log | cut -d' ' -f1)" = exit ] || grep -qx 'exit 0' $HOME/nca127/reports/build-da12b62c.log || exit 1
~/nca127/bin/quiet on
say "quiet on"
part a "$HOME/nca127/rel/nca-da12b62c"
part c "$HOME/nca127/rel/nca-main-e7db1b6f"
