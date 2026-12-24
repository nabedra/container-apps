# shellcheck shell=bash
# Sourced on a test machine: the test releases of VAWS-004 in $VAWS_REL, from the builds that the header of the
# caller names. own_key (1.2.4's update fixture) gives each build this machine's release key in place of the shipped one.
export PYTHONDONTWRITEBYTECODE=1
FINAL=docs/testing/1.2.4/daemon/helpers/shared/final
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
. "$FINAL/aws.sh"
export VAWS_REL=$HOME/.cache/vaws004/rel
export VAWS_CACHE=$HOME/.cache/vaws004-base
git remote get-url origin >/dev/null 2>&1 || git remote add origin https://github.com/nabedra/container-apps

# vaws_release NAME BUILD VERSION [FROM...]
vaws_release() {
    local name=$1 build=$2 version=$3
    shift 3
    own_key "$build" "$VAWS_REL/$name"
    [ "$("$VAWS_REL/$name" --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)" = "$version" ] ||
        { echo "the build $name is not $version: $("$VAWS_REL/$name" --version)"; return 1; }
    bash "$FINAL/releases.sh" sign "$VAWS_REL/$name" "$version" "$VAWS_REL/release-$name" --updates-from "$@"
    sha256sum "$VAWS_REL/$name"
}

# holds FILE MARKER: FILE was built with the digest that images.py gives the image of that marker.
holds() {
    local reference digests digest
    reference=$(sed -n 's/.*value = "\([^"]*\)".*/\1/p' "docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/patches/digest-$2.patch")
    if ! digests=$(python3 -I docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py digests); then
        echo "could not verify the base image for digest-$2.patch" >&2
        return 1
    fi
    digest=$(awk -v m="${2^^}" '$1 == m {print $2}' <<< "$digests")
    [ -n "$digest" ] && [ "$digest" = "${reference##*@}" ] ||
        { echo "patches/digest-$2.patch does not match the generated image digest" >&2; return 1; }
    grep -qaF "$reference" "$1" || { echo "$1 was not built with $reference"; return 1; }
}
