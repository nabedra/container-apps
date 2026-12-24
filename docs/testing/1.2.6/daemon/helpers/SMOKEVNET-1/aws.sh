#!/usr/bin/env bash
# Not a record and no attempt of one: the parts `form` and `update` of VNET-004 once with the product, to see
# that they run and find what they read. Nothing is judged.
# minutes: 35
# build: before 8a44782f
# build: old 5deee38c
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
VNET_SMOKE=parts exec bash "$here/../VNET-004/aws.sh"
