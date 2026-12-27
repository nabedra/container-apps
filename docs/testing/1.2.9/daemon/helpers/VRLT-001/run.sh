#!/usr/bin/env bash
# One Linux machine, its own Docker engine and the existing deploy API.
# Usage: bash run.sh OUT BINARY
set -euo pipefail
root=$(git rev-parse --show-toplevel)
out=$(realpath -m "${1:?output directory}")
binary=$(realpath "${2:?release binary}")
mkdir -p "$out"
umask 077
work=$(mktemp -d)
prefix=nca-vrlt001
network=$prefix-net
machine=$prefix-m1
address=172.31.183.11
registry=172.31.183.29:5000
domain=single.vrlt001.test

obs() { printf '%s\n' "$*" | tee -a "$out/observations.txt"; }
fail() { obs "FAIL $*"; exit 1; }
fixture() { obs "BLOCKED $*"; exit 2; }
mx() { timeout "${MX_TIMEOUT:-120}" docker exec -i "$machine" "$@"; }
cleanup() {
    docker rm -f "$machine" "$prefix-registry" >/dev/null 2>&1 || true
    docker volume rm "$prefix-docker" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
obs "commit $(git -C "$root" rev-parse HEAD)"
obs "binary $($binary --version) sha256 $(sha256sum "$binary" | cut -d' ' -f1)"
obs "Linux $(uname -r); Docker $(docker version --format '{{.Server.Version}}'); one systemd machine at $address"

# The registry is test infrastructure, not an NCA machine. Resolve the pushed image to its digest.
docker image inspect nca-live-machine:1 registry:2.8.3 busybox:stable >/dev/null || fixture 'machine or workload image absent'
docker network create --subnet 172.31.183.0/24 "$network" >/dev/null || fixture 'network creation'
docker run -d --name "$prefix-registry" --network "$network" --ip "${registry%:*}" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null || fixture 'registry start'
push_ref=$(docker port "$prefix-registry" 5000/tcp)/vrlt001/busybox:1
docker tag busybox:stable "$push_ref"
docker push "$push_ref" >"$work/push.txt" || fixture 'image push'
digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}).*/\1/p' "$work/push.txt" | tail -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || fixture 'registry digest unavailable'
image="$registry/vrlt001/busybox@$digest"
obs "pinned image $image"

docker run -d --name "$machine" --hostname vrlt001 --privileged --cgroupns=private --network "$network" --ip "$address" \
    --tmpfs /run --tmpfs /run/lock --tmpfs /tmp -v "$prefix-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro nca-live-machine:1 >/dev/null || fixture 'machine start'
for _ in $(seq 60); do mx systemctl is-active --quiet multi-user.target && break; sleep 2; done
mx systemctl is-active --quiet multi-user.target || fixture 'systemd boot'
mx cat /etc/docker/daemon.json | python3 -c 'import json,sys; config=json.load(sys.stdin); config["insecure-registries"]=[sys.argv[1]]; print(json.dumps(config))' "$registry" | mx sh -c 'cat >/etc/docker/daemon.json'
mx systemctl restart docker
for _ in $(seq 60); do mx docker info >/dev/null 2>&1 && break; sleep 2; done
mx docker info >/dev/null 2>&1 || fixture 'inner Docker'
mx docker pull "$image" >/dev/null || fixture 'pinned image pull'
docker cp "$binary" "$machine:/usr/local/bin/nca"

# Private test CA. The client verifies both the name and chain of the HTTPS route.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3 -subj /CN=VRLT001-test-CA \
    -addext keyUsage=critical,keyCertSign,cRLSign -keyout "$work/ca.key" -out "$work/ca.pem" 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=$domain" -keyout "$work/leaf.key" -out "$work/leaf.csr" 2>/dev/null
printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\n' "$domain" >"$work/ext"
openssl x509 -req -in "$work/leaf.csr" -CA "$work/ca.pem" -CAkey "$work/ca.key" -CAcreateserial -days 2 -extfile "$work/ext" -out "$work/leaf.pem" 2>/dev/null
cat "$work/leaf.pem" "$work/ca.pem" >"$work/chain.pem"
for f in chain.pem leaf.key; do docker cp "$work/$f" "$machine:/root/$f"; done

