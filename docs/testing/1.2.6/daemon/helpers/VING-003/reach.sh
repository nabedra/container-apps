# Sourced by run.sh (and by the probe that proves it). Needs $REACH (reach/main.go, built), $FIX_PREFIX and mx().
# Succeeds when the authority answers inside the Caddy container of MACHINE; else says why on stderr.
# (busybox wget there does not verify the fixture's certificate although Caddy does, so it is not asked.)
caddy_reaches() { # MACHINE
    local why
    docker cp "$REACH" "$FIX_PREFIX-$1:/usr/local/bin/nca-check-reach" &&
        mx "$1" docker cp /usr/local/bin/nca-check-reach nca-caddy:/nca-check-reach || return 1
    why=$(mx "$1" docker exec nca-caddy /nca-check-reach https://acme-v02.api.letsencrypt.org/directory 2>&1) && return 0
    echo "Caddy on $1: $why" | tr '\n' ' ' | cut -c1-500 >&2
    return 1
}
