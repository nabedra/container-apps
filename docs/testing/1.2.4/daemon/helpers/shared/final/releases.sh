#!/usr/bin/env bash
# Test releases of the update checks: a test key outside every clone, the patches of release A
# (the test key only), B (key, next patch version) and C (key, the one after), their release
# builds, and signed release directories.
#
#   releases.sh key [NAME]                  make ~/nca127/keys/NAME.key and NAME.pub.pem (default: test)
#   releases.sh patch A|B|C|faults OUT      write one patch against the product ref
#   releases.sh build OUT A|B|C [PATCH...]  release build of that release with extra patches on top
#   releases.sh sign FILE VERSION DIR [--key NAME] [--updates-from V...]
#                                           DIR becomes a signed release that serves FILE
#   releases.sh all [REF]                   build A, B, C and A-faults into ~/nca127/rel/updF and
#                                           sign A, B and C (the shared ones exist: do not run it)
#
# FIX_REF names the product ref of `patch` and `build` (default: the commit in rel/updF/REF, else
# 982a4fc9). A patch path in `build` may be `faults` (feature integration-faults on by
# default, for the pause points of VUPD-005). Builds wait for `quiet` and queue behind one lock.
set -euo pipefail
SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SHARED/../../../../../../.." && pwd)
KEYS=$HOME/nca127/keys
UPD=${FIX_UPD:-$HOME/nca127/rel/updF}
F=982a4fc9 # the commit that ships
PUBFILE=daemon/release-keys/release-2026-12.pub.pem

die() { printf 'releases.sh: %s\n' "$*" >&2; exit 1; }

ref() {
    local r=${FIX_REF:-}
    [ -n "$r" ] || r=$(cat "$UPD/REF" 2>/dev/null || echo "$F")
    git -C "$ROOT" rev-parse --verify -q "$r^{commit}" || die "unknown ref $r (git fetch first)"
}

make_key() {
    local name=${1:-test}
    (
        umask 077
        mkdir -p "$KEYS"
        chmod 700 "$KEYS"
        if [ ! -f "$KEYS/$name.key" ]; then
            openssl genpkey -algorithm ed25519 -out "$KEYS/$name.key"
        fi
        openssl pkey -in "$KEYS/$name.key" -pubout -out "$KEYS/$name.pub.pem"
    )
}

version_of() {
    git -C "$ROOT" show "$1:daemon/Cargo.toml" | sed -n 's/^version = "\(.*\)"/\1/p' | head -n 1
}

# release_version A|B|C: A is the ref's own version, B and C are one and two patch versions above.
release_version() {
    local base add
    base=$(version_of "$(ref)")
    case $1 in A) add=0 ;; B) add=1 ;; C) add=2 ;; *) die "release must be A, B or C" ;; esac
    printf '%s.%d\n' "${base%.*}" $((${base##*.} + add))
}

# patch A|B|C|faults OUT
patch() {
    local which=$1 out=$2 r tmp f base new
    r=$(ref)
    make_key test
    tmp=$(mktemp -d)
    for f in daemon/Cargo.toml daemon/Cargo.lock "$PUBFILE"; do
        mkdir -p "$tmp/$(dirname "$f")"
        git -C "$ROOT" show "$r:$f" >"$tmp/$f"
    done
    git -C "$tmp" init -q
    git -C "$tmp" add -A
    if [ "$which" = faults ]; then
        sed -i 's/^\[features\]$/[features]\ndefault = ["integration-faults"]/' "$tmp/daemon/Cargo.toml"
    else
        cat "$KEYS/test.pub.pem" >"$tmp/$PUBFILE"
        base=$(version_of "$r")
        new=$(release_version "$which")
        if [ "$new" != "$base" ]; then
            python3 - "$tmp/daemon" "$base" "$new" <<'PY'
import pathlib, sys
root, old, new = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
for name in ("Cargo.toml", "Cargo.lock"):
    path = root / name
    text = path.read_text()
    needle = f'name = "nabedra-container-apps"\nversion = "{old}"\n'
    assert text.count(needle) == 1, f"{name}: version line not found once"
    path.write_text(text.replace(needle, needle.replace(old, new)))
PY
        fi
    fi
    mkdir -p "$(dirname "$out")"
    git -C "$tmp" diff --no-color >"$out"
    rm -rf "$tmp"
    [ -s "$out" ] || die "the $which patch is empty"
}

# build OUT A|B|C [PATCH...]
build() {
    local out=$1 which=$2 r tmp p combined n=0
    shift 2
    r=$(ref)
    tmp=$(mktemp -d)
    combined=$tmp/combined.patch
    patch "$which" "$combined"
    for p in "$@"; do
        if [ "$p" = faults ]; then
            patch faults "$tmp/extra$n.patch"
            p=$tmp/extra$n.patch
        fi
        [ -s "$p" ] || die "no patch file $p"
        cat "$p" >>"$combined"
        n=$((n + 1))
    done
    [ -x "$HOME/nca127/bin/quiet" ] && "$HOME/nca127/bin/quiet" wait
    "$HOME/nca127/bin/build" "$r" "$out" "$combined"
    cp "$combined" "$out.patch"
    rm -rf "$tmp"
}

# sign FILE VERSION DIR [--key NAME] [--updates-from V...]
sign() {
    local file=$1 version=$2 dir=$3 key=test
    shift 3
    local from=()
    local given=
    while [ $# -gt 0 ]; do
        case $1 in
        --key) key=$2; shift 2 ;;
        --updates-from) given=1; shift; while [ $# -gt 0 ] && [[ $1 != --* ]]; do from+=("$1"); shift; done ;;
        *) die "unknown option $1" ;;
        esac
    done
    [ -n "$given" ] || die "name --updates-from (with no version for an empty list)"
    make_key "$key"
    mkdir -p "$dir"
    cp "$file" "$dir/nca-linux-amd64"
    chmod 644 "$dir/nca-linux-amd64"
    python3 -I "$ROOT/scripts/release/sign_release.py" "$dir" --version "$version" \
        --updates-from "${from[@]}" --key "$KEYS/$key.key" --trusted "$KEYS/$key.pub.pem" >/dev/null
    chmod 644 "$dir/release.json" "$dir/release.json.sig"
}

all() {
    local r a b c
    [ $# -eq 0 ] || export FIX_REF=$1
    FIX_REF=${FIX_REF:-$F}
    export FIX_REF
    r=$(ref)
    export FIX_REF=$r
    mkdir -p "$UPD"
    for x in A B C; do
        build "$UPD/$x" "$x"
    done
    build "$UPD/A-faults" A faults
    echo "$r" >"$UPD/REF"
    a=$(release_version A) b=$(release_version B) c=$(release_version C)
    rm -rf "$UPD/release-A" "$UPD/release-B" "$UPD/release-C"
    sign "$UPD/A" "$a" "$UPD/release-A" --updates-from
    sign "$UPD/B" "$b" "$UPD/release-B" --updates-from "$a"
    sign "$UPD/C" "$c" "$UPD/release-C" --updates-from "$b"
    (cd "$UPD" && sha256sum A B C A-faults >SHA256SUMS)
    printf 'product %s\nA %s, B %s, C %s under %s\n' "$r" "$a" "$b" "$c" "$UPD"
    cat "$UPD/SHA256SUMS"
}

case ${1:-} in
key) shift; make_key "$@"; printf 'key %s in %s\n' "${1:-test}" "$KEYS" ;;
patch) shift; patch "$@" ;;
build) shift; build "$@" ;;
sign) shift; sign "$@" ;;
all) shift; all "$@" ;;
*) sed -n '2,18p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac
