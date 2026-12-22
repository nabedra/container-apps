#!/usr/bin/env bash
# IDM-001 on 1.2.5. Run with `bash -l`. See EXPECTED.md.
#   run.sh product [BINARY]      (default ~/nca127/rel/nca-125-5b6b96b6)
#   run.sh control BINARY        the build with control.patch
#   run.sh down                  remove everything with the prefix nca-o5
# The control build:
#   ~/nca127/bin/build 5b6b96b6 ~/nca127/rel/t-o5/nca-control <this dir>/control.patch
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
shared=$here/../shared
export FIX_PREFIX=nca-o5 FIX_SUBNET=172.31.166 PYTHONDONTWRITEBYTECODE=1
mode=${1:?product, control or down}
if [ "$mode" = down ]; then exec bash "$shared/cluster.sh" down; fi
binary=${2:-$HOME/nca127/rel/nca-125-5b6b96b6}
out=$HOME/nca127/live-$FIX_PREFIX/idm001-$mode
~/nca127/bin/quiet wait
python3 -I -B "$here/check.py" "$mode" "$binary" "$out"
