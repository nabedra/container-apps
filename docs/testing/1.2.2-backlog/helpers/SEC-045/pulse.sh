#!/bin/bash
# SEC-045, runs inside a machine: pulse.sh KIND SECONDS INTERVAL ARG
# Withdraws again every INTERVAL seconds for SECONDS seconds (the daemon repairs in between). Logs "<epoch> act" per action.
#   KIND peer  ARG = the peer's public key  : wg set nca-wg peer KEY remove
#   KIND link                               : ip link set nca-wg down
#   KIND route ARG = the block              : ip route del BLOCK dev nca-wg
export LC_ALL=C
kind=$1; secs=$2; iv=$3; arg=$4
n=$(awk -v s="$secs" -v i="$iv" 'BEGIN{printf "%d", s/i}')
: > /tmp/pulse.log
for ((k=0; k<n; k++)); do
  echo "$EPOCHREALTIME act" >> /tmp/pulse.log
  case $kind in
    peer) wg set nca-wg peer "$arg" remove 2>/dev/null ;;
    link) ip link set nca-wg down 2>/dev/null ;;
    route) ip route del "$arg" dev nca-wg 2>/dev/null ;;
  esac
  sleep "$iv"
done
echo "$EPOCHREALTIME end" >> /tmp/pulse.log
