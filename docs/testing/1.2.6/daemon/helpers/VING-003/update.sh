# The move itself. run.sh sources this file, so it has mx(), mark(), observe(), fix() (= the 1.2.4
# cluster.sh; `fix source` = its release source), the ACME fixture, $UPD, $OUT, $KIND (product or
# second), $STAY and $AFTER. The judge reads the marks by their names. The names of the product are
# those of its code: config key `ingress_caddy_stay`, /var/lib/nca/ingress.json `phase`,
# `ingress_note` of `nca --json machine get`.

# Two keys of the node's config, written before the update; the 1.2.6 daemon reads them when it starts.
# `ingress_caddy_stay`: the clean-up time of the move (design C steps 10 and 11), which 1.2.5 ignores.
# Reading VING-003 (3), (5): it also ends the time Caddy may keep its open connections.
# `extra_acme_roots`: the roots of the test authority. A certificate that Caddy got is handed over only
# when clients would trust it, so Pebble's issuing root (new at each start of Pebble) has to be there,
# beside the root of the server in front of it.
configure() { # MACHINE...
    local m config
    for m in "$@"; do
        docker cp "$WORK/acme/issuer-root.pem" "$FIX_PREFIX-$m:/etc/nca-issuer-root.pem" || return 1
        config=$(mx "$m" cat /etc/nca/config.json) || return 1
        config=$(printf '%s' "$config" | STAY=$STAY python3 -I -c 'import json, os, sys
c = json.load(sys.stdin)
c["ingress_caddy_stay"] = {"secs": int(os.environ["STAY"]), "nanos": 0}
c["extra_acme_roots"] = ["/etc/nca-acme-root.pem", "/etc/nca-issuer-root.pem"]
print(json.dumps(c, indent=2))') || return 1
        printf '%s\n' "$config" | mx "$m" sh -c 'cat >/etc/nca/config.json' || return 1
    done
}

# When Caddy is stopped on each machine, as its Docker says it: the judge needs it for reading (3).
watch_caddy() {
    local m
    for m in m1 m2; do
        docker exec "$FIX_PREFIX-$m" docker events --filter container=nca-caddy --format '{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}}' \
            >"$OUT/caddy-events-$m.txt" 2>&1 &
        WATCHERS+=($!)
    done
}

within() { # SECONDS COMMAND...: try until it works
    local end=$((SECONDS + $1))
    shift
    until "$@"; do
        [ $SECONDS -lt $end ] || return 1
        sleep 3
    done
}
at_126() { # MACHINE...: the cluster says that each of them runs 1.2.6
    local list
    list=$(mx m1 nca --json machines 2>/dev/null) || list=$(mx m2 nca --json machines 2>/dev/null) || return 1
    printf '%s' "$list" | python3 -I -c 'import json, sys
ids = {line.split("\t")[0]: line.split("\t")[1] for line in open(sys.argv[1])}
runs = {m["id"]: m.get("daemon_version") for m in json.load(sys.stdin)["items"]}
sys.exit(not all(runs.get(ids[n]) == "1.2.6" for n in sys.argv[2:]))' "$OUT/machines.tsv" "$@"
}
phase() { mx "$1" sh -c 'cat /var/lib/nca/ingress.json 2>/dev/null' | grep -oE '"phase": *"[a-z]+"' | grep -oE '[a-z]+"$' | tr -d '"'; }
note_of() { # MACHINE: the reason the API shows for it
    local id
    id=$(awk -F'\t' -v n="$1" '$1 == n { print $2 }' "$OUT/machines.tsv")
    mx m1 nca --json machine get "$id" 2>/dev/null | python3 -I -c 'import json, sys; print(json.load(sys.stdin).get("ingress_note") or "")' 2>/dev/null
}

start_update() {
    fix source publish "$UPD/release-B" >>"$OUT/update.log" 2>&1 || return 1
    mark update-start
    local try
    for try in 1 2 3; do
        fix py start >>"$OUT/update.log" 2>&1 && return 0
        echo "update start failed (try $try): $(tail -n 2 "$OUT/update.log" | cut -c1-300)"
        sleep 5
    done
    return 1
}

both_ours() { [ "$(phase m1)" = ours ] && [ "$(phase m2)" = ours ]; }

move_product() { # sentences (1) to (5)
    docker stop -t 60 "$FIX_PREFIX-m3" >/dev/null || return 1
    mark m3-off
    sleep 45 # until the leader knows: it must not tell m3 to update
    start_update || return 1
    within 900 at_126 m1 m2 || { echo "m1 and m2 are not on 1.2.6 after 900 s"; observe one-off; return 1; }
    mark two-updated
    sleep "$AFTER"
    mark after-5min
    observe one-off

    docker start "$FIX_PREFIX-m3" >/dev/null || return 1
    mark m3-on
    within 180 mx m3 nca version >/dev/null || return 1
    # A start of the container gives it Docker's resolv.conf again.
    acme_point "$FIX_PREFIX-m3" && acme_trust "$FIX_PREFIX-m3"
    within 900 at_126 m3 || { echo "m3 is not on 1.2.6 after 900 s"; observe moved; return 1; }
    mark m3-updated
    within 660 both_ours || echo "both ingress machines are not on ours after 660 s: $(phase m1), $(phase m2)"
    sleep 30
    mark both-ours
    observe moved
    sleep $((2 * STAY))
    mark cleaned
    observe cleaned
    mark end
}

settled() { [ "$(phase m1)" = ours ] && { [ -n "$(note_of m2)" ] || [ "$(phase m2)" = ours ]; }; }

move_second() { # sentence (6): one certificate that m2's Caddy holds is made unusable on its disk
    mx m2 sh -c 'n=0
        for f in /var/lib/nca/caddy/data/caddy/certificates/*/b.nca.test/b.nca.test.key; do
            [ -f "$f" ] && echo unusable >"$f" && n=$((n + 1))
        done
        echo "spoiled $n key file(s) of b.nca.test"
        [ $n -ge 1 ]' || return 1
    mark spoiled
    start_update || return 1
    within 900 at_126 m1 m2 m3 || { echo "not all machines are on 1.2.6 after 900 s"; observe moved; return 1; }
    mark all-updated
    within 660 settled || echo "after 660 s: m1 $(phase m1), m2 $(phase m2), note '$(note_of m2)'"
    echo "after the move: m1 $(phase m1), m2 $(phase m2), note '$(note_of m2)'"
    sleep $((2 * STAY)) # past the clean-up time: a machine that stays with Caddy has to keep it
    observe moved
    mark end
}

move() {
    configure m1 m2 m3 || return 1
    watch_caddy
    sleep 2
    mark move-start
    if [ "$KIND" = product ]; then move_product; else move_second; fi
}
