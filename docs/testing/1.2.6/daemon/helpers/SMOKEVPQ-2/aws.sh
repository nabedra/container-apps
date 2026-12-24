#!/usr/bin/env bash
# Not a record and no attempt of one: the quiet control of VPQ-001, and beside it the parts of its (6) and (7)
# with the product, to see that they run and find what they read. The product is not judged.
# minutes: 40
# build: old 5deee38c
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
VPQ_SMOKE=67 exec bash "$here/../VPQ-001/aws.sh"
