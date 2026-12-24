#!/usr/bin/env bash
# The shared ACME fixture of 1.2.6. Source it; README.md says how to use it.
ACME_HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ACME_PEBBLE_IMAGE=ghcr.io/letsencrypt/pebble@sha256:0c81f05db371f436c97fb894bd6d2ab8fc9c8e2ce40f8bef8a8e15941bcd75ef
ACME_PYTHON_IMAGE=python@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e
: "${ACME_PREFIX:=nca-128t-acme}"
: "${ACME_LIFETIME:=7776000}"
ACME_DIRECTORY=https://pebble:14000/dir

acme_start() { # NETWORK GATE_IP PEBBLE_IP WORKDIR
  local net=$1; ACME_GATE_IP=$2; ACME_PEBBLE_IP=$3; ACME_WORK=$4
  mkdir -p "$ACME_WORK/state"
  acme_stop
  # Our own root signs what the gate shows. A product trusts it; clients of certificates do not.
  ( cd "$ACME_WORK" || exit 1
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 7 -subj "/CN=nca check ACME API root" \
      -keyout ca.key -out ca.pem -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign 2>/dev/null &&
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj "/CN=pebble" -keyout gate.key -out gate.csr 2>/dev/null &&
    printf 'subjectAltName=DNS:pebble,DNS:acme-v02.api.letsencrypt.org,DNS:acme-staging-v02.api.letsencrypt.org,IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n' "$ACME_GATE_IP" > gate.ext &&
    openssl x509 -req -in gate.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 7 -extfile gate.ext -out gate.pem 2>/dev/null ) || return 1
  # Exactly one profile: Pebble picks one at random when an order names none.
  cat > "$ACME_WORK/pebble.json" <<J
{"pebble":{"listenAddress":"0.0.0.0:14000","managementListenAddress":"0.0.0.0:15000",
"certificate":"test/certs/localhost/cert.pem","privateKey":"test/certs/localhost/key.pem",
"httpPort":80,"tlsPort":443,"ocspResponderURL":"","externalAccountBindingRequired":false,
"retryAfter":{"authz":3,"order":5},"keyAlgorithm":"ecdsa",
"profiles":{"default":{"description":"the only one","validityPeriod":$ACME_LIFETIME}}}}
J
  docker create --name "$ACME_PREFIX-pebble" --network "$net" --ip "$ACME_PEBBLE_IP" \
    -e PEBBLE_VA_NOSLEEP="${ACME_NOSLEEP:-1}" ${ACME_NONCEREJECT:+-e PEBBLE_WFE_NONCEREJECT=$ACME_NONCEREJECT} \
    ${ACME_AUTHZREUSE:+-e PEBBLE_AUTHZREUSE=$ACME_AUTHZREUSE} \
    "$ACME_PEBBLE_IMAGE" -config /c.json -dnsserver "$ACME_GATE_IP:53" >/dev/null || return 1
  docker cp "$ACME_WORK/pebble.json" "$ACME_PREFIX-pebble:/c.json"
  docker cp "$ACME_PREFIX-pebble:/test/certs/pebble.minica.pem" "$ACME_WORK/minica.pem"
  cp "$ACME_WORK/minica.pem" "$ACME_WORK/gate.pem" "$ACME_WORK/gate.key" "$ACME_WORK/state/"
  rm -f "$ACME_WORK/state/events.jsonl"
  docker create --name "$ACME_PREFIX-gate" --network "$net" --ip "$ACME_GATE_IP" \
    -e GATE_IP="$ACME_GATE_IP" -e PEBBLE_IP="$ACME_PEBBLE_IP" \
    "$ACME_PYTHON_IMAGE" python3 -u -I /gate.py >/dev/null || return 1
  docker cp "$ACME_HERE/gate.py" "$ACME_PREFIX-gate:/gate.py"
  docker cp "$ACME_WORK/state" "$ACME_PREFIX-gate:/state"
  docker start "$ACME_PREFIX-gate" "$ACME_PREFIX-pebble" >/dev/null || return 1
  local i
  for i in $(seq 1 60); do
    # The issuing root is new at every start of Pebble. Clients of certificates trust this one only.
    curl -sf -m 5 --cacert "$ACME_WORK/minica.pem" --resolve "localhost:15000:$ACME_PEBBLE_IP" \
      https://localhost:15000/roots/0 -o "$ACME_WORK/issuer-root.pem" &&
      curl -sf -m 5 --cacert "$ACME_WORK/ca.pem" --resolve "pebble:14000:$ACME_GATE_IP" "$ACME_DIRECTORY" >/dev/null &&
      return 0
    sleep 0.5
  done
  echo "acme fixture did not come up" >&2
  docker logs --tail 20 "$ACME_PREFIX-gate" >&2; docker logs --tail 20 "$ACME_PREFIX-pebble" >&2
  return 1
}