if mx nca setup </dev/null >"$work/setup.txt" 2>&1; then obs 'setup exit=0'; else fail 'single host setup'; fi
mx systemctl is-active --quiet nca || fail 'controller service inactive'
mx nca cert add /root/chain.pem /root/leaf.key >"$work/cert.txt" 2>&1 || fail 'certificate upload'
obs 'certificate upload exit=0'

PYTHONPATH="$root/sdk/python/src" python3 - "$image" "$domain" "$work" <<'PY'
import json
import sys
from pathlib import Path
from nabedra_container_apps import App, Route

image, domain, directory = sys.argv[1:]
for version in ("1", "2"):
    app = App("single", image=image, port=8080, scale=1, routes=[Route(domain, https=True)],
              command=["sh", "-c", 'echo "version $STAMP" >/tmp/index.html; exec httpd -f -p 8080 -h /tmp'],
              env={"STAMP": version}, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    Path(directory, f"v{version}.json").write_text(json.dumps({"resources": [{"kind": "app", "spec": app.to_dict()}]}))
PY

https() {
    curl --noproxy '*' -sS --max-time 5 --cacert "$work/ca.pem" --resolve "$domain:443:$address" \
        -o "$work/body.txt" -w '%{http_code}' "https://$domain/"
}
deploy() {
    local version=$1 code body
    docker cp "$work/v$version.json" "$machine:/root/app.json"
    MX_TIMEOUT=360 mx nca deploy -f /root/app.json --wait 5m >"$work/deploy.txt" 2>&1 || fail "deploy version $version"
    obs "deploy version $version exit=0"
    for _ in $(seq 60); do
        code=$(https 2>/dev/null || true)
        body=$(cat "$work/body.txt" 2>/dev/null || true)
        [[ $code == 200 && $body == "version $version" ]] && break
        sleep 2
    done
    [[ $code == 200 && $body == "version $version" ]] || fail "HTTPS version $version: code=$code body=$body"
    obs "HTTPS version $version: code=$code body=$body TLS verification=ok"
    mx nca --json machines >"$work/machines.json"
    mx nca --json cluster status >"$work/cluster.json"
    mx nca --json app pods single >"$work/pods.json"
    python3 - "$work" "$image" "$address" <<'PY' | tee -a "$out/observations.txt"
import json
import sys
from pathlib import Path

directory, image, address = sys.argv[1:]
def get(name):
    return json.loads(Path(directory, f"{name}.json").read_text())

machines, cluster, pods = get("machines")["items"], get("cluster"), get("pods")["items"]
assert len(machines) == 1, len(machines)
machine = machines[0]
assert machine["address"] == address + ":7400", machine["address"]
assert machine["state"] == "active" and machine["role"] == "controller" and machine["ingress"], machine
assert cluster["voter_ids"] == [machine["id"]] and cluster["leader_id"] == machine["id"] and cluster["quorum_available"], cluster
ready = [pod for pod in pods if pod["ready"]]
assert len(ready) == 1, len(ready)
pod = ready[0]
assert pod["machine_id"] == machine["id"] and pod["image"] == image, pod
print(f"machines=1 controller={machine['id']} ingress={machine['ingress']} voter=leader quorum=true ready_workloads=1 workload_machine={pod['machine_id']} generation={pod['generation']} image={pod['image']}")
PY
    mx systemctl list-units --plain --no-legend 'nca-ingress@*' | awk '$4 == "running" {print; found=1} END {exit !found}' | tee -a "$out/observations.txt"
    mx ss -lntp | awk '$4 ~ /:443$/ {print; found=1} END {exit !found}' | tee -a "$out/observations.txt"
    mx docker ps --format '{{.Image}} {{.Names}}' | tee -a "$out/observations.txt"
}
deploy 1
deploy 2
docker stop --time 30 "$machine" >/dev/null || fail 'host stop'
running=$(docker inspect -f '{{.State.Running}}' "$machine")
[[ $running == false ]] || fail 'host still running'
set +e
code=$(https 2>/dev/null)
rc=$?
set -e
obs "negative control: host running=$running HTTPS code=$code curl exit=$rc"
[[ $code == 000 && $rc != 0 ]] || fail 'service remained reachable after host stop'
obs 'PASS all VRLT-001 observations'
