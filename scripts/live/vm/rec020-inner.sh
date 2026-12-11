#!/usr/bin/env bash
# REC-020 inside the virtual machine: the three machines, the app, the checks. Run by rec020vm.sh over
# SSH, one phase per call, because the host reboots in between (state is kept in $WORK on the
# virtual machine's disk). It reuses lib.sh (machines, mx, nca_on, wait_until) and the logic of the
# VOLUMES step of blockers2.sh (a pod writes 64 MiB and its SHA-256 once; the check reads the file back
# and compares the digest, the machine, the volume directory's inode and the listing).
#
#   rec020-inner.sh setup            build the machine image, start the 3 machines (restart policy
#                                    unless-stopped: they start again with their host), init and join
#   rec020-inner.sh deploy           deploy v20 (scale 2, persistent volume), wait for both files, record
#                                    the baseline (digest recomputed from the seed in another process)
#   rec020-inner.sh op KIND          daemon | runtime: restart on all three machines at once
#   rec020-inner.sh check LABEL      wait until the cluster is ready again, then verify every criterion
#   rec020-inner.sh control          the negative control (a fresh, empty volume directory at container start)
#   rec020-inner.sh boot             boot id, uptime, machine containers, for the log
#   rec020-inner.sh cleanup          remove the machines, volumes, network
#
# Output: PASS / FAIL / NOTE lines (as blockers2.sh) and "READY label seconds"; diagnostics in $WORK/inner.log.
# shellcheck disable=SC2317,SC2329
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-v1}
LIVE_MACHINES=3
LIVE_MEMORY=${LIVE_MEMORY:-1536m}
LIVE_CPUS=${LIVE_CPUS:-2}
# The machine containers start again when their host (the virtual machine) starts: see rec020vm.sh.
LIVE_RUN_EXTRA="--restart unless-stopped --stop-timeout 120"
WORK=${WORK:-$HOME/work}
LOG=$WORK/inner.log
NCA_BIN=$HERE/nca
mkdir -p "$WORK"
# shellcheck source=scripts/live/lib.sh
source "$HERE/lib.sh"
LIVE_IMAGES=(python:3.12-alpine "$CADDY_IMAGE")
POD_IMAGE=python:3.12-alpine
CONTROLLERS="m1 m2 m3"
APP=v20
CONTROL_APP=v20c
SCALE=2
LISTING=data.bin,data.seed,data.sha,

pass() { printf 'PASS %s %s\n' "$1" "$2"; log "PASS $1 $2"; }
fail() { printf 'FAIL %s %s\n' "$1" "$2"; log "FAIL $1 $2"; }
note() { printf 'NOTE %s %s\n' "$1" "$2"; log "NOTE $1 $2"; }

nca_q() {
	local m
	for m in $CONTROLLERS; do
		if machine_running "$m" && mx "$m" nca --json cluster status >/dev/null 2>&1 </dev/null; then nca_on "$m" "$@"; return; fi
	done
	return 1
}
machines_ready() { nca_q machines | python3 "$HERE/lj.py" machines-ready "$1"; }
app_ready() { nca_q app status "$1" | python3 "$HERE/lj.py" app-ready "$2"; }

# ── setup ───────────────────────────────────────────────────────────────────────────────────

join_machine() { # M ROLE
	local out join
	out=$(nca_on m1 machine invite --role "$2") || return 1
	join=$(printf '%s' "$out" | python3 "$HERE/lj.py" get value) || return 1
	printf '%s' "$join" | MX_TIMEOUT=180 nca_on "$1" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$1"):7400" >>"$LOG"
}

