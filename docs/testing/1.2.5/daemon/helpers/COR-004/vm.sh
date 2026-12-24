#!/usr/bin/env bash
# COR-004: a copy of scripts/live/vm/vm.sh with one added line, VM_EXTRA (more QEMU words).
# The KVM virtual machine that runs the live cluster for REC-020 (decision 82): a "host reboot" is a
# reboot of this machine's kernel, the cluster's three machine containers live inside it, and the
# harness drives it from outside over SSH. Nothing here needs root: the user must be in group kvm.
#
#   vm.sh create            download the Ubuntu cloud image once, make the 30 GB sparse qcow2 overlay, the
#                           cloud-init seed and an SSH key; first boot installs Docker (waits until done)
#   vm.sh start             boot it (KVM, 6 vCPUs, 6 GB, user-mode networking, SSH on 127.0.0.1:$VM_SSH_PORT)
#   vm.sh start-nowait      the same without waiting for SSH (the harness times the boot itself)
#   vm.sh wait-ssh [SECS]   wait until SSH answers
#   vm.sh stop              clean power-off (kill after 120 s)
#   vm.sh kill              kill the QEMU process with SIGKILL: a power cut, no shutdown of the guest
#   vm.sh ssh CMD...        run a command in the virtual machine (stdin passed through)
#   vm.sh status            one line: running or not, pid, boot id
#   vm.sh destroy [--image] kill the virtual machine and delete its disk, seed, key and logs
#                           (--image also deletes the downloaded cloud image)
#
# Environment: VM_DIR (default <repo>/target/live/vm; keep it outside the clone for real runs),
# VM_SSH_PORT (22201), VM_CPUS (6), VM_MEM_MB (6144), VM_DISK (30G), VM_IMAGE_URL.
# shellcheck disable=SC2317
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
VM_DIR=${VM_DIR:-$ROOT/target/live/vm}
VM_SSH_PORT=${VM_SSH_PORT:-22201}
VM_CPUS=${VM_CPUS:-6}
VM_MEM_MB=${VM_MEM_MB:-6144}
VM_DISK=${VM_DISK:-30G}
VM_IMAGE_URL=${VM_IMAGE_URL:-https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img}
VM_USER=nca
BASE_DIR=$VM_DIR/base
KEY=$VM_DIR/ssh/id_ed25519
DISK=$VM_DIR/disk.qcow2
SEED=$VM_DIR/seed.img
PIDFILE=$VM_DIR/qemu.pid
MONITOR=$VM_DIR/monitor.sock
CONSOLE=$VM_DIR/console.log

