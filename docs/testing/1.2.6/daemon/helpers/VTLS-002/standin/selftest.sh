#!/usr/bin/env bash
# Every sentence of VTLS-002 seen to fail when it should, and all six to pass when nothing is wrong:
# the client, the tap, the scenario and the judge against stand-in clusters and a real Pebble.
#   selftest.sh WORKDIR [FAULT...]        NCA_DOCKER_PREFIX (default nca-128v2) names the one container
# The stand-ins run side by side, with certificates of 60 s. About 6 minutes. All pass six times with
# `none` and `silent-while-off`, the second with its excused connections listed below sentence (2).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
check=$(dirname "$here")
work=$(mkdir -p "$1" && cd "$1" && pwd)
shift
faults=("$@")
[ ${#faults[@]} -gt 0 ] || faults=(none never-renews renews-late breaks-a-handshake loses-the-order
    stale-after-return no-replaces ignores-ari late-without-ari logs-a-key silent-while-off
    refused-after-return silent-after-return fails-after-return refused-late drops-over-return hangs-over-return)
name=${NCA_DOCKER_PREFIX:-nca-128v2}-pebble
export PYTHONDONTWRITEBYTECODE=1

rm -rf "$work"/*
pids=()
cleanup() {
    kill "${pids[@]}" 2>/dev/null || true
    pkill -f "standin.py .*$work/" 2>/dev/null || true
    docker rm -f "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

cat >"$work/pebble.json" <<'J'
{"pebble":{"listenAddress":"0.0.0.0:14000","managementListenAddress":"0.0.0.0:15000",
"certificate":"test/certs/localhost/cert.pem","privateKey":"test/certs/localhost/key.pem",
"httpPort":5002,"tlsPort":5001,"ocspResponderURL":"","externalAccountBindingRequired":false,
"retryAfter":{"authz":1,"order":1},"keyAlgorithm":"ecdsa",
"profiles":{"default":{"description":"a minute","validityPeriod":60}}}}
J
chmod 644 "$work/pebble.json"
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" -p 127.0.0.1:24000:14000 -p 127.0.0.1:25000:15000 -e PEBBLE_VA_ALWAYS_VALID=1 \
    -e PEBBLE_VA_NOSLEEP=1 -e PEBBLE_AUTHZREUSE=0 -v "$work/pebble.json:/c.json:ro" \
    ghcr.io/letsencrypt/pebble:latest -config /c.json >/dev/null
sleep 2
docker cp "$name:/test/certs/pebble.minica.pem" "$work/minica.pem" >/dev/null
curl -fsS --cacert "$work/minica.pem" https://127.0.0.1:25000/roots/0 >"$work/root.pem"
bash "$check/tapcert.sh" "$work/tap" 127.0.0.1

i=0
for fault in "${faults[@]}"; do
    i=$((i + 1))
    d=$work/$fault
    mkdir -p "$d/logs"
    port=$((24100 + i))
    base=$((24200 + 10 * i))
    python3 "$check/tap.py" --listen "127.0.0.1:$port" --cert "$work/tap/tap.pem" --key "$work/tap/tap.key" \
        --upstream https://127.0.0.1:24000 --upstream-ca "$work/minica.pem" --state "$d" >"$d/tap.out" 2>&1 &
    tap=$!
    pids+=($tap)
    sleep 0.3
    kill -0 "$tap" || { echo "the tap of $fault did not start (port $port taken by an earlier run?): $(tail -1 "$d/tap.out")"; exit 1; }
    python3 "$here/standin.py" run "$d" --fault "$fault" --base-port "$base" \
        --directory "https://127.0.0.1:$port/dir" --ca "$work/tap/ca.pem" \
        --domain "a-$fault.test" --domain "b-$fault.test" >"$d/logs/journal-standin.txt" 2>&1 &
    pids+=($!)
    python3 "$check/client.py" --cafile "$work/root.pem" --out "$d/handshakes.jsonl" \
        --target "m1=127.0.0.1:$((base))" --target "m2=127.0.0.1:$((base + 1))" --target "m3=127.0.0.1:$((base + 2))" \
        --domain "a-$fault.test" --domain "b-$fault.test" >"$d/client.out" 2>&1 &
    client=$!
    pids+=($client)
    (
        python3 "$check/scenario.py" --dir "$d" --adapter "python3 $here/standin.py ctl $d" \
            --domain "a-$fault.test" --domain "b-$fault.test" --machine m1 --machine m2 --machine m3 \
            --lifetime 60 >"$d/scenario.out" 2>&1 || true
        kill "$client" 2>/dev/null || true
        sleep 5
        cp "$d/authority.jsonl" "$d/logs/events.txt"
        cp "$d/leader.jsonl" "$d/logs/api.txt"
        python3 "$check/judge.py" "$d" >"$d/judged.txt" 2>&1 || true
    ) &
    eval "run_$i=$!"
done
for n in $(seq "$i"); do
    v=run_$n
    wait "${!v}"
done
for fault in "${faults[@]}"; do
    printf '== %s\n' "$fault"
    cat "$work/$fault/judged.txt"
done
