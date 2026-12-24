#!/usr/bin/env bash
# Not a record and no attempt of one: a short run that shows that the checks of VPQ-001 and VNET-004 work with
# the product (the fixture comes up, each observation finds what it reads, the older builds start). It judges
# nothing.
# minutes: 35
# build: before 8a44782f
# build: old 5deee38c
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=$RECORD_OUT
vpq=0 vnet=0
RECORD_OUT=$out/vpq VPQ_SMOKE=${VPQ_SMOKE:-m4} bash "$here/../VPQ-001/aws.sh" || vpq=$?
: RECORD_OUT=$out/vnet VNET_SMOKE=1 bash "$here/../VNET-004/aws.sh" || vnet=$?
echo "SMOKE ended: VPQ-001 $vpq, VNET-004 $vnet (0 is: everything was found)"
[ "$vpq" = 0 ] && [ "$vnet" = 0 ]