die() { echo "vm.sh: $*" >&2; exit 1; }
say() { printf '%s vm.sh: %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }

ssh_opts=(-i "$KEY" -p "$VM_SSH_PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
	-o LogLevel=ERROR -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=5 -o ServerAliveCountMax=6
	-o IdentitiesOnly=yes)
vm_ssh() { ssh "${ssh_opts[@]}" "$VM_USER@127.0.0.1" "$@"; }

running() { [ -s "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

# QEMU: run directly when this shell can open /dev/kvm. Otherwise (the user is listed for group kvm only in a
# login session that predates it, and sudo here allows no -g) start it as the same user with group kvm added
# through `sudo setpriv`, which changes no permission on the host and leaves a process owned by this user.
QEMU=(qemu-system-x86_64)
kvm_access() {
	local me
	if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then return 0; fi
	me=(sudo -n setpriv --reuid "$(id -u)" --regid "$(id -g)" --groups kvm)
	if "${me[@]}" sh -c "exec 3<>/dev/kvm" 2>/dev/null; then
		QEMU=("${me[@]}" qemu-system-x86_64)
		return 0
	fi
	die "/dev/kvm is not usable by $(id -un) (group kvm?)"
}

need() { command -v "$1" >/dev/null 2>&1 || die "$1 is not installed"; }

wait_ssh() {
	local secs=${1:-300} deadline=$((SECONDS + ${1:-300}))
	while ! timeout 12 ssh "${ssh_opts[@]}" "$VM_USER@127.0.0.1" true 2>/dev/null; do
		[ "$SECONDS" -lt "$deadline" ] || die "SSH did not answer within ${secs}s (console: $CONSOLE)"
		running || die "the virtual machine is not running (console: $CONSOLE)"
		sleep 2
	done
}

download_image() {
	local name img sums
	name=$(basename "$VM_IMAGE_URL")
	img=$BASE_DIR/$name
	mkdir -p "$BASE_DIR"
	if [ ! -s "$img" ]; then
		say "downloading $VM_IMAGE_URL"
		curl -sSfL -o "$img.part" "$VM_IMAGE_URL"
		mv "$img.part" "$img"
	fi
	sums=$(curl -sSfL "$(dirname "$VM_IMAGE_URL")/SHA256SUMS" | awk -v n="*$name" -v m="$name" '$2 == n || $2 == m { print $1 }')
	[ -n "$sums" ] || die "no checksum for $name in SHA256SUMS"
	[ "$(sha256sum "$img" | cut -d' ' -f1)" = "$sums" ] || die "$img does not match SHA256SUMS (delete it and retry)"
	printf '%s\n' "$img" >"$BASE_DIR/current"
}

cmd_create() {
	local base
	need qemu-system-x86_64
	need qemu-img
	need setpriv
	need cloud-localds
	need ssh-keygen
	need curl
	kvm_access
	[ ! -e "$DISK" ] || die "$DISK exists: destroy the virtual machine first"
	mkdir -p "$VM_DIR/ssh"
	[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -C nca-rec020-vm -f "$KEY"
	download_image
	base=$(cat "$BASE_DIR/current")
	qemu-img create -q -f qcow2 -F qcow2 -b "$base" "$DISK" "$VM_DISK"
	cat >"$VM_DIR/meta-data" <<EOF
instance-id: nca-rec020-$(date +%s)
local-hostname: nca-rec020
EOF
	cat >"$VM_DIR/user-data" <<EOF
#cloud-config
users:
  - name: $VM_USER
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $(cat "$KEY.pub")
ssh_pwauth: false
package_update: true
packages: [docker.io, python3, curl, ca-certificates]
write_files:
  # A clean reboot must give the machine containers time to stop their own systemd, docker and daemon.
  - path: /etc/docker/daemon.json
    content: |
      {"shutdown-timeout": 150}
  - path: /etc/systemd/system/docker.service.d/stop-timeout.conf
    content: |
      [Service]
      TimeoutStopSec=240
runcmd:
  - [sh, -c, 'apt-get install -y --no-install-recommends "linux-modules-extra-\$(uname -r)" || true']
  - [usermod, -aG, docker, $VM_USER]
  - [systemctl, daemon-reload]
  - [systemctl, restart, docker]
  - [touch, /var/lib/nca-rec020-provisioned]
EOF
	cloud-localds "$SEED" "$VM_DIR/user-data" "$VM_DIR/meta-data"
	say "created $DISK (sparse, $VM_DISK) on $(basename "$base")"
	cmd_start
	say "waiting for cloud-init (Docker install)"
	vm_ssh 'cloud-init status --wait >/dev/null 2>&1; test -f /var/lib/nca-rec020-provisioned && sudo docker version --format "{{.Server.Version}}"' ||
		die "first boot did not finish (console: $CONSOLE)"
}

start_qemu() {
	[ -f "$DISK" ] || die "no virtual machine: run vm.sh create"
	running && die "the virtual machine is already running (pid $(cat "$PIDFILE"))"
	rm -f "$MONITOR"
	kvm_access
	"${QEMU[@]}" -name nca-rec020 -machine q35,accel=kvm -enable-kvm -cpu host \
		-smp "$VM_CPUS" -m "$VM_MEM_MB" \
		-drive "file=$DISK,if=virtio,format=qcow2,cache=writeback,discard=unmap" \
		-drive "file=$SEED,if=virtio,format=raw,readonly=on" \
		-netdev "user,id=n0,hostfwd=tcp:127.0.0.1:$VM_SSH_PORT-:22" -device virtio-net-pci,netdev=n0 \
		-device virtio-rng-pci \
		${VM_EXTRA:-} \
		-display none -chardev "file,id=c0,path=$CONSOLE,append=on" -serial chardev:c0 \
		-monitor "unix:$MONITOR,server,nowait" -pidfile "$PIDFILE" -daemonize
	say "qemu pid $(cat "$PIDFILE"), ssh 127.0.0.1:$VM_SSH_PORT"
}

cmd_start() { start_qemu; wait_ssh 300; }
cmd_start_nowait() { start_qemu; }

cmd_stop() {
	local i
	running || { say "not running"; return 0; }
	vm_ssh 'sudo systemctl poweroff' >/dev/null 2>&1 || true
	for i in $(seq 1 120); do running || return 0; sleep 1; done
	say "no clean power-off within 120 s: killing"
	cmd_kill
}

cmd_kill() {
	running || return 0
	kill -9 "$(cat "$PIDFILE")" 2>/dev/null || true
	while running; do sleep 0.2; done
	rm -f "$PIDFILE" "$MONITOR"
}

cmd_status() {
	if running; then
		echo "running pid=$(cat "$PIDFILE") boot_id=$(vm_ssh cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unreachable)"
	else
		echo "not running"
	fi
}

cmd_destroy() {
	cmd_kill
	rm -rf "$VM_DIR/ssh" "$DISK" "$SEED" "$VM_DIR/meta-data" "$VM_DIR/user-data" "$PIDFILE" "$MONITOR" "$CONSOLE"
	if [ "${1:-}" = --image ]; then rm -rf "$BASE_DIR"; fi
	say "deleted the virtual machine's files under $VM_DIR"
}

case ${1:-} in
create) cmd_create ;;
start) cmd_start ;;
start-nowait) cmd_start_nowait ;;
wait-ssh) wait_ssh "${2:-300}" ;;
stop) cmd_stop ;;
kill) cmd_kill ;;
ssh)
	shift
	vm_ssh "$@"
	;;
status) cmd_status ;;
destroy) cmd_destroy "${2:-}" ;;
*) sed -n '2,24p' "$0" >&2; exit 2 ;;
esac
