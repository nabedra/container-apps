# shellcheck shell=bash
# Common settings of the update fixture for F (release/1.2.5 at 982a4fc9). Sourced by cluster.sh,
# source.sh and observe.sh of this directory.
#
#   FIX_PREFIX   name prefix of everything in Docker (required, e.g. nca-u1)
#   FIX_SUBNET   first three octets of the cluster network (required, e.g. 172.31.201)
#   FIX_WORK     state directory outside every clone (default ~/nca127/live-$FIX_PREFIX)
: "${FIX_PREFIX:?set FIX_PREFIX, the Docker name prefix of your cluster}"
: "${FIX_SUBNET:?set FIX_SUBNET, three octets such as 172.31.201}"
SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SHARED/../../../../../../.." && pwd)
WORK=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX}
UPD=${FIX_UPD:-$HOME/nca127/rel/updF}
NET=$FIX_PREFIX-net
KEY_FILE=$WORK/api_key
PKI=$WORK/pki
PY_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-bookworm}
QUIET=$HOME/nca127/bin/quiet

# Return when no timed check of another record holds the laptop.
quiet_wait() { [ -x "$QUIET" ] && "$QUIET" wait; return 0; }

die() { printf '%s: %s\n' "${0##*/}" "$*" >&2; exit 1; }
