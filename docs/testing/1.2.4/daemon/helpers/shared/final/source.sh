#!/usr/bin/env bash
# The release source of a test cluster: a container on the cluster network that serves a signed
# release directory over HTTPS with a certificate from a test CA. Needs FIX_PREFIX, FIX_SUBNET.
# NAME is `source` (default, FIX_SUBNET.40) or `other` (FIX_SUBNET.41, the "other host").
#
#   source.sh start [NAME]            start it (makes the CA and certificate the first time)
#   source.sh publish DIR [NAME]      serve a copy of DIR from the next request on
#   source.sh rate BYTES_PER_S [NAME] limit every answer body (2000000 = 2 MB/s); 0 for no limit
#   source.sh redirect URL|off [NAME] answer 302 to URL/<file>
#   source.sh stop [NAME]             stop the container (connections are refused)
#   source.sh resume [NAME]           start it again, same address and settings
#   source.sh url [NAME]              https://IP:8443
#   source.sh log [NAME]              path of the access log
#   source.sh trust CONTAINER         put the CA into that machine's system store
#   source.sh remove [NAME]           remove the container (its log stays)
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

ip_for() {
    case $1 in
    source) echo "$FIX_SUBNET.40" ;;
    other) echo "$FIX_SUBNET.41" ;;
    *) die "source name must be source or other" ;;
    esac
}
container() { echo "$FIX_PREFIX-$1"; }
state() { echo "$WORK/src/$1"; }

make_pki() {
    [ -f "$PKI/server.crt" ] && return 0
    (
        umask 077
        mkdir -p "$PKI"
        cd "$PKI"
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 \
            -subj "/CN=nca test source CA $FIX_PREFIX" -keyout ca.key -out ca.crt \
            -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=release source" \
            -keyout server.key -out server.csr 2>/dev/null
        printf '%s\n' "subjectAltName=IP:$FIX_SUBNET.40,IP:$FIX_SUBNET.41" "basicConstraints=critical,CA:FALSE" \
            "keyUsage=critical,digitalSignature" "extendedKeyUsage=serverAuth" >server.ext
        openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 30 \
            -extfile server.ext -out server.crt 2>/dev/null
        chmod 644 ca.crt server.crt
    )
}

# set_control NAME FILE VALUE (empty value removes the file); atomic for the server.
set_control() {
    local ctl
    ctl=$(state "$1")/ctl
    mkdir -p "$ctl"
    if [ -z "$3" ]; then
        rm -f "$ctl/$2"
    else
        printf '%s\n' "$3" >"$ctl/.$2.new"
        mv -f "$ctl/.$2.new" "$ctl/$2"
    fi
}

start() {
    local name=${1:-source} dir
    dir=$(state "$name")
    make_pki
    mkdir -p "$dir/ctl" "$dir/releases"
    : >>"$dir/access.log"
    docker network inspect "$NET" >/dev/null 2>&1 || die "network $NET does not exist: bring the cluster up first"
    docker run -d --init --name "$(container "$name")" --network "$NET" --ip "$(ip_for "$name")" \
        --cpus 1 --memory 512m --user "$(id -u):$(id -g)" -e PYTHONDONTWRITEBYTECODE=1 \
        -v "$dir:/state" -v "$PKI:/pki:ro" -v "$SHARED/../source_server.py:/server.py:ro" \
        "$PY_IMAGE" python -u /server.py >/dev/null
    local i
    for i in $(seq 50); do
        grep -q '"listening"' "$dir/access.log" && return 0
        sleep 0.2
    done
    docker logs "$(container "$name")" >&2
    die "the source did not start"
}

publish() {
    local release name=${2:-source} dir n
    release=$(realpath "$1")
    dir=$(state "$name")
    [ -f "$release/release.json" ] || [ -n "${FIX_PUBLISH_ANY:-}" ] || die "$release has no release.json"
    mkdir -p "$dir/releases"
    n=$(($(cat "$dir/published" 2>/dev/null || echo 0) + 1))
    echo "$n" >"$dir/published"
    mkdir "$dir/releases/$n-${release##*/}"
    cp "$release"/* "$dir/releases/$n-${release##*/}/"
    chmod 644 "$dir/releases/$n-${release##*/}"/*
    set_control "$name" serve "$n-${release##*/}"
    printf '{"t": %s, "phase": "published", "served": "%s", "from": "%s"}\n' \
        "$(date +%s.%3N)" "$n-${release##*/}" "$release" >>"$dir/access.log"
}

case ${1:-} in
start) start "${2:-source}" ;;
publish) publish "${2:?release directory}" "${3:-source}" ;;
rate) set_control "${3:-source}" rate "$([ "${2:?bytes per second}" = 0 ] || echo "$2")" ;;
redirect) set_control "${3:-source}" redirect "$([ "${2:?URL or off}" = off ] || echo "$2")" ;;
stop) docker stop -t 2 "$(container "${2:-source}")" >/dev/null ;;
resume) docker start "$(container "${2:-source}")" >/dev/null ;;
url) printf 'https://%s:8443\n' "$(ip_for "${2:-source}")" ;;
log) printf '%s/access.log\n' "$(state "${2:-source}")" ;;
trust)
    make_pki
    docker cp "$PKI/ca.crt" "${2:?container}:/usr/local/share/ca-certificates/nca-test-source.crt"
    docker exec "$2" update-ca-certificates >/dev/null 2>&1
    ;;
remove) docker rm -f "$(container "${2:-source}")" >/dev/null 2>&1 || true ;;
*) sed -n '2,17p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac
