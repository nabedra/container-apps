#!/usr/bin/env bash
# VING-002 on one cluster: 3 machines that are containers, m1 the only ingress, the load in a container of
# their network, the phases of the row in turn. It records and then judges; see EXPECTED.md.
#
#   run.sh BINARY OUT product|control [BINARY_OF_ANOTHER_VERSION]
#
# `product` must come up with the ingress of nca, `control` with Caddy.
# Environment, for a smoke run that shows the harness and judges nothing: SMOKE=1, and fewer of everything with
# PHASES, QUIET (seconds, 240), ROUTES (60), ROLLOUTS (10), CERTS (10), RESTARTS (3), DOWN (seconds, 60),
# REPLACEMENTS (4: the other version, back, the other, back) and KILLS (3).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "$1") out=$2 mode=$3 other=${4:-}
phases=${PHASES:-1 2 3 4 5 6}
quiet=${QUIET:-240}
export ROUTES=${ROUTES:-60} ROLLOUTS=${ROLLOUTS:-10} CERTS=${CERTS:-10}
mkdir -p "$out"
out=$(realpath "$out")
P=nca-128t
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.228 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g NCA_BIN=$binary
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3)
caddy=${CADDY_IMAGE:-caddy:2.11.3}
caddy_other=caddy:2.11.2
# Only 1.2.5 runs its ingress from images. A product cluster gets neither, as a new one would not.
LIVE_IMAGES=(busybox:stable)
[ "$mode" = product ] || LIVE_IMAGES=("$caddy" "${RESOLVER_IMAGE:-coredns/coredns:1.13.1}")
ingress=$(ip_of m1)
load=$P-load
pod_image=$REGISTRY/ving/pod:1

stage() { printf '%s %5ss %s\n' "$mode" "$SECONDS" "$*"; }
# Milliseconds from bash's own clock: the `date` of Ubuntu 26.04 drops the leading zeros of %3N.
now() { local t=${EPOCHREALTIME/[.,]/}; echo "${t%???}"; }
mark() { printf '{"phase":"%s","t":%s}\n' "$1" "$(now)" >>"$out/phases.jsonl"; stage "phase $1"; }
act() { # what ok [json fields]
    printf '{"t":%s,"what":"%s","ok":%s%s}\n' "$(now)" "$1" "$2" "${3:+,$3}" >>"$out/actions.jsonl"
}

finish() {
    local code=$?
    docker logs "$load" >"$out/load-stderr.txt" 2>&1 || true
    [ ! -f "$work/out/load.jsonl" ] || gzip -c "$work/out/load.jsonl" >"$out/load.jsonl.gz"
    docker rm -f "$load" "$(ctr client)" >/dev/null 2>&1 || true
    mx m1 journalctl -u nca --no-pager -n 4000 </dev/null >"$out/m1-nca.log" 2>&1 || true
    mx m1 journalctl -u 'nca-ingress*' --no-pager -n 4000 </dev/null >"$out/m1-ingress.log" 2>&1 || true
    clean >/dev/null 2>&1 || true
    docker network rm "$LIVE_NET" >/dev/null 2>&1 || true
    sudo rm -rf "$work"
    exit "$code"
}
trap finish EXIT
: >"$out/phases.jsonl"
: >"$out/actions.jsonl"

# ── the load tool and the pod, one static binary ──
if [ ! -x "${TOOL:-/nonexistent}" ]; then
    go=$(mktemp -d)
    curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$go"
    (cd "$here/load" && CGO_ENABLED=0 GOCACHE="$go/cache" GOPATH="$go/path" GOFLAGS=-mod=readonly "$go/go/bin/go" build -o "$go/tool" .)
    TOOL=$go/tool
fi

stage "machines, registry, images"
prepare >/dev/null
[ "$mode" = product ] || docker image inspect "$caddy_other" >/dev/null 2>&1 || docker pull -q "$caddy_other" >/dev/null
mkdir -p "$work/pod" "$work/out" "$work/pki"
cp "$TOOL" "$work/pod/tool"
printf 'FROM busybox:stable\nCOPY tool /tool\nCMD ["/tool","pod"]\n' >"$work/pod/Dockerfile"
registry_host=$(cut -d/ -f1 "$work/registry-push-ref")
docker build -q -t "$registry_host/ving/pod:1" "$work/pod" >/dev/null
docker push -q "$registry_host/ving/pod:1" >/dev/null

