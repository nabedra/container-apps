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
#   PRIVATE_PEERS number of peers at the end of MACHINES for m1 to prepare offline
#   ROLE          `peer`: prepare the host and stop there; the check runs on m1
#   BOX_USER      who runs the check (default ubuntu)
#   MARK          set when NCA may start EC2 workers from here (`role: helpers`): the nca-run tag of what it makes.
#                 With it WORKERS, the most that may run at once; FILES, the EFS file system; CHECK_ENV, what the
#                 check finds in its environment; AWS_DEFAULT_REGION
#
# `box.sh end-workers MARK FILES` removes what NCA made. It runs before the result is written, and once more
# whenever the machine goes down: when its minutes are over, or when AWS takes it back.
#
# AT/console.log grows while the check runs. AT/done.json comes last: `passed`, `failed` (the check said no)
# or `machine` (this script broke, so the check says nothing about the product).
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)

made() { # MARK KIND: what NCA made in this check and that is not gone
  local ours=("Name=tag:nca-test,Values=1" "Name=tag:nca-run,Values=$1")
  case $2 in
    machines) aws ec2 describe-instances --output text --query 'Reservations[].Instances[].InstanceId' --filters \
      "${ours[@]}" Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped ;;
    volumes) aws ec2 describe-volumes --output text --query 'Volumes[].VolumeId' --filters \
      "${ours[@]}" Name=status,Values=creating,available,in-use,error ;;
    points) aws efs describe-access-points --file-system-id "$FILES" --output text --query \
      "AccessPoints[?Tags[?Key=='nca-run' && Value=='$1'] && LifeCycleState!='deleting' && LifeCycleState!='deleted'].AccessPointId" ;;
  esac
}

# Shared volumes leave folders in the file system, and a check may need one without any. Another controller may be
# using it: then the last one empties it. Mounted by the kernel alone, because the machine must not get nfs-common:
# a check could then not see that NCA needs it.
empty_files() { # MARK
  local others at
  others=$(aws ec2 describe-instances --output text --query "Reservations[].Instances[].Tags[?Key=='workers'].Value[]" \
    --filters Name=tag:nca-test,Values=1 Name=tag-key,Values=workers Name=instance-state-name,Values=pending,running) || return
  others=$(tr '\t' '\n' <<<"$others" | grep -vxF "$1")
  [ -z "$others" ] || { echo "the file system stays as it is: another check runs"; return; }
  at=$(getent ahostsv4 "$FILES.efs.$AWS_DEFAULT_REGION.amazonaws.com" | awk 'NR == 1 {print $1}')
  mkdir -p /run/check-files
  if [ -n "$at" ] && timeout 60 mount -i -t nfs4 -o "vers=4.1,soft,timeo=100,addr=$at" "$at:/" /run/check-files; then
    timeout 120 find /run/check-files -mindepth 1 -delete
    umount -l /run/check-files
  else
    echo "could not empty the file system"
  fi
}

end_workers() { # MARK
  local ids quiet=0 until=$((SECONDS + 240))
  # First NCA itself, on this machine: it would start the next worker while this one ends.
  systemctl stop --no-block 'nca*'
  pkill -KILL nca
  timeout 30 docker ps -q | timeout 60 xargs -r docker kill >/dev/null
  while [ "$quiet" -lt 3 ] && [ "$SECONDS" -lt "$until" ]; do # three looks: AWS lists a new machine late
    if ids=$(made "$1" machines); then
      if [ -z "$ids" ]; then
        quiet=$((quiet + 1))
      else
        quiet=0
        # shellcheck disable=SC2086
        aws ec2 terminate-instances --instance-ids $ids >/dev/null
      fi
    fi
    sleep 5
  done
  # A disk on this machine is let go here, and scripts/aws/check deletes it when the machine is gone.
  until=$((SECONDS + 60))
  while ids=$(made "$1" volumes) && [ -n "$ids" ] && [ "$SECONDS" -lt "$until" ]; do
    for id in $ids; do
      aws ec2 delete-volume --volume-id "$id" 2>/dev/null || aws ec2 detach-volume --force --volume-id "$id" >/dev/null 2>&1
    done
    sleep 5
  done
  for id in $(made "$1" points); do aws efs delete-access-point --access-point-id "$id"; done
  empty_files "$1"
}

if [ "${1:-}" = end-workers ]; then
  FILES=$3
  end_workers "$2"
  exit
fi

