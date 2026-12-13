#!/usr/bin/env bash
# Shared functions of the VDEP-001 candidate run. Sourced by run.sh stages, never run.
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX and NCA_BIN in the environment (see run.sh).
set -euo pipefail

TEST_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=docs/testing/1.2.0/daemon/helpers/shared/live.sh
source "$TEST_DIR/../../shared/live.sh"
OUT=${VDEP001_OUT:-$ROOT/docs/testing/1.2.0/daemon/evidence/coordination/assets/VDEP-001/run}
TOKENS=$WORK/tokens        # join tokens and bearers: never copied into the evidence
mkdir -p "$OUT" "$TOKENS"
chmod 700 "$TOKENS"

stamp() { date -u +%H:%M:%S.%3N; }
say() { printf '%s %s\n' "$(stamp)" "$*" | tee -a "$OUT/run.log"; }

# redact: drop join tokens, bootstrap scripts, bearers and API keys from nca JSON.
redact() {
    python3 "$TEST_DIR/redact.py"
}

# issue ROLE NAME [EXTRA...]: `nca machine invite` on the machine in $VIA; token to $TOKENS/NAME,
# the redacted answer to $OUT/invite-NAME.json. Prints the token id.
issue() {
    local role=$1 name=$2 raw
    shift 2
    raw=$(nca_on "$VIA" machine invite --role "$role" "$@")
    printf '%s\n' "$raw" | python3 "$HERE/lj.py" get value >"$TOKENS/$name" 2>/dev/null || true
    if ! [ -s "$TOKENS/$name" ]; then
        printf '%s\n' "$raw" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("token") or d.get("value") or "")' >"$TOKENS/$name"
    fi
    printf '%s\n' "$raw" | redact >"$OUT/invite-$name.json"
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$OUT/invite-$name.json"
}

controllers() { printf 'm1 m2 m4\n'; }

# leader_of: the machine name (m1, m2 or m4) that currently leads, asked of m1, m2 and m4.
leader_of() {
    local m id
    for m in m1 m2 m4; do
        id=$(nca_on "$m" cluster status 2>/dev/null | python3 "$HERE/lj.py" get leader_id 2>/dev/null) || continue
        case $id in
            0000000000000001) echo m1; return 0 ;;
            0000000000000002) echo m2; return 0 ;;
            0000000000000004) echo m4; return 0 ;;
        esac
    done
    return 1
}

# follower_of LEADER: a controller other than LEADER (m2 preferred, then m4, m1).
follower_of() {
    local m
    for m in m2 m4 m1; do [ "$m" != "$1" ] && { echo "$m"; return 0; }; done
}

# snap LABEL: the CLI view of every controller (cluster status, machines, token inventory, apps,
# each app's declaration) and the TLS API view, as one JSON file $OUT/snap-LABEL.json.
snap() {
    local label=$1 m app dir=$WORK/snap-$1
    rm -rf "$dir"
    mkdir -p "$dir"
    for m in m1 m2 m4; do
        nca_on "$m" cluster status >"$dir/$m.cluster.json"
        nca_on "$m" machines >"$dir/$m.machines.json"
        nca_on "$m" token list >"$dir/$m.tokens.json"
        mx "$m" sqlite3 -readonly -separator '|' /var/lib/nca/state.db \
            "select id, role, expires_at, uses_left, state from token order by id" >"$dir/$m.tokens-db.txt"
        nca_on "$m" apps >"$dir/$m.apps.json"
        for app in $(python3 -c 'import json,sys; print(" ".join(a["id"] for a in json.load(sys.stdin)["items"]))' <"$dir/$m.apps.json"); do
            nca_on "$m" app get "$app" >"$dir/$m.app-$app.json"
        done
    done
    nca_on m3 status >"$dir/m3.status.json" 2>/dev/null || true
    client m1 python3 - <"$TEST_DIR/snapshot.py" >"$dir/api.json"
    python3 "$TEST_DIR/snapshot_join.py" "$dir" "$OUT/snap-$label.json"
}

# same BEFORE AFTER: exit 0 if the two snapshots agree on membership, token inventory and declarations.
same() {
    python3 "$TEST_DIR/snapshot_join.py" "${3:---compare}" "$OUT/snap-$1.json" "$OUT/snap-$2.json"
}
