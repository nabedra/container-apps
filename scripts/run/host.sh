#!/usr/bin/env bash
# Prepares a GitHub-hosted Ubuntu runner for the live machine containers of scripts/live/lib.sh:
# kernel modules, inotify limits for four systemd containers, and the Docker Hub mirror that
# scripts/live/install-smoke-images.sh configures. Prints what the check gets.
#
# Ubuntu 26.04 confines the program `wg` with an AppArmor profile that lets it open keys only under
# /etc/wireguard. The profile stays loaded, as on a user's machine, unless the product under test still
# hands `wg` the path of its key file: such a product has no network between machines with it. The
# product's source says which it is, not its version.
# Usage: host.sh [PRODUCT_ROOT]      (default: product, where record.yml checks it out)
set -euo pipefail
product=${1:-product}

sudo modprobe -a wireguard vxlan br_netfilter
sudo sysctl -q -w fs.inotify.max_user_instances=1024 fs.inotify.max_user_watches=524288

config=/etc/docker/daemon.json
next=$(mktemp)
trap 'rm -f "$next"' EXIT
# The owner opens the temporary file in sticky /tmp. Only reading Docker's config needs sudo.
sudo python3 - "$config" https://mirror.gcr.io >"$next" <<'PY'
import json
import pathlib
import sys

source, mirror = sys.argv[1:]
original = pathlib.Path(source)
config = json.loads(original.read_text()) if original.is_file() else {}
config["registry-mirrors"] = [mirror] + [a for a in config.get("registry-mirrors", []) if a != mirror]
print(json.dumps(config))
PY
if sudo dockerd --validate --config-file "$next" >/dev/null; then
  sudo install -m 0644 "$next" "$config"
  sudo systemctl restart docker
fi
timeout 60 sh -c 'until docker info >/dev/null 2>&1; do sleep 1; done'

printf 'kernel %s, %s CPUs, %s MiB memory, %s free on /\n' "$(uname -r)" "$(nproc)" \
  "$(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)" "$(df -h --output=avail / | tail -n 1 | tr -d ' ')"
printf 'docker %s, cgroup %s, inotify instances %s\n' "$(docker version --format '{{.Server.Version}}')" \
  "$(stat -fc %T /sys/fs/cgroup)" "$(cat /proc/sys/fs/inotify/max_user_instances)"

# 0 when some `wg set ... private-key X` of the product has an X other than /dev/stdin.
hands_wg_a_key_file() {
  grep -rqPz --include='*.rs' '"private-key",\s*+(?!"/dev/stdin")' "$product/daemon/src"
}
if ! sudo grep -qs '^wg (' /sys/kernel/security/apparmor/profiles; then
  wg_profile='not loaded on this host'
elif [ ! -d "$product/daemon/src" ]; then
  wg_profile="loaded (no product source under $product)"
elif hands_wg_a_key_file; then
  sudo apparmor_parser -R /etc/apparmor.d/wg
  wg_profile='removed: this product hands wg the path of its key file'
else
  wg_profile='loaded'
fi
printf 'AppArmor profile of wg: %s\n' "$wg_profile"
