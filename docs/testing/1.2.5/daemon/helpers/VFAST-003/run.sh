#!/usr/bin/env bash
# VFAST-003 on a GitHub-hosted runner: one machine container of 4 CPUs and 4 GiB. See EXPECTED.md.
#   run.sh product OUT     the release build that record.yml made of this checkout
#   run.sh control OUT     1.2.4 (573ac3c5), built here, on a runner of its own
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref final/VFAST-003 -f record=VFAST-003 -f ref=final/VFAST-003 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VFAST-003/run.sh product "$RECORD_OUT"'
set -euo pipefail
mode=${1:?product or control}
mkdir -p "${2:?output directory}"
out=$(cd "$2" && pwd)
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../.." && pwd)
HERE=$ROOT/scripts/live
[ "$mode" = product ] || [ "$mode" = control ] || { echo "product or control" >&2; exit 2; }
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }

F=982a4fc91a42772c5fa132d4d274b8cabb553455
CONTROL=573ac3c523a27337ced78e3afb02e4b2fccc8b1b
NGINX=sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5

export LIVE_PREFIX=nca-f3 LIVE_SUBNET_PREFIX=172.31.233 LIVE_CPUS=4 LIVE_MEMORY=4g
WORK=${RUNNER_TEMP:?}/vfast003
LOG=$WORK/fixture.log
umask 077
rm -rf "$WORK"
mkdir -p "$WORK"
: >"$LOG"
# shellcheck source=/dev/null
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=nca-live-machine:1
MACHINES=(m1)
REGISTRY=$LIVE_SUBNET_PREFIX.29:5000
M=$(ctr m1)
REG=$(ctr registry)

redact() { sed -u -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }

finish() {
    local status=$?
    docker exec "$M" journalctl -u nca -u nca-update-guard --no-pager -o short-precise 2>&1 | redact >"$out/journal-m1.log" || true
    docker exec "$M" cat /root/rss.log >"$out/rss-each-second.txt" 2>/dev/null || true
    redact <"$LOG" >"$out/fixture.log" || true
    gzip -9 -f "$out/journal-m1.log" "$out/rss-each-second.txt" 2>/dev/null || true
    docker rm -f "$REG" "$M" >/dev/null 2>&1 || true
    docker volume rm "$REG-data" "$M-docker" >/dev/null 2>&1 || true
    docker network rm "$LIVE_NET" >/dev/null 2>&1 || true
    echo "CHECK left in Docker with the prefix $LIVE_PREFIX: $({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c "^$LIVE_PREFIX-" || true)"
    exit "$status"
}

echo "RESULT run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
echo "RESULT runner: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB, docker $(docker version --format '{{.Server.Version}}'), $(uptime)"
git -C "$ROOT" cat-file -e "$F^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q --depth=1 origin "$F"
echo "RESULT check commit: $(git -C "$ROOT" rev-parse HEAD); files that differ from F (${F:0:8}) outside docs/: [$(git -C "$ROOT" diff --name-only "$F" HEAD -- . ':!docs' | tr '\n' ' ')]"

