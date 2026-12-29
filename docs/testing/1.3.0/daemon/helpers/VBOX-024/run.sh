#!/bin/bash
# VBOX-024 only. Run from a fresh Linux clone on a systemd and KVM host.
# image.sh sets up a loopback registry. prepare.sh signs the staged files.
# run.sh WORK CASE... runs each named case once. diagnostic.sh creates fresh
# volumes for the second attempt. Use cleanup from the parent work directory.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
dir=$(realpath "$1")
[[ $dir =~ ^/var/tmp/vbox024\.[a-zA-Z0-9]{8}/work(/second)?$ ]]
shift
test -s "$dir/registry"
test -s "$dir/repository"
repo=$(cat "$dir/repository")
if [[ $1 == cleanup ]]; then
    [[ $dir != */second ]]
    [[ $repo =~ ^127\.0\.0\.1:[0-9]+/wp1/base$ ]]
    registry=$(cat "$dir/registry")
    [[ $registry =~ ^vbox024-registry-[0-9]+$ ]]
    docker rm -fv "$registry" >/dev/null
    docker image rm "$repo:default" >/dev/null 2>&1 || true
    if test -f "$dir/image"; then docker image rm "$(cat "$dir/image")" >/dev/null 2>&1 || true; fi
    # The directory also holds temporary keys. Only delete an explicit fixture.
    [[ $dir =~ ^/var/tmp/vbox024\.[a-zA-Z0-9]{8}/work$ ]]
    if findmnt -rn -o TARGET | grep -F "$dir/"; then exit 1; fi
    sudo -n rm -rf -- "$dir"
    rmdir "$(dirname "$dir")"
    exit
fi
for case in "$@"; do
    case "$case" in
        ordinary)
            PYTHONDONTWRITEBYTECODE=1 python3 -I "$here/incapable.py" "$dir"
            ;;
        corrupt|untrusted|xfs|ext4)
            test ! -e "$dir/$case-host"
            if [[ $case == ext4 || $case == xfs ]]; then
                pin=$(cat "$dir/image")
                if docker image inspect "$pin" >/dev/null 2>&1; then docker image rm "$pin" >/dev/null; fi
                echo "registry default $(curl --noproxy '*' -fsSI -H 'Accept: application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json' \
                    "http://${repo%%/*}/v2/wp1/base/manifests/default" | tr -d '\r' | awk 'tolower($1)=="docker-content-digest:" {print $2}')"
            fi
            if [[ $dir == */second ]]; then
                sudo -n strace -f -qq -e trace=write,writev --trace-fds=2 -s 220 \
                    -o "|grep -Ei '(failed to start|failed to set|invalid argument|permission denied|not supported|no such file|not permitted|unrecognized)' | grep -viE '(token|api.key|credential|pem|nca_v1|password)' >$dir/$case-stderr" \
                    unshare --net bash "$here/host.sh" "$dir" "$case"
            else
                sudo -n unshare --net bash "$here/host.sh" "$dir" "$case"
            fi
            ;;
        *) echo "Unknown case" >&2; exit 2 ;;
    esac
done
