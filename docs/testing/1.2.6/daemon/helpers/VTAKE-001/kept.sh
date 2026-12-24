#!/usr/bin/env bash
# What Caddy 2.11.3 keeps in /var/lib/nca/caddy with 1.2.5's config, with Pebble as the authority. Needs Docker.
#   kept.sh OUT
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); out=$1; n=nca-128c-k; work=$(mktemp -d); mkdir -p "$out"
clean() { docker rm -f $n-caddy $n-pebble $n-net >/dev/null 2>&1 || true; sudo rm -rf "$work"; }
clean; mkdir -p "$work"; trap clean EXIT
mkdir -p "$work"/{data,config,certs/a1}
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj /CN=up.test -addext subjectAltName=DNS:up.test \
  -keyout "$work/certs/a1/key.pem" -out "$work/certs/a1/fullchain.pem" 2>/dev/null
docker run -d --name $n-net busybox:latest sleep 900 >/dev/null
docker run -d --name $n-pebble --network container:$n-net -e PEBBLE_VA_ALWAYS_VALID=1 -e PEBBLE_VA_NOSLEEP=1 -e PEBBLE_WFE_NONCEREJECT=0 \
  ghcr.io/letsencrypt/pebble:latest >/dev/null
docker cp $n-pebble:/test/certs/pebble.minica.pem "$work/pebble.pem" >/dev/null
python3 "$here/config.py" pebble >"$work/config.json"
chmod -R a+rX "$work"
docker run -d --name $n-caddy --network container:$n-net -e XDG_DATA_HOME=/data -e XDG_CONFIG_HOME=/config -v "$work/data:/data" \
  -v "$work/config:/config" -v "$work/certs:/certs:ro" -v "$work/pebble.pem:/pebble.pem:ro" -v "$work/config.json:/c.json:ro" \
  caddy:2.11.3 caddy run --resume >/dev/null
for _ in $(seq 30); do docker exec $n-caddy wget -qO- --header 'Content-Type: application/json' --post-file /c.json http://127.0.0.1:2019/load && break; sleep 0.5; done
for _ in $(seq 60); do [ "$(sudo find "$work/data" -name '*.crt' | grep -cE '/(a|b|in)\.test\.crt')" = 3 ] && break; sleep 0.5; done
sleep 1
cd "$work"
{ echo "== files (mode, owner, size)"; sudo find data config -printf '%M %u:%g %s %TT %p\n' | sort -k5
  for f in $(sudo find data -name '*.json'); do echo "== $f"; sudo python3 -c '
import json, sys
def hide(v, k=""):
    if isinstance(v, dict): return {a: hide(b, a) for a, b in v.items()}
    if isinstance(v, list): return [hide(x, k) for x in v]
    return "(hidden)" if k in ("privateKey", "private_key", "d") else v
print(json.dumps(hide(json.load(open(sys.argv[1]))), indent=1))' "$f"; done
  for f in $(sudo find data -name '*.key'); do echo "== $f: $(sudo head -1 "$f")"; done
  for f in $(sudo find data -name '*.crt'); do echo "== $f: $(sudo grep -c BEGIN "$f") certificates"
    sudo openssl x509 -in "$f" -noout -subject -issuer -dates -serial -ext subjectAltName,basicConstraints 2>/dev/null; done
  echo "== log"; docker logs $n-caddy 2>&1 | grep -iE '"level":"(warn|error)"|obtained' | cut -c1-300 | head -20
} | tee "$out/kept.txt"
