#!/usr/bin/env bash
# Sourced by run.sh after the fixture's own live.sh (functions prepare, nca_on, join_machine, ...). It is the fixture's
# `enroll` with one difference: `nca init` gets `--admin-san $ADMIN_SAN`, so that the admin certificate of every
# controller also names a host name and a client can verify the certificate for an endpoint given by name. Everything
# else (binary, machines, joins, waits) is the fixture's own.
enroll_san() {
    local machine
    test -x "$NCA_BIN"
    umask 077
    install -m 700 "$NCA_BIN" "$WORK/nca"
    "$WORK/nca" --version
    sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
    for machine in "${MACHINES[@]}"; do
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
    done
    nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" --admin-san "$ADMIN_SAN" |
        python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    nca_on m1 cluster status >"$WORK/initial-cluster.json"
    python3 "$HERE/lj.py" len voter_ids <"$WORK/initial-cluster.json" | grep -qx 1
    join_machine m2 m1 controller --ingress
    join_machine m3 m2 worker
    join_machine m4 m2 controller
    wait_until 120 "four active machines" active
    printf 'Enrolled %s, controllers m1/m2/m4 and worker m3, admin SAN %s\n' "$LIVE_PREFIX" "$ADMIN_SAN"
}