stage "nca setup on m1 and two joins"
"$binary" --version | tee "$out/version.txt"
sha256sum "$binary" >>"$out/version.txt"
for m in "${MACHINES[@]}"; do docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"; done
MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1 || { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<key>/g' "$work/setup.out"; exit 1; }
(umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -1 >"$KEY_FILE")
[ -s "$KEY_FILE" ] || { echo "setup printed no key"; exit 1; }
MX_TIMEOUT=240 join_machine m2 m1 controller </dev/null
MX_TIMEOUT=240 join_machine m3 m1 controller </dev/null
three_active() {
    nca_on m1 machines </dev/null |
        python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i) or sum(bool(m.get("ingress")) for m in i)!=1)'
}
wait_until 180 "three active machines, one ingress" three_active || { echo "the cluster did not form"; tail -20 "$LOG"; exit 1; }

stage "certificates and apps"
(
    cd "$work/pki"
    ec=(-newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes)
    openssl req -x509 "${ec[@]}" -days 3 -subj '/CN=VING-002 root' -keyout ca.key -out ca.crt 2>/dev/null
    sign() { # name issuer subject extensions
        openssl req "${ec[@]}" -subj "/CN=$3" -keyout "$1.key" -out "$1.csr" 2>/dev/null
        printf '%b\n' "$4" >ext
        openssl x509 -req -in "$1.csr" -CA "$2.crt" -CAkey "$2.key" -CAcreateserial -days 2 -extfile ext -out "$1.crt" 2>/dev/null
    }
    # An uploaded chain has to name its issuer: the daemon accepts an intermediate and serves it.
    sign int ca 'VING-002 intermediate' 'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign'
    for i in $(seq 0 10); do sign "app$i" int app.test 'subjectAltName=DNS:app.test\nextendedKeyUsage=serverAuth'; done
    sign ws int ws.test 'subjectAltName=DNS:ws.test\nextendedKeyUsage=serverAuth'
    rm ca.key int.key ./*.srl ext ./*.csr
)
docker cp "$here/driver.py" "$(ctr client):/tmp/driver.py"
docker cp "$work/pki" "$(ctr client):/tmp/pki"
docker cp "$KEY_FILE" "$(ctr client):/tmp/api_key"
driver() {
    CX_TIMEOUT=2400 cx env PYTHONPATH=/sdk/src PYTHONDONTWRITEBYTECODE=1 "CONTROLLERS=$(ip_of m1) $(ip_of m2) $(ip_of m3)" \
        "INGRESS=$ingress" "POD_IMAGE=$pod_image" "ROUTES=$ROUTES" "ROLLOUTS=$ROLLOUTS" "CERTS=$CERTS" \
        python3 /tmp/driver.py "$1" </dev/null | tee -a "$out/actions.jsonl" | tail -n 3
}
driver setup
driver served

# The ingress of 1.2.6 is the process nca-ingress@N, its number in /run/nca-ingress.serving.
ours() { mx m1 test -f /run/nca-ingress.serving </dev/null; }
serving() { mx m1 cat /run/nca-ingress.serving </dev/null; }
caddy_runs() { mx m1 sh -c 'docker inspect -f "{{.State.Running}}" nca-caddy 2>/dev/null | grep -qx true' </dev/null; }
if ours; then flavor=ours; else flavor=caddy; fi
echo "ingress: $flavor" | tee -a "$out/version.txt"
if [ "$mode" = product ]; then
    { [ "$flavor" = ours ] && ! caddy_runs; } || { echo "the product does not serve through its own ingress alone"; exit 1; }
else
    { [ "$flavor" = caddy ] && caddy_runs; } || { echo "the control does not serve through Caddy"; exit 1; }
fi

stage "load"
cp "$work/pki/ca.crt" "$work/out/ca.crt"
docker run -d --name "$load" --network "$LIVE_NET" --ip "$LIVE_SUBNET_PREFIX.31" --ulimit nofile=200000:200000 \
    --sysctl net.ipv4.ip_local_port_range="1024 65535" --sysctl net.ipv4.tcp_tw_reuse=1 -v "$work/out:/out" \
    "$registry_host/ving/pod:1" /tool load -address "$ingress" -ca /out/ca.crt -out /out/load.jsonl >/dev/null

mark quiet
sleep "$quiet"

wait_nca() {
    wait_until 90 "NCA socket on m1" mx m1 test -S /run/nca/nca.sock </dev/null
    wait_until 180 "three active machines" three_active
}
main_pid() { mx m1 systemctl show -p MainPID --value "$1" </dev/null | tr -d '\r'; }
ingress_pid() {
    if ours; then main_pid "nca-ingress@$(serving)"; else mx m1 docker inspect -f '{{.State.Pid}}' nca-caddy </dev/null | tr -d '\r'; fi
}

restarts() {
    local k before after
    for k in $(seq "${RESTARTS:-3}"); do
        before=$(main_pid nca)
        mx m1 systemctl restart nca </dev/null || true
        wait_nca && after=$(main_pid nca) || after=$before
        [ "$after" != "$before" ] && [ "$after" != 0 ] && act restart true "\"i\":$k" || act restart false "\"i\":$k"
        sleep 15
    done
    mx m1 systemctl stop nca </dev/null || true
    before=$(mx m1 systemctl is-active nca </dev/null || true)
    local t0 t1
    t0=$(now)
    sleep "${DOWN:-60}"
    t1=$(now)
    mx m1 systemctl start nca </dev/null || true
    if [ "$before" = inactive ] && wait_nca; then act stopped true "\"ms\":$((t1 - t0))"; else act stopped false; fi
    sleep 15
}

# Puts a binary of another version in place and restarts the daemon, which brings the ingress to its version:
# the daemon's own path after an update. On 1.2.6 all three machines get it, because outside a running update
# machines refuse a peer of another version. With 1.2.5 the other binary names another Caddy image, on m1.
swap_to() { # binary expected-caddy-image
    local number=0 sha m pids=() on=(m1)
    if [ "$flavor" = ours ]; then number=$(serving); on=("${MACHINES[@]}"); fi
    for m in "${on[@]}"; do docker cp "$1" "$(ctr "$m"):/usr/local/bin/nca.new"; done
    for m in "${on[@]}"; do
        mx "$m" sh -c 'chmod 755 /usr/local/bin/nca.new && mv -f /usr/local/bin/nca.new /usr/local/bin/nca && systemctl restart nca' </dev/null &
        pids+=($!)
    done
    wait "${pids[@]}"
    if [ "$flavor" = ours ]; then
        sha=$(sha256sum "$1" | cut -d' ' -f1)
        # A newer process serves, and it runs this file. The daemon looks at once and then once a minute.
        wait_until 150 "the ingress runs $sha" mx m1 sh -c \
            "n=\$(cat /run/nca-ingress.serving) && test \$n -gt $number && test \"\$(sha256sum /proc/\$(systemctl show -p MainPID --value nca-ingress@\$n)/exe | cut -d' ' -f1)\" = $sha" </dev/null
    else
        wait_until 120 "nca-caddy from $2" mx m1 sh -c \
            "test \"\$(docker inspect -f '{{.State.Running}} {{.Config.Image}}' nca-caddy)\" = 'true $2'" </dev/null
    fi
}

replacements() {
    local another=$other there=$caddy_other k target image
    if [ -z "$another" ] && [ "$flavor" = caddy ]; then
        # 1.2.5: another version of its ingress is another Caddy. The same build, naming the image before.
        another=$work/nca-other
        python3 -I -c 'import sys; b=open(sys.argv[1],"rb").read(); a,n=sys.argv[3].encode(),sys.argv[4].encode()
assert len(a)==len(n) and a in b
open(sys.argv[2],"wb").write(b.replace(a,n))' "$binary" "$another" "$caddy" "$caddy_other"
        chmod 755 "$another"
        docker save "$caddy_other" | docker exec -i "$(ctr m1)" docker load >/dev/null
    fi
    if [ -z "$another" ]; then
        echo "no binary of another version was given: (5) is not run"
        return
    fi
    # The other, back, the other are the three; the fourth puts the binary under test back for (6).
    for k in $(seq "${REPLACEMENTS:-4}"); do
        if [ $((k % 2)) = 1 ]; then target=$another image=$there; else target=$binary image=$caddy; fi
        if swap_to "$target" "$image" && wait_nca; then act replaced true "\"i\":$k"; else act replaced false "\"i\":$k"; fi
        sleep 20
    done
}

kills() {
    local k pid unit t0 t1 after ok
    for k in $(seq "${KILLS:-3}"); do
        pid=$(ingress_pid)
        if [ "$flavor" = ours ]; then
            unit=nca-ingress@$(serving)
            t0=$(now)
            mx m1 systemctl kill -s KILL "$unit" </dev/null || true
        else
            t0=$(now)
            mx m1 kill -9 "$pid" </dev/null || true
        fi
        t1=$(now)
        sleep 10
        after=$(ingress_pid || echo 0)
        if [ "$pid" != 0 ] && [ "$after" != "$pid" ] && [ "$after" != 0 ]; then ok=true; else ok=false; fi
        act killed "$ok" "\"i\":$k,\"t0\":$t0,\"t1\":$t1,\"flavor\":\"$flavor\""
    done
}

for phase in $phases; do
    mark "$phase"
    case $phase in
    1) driver routes || stage "the driver ended early" ;;
    2) driver rollouts || stage "the driver ended early" ;;
    3) driver certs || stage "the driver ended early" ;;
    4) restarts ;;
    5) replacements ;;
    6) kills ;;
    esac
    sleep 10 # what a change sets off ends within its phase
done
mark end
docker stop -t 30 "$load" >/dev/null
gzip -c "$work/out/load.jsonl" >"$out/load.jsonl.gz"
python3 -I "$here/judge.py" "$out" "$mode" "$phases" | tee "$out/result.txt"
exit "${PIPESTATUS[0]}"
