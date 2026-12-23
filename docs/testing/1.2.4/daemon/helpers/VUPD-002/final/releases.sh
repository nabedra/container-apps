#!/usr/bin/env bash
# The builds and signed releases of VUPD-002 on F, into ~/nca127/rel/f-u2. FAST=1: thin LTO.
#
#   releases.sh build A60|B60|C60|A60-noperiodic   one release build (quiet wait, then the build queue)
#   releases.sh sign                              release-A60, -B60, -C60 from those builds
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-002/final/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
export FIX_REF=982a4fc9 FAST=1
mkdir -p "$R"
case ${1:-} in
build)
    case $2 in
    A60) bash "$S/releases.sh" build "$R/A60" A "$H/../interval60.patch" ;;
    B60) bash "$S/releases.sh" build "$R/B60" B "$H/../interval60.patch" ;;
    C60) bash "$S/releases.sh" build "$R/C60" C "$H/../interval60.patch" ;;
    A60-noperiodic) bash "$S/releases.sh" build "$R/A60-noperiodic" A "$H/../noperiodic60.patch" ;;
    *) echo "unknown build $2" >&2; exit 2 ;;
    esac
    ;;
sign)
    bash "$S/releases.sh" sign "$R/A60" 1.2.5 "$R/release-A60" --updates-from
    bash "$S/releases.sh" sign "$R/B60" 1.2.6 "$R/release-B60" --updates-from 1.2.5
    bash "$S/releases.sh" sign "$R/C60" 1.2.7 "$R/release-C60" --updates-from 1.2.6
    (cd "$R" && sha256sum A60 B60 C60 A60-noperiodic "$SHIPPED" | tee SHA256SUMS)
    for f in A60 B60 C60 A60-noperiodic; do "$R/$f" version; done
    ;;
*) sed -n '2,5p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac
