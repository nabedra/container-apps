#!/usr/bin/env bash
# Prepares a GitHub-hosted Ubuntu runner for the live machine containers of scripts/live/lib.sh:
# kernel modules, inotify limits for four systemd containers, and the Docker Hub mirror that
# scripts/live/install-smoke-images.sh configures. Prints what the check gets.
set -euo pipefail

sudo modprobe -a wireguard vxlan br_netfilter
sudo sysctl -q -w fs.inotify.max_user_instances=1024 fs.inotify.max_user_watches=524288

config=/etc/docker/daemon.json
next=$(mktemp)
sudo python3 - "$config" "$next" https://mirror.gcr.io <<'PY'
import json
import pathlib
import sys

source, destination, mirror = sys.argv[1:]
original = pathlib.Path(source)
config = json.loads(original.read_text()) if original.is_file() else {}
config["registry-mirrors"] = [mirror] + [a for a in config.get("registry-mirrors", []) if a != mirror]
pathlib.Path(destination).write_text(json.dumps(config) + "\n")
PY
if sudo dockerd --validate --config-file "$next" >/dev/null; then
  sudo install -m 0644 "$next" "$config"
  sudo systemctl restart docker
fi
rm -f "$next"
timeout 60 sh -c 'until docker info >/dev/null 2>&1; do sleep 1; done'

printf 'kernel %s, %s CPUs, %s MiB memory, %s free on /\n' "$(uname -r)" "$(nproc)" \
  "$(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo)" "$(df -h --output=avail / | tail -n 1 | tr -d ' ')"
printf 'docker %s, cgroup %s, inotify instances %s\n' "$(docker version --format '{{.Server.Version}}')" \
  "$(stat -fc %T /sys/fs/cgroup)" "$(cat /proc/sys/fs/inotify/max_user_instances)"
