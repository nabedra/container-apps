#!/usr/bin/env bash
# REC-020 (volume data survives a daemon restart, a host reboot and a container runtime restart), run
# the way decision 82 settles it: the whole 3-machine cluster runs inside one KVM virtual machine, a
# "host reboot" is a reboot of that virtual machine's kernel, and this script (the harness) stays outside
# and reaches the virtual machine over SSH, so it survives every reboot.
#
#   scripts/live/vm/rec020vm.sh [--destroy-on-pass] [--no-build]
#
# From a clean host (KVM, qemu-system-x86_64, cloud-localds, curl, ssh, cargo): that one command downloads
# the Ubuntu cloud image once, builds the virtual machine (Docker inside), builds `nca` if needed, copies
# the harness and the binary in, builds the machine image inside it (its Dockerfile, so nothing is copied
# from the host's Docker), starts three machines and runs, in this order:
#
#   baseline                          app v20, scale 2, persistent volume; each pod writes 64 MiB of seeded
#                                     random data with fsync and its SHA-256; the digest is recomputed from the
#                                     seed by another process
#   daemon restart   x3               systemctl restart nca on all three machines at once
#   host reboot      x3               1 clean (`systemctl reboot`), 2 abrupt (the QEMU process killed with
#                                     SIGKILL, the virtual machine started again), 3 clean
#   runtime restart  x3               systemctl restart docker (the machines' engines) on all three at once
#   negative control                  the same check given a fresh, empty volume directory at container start
#
# After every operation (rec020-inner.sh check): the cluster is ready again (3 machines active, both pods
# ready) on the same home machines; each pod's 64 MiB read back in full (drop_caches first) from the machine's
# own directory and inside the pod, its SHA-256 equal to the baseline; each slot lists only its own files; the
# volume directory's inode and the file's inode unchanged. For a reboot: the virtual machine's boot id differs
# and its uptime restarted.
#
# How the machines come back after a reboot: the three machine containers run with `--restart
# unless-stopped`. A machine here is a container whose PID 1 is systemd, with its own Docker engine and the
# daemon as a systemd unit (enabled by `nca install`), exactly as on a real machine. When the virtual machine's
# kernel boots, its Docker engine starts the machine containers, the way power returning starts a real
# machine; inside each, systemd then starts the engine and the daemon unit by itself. The harness starts
# nothing in the cluster after a reboot; it only waits and measures.
#
# Environment: VM_DIR (the VM's disk, key and downloaded image; default <repo>/target/live/vm), RUN_DIR (the
# run log, checksums and console; default <repo>/target/live/rec020vm/<time>), NCA_BIN (default
# daemon/target/release/nca), NCA_CARGO (default cargo; ~/nca110/bin/cg in the 1.1.0 run), LIVE_PREFIX (nca-v1),
# VM_SSH_PORT, VM_CPUS, VM_MEM_MB, REBOOT_ORDER (default "clean abrupt clean").
# Exit status: the number of FAIL lines.
# shellcheck disable=SC2317
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
export VM_DIR=${VM_DIR:-$ROOT/target/live/vm}
RUN_DIR=${RUN_DIR:-$ROOT/target/live/rec020vm/$(date -u +%Y%m%dT%H%M%SZ)}
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
NCA_CARGO=${NCA_CARGO:-cargo}
LIVE_PREFIX=${LIVE_PREFIX:-nca-v1}
REBOOT_ORDER=${REBOOT_ORDER:-clean abrupt clean}
DESTROY_ON_PASS=0
BUILD=1
for a in "$@"; do
	case $a in
	--destroy-on-pass) DESTROY_ON_PASS=1 ;;
	--no-build) BUILD=0 ;;
	*) echo "unknown argument $a" >&2; exit 2 ;;
	esac
done
VM=$HERE/vm.sh
mkdir -p "$RUN_DIR"
OUT=$RUN_DIR/run.log
RESULTS=$RUN_DIR/results.tsv
: >"$OUT"
printf 'operation\tround\tkind\tresult\tready_s_after_check_began\tssh_up_s_after_command\n' >"$RESULTS"

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$OUT"; }
mono() { awk '{ print $1 }' /proc/uptime; }
since() { awk -v a="$1" -v b="$(mono)" 'BEGIN { printf "%.1f", b - a }'; }
vmssh() { "$VM" ssh "$@"; }
# the guest's seconds since its kernel started (ssh joins its arguments, so the awk program is one string)
guest_uptime() { vmssh "awk '{ print \$1 }' /proc/uptime"; }
inner() { vmssh "LIVE_PREFIX=$LIVE_PREFIX \$HOME/live/rec020-inner.sh $(printf '%q ' "$@")"; }