acme_stop() { docker rm -f "$ACME_PREFIX-gate" "$ACME_PREFIX-pebble" >/dev/null 2>&1 || true; }

_acme_post() { curl -sf -m 10 -X POST "http://$ACME_GATE_IP:8055$1" -d "$2" >/dev/null; }
_acme_list() { local out= v; for v in "$@"; do out+="${out:+,}\"${v//\"/\\\"}\""; done; echo "[$out]"; }
acme_dns() { local n=$1 t=$2; shift 2; _acme_post /dns "{\"name\":\"$n\",\"type\":\"$t\",\"values\":$(_acme_list "$@")}"; } # NAME A|AAAA|CAA [VALUE...]
acme_nx() { _acme_post /dns "{\"name\":\"$1\",\"nx\":true}"; }
acme_zone() { _acme_post /dns "{\"name\":\"$1\",\"zone\":true}"; }     # nca.test is there already
acme_negative_ttl() { _acme_post /flags "{\"negative_ttl\":$1}"; }
acme_caa() { _acme_post /rule "{\"domain\":\"$1\",\"kind\":\"caa\"}"; }
acme_ratelimit() { _acme_post /rule "{\"domain\":\"$1\",\"kind\":\"rateLimited\",\"retry_after\":${2:-null}}"; } # DOMAIN [SECONDS]
acme_clear() { _acme_post /rule "{\"domain\":\"$1\",\"kind\":\"none\"}"; }
acme_ari() { _acme_post /flags "{\"ari\":$([ "$1" = on ] && echo true || echo false)}"; }
acme_down() { _acme_post /flags '{"down":true}'; }
acme_up() { _acme_post /flags '{"down":false}'; }

# A machine is a container. These change how it sees the authority.
acme_point() { # MACHINE: its resolver is the gate. Before `nca init`: containers copy resolv.conf when made.
  docker exec "$1" sh -c "printf 'nameserver %s\n' '$ACME_GATE_IP' > /etc/resolv.conf"
}
acme_trust() { # MACHINE: the gate's root joins the machine's system store, and /etc/nca-acme-root.pem
  docker cp "$ACME_WORK/ca.pem" "$1:/usr/local/share/ca-certificates/nca-acme-check.crt" &&
    docker cp "$ACME_WORK/ca.pem" "$1:/etc/nca-acme-root.pem" &&
    docker exec "$1" update-ca-certificates >/dev/null 2>&1
}
acme_trust_caddy() { # MACHINE: the same inside the Caddy container of 1.2.5, which is restarted
  docker exec "$1" sh -c '
    c=$(docker ps --format "{{.Names}}" | grep -m1 -E "caddy|proxy$") || exit 1
    docker cp /etc/nca-acme-root.pem "$c:/tmp/root.pem" &&
    docker exec "$c" sh -c "cat /tmp/root.pem >> /etc/ssl/certs/ca-certificates.crt" &&
    docker restart -t 5 "$c" >/dev/null'
}
acme_close_port() { docker exec "$1" iptables -t raw -I PREROUTING -p tcp -s "$ACME_PEBBLE_IP" --dport "$2" -j DROP; } # MACHINE PORT
acme_open_port() { docker exec "$1" iptables -t raw -D PREROUTING -p tcp -s "$ACME_PEBBLE_IP" --dport "$2" -j DROP; }

acme_log() { # [--json]: accounts, orders, finalized orders and validations per domain
  curl -sf -m 10 "http://$ACME_GATE_IP:8055/log" > "$ACME_WORK/events.jsonl" || return 1
  docker logs -t "$ACME_PREFIX-pebble" > "$ACME_WORK/pebble.log" 2>&1
  python3 -I "$ACME_HERE/acmelog.py" "$ACME_WORK/events.jsonl" "$ACME_WORK/pebble.log" "$@"
}