cmd_setup() {
	local m
	: >"$LOG"
	[ -x "$NCA_BIN" ] || { echo "no $NCA_BIN" >&2; return 1; }
	teardown
	build_machine_image || { fail REC-020 "setup: the machine image did not build"; return 1; }
	pull_and_save_images || { fail REC-020 "setup: the images did not pull"; return 1; }
	start_machines || { fail REC-020 "setup: the machines did not start"; return 1; }
	prepare_machines || { fail REC-020 "setup: the machines were not prepared"; return 1; }
	rm -f "$WORK/images.tar"
	for m in "${MACHINES[@]}"; do
		mx "$m" nca install >>"$LOG" 2>&1 </dev/null || { fail REC-020 "setup: nca install on $m"; return 1; }
		wait_until 60 "socket on $m" mx "$m" test -S /run/nca/nca.sock || { fail REC-020 "setup: no socket on $m"; return 1; }
	done
	(umask 077 && MX_TIMEOUT=180 nca_on m1 init --name rec020 --advertise "$(ip_of m1):7400" >"$WORK/init.json" 2>>"$LOG") ||
		{ fail REC-020 "setup: nca init"; return 1; }
	join_machine m2 controller || { fail REC-020 "setup: join m2"; return 1; }
	join_machine m3 controller || { fail REC-020 "setup: join m3"; return 1; }
	wait_until 120 "3 machines active" machines_ready 3 || { fail REC-020 "setup: 3 machines not active"; return 1; }
	for m in "${MACHINES[@]}"; do
		[ "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$(ctr "$m")")" = unless-stopped ] ||
			{ fail REC-020 "setup: $m has no restart policy"; return 1; }
	done
	pass REC-020 "setup: 3 machines (m1 m2 m3, all controllers, Raft of 3 voters) active in the virtual machine, kernel $(uname -r), boot id $(cat /proc/sys/kernel/random/boot_id), machine containers with restart policy unless-stopped"
}

# ── the app and its state ───────────────────────────────────────────────────────────────────

# deploy APP
deploy_app() {
	local id=$1 cmd
	cmd="echo $(base64 -w0 "$HERE/rec020-pod.py") | base64 -d > /tmp/w.py; exec python3 /tmp/w.py"
	python3 "$HERE/mkapp.py" "$id" --image "$POD_IMAGE" --scale "$SCALE" --cpu 0.1 --mem 192 --health / \
		--cmd "$cmd" --volume /data:vol:persistent:256:noretain |
		mx m1 sh -c "cat > /tmp/$id.json" || return 1
	MX_TIMEOUT=240 nca_on m1 app deploy -f "/tmp/$id.json" --wait 180s >>"$LOG"
}

