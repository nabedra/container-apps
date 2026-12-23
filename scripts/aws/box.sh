#!/usr/bin/env bash
# Runs on a test machine, as root, once: prepares the host the way .github/workflows/record.yml prepares a
# GitHub runner, runs one record's check and writes the result to the bucket. scripts/aws/check starts it
# and gives it everything through the environment:
#
#   AT            s3://bucket/runs/<run>/<record>, where the results go
#   BINARIES      "product=s3://... control=s3://...": installed as $NCA_BIN and $NCA_BIN_<name>
#   RECORD, REF   the record and the full commit that holds the product and the check
#   CHECK         path of the record's aws.sh in that commit, or empty: then RECORD_COMMAND, or the command
#                 that scripts/run/command.py derives from the record's note
#   MACHINES      private addresses of the machines m1, m2, ... of a real cluster, or empty
#   ROLE          `peer`: prepare the host and stop there; the check runs on m1
#   BOX_USER      who runs the check (default ubuntu)
#
# AT/console.log grows while the check runs. AT/done.json comes last: `passed`, `failed` (the check said no)
# or `machine` (this script broke, so the check says nothing about the product).
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
user=${BOX_USER:-ubuntu}
home=$(getent passwd "$user" | cut -d: -f6)
dir=$home/record
began=$(date +%s)
MACHINES=${MACHINES:-}
MACHINES=${MACHINES/127.0.0.1/$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')}

finish() {
  jq -n --arg result "$1" --arg why "$2" --argjson seconds "$(($(date +%s) - began))" \
    --arg host "$(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1048576)}' /proc/meminfo) GB" \
    '{result: $result, why: $why, seconds: $seconds, host: $host}' | aws s3 cp --quiet - "$AT/done.json"
}

as_user() { sudo -u "$user" -H --preserve-env=RECORD_COMMAND,NCA_BIN,NCA_MACHINES bash -c "$1" _ "${@:2}"; }

prepare() {
  set -e
  export DEBIAN_FRONTEND=noninteractive
  local missing=()
  for tool in docker:docker.io jq:jq git:git wg:wireguard-tools python3:python3; do
    command -v "${tool%%:*}" >/dev/null || missing+=("${tool##*:}")
  done
  [ ${#missing[@]} -eq 0 ] || apt-get install -y -q "${missing[@]}" >/dev/null
  modprobe -a wireguard vxlan br_netfilter 2>/dev/null ||
    apt-get install -y -q "linux-modules-extra-$(uname -r)" >/dev/null
  usermod -aG docker "$user"
  sudo -u "$user" -H bash "$here/scripts/run/host.sh"
  # Machines that are containers must not find this machine's own cloud metadata, or its role: no answer, as on the laptop.
  [ -n "$MACHINES" ] || [ "${ROLE:-}" = peer ] || iptables -I DOCKER-USER -d 169.254.169.254 -j DROP

  if [ -n "$MACHINES" ]; then
    local n=0 ip
    install -d -m 700 -o "$user" -g "$user" "$home/.ssh"
    for ip in $MACHINES; do
      n=$((n + 1))
      printf 'Host m%d\n  HostName %s\n  StrictHostKeyChecking accept-new\n' "$n" "$ip" >>"$home/.ssh/config"
    done
    chown "$user:$user" "$home/.ssh/config"
  fi
}

fetch() {
  set -e
  install -d -o "$user" -g "$user" "$dir" "$home/bin"
  as_user 'git init -q "$1" && cd "$1" && git fetch -q --depth 1 "$2" "$3" && git checkout -q FETCH_HEAD' \
    "$home/product" https://github.com/nabedra/container-apps "$REF"
  local pair
  for pair in $BINARIES; do
    aws s3 cp --quiet "${pair#*=}" "$home/bin/nca-${pair%%=*}"
    chmod 755 "$home/bin/nca-${pair%%=*}"
    [ "${pair%%=*}" = product ] ||
      printf 'export NCA_BIN_%s=%q\n' "${pair%%=*}" "$home/bin/nca-${pair%%=*}" >>"$home/bin/env"
  done
  sha256sum "$home"/bin/nca-*

  if [ -n "${CHECK:-}" ]; then
    printf '. ~/bin/env 2>/dev/null || true\nbash %q\n' "$CHECK" >"$dir/command.sh"
  else
    as_user 'python3 "$1/scripts/run/command.py" "$2" "$3" "$4"' \
      "$here" "$home/product" "$RECORD" "$dir/command.sh"
  fi
  chown -R "$user:$user" "$dir"
  as_user 'bash "$1/scripts/run/layout.sh" "$2" "$3" "$4" "$5"' \
    "$here" "$home/product" "$home/bin/nca-product" "$RECORD" "$dir/command.sh"

  # What checks written on the laptop call to share it with others. This machine is theirs alone.
  as_user 'mkdir -p ~/nca127/bin ~/nca127/rel; cp ~/bin/nca-* ~/nca127/rel/
    printf "#!/bin/sh\nexit 0\n" >~/nca127/bin/quiet; printf "#!/bin/sh\necho 0\n" >~/nca127/bin/clusters
    chmod 755 ~/nca127/bin/*'
  mkdir -p /mnt/c

  [ -n "$MACHINES" ] || as_user 'bash "$1/scripts/run/images.sh" "$2"' "$here" "$home/product"
}

(prepare) || { finish machine "could not prepare the host"; exit 1; }
if [ "${ROLE:-}" = peer ]; then
  finish passed "ready"
  exit 0
fi
(fetch) || { finish machine "could not fetch the product, the binaries or the images"; exit 1; }
for pair in $BINARIES; do # a control that is the product would say nothing, and may look like a pass
  [ "${pair%%=*}" = product ] || ! cmp -s "$home/bin/nca-product" "$home/bin/nca-${pair%%=*}" ||
    { finish machine "the build ${pair%%=*} is the same file as the product"; exit 1; }
done

if [ -n "$MACHINES" ]; then
  n=0
  for ip in $MACHINES; do
    n=$((n + 1))
    timeout 300 sudo -u "$user" -H bash -c \
      'until ssh -o ConnectTimeout=5 "$1" "sudo docker info" >/dev/null 2>&1; do sleep 3; done' _ "m$n" ||
      { finish machine "m$n was not ready within five minutes"; exit 1; }
  done
fi

while sleep 20; do aws s3 cp --quiet "$dir/console.log" "$AT/console.log" 2>/dev/null; done &
copying=$!
export NCA_BIN=$home/bin/nca-product NCA_MACHINES=$MACHINES
as_user 'bash "$1/scripts/run/check.sh" "$2" "$3" >"$3/console.log" 2>&1' "$here" "$home/product" "$dir"
code=$?
kill "$copying" 2>/dev/null

# check.sh hides keys in what it prints, and scan.py refuses the files when one is left in them.
as_user 'bash "$1/scripts/run/collect.sh" "$2" && python3 "$1/scripts/run/scan.py" "$2/upload"' "$here" "$dir" \
  >"$dir/collect.log" 2>&1
scanned=$?
aws s3 cp --quiet "$dir/console.log" "$AT/console.log"
aws s3 cp --quiet "$dir/collect.log" "$AT/collect.log"
[ "$scanned" -ne 0 ] || aws s3 cp --quiet --recursive "$dir/upload" "$AT/files"
note=$(tail -n 1 "$dir/console.log" | cut -c1-300)
[ "$scanned" -eq 0 ] || note="$note; the files were kept back, see collect.log"
if [ "$code" -eq 0 ]; then finish passed "$note"; else finish failed "$note"; fi
