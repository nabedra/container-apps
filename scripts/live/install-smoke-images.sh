#!/usr/bin/env bash
set -euo pipefail

config=/etc/docker/daemon.json
mirror=https://mirror.gcr.io
temp_dir=$(mktemp -d)
trap 'rm -f -- "$temp_dir/original.json" "$temp_dir/mirror.json"; rmdir -- "$temp_dir"' EXIT
had_config=false
if sudo test -f "$config"; then
  sudo cp --preserve=mode,ownership "$config" "$temp_dir/original.json"
  had_config=true
fi

sudo python3 - "$config" "$temp_dir/mirror.json" "$mirror" <<'PY'
import json
import pathlib
import sys

source, destination, mirror = sys.argv[1:]
original = pathlib.Path(source)
config = json.loads(original.read_text()) if original.is_file() else {}
config["registry-mirrors"] = [mirror] + [
    address for address in config.get("registry-mirrors", []) if address != mirror
]
pathlib.Path(destination).write_text(json.dumps(config) + "\n")
PY

verify_images() {
  local reference repository result digest
  for reference in nginx:stable-alpine caddy:2.10.2; do
    repository=${reference%%:*}
    result=$(sudo timeout 120 docker pull "docker.io/library/$reference") || return
    digest=$(awk '/^Digest: sha256:/ {print $2}' <<< "$result")
    if ! [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]; then
      printf 'Docker pull did not report a digest for %s\n' "$reference" >&2
      return 1
    fi
    if ! sudo docker image inspect "docker.io/library/$reference" \
      --format '{{range .RepoDigests}}{{println .}}{{end}}' |
      awk -v expected="$repository@$digest" '
        { sub(/^(index\.)?docker\.io\/library\//, "") }
        $0 == expected { found = 1 }
        END { exit !found }
      '; then
      printf 'Docker did not inspect the official repository digest for %s\n' "$reference" >&2
      return 1
    fi
    printf 'Verified docker.io/library/%s at %s\n' "$reference" "$digest"
  done
}

# Docker Engine tries Docker Hub when a mirror misses these official tags.
if sudo dockerd --validate --config-file "$temp_dir/mirror.json" &&
  sudo install -m 0600 "$temp_dir/mirror.json" "$config"; then
  if sudo systemctl restart docker && verify_images; then
    exit 0
  fi
  printf 'Mirror preflight failed. Restoring the original Docker configuration.\n' >&2
  if "$had_config"; then
    sudo cp --preserve=mode,ownership "$temp_dir/original.json" "$config"
  else
    sudo rm -f -- "$config"
  fi
  sudo systemctl restart docker
fi
verify_images