# vol_state APP: one line per running container of APP, sorted:
#   alloc machine container host-dir dir-inode file-inode host-sha256 in-pod-check listing seed
# host-sha256 is read from the machine's own directory, the whole 64 MiB; in-pod-check is
# `sha256sum -c data.sha` inside the pod (reads the file through the pod's mount).
vol_state() {
	local m cid alloc src
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		mx "$m" docker ps --filter label=nca.op=instance --format '{{.ID}} {{.Label "nca.alloc"}}' </dev/null 2>/dev/null |
			awk -v a="$1/" 'index($2, a) == 1 { print $1, $2 }' | while read -r cid alloc; do
			src=$(mx "$m" docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$cid" </dev/null)
			printf '%s %s %s %s %s %s %s %s %s %s\n' "$alloc" "$m" "$cid" "${src:--}" \
				"$(mx "$m" stat -c %i "$src" </dev/null 2>/dev/null || echo -)" \
				"$(mx "$m" stat -c %i "$src/data.bin" </dev/null 2>/dev/null || echo -)" \
				"$(mx "$m" sha256sum "$src/data.bin" </dev/null 2>/dev/null | cut -d' ' -f1 | grep . || echo -)" \
				"$(mx "$m" docker exec "$cid" sh -c 'cd /data && sha256sum -c data.sha >/dev/null 2>&1 && echo ok || echo BAD' </dev/null)" \
				"$(mx "$m" docker exec "$cid" sh -c 'ls /data | tr "\n" ,' </dev/null)" \
				"$(mx "$m" cat "$src/data.seed" </dev/null 2>/dev/null | grep . || echo -)"
		done
	done </dev/null | sort
}

drop_caches() { sudo -n sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'; }

# state_ok APP: two running containers, each with its check ok (the data was written)
state_ok() { local s; s=$(vol_state "$1"); [ "$(printf '%s\n' "$s" | grep -c .)" = "$SCALE" ] && ! printf '%s\n' "$s" | awk '$8 != "ok" { f = 1 } END { exit !f }'; }

# record_baseline APP: the digest each file must have is recomputed from its seed by another process.
record_baseline() {
	local app=$1 state alloc m cid src dino fino sha ok ls seed exp bad=0
	drop_caches
	state=$(vol_state "$app")
	: >"$WORK/baseline-$app.txt"
	while read -r alloc m cid src dino fino sha ok ls seed; do
		exp=$(python3 "$HERE/rec020-expect.py" "$seed")
		if [ "$exp" != "$sha" ] || [ "$ok" != ok ] || [ "$ls" != "$LISTING" ]; then
			log "baseline mismatch $alloc: expected $exp, on disk $sha, in-pod $ok, listing $ls"
			bad=1
		fi
		printf '%s %s %s %s %s %s %s\n' "$alloc" "$m" "$src" "$dino" "$fino" "$sha" "$seed" >>"$WORK/baseline-$app.txt"
	done <<<"$state"
	[ "$(grep -c . "$WORK/baseline-$app.txt")" = "$SCALE" ] || bad=1
	[ "$(awk '{print $6}' "$WORK/baseline-$app.txt" | sort -u | wc -l)" = "$SCALE" ] || bad=1
	return $bad
}

# verify APP: compare the state now with the baseline; prints one summary line (also in $WORK/verify.txt),
# returns 1 when any criterion differs. Nothing is read from the baseline's pods but their identities.
verify() {
	local app=$1 base=$WORK/baseline-$1.txt state alloc m cid src dino fino sha ok ls seed b bm bsrc bdino bfino bsha bseed bad=() sum=() n pods
	drop_caches
	state=$(vol_state "$app")
	log "verify $app state: $state"
	n=$(printf '%s\n' "$state" | grep -c .)
	[ "$n" = "$SCALE" ] || bad+=("$n running containers (want $SCALE)")
	pods=$(nca_q app pods "$app" | python3 -c 'import json,sys; p=json.load(sys.stdin)["items"]; print(len(p), sum(1 for x in p if x.get("ready") and x.get("status")=="ready"))' 2>/dev/null)
	[ "$pods" = "$SCALE $SCALE" ] || bad+=("pods listed and ready: ${pods:-none} (want $SCALE $SCALE)")
	while read -r alloc m cid src dino fino sha ok ls seed; do
		[ -n "$alloc" ] || continue
		b=$(awk -v a="$alloc" '$1 == a' "$base")
		[ -n "$b" ] || { bad+=("$alloc is not a slot of the baseline"); continue; }
		read -r _ bm bsrc bdino bfino bsha bseed <<<"$b"
		[ "$m" = "$bm" ] || bad+=("$alloc moved from $bm to $m")
		[ "$src" = "$bsrc" ] || bad+=("$alloc volume directory $bsrc is now $src")
		[ "$dino" = "$bdino" ] || bad+=("$alloc volume directory inode $bdino is now $dino")
		[ "$fino" = "$bfino" ] || bad+=("$alloc data.bin inode $bfino is now $fino")
		[ "$sha" = "$bsha" ] || bad+=("$alloc SHA-256 of data.bin ${bsha:0:12} is now ${sha:0:12}")
		[ "$ok" = ok ] || bad+=("$alloc sha256sum -c inside the pod: $ok")
		[ "$ls" = "$LISTING" ] || bad+=("$alloc lists $ls (want $LISTING)")
		[ "$seed" = "$bseed" ] || bad+=("$alloc seed $bseed is now $seed")
		[ "${seed%%:*}" = "main-${alloc##*/}" ] || bad+=("$alloc holds the file of ${seed%%:*}")
		sum+=("$alloc on $m: dir inode $dino file inode $fino sha256 ${sha:0:12} ($ok) lists ${ls%,}")
	done <<<"$state"
	[ "$(printf '%s\n' "$state" | awk '{print $4}' | sort -u | grep -c .)" = "$SCALE" ] || bad+=("the slots do not have two distinct volume directories")
	if [ ${#bad[@]} -eq 0 ]; then
		printf '%s' "$(IFS=';'; echo "${sum[*]}")" >"$WORK/verify.txt"
		return 0
	fi
	printf '%s' "$(IFS=';'; echo "${bad[*]}")" >"$WORK/verify.txt"
	return 1
}

cmd_deploy() {
	deploy_app $APP || { fail REC-020 "deploy of $APP failed"; return 1; }
	wait_until 180 "$APP files written" state_ok $APP || { fail REC-020 "$APP: the pods did not write their files"; return 1; }
	sleep 5
	record_baseline $APP || { fail REC-020 "baseline: the digest recomputed from the seed differs from the file, or a slot is missing ($(tr '\n' ' ' <"$WORK/baseline-$APP.txt"))"; return 1; }
	verify $APP || { fail REC-020 "baseline does not verify: $(cat "$WORK/verify.txt")"; return 1; }
	pass REC-020 "baseline: app $APP scale=2 with a persistent volume, each pod wrote 64 MiB seeded data with fsync and its SHA-256; recomputed from the seed in another process, the digests are equal; $(cat "$WORK/verify.txt")"
}

# ── operations and the check ────────────────────────────────────────────────────────────────

cmd_op() {
	local m
	for m in "${MACHINES[@]}"; do
		case $1 in
		daemon) MX_TIMEOUT=240 mx "$m" systemctl restart nca >>"$LOG" 2>&1 </dev/null & ;;
		runtime) MX_TIMEOUT=240 mx "$m" systemctl restart docker >>"$LOG" 2>&1 </dev/null & ;;
		*) echo "unknown op $1" >&2; return 2 ;;
		esac
	done
	wait
	# the status the daemon answers right after a restart may still be the old one
	sleep 8
}

cluster_ready() { machines_ready 3 && app_ready "$1" "$SCALE" && state_ok "$1"; }

cmd_check() {
	local label=$1 t0 ready detail
	t0=$(date +%s.%N)
	local deadline=$((SECONDS + 900))
	until cluster_ready $APP >>"$LOG" 2>&1; do
		if [ "$SECONDS" -ge "$deadline" ]; then
			fail REC-020 "$label: the cluster was not ready (3 machines active, $APP ready 2 of 2) 900 s after the check began"
			return 1
		fi
		sleep 1
	done
	ready=$(awk -v a="$t0" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f", b - a }')
	printf 'READY %s %s\n' "$label" "$ready"
	sleep 3
	if verify $APP; then
		detail=$(cat "$WORK/verify.txt")
		pass REC-020 "$label: both pods ready again on the same home machines, 64 MiB of each file read back in full and its SHA-256 equal to the baseline, each slot lists only its own files, the volume directory's inode and the file's inode unchanged, never recreated; ready ${ready} s after the check began; $detail"
	else
		fail REC-020 "$label: $(cat "$WORK/verify.txt")"
		return 1
	fi
}

cmd_boot() {
	local m
	printf 'boot_id=%s uptime_s=%s kernel=%s\n' "$(cat /proc/sys/kernel/random/boot_id)" "$(cut -d. -f1 /proc/uptime)" "$(uname -r)"
	for m in "${MACHINES[@]}"; do
		printf '%s: %s restarts=%s started=%s\n' "$m" "$(docker inspect -f '{{.State.Status}}' "$(ctr "$m")" 2>&1)" \
			"$(docker inspect -f '{{.RestartCount}}' "$(ctr "$m")" 2>&1)" "$(docker inspect -f '{{.State.StartedAt}}' "$(ctr "$m")" 2>&1)"
	done
}

# ── the negative control (decision 73) ──────────────────────────────────────────────────────

# A build that creates a fresh volume directory on every container start is stood for by the same
# check given such a directory: the daemon is stopped, each pod's container is stopped, its volume
# directory is moved aside and a new empty one is made at the same path, the container is started
# (Docker mounts the new directory) and the daemon is started. verify must then FAIL.
cmd_control() {
	local m cid alloc src mode state
	deploy_app $CONTROL_APP || { fail REC-020 "negative control: deploy of $CONTROL_APP failed"; return 1; }
	wait_until 180 "$CONTROL_APP files written" state_ok $CONTROL_APP || { fail REC-020 "negative control: the pods did not write their files"; return 1; }
	sleep 5
	record_baseline $CONTROL_APP || { fail REC-020 "negative control: no valid baseline for $CONTROL_APP"; return 1; }
	verify $CONTROL_APP || { fail REC-020 "negative control: the check fails before the variant is applied ($(cat "$WORK/verify.txt")): the control is void"; return 1; }
	note REC-020 "negative control: the check passes on the untouched control app $CONTROL_APP: $(cat "$WORK/verify.txt")"
	for m in "${MACHINES[@]}"; do mx "$m" systemctl stop nca >>"$LOG" 2>&1 </dev/null; done
	for m in "${MACHINES[@]}"; do
		mx "$m" docker ps --filter label=nca.op=instance --format '{{.ID}} {{.Label "nca.alloc"}}' </dev/null 2>/dev/null |
			awk -v a="$CONTROL_APP/" 'index($2, a) == 1 { print $1, $2 }' | while read -r cid alloc; do
			src=$(mx "$m" docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$cid" </dev/null)
			mode=$(mx "$m" stat -c %a "$src" </dev/null)
			mx "$m" docker stop -t 10 "$cid" >>"$LOG" 2>&1 </dev/null
			mx "$m" sh -c "mv '$src' '$src.control-old' && mkdir '$src' && chmod $mode '$src'" >>"$LOG" 2>&1 </dev/null
			mx "$m" docker start "$cid" >>"$LOG" 2>&1 </dev/null
			log "control: $alloc on $m: fresh directory at $src"
		done
	done
	for m in "${MACHINES[@]}"; do mx "$m" systemctl start nca >>"$LOG" 2>&1 </dev/null; done
	# the pods write new files into the fresh directories; wait for that, then run the same check
	wait_until 240 "$CONTROL_APP rewritten" state_ok $CONTROL_APP || log "control: the pods did not settle"
	sleep 5
	if verify $CONTROL_APP; then
		fail REC-020 "negative control: the check PASSED on a fresh volume directory: it cannot tell a recreated volume from the original ($(cat "$WORK/verify.txt"))"
		nca_q app remove $CONTROL_APP >>"$LOG" 2>&1
		return 1
	fi
	printf 'CONTROL-CHECK FAIL REC-020 the check, given a fresh empty volume directory at container start: %s\n' "$(cat "$WORK/verify.txt")"
	log "CONTROL-CHECK FAIL $(cat "$WORK/verify.txt")"
	pass REC-020 "negative control: the check reported FAIL when each pod's volume directory was replaced by a fresh empty one at container start (inode, file and SHA-256 differ), so the step does fail a build that does that"
	nca_q app remove $CONTROL_APP >>"$LOG" 2>&1
	return 0
}

cmd_cleanup() { teardown; docker volume prune -f >/dev/null 2>&1; }

case ${1:-} in
setup) cmd_setup ;;
deploy) cmd_deploy ;;
op) cmd_op "$2" ;;
check) cmd_check "$2" ;;
control) cmd_control ;;
boot) cmd_boot ;;
cleanup) cmd_cleanup ;;
*) sed -n '2,20p' "$0" >&2; exit 2 ;;
esac
