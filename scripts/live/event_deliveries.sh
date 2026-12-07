#!/usr/bin/env bash
# A real CLI, systemd daemon and HTTPS receiver outside the cluster.
set -Eeuo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live"
LOG="$WORK/live.log"
LIVE_PREFIX=nca-review-events
LIVE_SUBNET_PREFIX=172.31.243
export LIVE_PREFIX LIVE_SUBNET_PREFIX
source "$HERE/lib.sh"

receiver_dir=$(mktemp -d)
receiver_pid=
stage=provision
cleanup() {
    if [ -n "$receiver_pid" ]; then kill "$receiver_pid" 2>/dev/null || true; fi
    teardown
    rm -f -- "$receiver_dir"/{ca.pem,ca.key,leaf.csr,leaf.pem,leaf.key,leaf.ext,ready,requests,openssl.log}
    rmdir -- "$receiver_dir"
}
trap cleanup EXIT
trap 'status=$?; printf "live event fixture failed at %s line %s (status %s)\n" "$stage" "$LINENO" "$status" >&2' ERR

LIVE_KEEP=1 bash "$HERE/run.sh" --provision

generate_certificate() {
    local status=0
    timeout 30 openssl "$@" >"$receiver_dir/openssl.log" 2>&1 || status=$?
    if [ "$status" -ne 0 ]; then
        tail -c 2048 "$receiver_dir/openssl.log" >&2
        return "$status"
    fi
}
stage=create-ca
ca_args=(
    req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=NCA event fixture CA'
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
    -keyout "$receiver_dir/ca.key" -out "$receiver_dir/ca.pem"
)
generate_certificate "${ca_args[@]}"
stage=create-receiver-key
leaf_args=(
    req -new -newkey rsa:2048 -nodes -subj '/CN=NCA event fixture receiver'
    -keyout "$receiver_dir/leaf.key" -out "$receiver_dir/leaf.csr"
)
generate_certificate "${leaf_args[@]}"
printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\n' "$GATEWAY" >"$receiver_dir/leaf.ext"
stage=sign-receiver-certificate
sign_args=(
    x509 -req -in "$receiver_dir/leaf.csr" -CA "$receiver_dir/ca.pem"
    -CAkey "$receiver_dir/ca.key" -set_serial 1 -days 1 -extfile "$receiver_dir/leaf.ext"
    -out "$receiver_dir/leaf.pem"
)
generate_certificate "${sign_args[@]}"
stage=install-fixture-trust-root
docker cp "$receiver_dir/ca.pem" "$(ctr m1):/usr/local/share/ca-certificates/nca-event-fixture.crt"
mx m1 update-ca-certificates >/dev/null

stage=verify-daemon-lifecycle
before=$(mx m1 sqlite3 -readonly /var/lib/nca/local.db "SELECT MAX(seq) FROM local_event")
[[ $before =~ ^[0-9]+$ ]]
mx m1 nca stop
mx m1 nca start
wait_until 30 'daemon answers after stop and start' nca_on m1 apps list
local_types=$(mx m1 sqlite3 -readonly /var/lib/nca/local.db "SELECT type FROM local_event WHERE seq > $before ORDER BY seq")
test "$local_types" = $'daemon.stopping\ndaemon.started\ndaemon.ready'
printf 'COR-105 live daemon sequence includes graceful stop and restart\n'

stage=start-https-receiver
python3 - "$receiver_dir" "$GATEWAY" <<'PY' &
import http.server
import json
import pathlib
import ssl
import sys

directory = pathlib.Path(sys.argv[1])

class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert len(body) == 1 and body[0]["type"] == "webhook.test"
        assert body[0]["id"] == 0 and self.headers["X-NCA-Event-ID"] == "0"
        assert "X-NCA-Signature" not in self.headers
        with (directory / "requests").open("a") as out:
            print("one synthetic event", file=out)
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass

server = http.server.HTTPServer((sys.argv[2], 0), Receiver)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(directory / "leaf.pem", directory / "leaf.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
(directory / "ready").write_text(str(server.server_port), encoding="utf-8")
server.serve_forever()
PY
receiver_pid=$!
wait_until 15 'HTTPS receiver listening outside the cluster' test -s "$receiver_dir/ready"
port=$(cat "$receiver_dir/ready")
stage=verify-https-test-delivery
nca_on m1 webhook create --scope cluster --name event-fixture --url "https://$GATEWAY:$port/test" --events app.degraded >/dev/null
out=$(mx m1 nca webhook test event-fixture --scope cluster)
grep -F 'HTTP 200' <<<"$out"
nca_on m1 webhook deliveries event-fixture --scope cluster |
    jq -e '.items | map(select(.event == 0)) | length == 1 and .[0].status == 200 and .[0].attempt == 1' >/dev/null
test "$(wc -l <"$receiver_dir/requests")" = 1
printf 'COR-112 live HTTPS status=200 attempts=1\n'
