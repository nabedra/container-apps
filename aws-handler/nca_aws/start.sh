#!/bin/sh
# nca-aws: makes this machine a worker: the owner's script, Docker, then `nca join`. The console gets
# one line for each step. All output goes to files that only root can read, because it can hold what
# must not be read by others.
dir=/var/lib/nca-aws
umask 077
exec > "$dir/start.log" 2>&1 < /dev/null
export HOME=/root DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
mark=$(cat "$dir/mark")
[ -d "$mark" ] && exit 0

say() { printf '\nnca-aws: %s\n' "$1" > /dev/console; }
step() {
  printf '%s' "$1" > "$dir/step"
  say "$1"
}
has() { command -v "$1" > /dev/null; }
# again COMMAND...: until it works. The limit of 8 minutes ends it, and reports the step.
again() {
  until "$@" > "$dir/try" 2>&1; do
    cat "$dir/try"
    sleep 5
  done
  cat "$dir/try"
}

apt() {
  apt-get -q -y --no-install-recommends -o DPkg::Lock::Timeout=60 -o Acquire::Retries=3 \
    -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 "$@"
}
bookworm_docker() {
  # Bookworm's docker.io is 20.10. Restrict Docker's signing key to this repository
  # and pin its primary fingerprint even when the download succeeds over TLS.
  apt install ca-certificates curl || return 1
  repo=https://download.docker.com/linux/debian
  key=/etc/apt/keyrings/nca-docker.asc
  install -d -m 755 /etc/apt/keyrings &&
    curl -fsS --max-time 30 "$repo/gpg" -o "$dir/docker.asc" &&
    install -m 644 "$dir/docker.asc" "$key" &&
    printf 'deb [arch=%s signed-by=%s,9DC858229FC7DD38854AE2D88D81803C0EBFCD88] %s bookworm stable\n' \
      "$(dpkg --print-architecture)" "$key" "$repo" > "$dir/docker.list" &&
    install -m 644 "$dir/docker.list" /etc/apt/sources.list.d/nca-docker.list &&
    apt update
}
network_modules() {
  { [ -d /sys/module/br_netfilter ] || modprobe br_netfilter; } &&
    { [ -d /sys/module/wireguard ] || modprobe wireguard; }
}
packages() {
  if has apt-get; then
    # The NFS client brings a port mapper that NFS 4 doesn't use. It must not listen on the network.
    [ -e /usr/lib/systemd/system/rpcbind.service ] || systemctl mask rpcbind.service rpcbind.socket
    apt update || return 1
    set -- apparmor ca-certificates curl nfs-common iproute2 nftables kmod
    if ! has dockerd; then
      if [ "$system" = debian:12 ]; then
        bookworm_docker || return 1
        set -- "$@" docker-ce docker-ce-cli containerd.io
      else
        set -- "$@" docker.io
        if [ "$system" = debian:13 ]; then set -- "$@" docker-cli; fi
      fi
    fi
    apt install "$@" || return 1
    # Check after kmod is installed. A missing modprobe alone doesn't require an extra kernel package.
    if ! network_modules; then
      case "$system" in ubuntu:*) apt install "linux-modules-extra-$(uname -r)" || return 1 ;; esac
    fi
  elif has dnf; then
    set -- nfs-utils nftables iproute kmod
    if ! has dockerd; then set -- "$@" docker; fi
    if ! has curl && ! has wget && ! has nca; then set -- "$@" curl ca-certificates; fi
    dnf -q -y --setopt=timeout=20 install "$@" || return 1
    if ! network_modules; then
      dnf -q -y --setopt=timeout=20 install "kernel-modules-extra-$(uname -r)" || return 1
    fi
  else
    /bin/sh "$dir/end" "no apt-get or dnf; include Docker, nft, ip, curl, bridge filtering and WireGuard in the image"
    return 1
  fi
  if ! network_modules; then
    /bin/sh "$dir/end" "the kernel needs bridge filtering and WireGuard support"
    return 1
  fi
}
docker_runs() {
  systemctl enable --now docker.service && [ -S /var/run/docker.sock ]
}

if [ -s "$dir/start_script" ]; then
  step "running start_script"
  if [ "$(head -c 2 "$dir/start_script")" = '#!' ]; then
    chmod 700 "$dir/start_script"
    "$dir/start_script" > "$dir/start_script.log" 2>&1
  else
    /bin/sh "$dir/start_script" > "$dir/start_script.log" 2>&1
  fi
  code=$?
  [ "$code" -eq 0 ] || exec /bin/sh "$dir/end" "start_script ended with exit code $code"
fi

system=$(. /etc/os-release && printf '%s:%s' "$ID" "$VERSION_ID")
if ! has dockerd || ! has nft || ! has ip || ! network_modules ||
    { ! has curl && ! has wget && ! has nca; }; then
  step "installing Docker and network tools"
  again packages
elif ! has mount.nfs4; then
  # Only shared volumes need it. Keep an offline image usable without it.
  step "installing the NFS client"
  if has apt-get; then
    [ -e /usr/lib/systemd/system/rpcbind.service ] || systemctl mask rpcbind.service rpcbind.socket
    apt update && apt install nfs-common
  elif has dnf; then dnf -q -y --setopt=timeout=20 install nfs-utils
  fi
fi
step "starting Docker"
again docker_runs

step "joining the cluster"
again /bin/sh "$dir/join"
if mkdir "$mark"; then
  systemctl stop nca-aws-limit.timer
  say "joined the cluster"
fi
rm -f "$dir/join" "$dir/try" "$dir/start_script"
