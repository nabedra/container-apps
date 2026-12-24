# shellcheck shell=bash
# Sourced after helpers/shared/final/aws.sh of 1.2.4, by the aws.sh of VUPD-001 to VUPD-005, to check another
# daemon than 982a4fc9's. The shared releases() refuses every other daemon because the checks name the versions
# 1.2.5 and 1.2.6. This one checks those names on the builds themselves; the rest is the shared function.
releases() {
    own_key "$NCA_BIN_a" "$UPD/A"
    own_key "$NCA_BIN_b" "$UPD/B"
    [ -z "${NCA_BIN_a_faults:-}" ] || own_key "$NCA_BIN_a_faults" "$UPD/A-faults"
    [ "$("$UPD/A" version | awk '{print $2}')" = 1.2.5 ] && [ "$("$UPD/B" version | awk '{print $2}')" = 1.2.6 ] ||
        { echo "A and B are not 1.2.5 and 1.2.6"; return 1; }
    # run.sh of VUPD-001 asks for this mark. It names the commit the check was written for, not the one checked.
    echo 982a4fc91a42772c5fa132d4d274b8cabb553455 >"$UPD/REF"
    bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
    bash "$UPD_SHARED/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
    (cd "$UPD" && sha256sum A* B >SHA256SUMS && cat SHA256SUMS)
}
