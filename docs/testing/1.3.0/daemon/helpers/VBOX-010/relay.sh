#!/bin/bash
# relay.sh WORK INBOX : started by run.sh outside the controller namespace. It publishes the API and the
# helper of serve.py on two ports of this host, carries the public halves in and ready.json out.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
work=$1
inbox=$2
address=${RELAY_ADDRESS:-0.0.0.0}
sudo -n python3 -I -B "$here/relay.py" "$address:${API_PORT:-443}" "$work/api.sock" \
    "$address:${SIDE_PORT:-80}" "$work/side.sock" &
trap 'sudo -n pkill -f "relay.py $address:.*$work/" || true' EXIT
trap exit TERM
bring() { if [[ $inbox == s3://* ]]; then aws s3 cp --quiet "$1" "$2" 2>/dev/null; else cp "$1" "$2" 2>/dev/null; fi; }
mkdir "$work/carried"
while sleep 3; do
    if [[ ! -e $work/carried/told ]] && sudo -n cat "$work/ready.json" >"$work/carried/ready" 2>/dev/null &&
        bring "$work/carried/ready" "$inbox/ready.json"; then
        touch "$work/carried/told"
    fi
    for system in linux macos windows; do
        if [[ ! -e $work/carried/$system ]] && bring "$inbox/$system.pem" "$work/carried/$system"; then
            sudo -n install -D -m 600 "$work/carried/$system" "$work/inbox/$system.pem"
        fi
    done
done
