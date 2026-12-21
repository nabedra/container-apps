#!/usr/bin/env bash
# Recreates on a runner the workspace layout the committed checks of docs/testing/1.2.2-backlog expect:
#   <root>/bin/live          this directory's `live`
#   <root>/rel/nca-<sha8>    the release binary of the product checkout (8 hex of its commit)
#   <root>/rel/CURRENT       the path of that binary
#   <root>/<clone>           a symlink to the product checkout, for every clone name the record uses
# The root is NCA_WORKSPACE, default ~/nca123. Clone names are `int`, LIVE_CLONE if set, and every
# `t<n>` name that the record's note, its helper directory or the given extra files mention.
# Usage: layout.sh PRODUCT_ROOT BINARY RECORD_ID [EXTRA_FILE...]
set -euo pipefail
product=$(realpath "$1")
binary=$2
record=$3
shift 3
root=${NCA_WORKSPACE:-$HOME/nca123}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

mkdir -p "$root/bin" "$root/rel"
ln -sfn "$here/live" "$root/bin/live"
sha8=$(git -C "$product" rev-parse HEAD | cut -c1-8)
install -m 0755 "$binary" "$root/rel/nca-$sha8"
printf '%s\n' "$root/rel/nca-$sha8" >"$root/rel/CURRENT"

sources=()
for path in "docs/testing/1.2.2-backlog/evidence/$record.md" "docs/testing/1.2.2-backlog/helpers/$record"; do
  if [ -e "$product/$path" ]; then sources+=("$product/$path"); fi
done
sources+=("$@")
mapfile -t names < <(
  { printf '%s\n' int
    if [ ${#sources[@]} -gt 0 ]; then
      grep -rhoE '(nca123/|LIVE_CLONE(=|:-))[A-Za-z0-9_.-]+' "${sources[@]}" 2>/dev/null | sed -E 's/.*[/=-]//'
    fi
  } | grep -E '^(t[0-9]*|int)$' | sort -u)
names+=(${LIVE_CLONE:-})
for name in "${names[@]}"; do
  if [ -e "$root/$name" ] && [ ! -L "$root/$name" ]; then
    printf '%s/%s exists and is not a link; left alone\n' "$root" "$name" >&2
    continue
  fi
  ln -sfn "$product" "$root/$name"
done

printf 'root %s\n' "$root"
printf 'rel/CURRENT %s (%s)\n' "$(cat "$root/rel/CURRENT")" "$("$root/rel/nca-$sha8" --version)"
printf 'clones linked to %s: %s\n' "$product" "${names[*]}"
