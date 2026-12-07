#!/usr/bin/env bash
# Three real daemons, a Docker volume, a mounted job, and an ingress request.
set -Eeuo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live"
LOG="$WORK/live.log"
export LIVE_PREFIX=nca-review-event-storage
export LIVE_SUBNET_PREFIX=172.31.242
source "$HERE/lib.sh"

trap teardown EXIT
stage=provision
trap 'status=$?; printf "live storage fixture failed in %s at line %s (status %s)\n" "$stage" "$LINENO" "$status" >&2' ERR
LIVE_KEEP=1 bash "$HERE/run.sh" --provision

event_inventory() {
    local types=$1 key=$2 subject=$3
    nca_on m1 events list --types "$types" | jq -ce --arg key "$key" --arg subject "$subject" '
        [.items[] | select(.data.app == "event-storage" and .data[$key] == $subject) | .type]'
}

inventory_matches() {
    local types=$1 key=$2 subject=$3 expected=$4
    test "$(event_inventory "$types" "$key" "$subject")" = "$expected"
}

capabilities_active() {
    local machine
    for machine in "${MACHINES[@]}"; do
        test "$(mx "$machine" sqlite3 -readonly /var/lib/nca/state.db \
          "SELECT COUNT(*) FROM state_meta WHERE value=1 AND key IN ('volume_receipts','job_volume_receipts','route_receipts')")" = 3 || return 1
    done
}

stage=activate
wait_until 90 'three voters activated the volume and route protocols' capabilities_active

stage=deploy
mx m1 sh -c 'cat > /tmp/event-storage.json' <<'JSON'
{"apps":[{"name":"event-storage","volumes":[
  {"name":"data","type":"persistent","scope":"pod","size":"10Mi","retain":false},
  {"name":"scratch","type":"ephemeral","retain":false}
],"pods":[{
  "name":"server","image":"busybox:stable","replicas":1,"ports":[8080],
  "command":["sh","-ec","echo stored-through-docker > /review/marker; exec httpd -f -p 8080 -h /review"],
  "mounts":[{"volume":"data","path":"/review"}],
  "readiness":{"type":"tcp","port":8080,"interval":"1s","timeout":"1s","retries":1}
}],"routes":[{"name":"stored","domain":"stored.event-review.test","target":"server:8080","https":false}]}]}
JSON
nca_on m1 blueprint apply /tmp/event-storage.json >/dev/null

route_has_marker() {
    test "$(curl -fsS -m 5 -H 'Host: stored.event-review.test' "http://$(ip_of "$1")/marker")" = stored-through-docker
}

stage=mounted-ingress
wait_until 120 'ingress m1 fetched the Docker-mounted value' route_has_marker m1
wait_until 120 'ingress m2 fetched the Docker-mounted value' route_has_marker m2
test "$(pod_exec event-storage server 0 cat /review/marker)" = stored-through-docker
wait_until 60 'volume and route receipts follow deployment' inventory_matches \
    volume.created,volume.attached volume data '["volume.created","volume.attached"]'
wait_until 60 'route presents the installed upstream' inventory_matches \
    route.created,route.ready route stored '["route.created","route.ready"]'
printf 'COR-104 real volume content served through both ingresses\n'

stage=mounted-job
mx m1 sh -c 'cat > /tmp/event-storage-job.json' <<'JSON'
{"name":"write","app":"event-storage","image":"busybox:stable",
 "command":["sh","-ec","echo mounted-job > /work/marker; cat /work/marker; sleep 2"],
 "mounts":[{"volume":"scratch","path":"/work"}]}
JSON
run=$(nca_on m1 jobs create /tmp/event-storage-job.json | jq -er '.id')
[[ $run =~ ^[0-9a-f-]{36}$ ]]
instance="event-storage/write.$run/1"
job_completed() {
    nca_on m1 jobs get "event-storage/$run" | jq -e --arg run "$run" '.id == $run and .state == "succeeded"' >/dev/null
}
wait_until 120 'mounted job runs to success' job_completed
wait_until 60 'exact job attempt attached and detached' inventory_matches \
    volume.attached,volume.detached instance "$instance" '["volume.attached","volume.detached"]'
printf 'COR-104 real mounted job recorded an attach and detach for its committed run attempt\n'

stage=unmount
nca_on m1 pod scale event-storage/server --replicas 0 >/dev/null
wait_until 90 'pod removal closes exact mount' inventory_matches \
    volume.created,volume.attached,volume.detached volume data '["volume.created","volume.attached","volume.detached"]'
wait_until 90 'live route reports the committed lost upstream' inventory_matches \
    route.created,route.ready,route.failed route stored '["route.created","route.ready","route.failed"]'
nca_on m1 routes delete event-storage/stored >/dev/null
nca_on m1 volumes delete event-storage/data >/dev/null
inventory_matches volume.created,volume.attached,volume.detached,volume.deleted volume data \
    '["volume.created","volume.attached","volume.detached","volume.deleted"]'
inventory_matches route.created,route.ready,route.failed,route.deleted route stored \
    '["route.created","route.ready","route.failed","route.deleted"]'
printf 'COR-104 real ingress and volume loss and removal matched the expected ordered events\n'