FAILS=0
# phase ARGS...: run an inner phase, keep its output in the log, count its FAIL lines.
phase() {
	local out rc
	out=$(inner "$@" 2>&1)
	rc=$?
	printf '%s\n' "$out" | tee -a "$OUT"
	LAST_OUT=$out
	FAILS=$((FAILS + $(printf '%s\n' "$out" | grep -c '^FAIL')))
	[ "$rc" -eq 0 ] || { [ "$(printf '%s\n' "$out" | grep -c '^FAIL')" -gt 0 ] || { say "FAIL REC-020 the phase '$*' exited $rc without a verdict"; FAILS=$((FAILS + 1)); }; }
	return "$rc"
}

record() { # OP ROUND KIND RESULT READY SSH
	printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$5" "$6" >>"$RESULTS"
}
result_of() { printf '%s\n' "$LAST_OUT" | grep -q '^PASS' && echo PASS || echo FAIL; }
ready_of() { printf '%s\n' "$LAST_OUT" | awk '$1 == "READY" { print $NF }'; }

# ── the binary and the commit ───────────────────────────────────────────────────────────────

prepare_binary() {
	if [ "$BUILD" = 1 ]; then
		say "building nca ($NCA_CARGO build --release --locked)"
		(cd "$ROOT/daemon" && $NCA_CARGO build --release --locked) >>"$OUT" 2>&1 || { say "FAIL REC-020 the build failed"; return 1; }
	fi
	[ -x "$NCA_BIN" ] || { say "FAIL REC-020 no binary at $NCA_BIN"; return 1; }
	{
		echo "head $(git -C "$ROOT" rev-parse HEAD)"
		echo "daemon-tree $(git -C "$ROOT" rev-parse HEAD:daemon)"
		echo "tree-clean $(git -C "$ROOT" status --porcelain -- daemon sdk | wc -l) changed paths under daemon/ and sdk/"
		echo "binary $(sha256sum "$NCA_BIN" | cut -d' ' -f1) $(stat -c %s "$NCA_BIN") bytes $NCA_BIN"
		echo "qemu $(qemu-system-x86_64 --version | head -n 1)"
		echo "host $(uname -srm)"
	} >"$RUN_DIR/commit.txt"
	cat "$RUN_DIR/commit.txt" | tee -a "$OUT"
}

provision() {
	vmssh 'rm -rf "$HOME/live" && mkdir -p "$HOME/live"' || return 1
	tar -C "$HERE/.." -cf - lib.sh mkapp.py lj.py Dockerfile.machine | vmssh 'tar -xf - -C "$HOME/live"' || return 1
	tar -C "$HERE" -cf - rec020-inner.sh rec020-pod.py rec020-expect.py | vmssh 'tar -xf - -C "$HOME/live"' || return 1
	vmssh 'cat > "$HOME/live/nca" && chmod +x "$HOME/live/nca" && chmod +x "$HOME/live/rec020-inner.sh"' <"$NCA_BIN" || return 1
}

# ── reboots ─────────────────────────────────────────────────────────────────────────────────

# reboot_vm KIND ROUND: clean = `systemctl reboot` in the guest; abrupt = QEMU killed with SIGKILL and started again.
# Sets SSH_UP (seconds from the command until SSH answers on a new boot) and prints the proof.
reboot_vm() {
	local kind=$1 round=$2 bid0 bid1 up pid0 pid1 t0 deadline
	bid0=$(vmssh cat /proc/sys/kernel/random/boot_id)
	pid0=$(cat "$VM_DIR/qemu.pid")
	say "host reboot $round ($kind): boot id $bid0 qemu pid $pid0, uptime $(guest_uptime) s"
	t0=$(mono)
	if [ "$kind" = clean ]; then
		timeout 30 "$VM" ssh 'sudo systemctl reboot' >/dev/null 2>&1 || true
	else
		"$VM" kill
		"$VM" start-nowait >>"$OUT" 2>&1
	fi
	deadline=$(awk -v t="$t0" 'BEGIN { print t + 900 }')
	bid1=""
	while :; do
		bid1=$(timeout 15 "$VM" ssh cat /proc/sys/kernel/random/boot_id 2>/dev/null) || bid1=""
		[ -n "$bid1" ] && [ "$bid1" != "$bid0" ] && break
		awk -v n="$(mono)" -v d="$deadline" 'BEGIN { exit !(n > d) }' && { say "FAIL REC-020 host reboot $round ($kind): the virtual machine did not come back in 900 s"; return 1; }
		sleep 2
	done
	SSH_UP=$(since "$t0")
	pid1=$(cat "$VM_DIR/qemu.pid")
	up=$(guest_uptime)
	say "host reboot $round ($kind): SSH answers $SSH_UP s after the command; new boot id $bid1 (was $bid0); guest uptime ${up} s (restarted); qemu pid $pid1 (was $pid0: $([ "$pid0" = "$pid1" ] && echo same || echo restarted))"
	[ -n "$up" ] && awk -v u="$up" -v s="$SSH_UP" 'BEGIN { exit !(u + 0 <= s + 5) }' || { say "FAIL REC-020 host reboot $round ($kind): the guest's uptime ${up} s is longer than the time since the command ($SSH_UP s)"; return 1; }
	return 0
}

# ── the run ─────────────────────────────────────────────────────────────────────────────────

main() {
	local t_start op round kind res i orders
	t_start=$(mono)
	say "REC-020 on a KVM virtual machine; run directory $RUN_DIR"
	prepare_binary || return 1
	if [ ! -f "$VM_DIR/disk.qcow2" ]; then
		say "creating the virtual machine"
		"$VM" create >>"$OUT" 2>&1 || { say "FAIL REC-020 the virtual machine was not created (see $OUT)"; return 1; }
	elif ! "$VM" ssh true >/dev/null 2>&1; then
		"$VM" start >>"$OUT" 2>&1 || { say "FAIL REC-020 the virtual machine did not start"; return 1; }
	fi
	say "virtual machine: $(vmssh 'printf "%s, %s vCPUs, %s MB, Docker %s" "$(uname -r)" "$(nproc)" "$(free -m | awk "/Mem:/ {print \$2}")" "$(docker version --format "{{.Server.Version}}")"')"
	provision || { say "FAIL REC-020 the harness could not be copied into the virtual machine"; return 1; }
	phase setup || return 1
	phase deploy || return 1
	cp /dev/null "$RUN_DIR/checksums.txt"
	printf '# alloc machine volume-dir dir-inode file-inode sha256 seed (baseline, recomputed from the seed in another process)\n' >"$RUN_DIR/checksums.txt"
	vmssh 'cat $HOME/work/baseline-v20.txt' >>"$RUN_DIR/checksums.txt"
	record baseline 0 - "$(result_of)" - -

	for round in 1 2 3; do
		phase op daemon
		phase check "daemon restart $round of 3"
		record "daemon restart" "$round" - "$(result_of)" "$(ready_of)" -
	done
	i=0
	for kind in $REBOOT_ORDER; do
		i=$((i + 1))
		if reboot_vm "$kind" "$i"; then
			inner boot 2>&1 | tee -a "$OUT"
			phase check "host reboot $i of 3 ($kind)"
			record "host reboot" "$i" "$kind" "$(result_of)" "$(ready_of)" "$SSH_UP"
		else
			FAILS=$((FAILS + 1))
			record "host reboot" "$i" "$kind" FAIL - -
			break
		fi
	done
	for round in 1 2 3; do
		phase op runtime
		phase check "runtime restart $round of 3"
		record "runtime restart" "$round" - "$(result_of)" "$(ready_of)" -
	done
	phase control
	record "negative control" 1 - "$(result_of)" - -

	vmssh 'cat $HOME/work/inner.log' >"$RUN_DIR/inner.log" 2>&1
	cp "$VM_DIR/console.log" "$RUN_DIR/console.log" 2>/dev/null
	say "---- results"
	{ column -t -s "$(printf '\t')" "$RESULTS" || cat "$RESULTS"; } | tee -a "$OUT"
	say "NOTE REC-020 not shown: the three machines are containers of one virtual machine, so a host reboot restarts all three at once and their kernel is one kernel (a cluster of real hosts rebooting one at a time is COR-311's and FT-304's ground, not this record's)"
	say "NOTE REC-020 the abrupt reboot is a SIGKILL of the QEMU process: the guest loses its memory and dirty pages and gets no shutdown, but the host's page cache keeps what the guest wrote to the virtual disk, so the loss of a physical disk's write cache is not shown"
	say "DONE $FAILS failed, $(since "$t_start" | cut -d. -f1) s, run directory $RUN_DIR"
	return "$FAILS"
}

main
rc=$?
if [ "$rc" -eq 0 ] && [ "$DESTROY_ON_PASS" = 1 ]; then
	"$VM" destroy --image >>"$OUT" 2>&1
fi
exit "$rc"
