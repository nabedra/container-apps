#!/usr/bin/env bash
# Second run of VSTART-001: wait for the builds, hold the laptop, one part each, release.
cd ~/nca127/t-start || exit 1
H=docs/testing/1.2.4/daemon/helpers/VSTART-001
R=.run
say() { echo "$(date -u +%FT%TZ) $*"; }
finish() { ~/nca127/bin/quiet off; touch ~/nca127/reports/t-start2.done; say "quiet off, done file written"; }
trap finish EXIT

compilers() { pgrep -ax cargo; pgrep -ax rustc; pgrep -ax clippy-driver; pgrep -af 'sccache .*rustc'; }
others() { docker ps --format '{{.Names}}' | grep -E '^nca-(u|tf|st)'; }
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
	df -BG /mnt/c | tail -1
}
sample() {
	local log=$1 out=$2 started=0 ended=0
	while :; do
		printf '%s load %s compile %s\n' "$(date -u +%T)" "$(cut -d' ' -f1 /proc/loadavg)" "$(compilers | wc -l)" >>"$out"
		if [ $started = 0 ] && grep -q 'counted part starts' "$log"; then { echo "== at counted start"; state; } >>"$out.marks"; started=1; fi
		if [ $ended = 0 ] && grep -q 'counted part ends' "$log"; then { echo "== at counted end"; state; } >>"$out.marks"; ended=1; fi
		sleep 5
	done
}
part() {
	local name=$1 binary=$2 tag=r2$1 i sampler status
	for i in $(seq 1 60); do
		if [ -z "$(compilers)" ] && [ -z "$(others)" ] && awk '{exit !($1<8)}' /proc/loadavg; then break; fi
		say "part $name waits: load $(cut -d' ' -f1 /proc/loadavg) compile $(compilers | wc -l) others $(others | tr '\n' ' ')"
		sleep 30
	done
	record >"$R/$tag-pre.txt"
	if [ -n "$(compilers)" ] || [ -n "$(others)" ]; then say "part $name: a compiler or another container of this run is still there after 30 min; giving up"; exit 1; fi
	awk '{exit !($1<8)}' /proc/loadavg || say "part $name: load still 8 or more after 30 min, running anyway"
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

[ -e $R/r2a ] || [ -e $R/r2c ] && { say "output of a second run exists"; exit 1; }
for f in build-12af2d56 build-upd-12af2d56; do
	log=$HOME/nca127/reports/$f.log
	until [ -f "$log" ] && tail -n 1 "$log" | grep -q '^exit '; do sleep 60; done
	say "$f: $(tail -n 1 "$log")"
	[ "$(tail -n 1 "$log")" = "exit 0" ] || exit 1
done
~/nca127/bin/quiet on
part a "$HOME/nca127/rel/nca-12af2d56"
part c "$HOME/nca127/rel/nca-main-e7db1b6f"