built=$(cat "$HOME/nca123/rel/CURRENT")
echo "RESULT binary that record.yml built of this checkout: sha256 $(sha256sum "$built" | cut -c1-64), $(stat -c %s "$built") bytes, $("$built" version)"
binary=$built
sdk=$ROOT/sdk/python/src
if [ "$mode" = control ]; then
    wt=$RUNNER_TEMP/vfast003-control
    git -C "$ROOT" cat-file -e "$CONTROL^{commit}" 2>/dev/null || git -C "$ROOT" fetch -q --depth=1 origin "$CONTROL"
    git -C "$ROOT" worktree add -q --detach "$wt" "$CONTROL"
    start=$SECONDS
    (cd "$wt/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) >"$out/build-control.log" 2>&1 ||
        { tail -30 "$out/build-control.log"; exit 1; }
    mkdir -p "$RUNNER_TEMP/vfast003-bin"
    binary=$RUNNER_TEMP/vfast003-bin/nca
    install -m 0755 "$ROOT/daemon/target/release/nca" "$binary"
    sdk=$wt/sdk/python/src
    echo "RESULT control binary: commit $(git -C "$wt" rev-parse HEAD), built in $((SECONDS - start)) s, sha256 $(sha256sum "$binary" | cut -c1-64), $(stat -c %s "$binary") bytes, $("$binary" version)"
fi

# 1.2.4 at 573ac3c5 hands `wg` the path of its key file, which the runner's AppArmor profile of `wg` refuses
# (EXPECTED.md, "After the first control run"). host.sh removes the profile for such a product; it looked
# at this checkout's source only, so the control does it here.
if [ "$mode" = control ] && sudo grep -qs '^wg (' /sys/kernel/security/apparmor/profiles; then
    sudo apparmor_parser -R /etc/apparmor.d/wg
    echo "CHECK control: AppArmor profile of wg removed"
fi

# The machine, the registry beside it, the images.
trap finish EXIT
start_machines || { echo "RESULT the machine did not start"; exit 1; }
docker run -d --name "$REG" --network "$LIVE_NET" --ip "${REGISTRY%:*}" -p 127.0.0.1::5000 \
    -v "$REG-data:/var/lib/registry" registry:2.8.3 >>"$LOG"
port=$(docker port "$REG" 5000/tcp)
wait_until 30 "registry" curl -fsS "http://$port/v2/"
docker image inspect "nginx@$NGINX" >/dev/null 2>&1 || timeout 600 docker pull -q "nginx@$NGINX" >>"$LOG"
docker tag "nginx@$NGINX" "$port/vstart/nginx:perf011"
pushed=$(docker push "$port/vstart/nginx:perf011" | grep -oE 'digest: sha256:[0-9a-f]{64}' | cut -d' ' -f2)
[ -n "$pushed" ] || { echo "RESULT the push of the image named no digest"; exit 1; }
echo "CHECK image: nginx@$NGINX, in the registry as $pushed"
docker save -o "$WORK/images.tar" "$CADDY_IMAGE" "$RESOLVER_IMAGE"
conf=$(mx m1 cat /etc/docker/daemon.json </dev/null |
    python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$REGISTRY")
printf '%s\n' "$conf" | mx m1 sh -ec 'cat > /etc/docker/daemon.json'
mx m1 sh -ec 'mkdir -p /var/log/journal && journalctl --flush && systemctl restart docker' </dev/null
wait_until 90 "inner docker" inner_docker_up m1
mx m1 docker load <"$WORK/images.tar" >>"$LOG"
image=$REGISTRY/vstart/nginx@$pushed
mx m1 docker pull "$image" </dev/null >>"$LOG" 2>&1
rm -f "$WORK/images.tar"
docker cp "$binary" "$M:/usr/local/bin/nca"

# The cluster of one machine.
address=$(ip_of m1):7400
if [ "$mode" = product ]; then
    mx m1 nca setup --name "$LIVE_PREFIX" --advertise "$address" </dev/null >"$WORK/setup.out" 2>&1 ||
        { redact <"$WORK/setup.out"; exit 1; }
else
    mx m1 nca install </dev/null >"$WORK/install.out" 2>&1 || { redact <"$WORK/install.out"; exit 1; }
    wait_until 60 "nca socket" mx m1 test -S /run/nca/nca.sock
    mx m1 nca init --name "$LIVE_PREFIX" --advertise "$address" </dev/null >"$WORK/setup.out" 2>&1 ||
        { redact <"$WORK/setup.out"; exit 1; }
fi
NCA_API_KEY=$(grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$WORK/setup.out" | head -1 || true)
[ -n "$NCA_API_KEY" ] || { echo "RESULT the setup printed no admin key"; redact <"$WORK/setup.out"; exit 1; }
rm -f "$WORK/setup.out"
export NCA_API_KEY

healthy() {
    nca_on m1 machines </dev/null |
        python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 1 or i[0]["state"] != "active")'
}
ingress_up() { [ "$(mx m1 docker ps -q </dev/null | wc -l)" = 2 ]; }
wait_until 180 "one active machine" healthy || { echo "RESULT the cluster did not become healthy"; exit 1; }
wait_until 180 "two ingress containers" ingress_up || echo "CHECK the two ingress containers did not both run within 180 s"

{
    echo "machine container: $(docker inspect -f 'NanoCpus {{.HostConfig.NanoCpus}}, Memory {{.HostConfig.Memory}}' "$M")"
    echo "its cgroup: cpu.max $(mx m1 cat /sys/fs/cgroup/cpu.max </dev/null), memory.max $(mx m1 cat /sys/fs/cgroup/memory.max </dev/null)"
    echo "nca version: $(mx m1 nca version </dev/null)"
    echo "sha256 on the machine: $(mx m1 sha256sum /usr/local/bin/nca </dev/null | cut -c1-64)"
    echo "containers of the machine: $(mx m1 docker ps --format '{{.Names}} {{.Image}}' </dev/null | tr '\n' ';')"
    echo "machines: $(nca_on m1 machines </dev/null)"
} | tee "$out/machine.txt" | sed 's/^/CHECK /'

# A reading of the daemon's resident memory once a second, for the whole run.
# shellcheck disable=SC2016
docker exec -d "$M" sh -c 'pid=0; while :; do [ -r /proc/$pid/status ] || pid=$(systemctl show -p MainPID --value nca); echo "$(date +%s.%N) $(awk "/^VmRSS/ {print \$2}" /proc/$pid/status)"; sleep 1; done >/root/rss.log 2>&1'

PYTHONPATH=$sdk PYTHONDONTWRITEBYTECODE=1 python3 -B "$SELF/measure.py" \
    --container "$M" --endpoint "$address" --image "$image" --out "$out"

journal=$(mx m1 journalctl -u nca --no-pager </dev/null)
echo "CHECK daemon journal: $(grep -cE ' (WARN|ERROR) ' <<<"$journal" || true) WARN or ERROR lines, of them $(grep -cE 'overlay (update|repair) failed|bridge setup failed' <<<"$journal" || true) about the network between machines"
echo "CHECK at the end: nca $(mx m1 nca version </dev/null), unit $(mx m1 systemctl show -p ActiveState -p NRestarts --value nca </dev/null | tr '\n' ' '), $(uptime)"
