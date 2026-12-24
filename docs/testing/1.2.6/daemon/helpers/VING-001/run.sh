#!/usr/bin/env bash
# run.sh OUT PRODUCT REF CONTROL [fuzz count]
# One-machine clusters (containers with systemd) on one Docker network, each with the same echo apps and the same
# uploaded certificate; then check.py sends the set to all at once and fuzz.py the mutated requests to the product.
# Exit 0 only if every sentence held on the product and the control failed sentence (1).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
out=$(realpath -m "$1")
declare -A BIN=([ref]=$(realpath "$3") [product]=$(realpath "$2") [control]=$(realpath "$4"))
declare -A IP=([ref]=172.31.216.11 [product]=172.31.216.12 [control]=172.31.216.13)
count=${5:-100000}
P=nca-128v
NET=$P-net
REG=172.31.216.29:5000
work=$(mktemp -d)
mkdir -p "$out"
export PYTHONDONTWRITEBYTECODE=1
say() { echo "$(date -u +%H:%M:%S) $*"; }
die() { echo "FAIL $*"; exit 1; }

down() {
  local s
  for s in ref product control registry; do docker rm -f "$P-$s" >/dev/null 2>&1 || true; done
  for s in ref product control; do docker volume rm "$P-$s-docker" >/dev/null 2>&1 || true; done
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap 'down; rm -rf "$work"' EXIT
down

[[ $("${BIN[ref]}" --version) == *1.2.5* ]] || die "the reference is not 1.2.5: $("${BIN[ref]}" --version) (see EXPECTED.md, the build line of aws.sh)"
for s in ref product control; do say "$s: $("${BIN[$s]}" --version) $(sha256sum <"${BIN[$s]}" | cut -c1-12)"; done
for s in product control; do [[ $("${BIN[$s]}" --version) == *1.2.6* ]] || die "$s is not 1.2.6"; done

say "certificate, registry, images"
(
  cd "$work"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3 -subj /CN=ving001-ca -addext keyUsage=critical,keyCertSign,cRLSign -keyout ca.key -out ca.pem 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=tls.test -keyout key.pem -out leaf.csr 2>/dev/null
  printf 'subjectAltName=DNS:tls.test,DNS:tlspath.test,DNS:tlspath2.test,DNS:both.test\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\nkeyUsage=critical,digitalSignature\n' >ext
  openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile ext -out leaf.pem 2>/dev/null
  cat leaf.pem ca.pem >chain.pem
)
docker image inspect nca-live-machine:1 >/dev/null 2>&1 ||
  docker build -q -t nca-live-machine:1 --build-arg DOCKER_ENGINE_PACKAGE=docker.io -f "$root/scripts/live/Dockerfile.machine" "$root/scripts/live" >/dev/null
for image in caddy:2.11.3 coredns/coredns:1.13.1 registry:2.8.3 python:3.11-slim-bookworm; do
  docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image" >/dev/null
done
docker network create --subnet 172.31.216.0/24 "$NET" >/dev/null
docker run -d --name "$P-registry" --network "$NET" --ip "${REG%:*}" -p 127.0.0.1:5128:5000 registry:2.8.3 >/dev/null
mkdir -p "$work/echo"
cp "$here/echo.py" "$work/echo/"
printf 'FROM python:3.11-slim-bookworm\nCOPY echo.py /echo.py\nCMD ["python3","-u","/echo.py"]\n' >"$work/echo/Dockerfile"
docker build -q -t 127.0.0.1:5128/ving/echo:1 "$work/echo" >/dev/null
for _ in $(seq 30); do docker push -q 127.0.0.1:5128/ving/echo:1 >/dev/null 2>&1 && break; sleep 2; done
docker save -o "$work/images.tar" caddy:2.11.3 coredns/coredns:1.13.1

PYTHONPATH=$root/sdk/python/src python3 - "$REG/ving/echo:1" "$work" <<'PY'
import json, sys
from nabedra_container_apps import App, Route

image, work = sys.argv[1:]

def app(name, routes, scale=1, **more):
    options = dict(image=image, port=8080, scale=scale, env={"APP": name}, routes=routes, reserved_cpu=0.05,
                   reserved_memory="32Mi", max_memory="1Gi", stop_timeout="1s")
    options.update(more)
    return {"kind": "app", "spec": App(name, **options).to_dict()}

http = lambda d, p="/": Route(d, path=p, https=False)
tls = lambda d, p="/": Route(d, path=p, https=True)

def paths(*wanted):
    return [make(d, p) for make, d in ((http, "path.test"), (tls, "tlspath.test"), (http, "path2.test"), (tls, "tlspath2.test")) for p in wanted]

json.dump({"resources": [{"kind": "updates", "spec": {"automatic": False, "source": None}}]}, open(work + "/updates.json", "w"))
json.dump({"resources": [
    app("root", [http("plain.test"), tls("tls.test"), http("path2.test"), tls("tlspath2.test"), tls("both.test")]),
    app("api", paths("/api") + [http("both.test", "/plain")]),
    app("deep", paths("/api/v2")),
    app("special", paths("/a.b", "/Case", "/pct%41", "/x(y)")),
    app("stopped", [http("stopped.test")]),
]}, open(work + "/apps.json", "w"))
json.dump({"resources": [app("notready", [http("notready.test")], command=["sleep", "infinity"])]}, open(work + "/notready.json", "w"))
PY

mx() { local s=$1; shift; timeout "${T:-180}" docker exec -i "$P-$s" "$@"; }
up() {
  local s=$1 i
  docker run -d --name "$P-$s" --hostname "ving-$s" --privileged --cgroupns=private --network "$NET" --ip "${IP[$s]}" \
    --tmpfs /run --tmpfs /run/lock --tmpfs /tmp -v "$P-$s-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro nca-live-machine:1 >/dev/null
  for i in $(seq 60); do mx "$s" systemctl is-active --quiet multi-user.target && break; sleep 2; done
  mx "$s" cat /etc/docker/daemon.json | python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$REG" >"$work/daemon-$s.json"
  mx "$s" sh -c 'cat >/etc/docker/daemon.json' <"$work/daemon-$s.json"
  mx "$s" systemctl restart docker
  for i in $(seq 60); do mx "$s" docker info >/dev/null 2>&1 && break; sleep 2; done
  mx "$s" docker load <"$work/images.tar" >/dev/null
  docker cp "${BIN[$s]}" "$P-$s:/usr/local/bin/nca"
  for f in chain.pem key.pem updates.json apps.json notready.json; do docker cp "$work/$f" "$P-$s:/root/$f"; done
  # what `nca setup` prints holds the admin key: it stays in the work directory, which is removed
  mx "$s" nca setup </dev/null >"$work/setup-$s.out" 2>&1 || { grep -v nca_v1 "$work/setup-$s.out"; die "$s: nca setup"; }
  mx "$s" nca deploy -f /root/updates.json >/dev/null
  mx "$s" nca cert add /root/chain.pem /root/key.pem >/dev/null || die "$s: certificate"
  T=400 mx "$s" nca deploy -f /root/apps.json --wait 5m >/dev/null || { mx "$s" nca app list; die "$s: apps not ready"; }
  mx "$s" nca deploy -f /root/notready.json >/dev/null
  mx "$s" nca app stop stopped >/dev/null || die "$s: stop"
  for i in $(seq 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: plain.test' "http://${IP[$s]}/")" = 200 ] &&
      [ "$(curl -s -o /dev/null -w '%{http_code}' --cacert "$work/ca.pem" --resolve "tls.test:443:${IP[$s]}" https://tls.test/)" = 200 ] &&
      [ "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: path.test' "http://${IP[$s]}/api/v2")" = 200 ] && break
    sleep 2
  done
  say "$s is up: $(mx "$s" docker ps --format '{{.Names}} {{.Image}}' | grep -E 'caddy|ingress' | tr '\n' ' ')$(mx "$s" sh -c "systemctl list-units --plain --no-legend 'nca-ingress*' | awk '{print \$1}'" | tr '\n' ' ')"
}

say "three clusters"
pids=()
for s in ref product control; do up "$s" >"$out/up-$s.log" 2>&1 & pids+=($!); done
failed=0
for p in "${pids[@]}"; do wait "$p" || failed=1; done
cat "$out"/up-*.log
[ "$failed" = 0 ] || die "a cluster did not come up (no sentence observed)"
mx ref docker ps --format '{{.Names}}' | grep -q nca-caddy || die "the reference does not serve with Caddy"
for s in product control; do
  if mx "$s" docker ps --format '{{.Names}}' | grep -q nca-caddy; then die "$s still serves with Caddy"; fi
  mx "$s" sh -c "systemctl list-units --plain --no-legend 'nca-ingress@*' | grep -q running" || die "$s: no ingress process runs"
done

sleep 5
say "the set"
rc=0
(cd "$here" && python3 -u check.py "$out" "$work/ca.pem" "ref=${IP[ref]}=$P-ref" "product=${IP[product]}=$P-product" "control=${IP[control]}=$P-control") || rc=1
say "the mutated requests"
(cd "$here" && python3 -u fuzz.py "$out" "$work/ca.pem" "${IP[product]}" "$P-product" "$count") || rc=1
for s in ref product control; do mx "$s" sh -c 'journalctl -u nca --no-pager | grep -ciE "panicked" || true' | sed "s/^/NOTE panics in the daemon of $s: /"; done
say "done, exit $rc"
exit $rc