user=${BOX_USER:-ubuntu}
home=$(getent passwd "$user" | cut -d: -f6)
dir=$home/record
began=$(date +%s)
MACHINES=${MACHINES:-}
MACHINES=${MACHINES/127.0.0.1/$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')}

finish() {
  [ -z "${MARK:-}" ] || end_workers "$MARK"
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
  # A machine that is a controller itself answers as AWS does.
  [ -n "${MARK:-}" ] || [ -n "$MACHINES" ] || [ "${ROLE:-}" = peer ] || iptables -I DOCKER-USER -d 169.254.169.254 -j DROP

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

private_ssh() {
  timeout 240 sudo -u "$user" -H ssh -o BatchMode=yes -o ConnectTimeout=5 "$@"
}

prepare_private() (
  set -e
  packages=(docker.io jq git wireguard-tools python3 unzip)
  cache=$(mktemp -d)
  trap 'rm -rf "$cache"' EXIT
  mkdir "$cache/archives"
  # Every peer boots the same image. Resolve once against an untouched peer, since m1
  # already has Docker and its dependencies. Use m1's signed Ubuntu indexes and an empty cache.
  for peer in "$@"; do
    timeout 180 sudo -u "$user" -H bash -c '
      until ssh -n -o BatchMode=yes -o ConnectTimeout=5 "$1" test -f /run/nca-private-ready; do sleep 3; done
    ' _ "$peer"
  done
  private_ssh "$1" cat /var/lib/dpkg/status >"$cache/status"
  if ! private_ssh "$1" sudo modprobe -a wireguard vxlan br_netfilter; then
    packages+=("linux-modules-extra-$(uname -r)")
  fi
  timeout 240 apt-get -o Dir::State::status="$cache/status" -o Dir::Cache::archives="$cache/archives" \
    -o Dir::Cache::pkgcache="" -o Acquire::Retries=3 --download-only --no-install-recommends install -y -q "${packages[@]}"
  cd "$cache/archives"
  for peer in "$@"; do
    tar cf - ./*.deb | private_ssh "$peer" '
      set -e
      cache=$(mktemp -d)
      cd "$cache"
      tar xf -
      sudo env DEBIAN_FRONTEND=noninteractive dpkg -i ./*.deb
      sudo usermod -aG docker "$(id -un)"
      rm -rf "$cache"
    '
    # A new login picks up the docker group.
    private_ssh "$peer" bash -s <"$here/scripts/run/host.sh"
  done
)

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
  [ -z "${CHECK_ENV:-}" ] || printf '%s\n' "$CHECK_ENV" >>"$home/bin/env"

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

if [ -n "${MARK:-}" ]; then
  cat >/etc/systemd/system/check-workers.service <<EOF
[Unit]
Description=Ends what NCA started in this check when the machine goes down
Wants=network-online.target
After=network-online.target systemd-resolved.service docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
Environment=HOME=/root AWS_DEFAULT_REGION=$AWS_DEFAULT_REGION
ExecStart=/bin/true
ExecStop=/bin/bash $here/scripts/aws/box.sh end-workers $MARK $FILES
TimeoutStopSec=540
EOF
  systemctl daemon-reload && systemctl start check-workers.service ||
    { finish machine "could not make sure that the workers end"; exit 1; }
fi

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
  if [ "${PRIVATE_PEERS:-0}" -gt 0 ]; then
    read -ra hosts <<<"$MACHINES"
    peers=()
    for ((n = ${#hosts[@]} - PRIVATE_PEERS + 1; n <= ${#hosts[@]}; ++n)); do peers+=("m$n"); done
    prepare_private "${peers[@]}"
    if [ "$?" -ne 0 ]; then finish machine "could not prepare private peers"; exit 1; fi
  fi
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
counting=
if [ -n "${MARK:-}" ]; then
  empty_files "$MARK"
  # AWS can't limit how many machines a role starts, and the month's limit counted on this number.
  while sleep 15; do
    running=$(aws ec2 describe-instances --query 'length(Reservations[].Instances[])' --output json --filters \
      "Name=tag:nca-run,Values=$MARK" Name=instance-state-name,Values=pending,running) || continue
    [ "$running" -gt "$WORKERS" ] || continue
    echo "NCA ran $running workers at once, and the record allows $WORKERS" >"$dir/too-many"
    pkill -KILL -u "$user"
    break
  done &
  counting=$!
fi
export NCA_BIN=$home/bin/nca-product NCA_MACHINES=$MACHINES
as_user 'bash "$1/scripts/run/check.sh" "$2" "$3" >"$3/console.log" 2>&1' "$here" "$home/product" "$dir"
code=$?
kill "$copying" $counting 2>/dev/null

# check.sh hides keys in what it prints, and scan.py refuses the files when one is left in them.
as_user 'bash "$1/scripts/run/collect.sh" "$2" && python3 "$1/scripts/run/scan.py" "$2/upload"' "$here" "$dir" \
  >"$dir/collect.log" 2>&1
scanned=$?
aws s3 cp --quiet "$dir/console.log" "$AT/console.log"
aws s3 cp --quiet "$dir/collect.log" "$AT/collect.log"
[ "$scanned" -ne 0 ] || aws s3 cp --quiet --recursive "$dir/upload" "$AT/files"
note=$(tail -n 1 "$dir/console.log" | cut -c1-300)
[ "$scanned" -eq 0 ] || note="$note; the files were kept back, see collect.log"
if [ -s "$dir/too-many" ]; then finish failed "$(cat "$dir/too-many")"
elif [ "$code" -eq 0 ]; then finish passed "$note"; else finish failed "$note"; fi
