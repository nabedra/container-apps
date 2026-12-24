#!/usr/bin/env bash
# VTLS-001: three machine containers, all ingress, the shared ACME fixture, then check.py.
#   run.sh product|control BINARY OUT [full|smoke]
# product: the daemon is told where the authority is (config.json). control: 1.2.5, whose Caddy has no setting,
# so the authority's public name is the gate and the gate's root is added inside the Caddy container.
# Exit 0: every sentence PASS. OUT/results.json has each one.
set -euo pipefail
MODE=${1:?product or control} BINARY=${2:?the nca binary} OUT=${3:?output directory} PART=${4:-full}
[ "$MODE" = product ] || [ "$MODE" = control ] || { echo "product or control" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
CLUSTER=$ROOT/docs/testing/1.2.5/daemon/helpers/shared/cluster.sh
export FIX_PREFIX=${FIX_PREFIX:-nca-128t1-vtls} FIX_SUBNET=${FIX_SUBNET:-172.31.231} PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=${FIX_WORK:-$HOME/nca128/live-$FIX_PREFIX}
export ACME_PREFIX=$FIX_PREFIX-acme ACME_WORK=$FIX_WORK/acme
export ACME_GATE_IP=$FIX_SUBNET.53 ACME_PEBBLE_IP=$FIX_SUBNET.54
# shellcheck source=docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh
source "$HERE/../shared/acme/fixture.sh"
mkdir -p "$OUT" "$FIX_WORK"
say() { printf '%s %s\n' "$(date -u +%H:%M:%S.%3N)" "$*"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
fx() { bash "$CLUSTER" "$@"; }

finish() {
  # Keys never leave the work directory: what is copied is the authority's own log.
  cp "$ACME_WORK/events.jsonl" "$ACME_WORK/pebble.log" "$OUT/" 2>/dev/null || true
  if [ "${KEEP:-}" != 1 ]; then
    acme_stop
    fx down 2>&1 | tail -1
  fi
}
trap finish EXIT

say "$MODE: $("$BINARY" --version), Docker prefix $FIX_PREFIX, load $(cut -d' ' -f1-3 /proc/loadavg)"
fx machines 3 --binary "$BINARY" >"$OUT/machines.log" 2>&1
for i in "$ACME_PEBBLE_IMAGE" "$ACME_PYTHON_IMAGE"; do
  for try in 1 2 3; do docker pull -q "$i" >/dev/null && break; sleep 10; done
done
say "3 machines up; ACME fixture"
acme_start "$FIX_PREFIX-net" "$ACME_GATE_IP" "$ACME_PEBBLE_IP" "$ACME_WORK"
for m in m1 m2 m3; do
  acme_point "$FIX_PREFIX-$m"
  acme_trust "$FIX_PREFIX-$m"
  if [ "$MODE" = product ]; then
    # Where the test authority is. A user has Let's Encrypt, the default, and sets nothing.
    printf '{"acme_directory": "%s", "extra_acme_roots": ["/etc/nca-acme-root.pem"]}\n' "$ACME_DIRECTORY" |
      docker exec -i "$FIX_PREFIX-$m" sh -c 'mkdir -p /etc/nca && cat >/etc/nca/config.json'
  fi
done

say "nca setup on m1 (always ingress), nca join --ingress on m2 and m3 as controllers"
fx setup m1 2>&1 | redact >"$OUT/setup.log" || { tail -20 "$OUT/setup.log"; exit 1; }
for m in m2 m3; do
  fx join "$m" --role controller -- --ingress >"$OUT/join-$m.log" 2>&1 || { tail -20 "$OUT/join-$m.log"; exit 1; }
done
formed() {
  fx cli m1 machines 2>/dev/null | python3 -c '
import json, sys
m = json.load(sys.stdin)["items"]
sys.exit(not (len(m) == 3 and all(x["state"] == "active" and x.get("ingress") for x in m)))'
}
for i in $(seq 90); do formed && break; [ "$i" != 90 ] || { say "the cluster did not form"; exit 1; }; sleep 2; done
say "3 machines active, all ingress"

if [ "$MODE" = control ]; then
  for m in m1 m2 m3; do
    for i in $(seq 60); do
      acme_trust_caddy "$FIX_PREFIX-$m" 2>/dev/null && break
      [ "$i" != 60 ] || { say "no Caddy container on $m"; exit 1; }
      sleep 2
    done
  done
  say "the gate's root is in the three Caddy containers, restarted"
  sleep 10 # the daemon looks at its Caddy every 5 s and loads the config again
fi

# That setup and join left the harness's two keys where the daemon reads them.
if [ "$MODE" = product ]; then
  for m in m1 m2 m3; do
    say "$m config.json: $(docker exec "$FIX_PREFIX-$m" cat /etc/nca/config.json | python3 -c '
import json, sys
c = json.load(sys.stdin)
print(json.dumps({k: c.get(k) for k in ("acme_directory", "extra_acme_roots", "acme_profile")}))')"
  done
fi

export API_KEY_FILE=$FIX_WORK/api_key CLIENT_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-bookworm} REPO=$ROOT
export APP_IMAGE=$FIX_SUBNET.29:5000/live/busybox:stable
rc=0
SMOKE_OF=$MODE python3 -u "$HERE/check.py" "$OUT" "$PART" 2>&1 | redact | tee "$OUT/check.log" || rc=$?

# (not a sentence of the pass criteria) what the daemons and Caddy said about certificates, without keys.
for m in m1 m2 m3; do
  docker exec "$FIX_PREFIX-$m" sh -c 'journalctl -u nca -u "nca-ingress*" --no-pager -o cat |
      grep -iE "acme|certificate|ingress" | tail -60
    docker logs nca-caddy 2>&1 | grep -E "\"level\":\"error\"" | tail -15' 2>/dev/null |
    redact | cut -c1-400 >"$OUT/said-$m.log" || true
done
say "$MODE ends with $rc: $(cat "$OUT/results.json" 2>/dev/null)"
exit "$rc"
