# shellcheck shell=bash
# Sourced by the aws.sh of VUPD-001 to 005 on 1.2.6: the 1.2.4 aws.sh of the record runs twice on one machine,
# on copies that vupd.py makes, first from release/1.2.5 to this 1.2.6 and then from 1.2.6 to 1.2.7.
# A build X of the headers serves the first leg, X_next the second. In the first leg B is the product; in the
# second the product is A. The record's aws.sh reads NCA_BIN (A, the build a cluster starts with) and
# NCA_BIN_<name>.
set -uo pipefail
export PYTHONDONTWRITEBYTECODE=1
PRODUCT=$NCA_BIN
OUT=$RECORD_OUT
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
# The job's clone is shallow and has no origin; the fixture fetches a commit by name.
git remote get-url origin >/dev/null 2>&1 || git remote add origin https://github.com/nabedra/container-apps

clean() {
    docker ps -aq --filter name=^nca-u | xargs -r docker rm -f -v >/dev/null 2>&1
    docker volume ls -q --filter name=^nca-u | xargs -r docker volume rm >/dev/null 2>&1
    docker network ls -q --filter name=^nca-u | xargs -r docker network rm >/dev/null 2>&1
    rm -rf "$HOME/nca127/rel" "$HOME"/nca127/live-nca-u* .run/results .run/chain.log
}

# legs RECORD NAME...: NAME... are the builds the record's aws.sh reads besides a and b.
legs() {
    local record=$1 leg dir name suffix rc=0 one
    shift
    for leg in $ONE_LEG; do
        clean
        dir=$(python3 -B docs/testing/1.2.6/daemon/helpers/shared-older/vupd.py "$record" "$leg") || exit 1
        suffix=
        [ "$leg" = from125 ] || suffix=_next
        mkdir -p "$OUT/$leg"
        (
            if [ "$leg" = from125 ]; then
                export NCA_BIN=$NCA_BIN_a NCA_BIN_b=$PRODUCT
            else
                export NCA_BIN=$PRODUCT NCA_BIN_a=$PRODUCT NCA_BIN_b=$NCA_BIN_b_next
            fi
            for name in "$@"; do
                [ -z "$suffix" ] || { one=NCA_BIN_$name$suffix; export "NCA_BIN_$name=${!one}"; }
            done
            export RECORD_OUT=$OUT/$leg
            echo "=== $record, leg $leg: $("$NCA_BIN" --version) to $("$NCA_BIN_b" --version)"
            python3 -B "$TRIAL/only.py" "$dir/$record/aws.sh" && bash "$dir/$record/aws.sh"
        )
        one=$?
        echo "RESULT $record leg $leg exited $one"
        [ "$one" = 0 ] || rc=1
    done
    clean
    exit "$rc"
}
