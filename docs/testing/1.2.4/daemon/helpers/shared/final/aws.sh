# shellcheck shell=bash
# Sourced by the aws.sh of the update checks, on a test machine (scripts/aws/check).
#
# The builds carry the public half of the laptop's test key (patches/), and its private half stays on the
# laptop. This machine makes a key of its own and puts its public half in the same place of each build:
# the daemon holds the PEM text once, and the text of an Ed25519 key always has the same length.
UPD_SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
UPD=$HOME/nca127/rel/updF

# own_key FROM TO: a copy of the build FROM that trusts this machine's key.
own_key() {
    [ -f ~/nca127/keys/test.pub.pem ] || bash "$UPD_SHARED/releases.sh" key >/dev/null
    mkdir -p "$(dirname "$2")"
    python3 -I - "$1" "$2" ~/nca127/keys/test.pub.pem <<'PY'
import re, sys
build, key = open(sys.argv[1], "rb").read(), open(sys.argv[3], "rb").read()
found = re.findall(rb"-----BEGIN PUBLIC KEY-----\n[^-]+\n-----END PUBLIC KEY-----\n", build)
if len(found) != 1 or len(found[0]) != len(key):
    sys.exit(f"{sys.argv[1]} holds {len(found)} public keys, not one of {len(key)} bytes")
open(sys.argv[2], "wb").write(build.replace(found[0], key))
PY
    chmod 755 "$2"
}

# releases: ~/nca127/rel/updF as README.md describes it, from $NCA_BIN_a, $NCA_BIN_b and, where the check
# has it, $NCA_BIN_a_faults.
releases() {
    own_key "$NCA_BIN_a" "$UPD/A"
    own_key "$NCA_BIN_b" "$UPD/B"
    [ -z "${NCA_BIN_a_faults:-}" ] || own_key "$NCA_BIN_a_faults" "$UPD/A-faults"
    # The checks name the versions 1.2.5 and 1.2.6: they hold for the daemon of 982a4fc9 only.
    [ "$(git rev-parse HEAD:daemon)" = 162e70bc205d74b0ad05d7131145c102758962c7 ] ||
        { echo "the daemon of this commit is not the one of 982a4fc9"; return 1; }
    echo 982a4fc91a42772c5fa132d4d274b8cabb553455 >"$UPD/REF"
    bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
    bash "$UPD_SHARED/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
    (cd "$UPD" && sha256sum A* B >SHA256SUMS && cat SHA256SUMS)
}
