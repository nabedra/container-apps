#!/usr/bin/env bash
# VPOD-003 host-pressure trials in a disposable KVM virtual machine (its own kernel). From the repository root
# in WSL; reuses scripts/live/vm/vm.sh (REC-020's virtual machine) unchanged.
#
#   host_pressure_vm.sh create     boot the guest (Ubuntu 24.04 cloud image, 2 vCPUs, 2 GiB, 6 GB disk, no swap)
#   host_pressure_vm.sh provision  guest packages, workload and registry images from the WSL Docker, the
#                                  candidate binary (nca install, nca init), the pressure image
#   host_pressure_vm.sh run N      N isolated trials inside the guest; copies the results out
#   host_pressure_vm.sh destroy    delete the virtual machine, its disk and the downloaded image
#
# Environment: NCA_BIN (candidate), VM_DIR (default $HOME/nca120p/vm-vpod003), VM_SSH_PORT (22203),
# RESULTS (default docs/testing/1.2.0/daemon/evidence/resource_management/assets/VPOD-003/host-pressure).
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
export VM_DIR=${VM_DIR:-$HOME/nca120p/vm-vpod003}
export VM_SSH_PORT=${VM_SSH_PORT:-22203}
export VM_CPUS=${VM_CPUS:-2}
export VM_MEM_MB=${VM_MEM_MB:-2048}
export VM_DISK=${VM_DISK:-6G}
NCA_BIN=${NCA_BIN:-$HOME/nca120p/bin/nca-1.2.0}
RESULTS=${RESULTS:-$ROOT/docs/testing/1.2.0/daemon/evidence/resource_management/assets/VPOD-003/host-pressure}
VM=$ROOT/scripts/live/vm/vm.sh
vm() { bash "$VM" ssh "$@"; }
say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; }

create() {
	local free
	free=$(df -BG /mnt/c | tail -1 | awk '{ gsub("G", "", $4); print $4 }')
	[ "$free" -ge 35 ] || { echo "host disk has ${free} GB free (< 35): stop" >&2; exit 1; }
	bash "$VM" create
	vm 'uname -a; sudo swapon --show; free -m; nproc'
}

provision() {
	local work=$HERE
	say "guest packages"
	vm 'sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nftables iproute2 sqlite3 openssl wireguard-tools kmod procps >/dev/null && echo packages ok'
	say "images from the WSL engine: registry, busybox, caddy, coredns"
	docker save registry:2.8.3 busybox:stable caddy:2.10.2 coredns/coredns:1.13.1 | vm 'sudo docker load'
	say "workload"
	cc -O2 -static -Wall -Wextra "$work/touch_pressure.c" -o /tmp/touch-pressure.vpod003
	vm 'rm -rf $HOME/build && mkdir -p $HOME/build $HOME/sdk $HOME/out'
	{ printf 'FROM busybox:stable\nCOPY touch-pressure /usr/local/bin/touch-pressure\n' >/tmp/Dockerfile.vpod003
	  tar -C /tmp -cf - --transform 's/touch-pressure.vpod003/touch-pressure/;s/Dockerfile.vpod003/Dockerfile/' \
		touch-pressure.vpod003 Dockerfile.vpod003; } | vm 'tar -xf - -C $HOME/build'
	rm -f /tmp/touch-pressure.vpod003 /tmp/Dockerfile.vpod003
	tar -C "$ROOT/sdk/python" -cf - src | vm 'tar -xf - -C $HOME/sdk'
	vm 'cat > $HOME/host_pressure.py' <"$work/host_pressure.py"
	say "candidate binary"
	vm 'sudo tee /usr/local/bin/nca >/dev/null && sudo chmod 755 /usr/local/bin/nca && sha256sum /usr/local/bin/nca' <"$NCA_BIN"
	vm 'sudo nca install >/dev/null; for i in $(seq 1 60); do sudo test -S /run/nca/nca.sock && break; sleep 1; done; sudo test -S /run/nca/nca.sock && echo socket ok'
	vm 'sudo nca --json init --name vpod003 --advertise 10.0.2.15:7400' |
		python3 -c 'import json,sys; print(json.load(sys.stdin)["api_key"])' | vm 'umask 077; cat > $HOME/api_key'
	say "registry and pressure image"
	vm 'sudo docker run -d --name vpod003-registry -p 127.0.0.1:5000:5000 registry:2.8.3 >/dev/null
		cd $HOME/build && sudo docker build -q -t 127.0.0.1:5000/vpod/pressure:1 . && sudo docker push 127.0.0.1:5000/vpod/pressure:1 | tail -1'
	vm 'sudo nca --json status; free -m'
}

run() {
	local trials=${1:-5} commit
	commit=$(git -C "$ROOT" rev-parse HEAD)
	mkdir -p "$RESULTS"
	vm "rm -rf \$HOME/out && mkdir -p \$HOME/out"
	say "$trials trials in the guest (commit $commit)"
	vm "sudo env PYTHONPATH=\$HOME/sdk/src PYTHONDONTWRITEBYTECODE=1 VPOD_OUT=\$HOME/out VPOD_COMMIT=$commit \
		NCA_SHA256=\$(sha256sum /usr/local/bin/nca | cut -d' ' -f1) NCA_ENDPOINT=https://10.0.2.15:7400 \
		NCA_API_KEY_FILE=\$HOME/api_key python3 \$HOME/host_pressure.py $trials" >"$RESULTS/driver.log" 2>&1 || say "driver exit $?"
	collect
}

collect() {
	mkdir -p "$RESULTS"
	vm 'cd $HOME/out && sudo tar -cf - .' | tar -xf - -C "$RESULTS"
	vm 'sudo dmesg --time-format iso' >"$RESULTS/dmesg.log"
	vm 'sudo journalctl -k -o short-iso-precise --no-pager' >"$RESULTS/kernel-journal.log"
	vm 'sudo journalctl -u nca -o short-iso-precise --no-pager' >"$RESULTS/nca-journal.log"
	vm 'sudo journalctl -u docker -o short-iso-precise --no-pager' >"$RESULTS/docker-journal.log"
	vm 'cat /proc/version; uname -a; cat /proc/cmdline; free -m; sudo swapon --show' >"$RESULTS/guest.txt"
	gzip -f "$RESULTS/samples.jsonl" "$RESULTS/dmesg.log" "$RESULTS/kernel-journal.log" "$RESULTS/nca-journal.log" \
		"$RESULTS/docker-journal.log" 2>/dev/null || true
	say "results in $RESULTS"
}

case ${1:-} in
create) create ;;
provision) provision ;;
run) run "${2:-5}" ;;
collect) collect ;;
destroy) bash "$VM" destroy --image; rm -rf "$VM_DIR" ;;
*) sed -n '2,13p' "$0" >&2; exit 2 ;;
esac
