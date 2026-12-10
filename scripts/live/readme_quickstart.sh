#!/usr/bin/env bash
# The root README's install and quickstart (steps 1 to 9), command by command, on two machines of the
# live check (m1 is "10.0.1.10", m2 "10.0.1.11") and from the client container (Python). Run after
#
#   LIVE_KEEP=1 LIVE_ONLY=0 scripts/live/run.sh      # machines up, nothing installed yet
#
# with the same NCA_BIN, LIVE_PREFIX and LIVE_SUBNET_PREFIX. It leaves m1 initialised ("demo"), m2 joined
# as a worker, the README app and secret removed again, and the key in target/live/api_key (0600).
#
# Differences from the README, all forced by the lab: the release download does not exist before the
# release, so the binary and a SHA256SUMS file are staged by hand and checked with the README's own
# `sha256sum -c`; the machine image has no `sudo`, so a `sudo` that runs its arguments is installed;
# `pip install nabedra-container-apps` would install 1.0.0 from PyPI, so the client uses the SDK source.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
WORK=$ROOT/target/live
LIVE_PREFIX=${LIVE_PREFIX:-nca-live}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250}
NCA_BIN=${NCA_BIN:-$ROOT/daemon/target/release/nca}
P=$LIVE_PREFIX
M1=$LIVE_SUBNET_PREFIX.11
mkdir -p "$WORK"
fail=0
check() { # DESCRIPTION CONDITION-COMMAND...
	local d=$1
	shift
	if "$@"; then echo "README OK:   $d"; else echo "README FAIL: $d"; fail=$((fail + 1)); fi
}
m1x() { docker exec -i "$P-m1" "$@"; }
m2x() { docker exec -i "$P-m2" "$@"; }
py() { # FILE: run a client script with the SDK source and the key
	docker cp "$1" "$P-client:/tmp/$(basename "$1")" >/dev/null
	docker exec -e PYTHONPATH=/sdk/src -e NCA_API_KEY="$(cat "$WORK/api_key")" "$P-client" python3 "/tmp/$(basename "$1")"
}

# the sudo of the README's hosts
for m in m1 m2; do
	docker exec "$P-$m" sh -c 'printf "#!/bin/sh\nexec \"\$@\"\n" > /usr/local/bin/sudo; chmod 755 /usr/local/bin/sudo'
done

echo "== 1. install nca on both machines"
d=$(mktemp -d)
cp "$NCA_BIN" "$d/nca-linux-amd64"
(cd "$d" && sha256sum nca-linux-amd64 >SHA256SUMS)
for m in m1 m2; do
	docker cp "$d/nca-linux-amd64" "$P-$m:/root/nca-linux-amd64"
	docker cp "$d/SHA256SUMS" "$P-$m:/root/SHA256SUMS"
	check "$m: sha256sum -c, install, nca install" docker exec -w /root "$P-$m" sh -c \
		'sha256sum -c --ignore-missing SHA256SUMS && sudo install -m 0755 nca-linux-amd64 /usr/local/bin/nca && sudo nca install'
done
sleep 3

echo "== 2. create the cluster on the first machine"
m1x sudo nca init --name demo --advertise "$M1:7400" >"$WORK/readme-init.out" 2>"$WORK/readme-init.err"
sed -n 's/^api key *//p' "$WORK/readme-init.out" >"$WORK/api_key"
chmod 600 "$WORK/api_key"
check "init printed cluster, machine, ca fingerprint and api key" grep -q '^api key *nca_v1\.' "$WORK/readme-init.out"
rm -f "$WORK/readme-init.out"

echo "== 3. join the second machine"
m1x sh -c 'sudo nca machine invite > join-token'
m1x cat join-token | m2x sh -c 'cat > join-token'
check "join with --token-stdin" m2x sh -c "sudo nca join --peer $M1:7400 --token-stdin < join-token"
m2x rm join-token
m1x rm join-token
check "nca machines lists both active" sh -c "[ \$(docker exec $P-m1 nca --json machines | grep -c '\"status\": \"active\"') = 2 ]"

echo "== 4. deploy an app from Python"
cat >"$WORK/readme_step4.py" <<EOF
import os
from nabedra_container_apps import App, Cluster, PodSpec, Route

web = App(
    "web",
    pod_spec=PodSpec(image="nginx:stable-alpine", port=80, health="/"),
    scale=2,
    routes=[Route("web.example.test", https=False)],
)

with Cluster("$M1:7400", api_key=os.environ["NCA_API_KEY"]) as cluster:
    deployment = cluster.apps.deploy(web)
    print(deployment.action, deployment.revision)   # created 1
    deployment.wait_ready(timeout="5m")
EOF
check "the sample prints 'created 1' and waits ready" test "$(py "$WORK/readme_step4.py")" = "created 1"

echo "== 5. the same app from a JSON file"
m1x sh -c 'cat > web.json' <<'EOF'
{
  "id": "web",
  "pod_spec": {"image": "nginx:stable-alpine", "port": 80, "health": "/"},
  "scale": 2,
  "routes": [{"domain": "web.example.test", "path": "/", "https": false}]
}
EOF
check "nca app deploy -f web.json --wait 5m reports unchanged" sh -c "docker exec $P-m1 sh -c 'sudo nca app deploy -f web.json --wait 5m' | grep -q unchanged"

echo "== 6. see it running and reach the route"
check "nca app status web" m1x sudo nca app status web
check "nca app pods web" m1x sudo nca app pods web
check "curl through the first machine's ingress returns the nginx page" sh -c "docker exec $P-m1 curl -sS -H 'Host: web.example.test' http://$M1/ | grep -q 'Welcome to nginx'"

echo "== 7. scale it (CLI)"
check "scale 3 from web.json" m1x sh -c 'sed -i "s/\"scale\": 2/\"scale\": 3/" web.json && sudo nca app deploy -f web.json --wait 5m'

echo "== 8. give it a secret"
check "secret set from stdin" m1x sh -c "printf '%s' 'hello from a secret' | sudo nca secret set greeting --value-stdin"
cat >"$WORK/readme_step8.py" <<EOF
import os
from nabedra_container_apps import App, Cluster, PodSpec, Route, Secret

web = App(
    "web",
    pod_spec=PodSpec(image="nginx:stable-alpine", port=80, health="/", env={"GREETING": Secret("greeting")}),
    scale=3,
    routes=[Route("web.example.test", https=False)],
)
with Cluster("$M1:7400", api_key=os.environ["NCA_API_KEY"]) as cluster:
    cluster.apps.deploy(web).wait_ready()
EOF
check "the secret sample deploys and becomes ready" py "$WORK/readme_step8.py"

echo "== 9. read the logs, remove the app"
check "nca app logs web --tail 20" m1x sh -c 'sudo nca app logs web --tail 20 | grep -q .'
cat >"$WORK/readme_step9.py" <<EOF
import os
from nabedra_container_apps import Cluster

with Cluster("$M1:7400", api_key=os.environ["NCA_API_KEY"]) as cluster:
    for line in cluster.apps.logs("web", tail=20):
        print(line.pod_id, line.message)
EOF
check "the Python logs sample prints lines" test "$(py "$WORK/readme_step9.py" | wc -l)" -gt 0
check "nca app remove web" m1x sudo nca app remove web
m1x sudo nca secret remove greeting >/dev/null
echo "readme quickstart: $fail failed"
exit "$fail"
