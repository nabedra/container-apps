#!/usr/bin/env bash
# PYSEC-010 SDK mutant: a copy of sdk/python/src (cp -rL, never a link) in which the answer code `forbidden` is raised as
# AuthenticationError instead of ForbiddenError (errors.py, the table of codes). Usage: mutant.sh make | remove
# The check is run against it with:  NCA_SDK_SRC=$HOME/nca123/rel/mut-PYSEC-010 bash run.sh mutant OUT
set -eu
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$SELF/../../../../.." && pwd)
DEST=$HOME/nca123/rel/mut-PYSEC-010
case ${1:-} in
make)
    rm -rf "$DEST"
    mkdir -p "$DEST"
    cp -rL "$REPO/sdk/python/src/nabedra_container_apps" "$DEST/"
    find "$DEST" -name __pycache__ -prune -exec rm -rf {} +
    n=$(grep -c '^    "forbidden": ForbiddenError,$' "$DEST/nabedra_container_apps/errors.py")
    [ "$n" = 1 ] || { echo "the line to patch occurs $n times"; exit 2; }
    sed -i 's/^    "forbidden": ForbiddenError,$/    "forbidden": AuthenticationError,/' "$DEST/nabedra_container_apps/errors.py"
    diff -u "$REPO/sdk/python/src/nabedra_container_apps/errors.py" "$DEST/nabedra_container_apps/errors.py" || true
    ;;
remove)
    rm -rf "$DEST"
    ;;
*) echo "usage: mutant.sh make|remove" >&2; exit 2 ;;
esac
