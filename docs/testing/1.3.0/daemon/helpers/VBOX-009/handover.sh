#!/bin/bash
# Run this only from the operator's own interactive terminal, outside unshare.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
work=$(cat "$here/.active")
[[ $work =~ ^/var/tmp/vbox024\.[a-zA-Z0-9]{8}/work$ && -t 1 ]]
sudo -n test -f "$work/challenge"
echo 'Open the printed local URL. Complete the challenge and leave guest Chromium open.'
echo 'Close only your local tab showing the loopback address, then press Ctrl+C here.'
trap 'sudo -n touch "$work/closed"' EXIT
trap 'exit 0' INT
# The CLI opens just the loopback listener. No desktop launcher in PATH.
sudo -n timeout 600 env -i PATH=/nonexistent NCA_SOCKET="$work/ready/nca.sock" \
    "$work/nca" --context local box screen desktop
