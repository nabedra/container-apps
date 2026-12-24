#!/usr/bin/env bash
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-084/run.sh: the root is the cluster's, from the API.
# COR-084 live run. Usage: run.sh OUT_DIR [parts]   (cluster must be up: live prepare && live enroll)
# COMBOS="internal" runs only that mode; SKIP_DEPLOY=1 does not deploy again (both for a part that has to be rerun).
# parts: "ws,sse,chunked" (default, the product run) or "sse,chunked" (the control: same client, the websocket part left out).
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE. The four combinations (m1 and m2, http and internal) run at the same time.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor084} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t14}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
PARTS=${2:-ws,sse,chunked}
SUB=$LIVE_SUBNET_PREFIX
D_HTTP=ws-http.cor084.test D_INT=ws-int.cor084.test
mkdir -p "$OUT"
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"

# image: the python:3.13 image the laptop already has, pushed to this cluster's registry
if ! docker image inspect "$(docker port "$LIVE_PREFIX-registry" 5000/tcp)/live/python:cor084" >/dev/null 2>&1; then
  REG=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
  docker tag python:3.13.5-slim-bookworm "$REG/live/python:cor084"
  docker push "$REG/live/python:cor084" >"$OUT/push.log" 2>&1
fi
[ -n "${SKIP_DEPLOY:-}" ] || python3 "$HERE/deploy.py" "$OUT" | tee "$OUT/deploy.log"

# wait until both routes answer /health on both ingress machines
for m in 1 2; do
  for d in $D_HTTP; do
    for i in $(seq 1 60); do
      curl -fsS -m 3 -H "Host: $d" "http://$SUB.1$m/health" >/dev/null 2>&1 && break; sleep 2
    done
  done
done

# the one internal root of the cluster, as the API gives it, written once for each ingress machine
for m in m1 m2; do
  for i in $(seq 1 60); do
    docker exec "$LIVE_PREFIX-m1" nca --json cert list 2>/dev/null |
      python3 -c 'import json,sys; print(next(c["id"] for c in json.load(sys.stdin)["items"] if c.get("kind")=="internal" and sys.argv[1] in c["domains"]))' "$D_INT" >"$OUT/root.id" 2>/dev/null &&
      docker exec "$LIVE_PREFIX-m1" nca --json cert get "$(cat "$OUT/root.id")" |
      python3 -c 'import json,sys; sys.stdout.write(json.load(sys.stdin)["root"])' >"$OUT/root-$m.crt" && [ -s "$OUT/root-$m.crt" ] && break
    sleep 2
  done
  openssl x509 -in "$OUT/root-$m.crt" -noout -subject -issuer -fingerprint -sha256 -dates >"$OUT/root-$m.txt"
done
for m in 1 2; do
  for i in $(seq 1 30); do
    curl -fsS -m 5 --cacert "$OUT/root-m$m.crt" --resolve "$D_INT:443:$SUB.1$m" "https://$D_INT/health" >/dev/null 2>&1 && break; sleep 2
  done
done

pids=()
for m in 1 2; do
  case " ${COMBOS:-http internal} " in *" http "*)
    python3 "$HERE/check.py" --ingress "$SUB.1$m" --domain $D_HTTP --mode http --out "$OUT/m$m-http.json" --parts "$PARTS" >"$OUT/m$m-http.log" 2>&1 & pids+=($!) ;; esac
  case " ${COMBOS:-http internal} " in *" internal "*)
    python3 "$HERE/check.py" --ingress "$SUB.1$m" --domain $D_INT --mode internal --cafile "$OUT/root-m$m.crt" --out "$OUT/m$m-internal.json" --parts "$PARTS" >"$OUT/m$m-internal.log" 2>&1 & pids+=($!) ;; esac
done
for p in "${pids[@]}"; do wait "$p"; done
uptime >>"$OUT/uptime.txt"
docker exec "$LIVE_PREFIX-m1" nca --json apps pods web >"$OUT/pods-after.json" 2>/dev/null || true
python3 "$HERE/analyze.py" "$OUT" 2>&1 | tee "$OUT/analyze.log"
echo "analyze exit ${PIPESTATUS[0]}" >>"$OUT/uptime.txt"
