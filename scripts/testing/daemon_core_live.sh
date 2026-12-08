#!/usr/bin/env bash
# Native systemd smoke on a disposable hosted Ubuntu runner.
set -euo pipefail

mode=${1:?expected fixed or no-enable}
: "${NCA_BIN:?the hosted job sets NCA_BIN}"
output=${RUNNER_TEMP:?this fixture uses the hosted runner}

echo "CORE native revision=$(git rev-parse HEAD) variant=$mode"
if systemctl list-unit-files nca.service --no-legend | grep -q '^nca\.service'; then
    echo "COR-001 precondition failed: nca.service already exists" >&2
    exit 1
fi
if sudo test -e /var/lib/nca; then
    echo "COR-001 precondition failed: /var/lib/nca already exists" >&2
    exit 1
fi
sudo docker info >/dev/null
sudo install -m 0755 "$NCA_BIN" /usr/local/bin/nca

start=$(date +%s%N)
echo '$ sudo nca install'
timeout 30s sudo nca install
deadline=$((start + 30000000000))
until sudo test -S /run/nca/nca.sock; do
    test "$(date +%s%N)" -lt "$deadline"
    sleep 0.1
done
test "$(systemctl is-active nca)" = active
grep -q '^Restart=always$' /etc/systemd/system/nca.service
sudo test -f /etc/nca/config.json
sudo test -d /var/lib/nca
sudo test -d /run/nca
sudo nca --json status | python3 -c '
import json, sys
status = json.load(sys.stdin)
assert status["daemon"] == "running" and status["cluster"] is None, status
'
status=0
sudo nca --json machines list > "$output/core-before-init.out" \
    2> "$output/core-before-init.err" || status=$?
test "$status" -eq 1
test ! -s "$output/core-before-init.out"
test -z "$(sudo docker ps --filter label=nca.alloc --format '{{.ID}}')"
test "$(date +%s%N)" -lt "$deadline"

enabled=$(systemctl is-enabled nca 2>/dev/null || true)
if [ "$mode" = no-enable ]; then
    test "$enabled" = disabled
    echo "COR-001 no-enable control caught by systemctl is-enabled"
    exit 0
fi
test "$enabled" = enabled
echo "COR-001 fresh, active and enabled; elapsed_ms=$((($(date +%s%N)-start)/1000000))"

sudo apt-get update
sudo apt-get install -y --no-install-recommends wireguard-tools
sudo modprobe -a wireguard br_netfilter
addr=$(ip -4 route get 1.1.1.1 | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}')
echo '$ sudo nca --json init --name core-review --advertise <host>:7400'
# Init output contains the one-time admin bearer. Keep it out of hosted logs.
timeout 30s sudo nca --json init --name core-review --advertise "$addr:7400" >/dev/null
check_voter() {
    sudo nca --json cluster status | python3 -c '
import json, sys
s = json.load(sys.stdin)
assert len(s["voters"]) == 1 and s["voters"][0] == s["leader"], s
'
}
deadline=$((SECONDS + 30))
until check_voter 2>/dev/null; do
    test "$SECONDS" -lt "$deadline"
    sleep 0.2
done

timed_cli() {
    local start
    start=$(date +%s%N)
    printf '\n$ sudo nca --json'
    printf ' %q' "$@"
    printf '\n'
    timeout 2s sudo nca --json "$@"
    echo "EDGE-001 command_ms=$((($(date +%s%N)-start)/1000000))"
    check_voter
}

cat > "$output/core-one-node.json" <<'JSON'
{
  "apps": [{
    "name": "core",
    "pods": [
      {"name": "backend", "image": "nginx:stable-alpine", "replicas": 1,
       "ports": [80], "readiness": {"type": "http", "path": "/", "port": 80, "interval": "1s"}},
      {"name": "web", "image": "nginx:stable-alpine", "replicas": 1, "depends_on": ["backend"],
       "ports": [80], "readiness": {"type": "http", "path": "/", "port": 80, "interval": "1s"},
       "mounts": [{"volume": "data", "path": "/srv/core-data"}]}
    ],
    "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "16Mi"}],
    "routes": [{"name": "web", "domain": "core-review.test", "target": "web:80", "https": false}]
  }]
}
JSON

timed_cli blueprint apply "$output/core-one-node.json"
timed_cli pod scale core/web --replicas 2
timed_cli cluster backup "$output/core-one-node.backup"
sudo test -s "$output/core-one-node.backup"
echo "EDGE-001 one-voter blueprint, scale and backup commands completed"

status=0
sudo nca --json token create --scope join --max-uses 0 > "$output/core-token.out" \
    2> "$output/core-token.err" || status=$?
test "$status" -ne 0
test ! -s "$output/core-token.out"
grep -Eq 'max.?uses' "$output/core-token.err"
echo "EDGE-025 native CLI refused zero token uses"

for case in not_found conflict invalid; do
    case "$case" in
        not_found) verb=GET; path=/v1/apps/no-such-app; value=; http=404 ;;
        conflict) verb=PUT; path=/v1/apps/core/pods/web; value='{"name":"web","image":"nginx:stable-alpine","replicas":1}'; http=409 ;;
        invalid) verb=POST; path=/v1/apps/core/pods; value='{"name":"Upper","image":"nginx:stable-alpine","replicas":0}'; http=400 ;;
    esac
    options=()
    if [ "$verb" != GET ]; then options+=(-H 'Content-Type: application/json' --data "$value"); fi
    if [ "$case" = conflict ]; then options+=(-H 'If-Match: 0'); fi
    result=$(sudo curl --silent --show-error --unix-socket /run/nca/nca.sock \
        -X "$verb" "${options[@]}" -o "$output/core-local-error.json" -w '%{http_code}:%{content_type}' "http://localhost$path")
    test "$result" = "$http:application/json"
    python3 - "$case" "$output/core-local-error.json" <<'PY'
import json
import sys
from pathlib import Path

body = json.loads(Path(sys.argv[2]).read_text())
assert set(body) == {"error"}
assert set(body["error"]) == {"code", "message", "request_id"}
assert body["error"]["code"] == sys.argv[1]
assert body["error"]["message"] and body["error"]["request_id"]
PY
    echo "COR-020 local socket matched $case ($http)"
done
