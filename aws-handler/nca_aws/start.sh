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
  : > "$dir/last"
  say "$1"
}
has() { command -v "$1" > /dev/null; }
# again COMMAND...: until it works. The limit of 8 minutes ends it, and tells the last line it printed.
again() {
  until "$@" > "$dir/try" 2>&1; do
    cat "$dir/try"
    grep -v '^[[:space:]]*$' "$dir/try" | tail -n 1 | tr -cd '[:print:]' |
      sed 's/ncaj_[A-Za-z0-9_.=-]*/.../g' | cut -c 1-300 > "$dir/last"
    sleep 5
  done
  cat "$dir/try"
}

packages() {
  if has apt-get; then
    # The NFS client brings a port mapper that NFS 4 doesn't use. It must not listen on the network.
    [ -e /usr/lib/systemd/system/rpcbind.service ] || systemctl mask rpcbind.service rpcbind.socket
    apt-get -q -o Acquire::Retries=3 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 update &&
      apt-get -q -y --no-install-recommends -o DPkg::Lock::Timeout=60 -o Acquire::Retries=3 \
        -o Acquire::http::Timeout=20 install $wanted
  elif has dnf; then
    dnf -q -y --setopt=timeout=20 install $wanted
  else
    /bin/sh "$dir/end" "Docker is missing and this system has neither apt-get nor dnf; put Docker into the image"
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

if ! has dockerd; then
  step "installing Docker"
  if has apt-get; then wanted="docker.io apparmor ca-certificates curl nfs-common"; else wanted="docker nfs-utils"; fi
  again packages
elif ! has mount.nfs4; then
  # Only shared volumes need it. An image that already has Docker may have no way to install more.
  step "installing the NFS client"
  if has apt-get; then wanted=nfs-common; else wanted=nfs-utils; fi
  has apt-get || has dnf && packages
fi
step "starting Docker"
again docker_runs

step "joining the cluster"
again /bin/sh "$dir/join"
if mkdir "$mark"; then
  systemctl stop nca-aws-limit.timer
  say "joined the cluster"
fi
rm -f "$dir/join" "$dir/try" "$dir/last" "$dir/start_script"
