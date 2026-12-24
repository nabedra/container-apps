#!/usr/bin/env bash
# The cluster of the 1.2.5 checks: machine containers with systemd and Docker behind a firewall, the
# test website(s) on a second network (the platform's), `nca setup` and `nca join`. Needs FIX_PREFIX
# and FIX_SUBNET. Read README.md first. It records; it decides nothing.
#
#   cluster.sh up --binary F [--controllers 3] [--workers 1] [--token LABEL] [--scope S] [--workloads W]
#                 [--mode at_once|hold] [--ingress "mN mM"] [-- OPTIONS of nca setup]
#   cluster.sh machines N --binary F [--mode M]   networks, firewall, website, N bare machines, no setup
#   cluster.sh add                                one more bare machine
#   cluster.sh setup mN [--token LABEL] [--scope S] [--workloads W] [--web web2] [-- OPTIONS]
#   cluster.sh join mN [--peer m1] [--role worker] [--label K=V] [-- OPTIONS of nca join]
#   cluster.sh link LABEL [--scope S] [--workloads W] [--web web2]     a token and POST /v3/links
#   cluster.sh down                               remove everything with your prefix
#   cluster.sh env                                `eval` this: FIX_*, WEB, NCA_FIXTURE_IMAGE
#   cluster.sh endpoints | leader | ip mN | caller LABEL
#   cluster.sh mx mN CMD...  |  cli mN ARGS...    a command on a machine; `nca --json` on a machine
#   cluster.sh stop|kill|start mN                 the machine: clean stop, pulled plug, start again
#   cluster.sh daemon mN stop|start|restart|kill  its daemon (kill: kill -9 of the process)
#   cluster.sh isolate mN | rejoin mN             the machine loses its network, nothing is closed
#   cluster.sh cut mN mA... | uncut mN            mN and mA... drop each other's packets
#   cluster.sh hide mN PROGRAM | unhide mN PROGRAM     take a program (wg) away and put it back
#   cluster.sh residue mN                         units, data directories, containers, network objects
#   cluster.sh listening mN                       listening sockets (ss -lntu)
#   cluster.sh databases mN DIR                   copy /var/lib/nca/*.db* out
#   cluster.sh fw rules | cut WHO | restore WHO | delay MS|off | capture start NAME | capture stop |
#                 flows NAME                      the firewall (WHO: web, web2, or an address)
#   cluster.sh web start NAME | ctl NAME OP [k=v...] | log NAME      a website (web, web2)
#   cluster.sh load start LOAD [--netns mN] CMD... | load stop [LOAD...]   clients.py of the 1.2.4 fixture
set -euo pipefail

: "${FIX_PREFIX:?set FIX_PREFIX, the Docker name prefix of your cluster}"
: "${FIX_SUBNET:?set FIX_SUBNET, three octets such as 172.31.201}"
SHARED=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SHARED/../../../../../.." && pwd)
HERE=$ROOT/scripts/live # lib.sh takes the machine image's Dockerfile and lj.py from here
WORK=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX}
OUTNET_PREFIX=${FIX_OUT:-198.18.${FIX_SUBNET##*.}}
LOG=$WORK/fixture.log
KEY_FILE=$WORK/api_key
PKI=$WORK/pki
NET=$FIX_PREFIX-net
PLATFORM_NET=$FIX_PREFIX-out
FW=$FIX_PREFIX-fw
FW_IN=$FIX_SUBNET.2
FW_OUT=$OUTNET_PREFIX.2
REGISTRY=$FIX_SUBNET.29:5000
IMAGE=$REGISTRY/live/busybox:stable
declare -A WEB_IP=([web]=$OUTNET_PREFIX.10 [web2]=$OUTNET_PREFIX.11)
declare -A WEB_HOST=([web]=platform.test [web2]=platform2.test)

export LIVE_PREFIX=$FIX_PREFIX LIVE_SUBNET_PREFIX=$FIX_SUBNET
export LIVE_CPUS=${FIX_CPUS:-4} LIVE_MEMORY=${FIX_MEMORY:-4g}
export CLIENT_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-bookworm}
mkdir -p "$WORK"
# shellcheck source=scripts/live/lib.sh
source <(sed 's/\r$//' "$HERE/lib.sh")
LIVE_IMAGE=${LIVE_BASE_IMAGE:-nca-live-machine:1}
read -r -a LIVE_IMAGES <<<"$CADDY_IMAGE $RESOLVER_IMAGE ${FIX_IMAGES:-}"
# No name outside the cluster's network resolves but the platform's: `--dns 127.0.0.1` has no server.
LIVE_RUN_EXTRA="--add-host ${WEB_HOST[web]}:${WEB_IP[web]} --add-host ${WEB_HOST[web2]}:${WEB_IP[web2]} --dns 127.0.0.1"
ip_of() { echo "$FIX_SUBNET.$((10 + ${1#m}))"; }

die() { printf 'cluster.sh: %s\n' "$*" >&2; exit 1; }
quiet_wait() { [ -x "$HOME/nca127/bin/quiet" ] && "$HOME/nca127/bin/quiet" wait; return 0; }
START=$SECONDS
stage() { printf '%5ss %s\n' "$((SECONDS - START))" "$*"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
machines_all() { docker ps -a --format '{{.Names}}' | sed -n "s/^$FIX_PREFIX-\(m[0-9]*\)$/\1/p" | sort -V; }
map_machines() { mapfile -t MACHINES < <(machines_all); }
control() { echo "http://${WEB_IP[$1]}:8080"; }
webpy() { python3 -I "$SHARED/website.py" "$@"; }
# py SCRIPT ARGS: a Python snippet with the fixture's modules importable.
py() {
    local script=$1
    shift
    FIX_WORK=$WORK python3 -c "import sys; sys.path.insert(0, '$SHARED'); $script" "$@"
}

# ── networks, firewall, website ─────────────────────────────────────────────────────────────────

network() { # name subnet-prefix
    local other
    other=$(docker network ls -q | xargs docker network inspect \
        -f '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}' | grep -F " $2.0/24" | grep -v "^$1 " || true)
    [ -z "$other" ] || die "subnet $2.0/24 is taken by: $other"
    docker network inspect "$1" >/dev/null 2>&1 && return 0
    # No masquerade: the only way out of the cluster's network is the firewall. nat-unprotected: Docker
    # would otherwise drop, before the firewall sees them, packets to a container of another network.
    docker network create --subnet "$2.0/24" --gateway "$2.1" --label "nca.fixture=$FIX_PREFIX" \
        -o com.docker.network.bridge.enable_ip_masquerade=false \
        -o com.docker.network.bridge.gateway_mode_ipv4=nat-unprotected "$1" >>"$LOG"
}

fw_up() {
    docker ps --format '{{.Names}}' | grep -qx "$FW" && return 0
    mkdir -p "$WORK/cap"
    docker run -d --name "$FW" --hostname fw --privileged --network "$NET" --ip "$FW_IN" \
        --sysctl net.ipv4.ip_forward=1 -v /lib/modules:/lib/modules:ro -v "$WORK/cap:/cap" \
        "$LIVE_IMAGE" sleep infinity >>"$LOG"
    docker network connect --ip "$FW_OUT" "$PLATFORM_NET" "$FW"
    docker exec "$FW" modprobe sch_netem >>"$LOG" 2>&1 || true
    docker exec -i "$FW" nft -f - <<EOF
table inet fix {
    set platform { type ipv4_addr; elements = { ${WEB_IP[web]}, ${WEB_IP[web2]} } }
    set cut { type ipv4_addr; }
    chain forward {
        type filter hook forward priority 0; policy drop;
        ip saddr @cut counter drop comment "cut"
        ip daddr @cut counter drop comment "cut"
        ct state established,related accept
        ip saddr $FIX_SUBNET.0/24 ip daddr @platform tcp dport 443 counter accept comment "out to the platform"
        ip saddr $FIX_SUBNET.0/24 counter drop comment "blocked from inside"
        counter drop comment "blocked from outside"
    }
}
EOF
}

web_start() { # NAME [MODE]
    local name=$1 mode=${2:-at_once} ip host
    ip=${WEB_IP[$name]:-} host=${WEB_HOST[$name]:-}
    [ -n "$ip" ] || die "a website is web or web2"
    docker ps --format '{{.Names}}' | grep -qx "$FIX_PREFIX-$name" && return 0
    mkdir -p "$WORK/web/$name"
    docker run -d --name "$FIX_PREFIX-$name" --hostname "$name" --network "$PLATFORM_NET" --ip "$ip" \
        --user "$(id -u):$(id -g)" -v "$SHARED:/fix:ro" -v "$WORK/web/$name:/state" -v "$PKI:/pki:ro" \
        -e PYTHONDONTWRITEBYTECODE=1 "$CLIENT_IMAGE" python -u /fix/website.py serve --state /state \
        --certs /pki --url "https://$host/link" --mode "$mode" >>"$LOG"
    # The platform's host reaches the cluster's network only through the firewall.
    docker run --rm --net "container:$FIX_PREFIX-$name" --cap-add NET_ADMIN "$LIVE_IMAGE" \
        ip route add "$FIX_SUBNET.0/24" via "$FW_OUT"
    wait_until 30 "website $name" curl -fsS --noproxy '*' -d '{"op":"state"}' "$(control "$name")/" ||
        die "website $name did not start: $(docker logs "$FIX_PREFIX-$name" 2>&1 | tail -5)"
}

pki() {
    [ -f "$PKI/ca.crt" ] && return 0
    webpy pki "$PKI" --name "${WEB_HOST[web]}" --name "${WEB_HOST[web2]}" --name localhost \
        --ip "${WEB_IP[web]}" --ip "${WEB_IP[web2]}" --ip 127.0.0.1
    chmod 644 "$PKI/ca.crt"
}

# ── machines ────────────────────────────────────────────────────────────────────────────────────

registry_up() {
    docker ps --format '{{.Names}}' | grep -qx "$(ctr registry)" && return 0
    local port
    start_client
    docker run -d --name "$(ctr registry)" --network "$NET" --ip "${REGISTRY%:*}" -p 127.0.0.1::5000 \
        registry:2.8.3 >>"$LOG"
    port=$(docker port "$(ctr registry)" 5000/tcp)
    printf '%s\n' "$port/live/busybox:stable" >"$WORK/registry-push-ref"
    wait_until 30 "registry $port" curl -fsS --noproxy '*' "http://$port/v2/" || die "no registry"
    docker tag busybox:stable "$port/live/busybox:stable"
    docker push "$port/live/busybox:stable" >>"$LOG" 2>&1
    docker save -o "$WORK/images.tar" "${LIVE_IMAGES[@]}"
}

# One bare machine: Docker with the images, the platform's CA, the route through the firewall and the
# binary. Nothing of nca is installed.
machine_up() { # mN
    local m=$1 docker_config
    MACHINES=("$m")
    start_machines || die "machine $m did not start (see $LOG)"
    mx "$m" sh -c "cat >/etc/systemd/system/fix-route.service" <<EOF
[Unit]
Description=fixture: the default route goes through the firewall
Before=nca.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'ip route replace default via $FW_IN'
[Install]
WantedBy=multi-user.target
EOF
    docker_config=$(mx "$m" cat /etc/docker/daemon.json </dev/null |
        python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$REGISTRY")
    printf '%s\n' "$docker_config" | mx "$m" sh -ec 'cat >/etc/docker/daemon.json'
    docker cp "$PKI/ca.crt" "$(ctr "$m"):/usr/local/share/ca-certificates/fix-platform.crt"
    mx "$m" sh -ec 'systemctl daemon-reload; systemctl enable --quiet --now fix-route.service
        update-ca-certificates >/dev/null; mkdir -p /var/log/journal; journalctl --flush
        systemctl restart docker' </dev/null >>"$LOG" 2>&1
    wait_until 90 "inner Docker on $m" inner_docker_up "$m" || die "no Docker on $m"
    mx "$m" docker load <"$WORK/images.tar" >>"$LOG"
    mx "$m" docker pull "$IMAGE" </dev/null >>"$LOG" 2>&1
    docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca"
}

machines() { # N --binary F
    local n=$1 binary=${FIX_BINARY:-} mode=at_once
    shift
    while [ $# -gt 0 ]; do
        case $1 in
        --binary) binary=$2; shift 2 ;;
        --mode) mode=$2; shift 2 ;;
        *) die "unknown option $1" ;;
        esac
    done
    [ -x "$binary" ] || die "give --binary (a release build of the commit under test), got '$binary'"
    [ -z "$(docker ps -a --format '{{.Names}}' | grep "^$FIX_PREFIX-" || true)" ] ||
        die "$FIX_PREFIX-* exists: cluster.sh down first"
    local free
    free=$(df -BG --output=avail /mnt/c | tail -1 | tr -dc 0-9)
    [ "$free" -ge 35 ] || die "only $free GB free on C:"
    docker image inspect "$LIVE_IMAGE" "$CLIENT_IMAGE" registry:2.8.3 busybox:stable "${LIVE_IMAGES[@]}" >/dev/null
    quiet_wait
    umask 077
    local old
    old=$WORK/prev-$(date -u +%Y%m%dT%H%M%S.%NZ)
    for d in out web cap; do
        if [ -d "$WORK/$d" ]; then mkdir -p "$old"; mv "$WORK/$d" "$old/"; fi
    done
    mkdir -p "$WORK/out" "$WORK/web" "$WORK/cap"
    rm -f "$KEY_FILE" "$WORK"/api_key.* "$WORK"/setup-*.out
    : >"$LOG"
    install -m 755 "$binary" "$WORK/nca"
    sha256sum "$WORK/nca" | tee "$WORK/candidate.sha256"
    stage "networks $NET ($FIX_SUBNET.0/24) and $PLATFORM_NET ($OUTNET_PREFIX.0/24), firewall, website"
    pki
    network "$NET" "$FIX_SUBNET"
    network "$PLATFORM_NET" "$OUTNET_PREFIX"
    fw_up
    web_start web "$mode"
    stage "client and registry"
    registry_up
    local i
    for i in $(seq "$n"); do
        stage "machine m$i"
        machine_up "m$i"
    done
}

add() {
    quiet_wait
    map_machines
    local n=$((${#MACHINES[@]} + 1))
    while machines_all | grep -qx "m$n"; do n=$((n + 1)); done
    [ -f "$WORK/images.tar" ] || die "run machines or up first"
    machine_up "m$n"
    echo "m$n $(ip_of "m$n")"
}

# ── setup, join, link ───────────────────────────────────────────────────────────────────────────

token_for() { # website label scope workloads  -> the token on stdout
    py 'from website import Website
w = Website(sys.argv[1]); known = w.state()["links"]
if sys.argv[2] in known:
    print(open(sys.argv[5] + "/secrets/" + sys.argv[2] + ".token").read())
else:
    print(w.token(sys.argv[2], scope=sys.argv[3], workloads=sys.argv[4].split(",") if sys.argv[4] else None))' \
        "$(control "$1")" "$2" "$3" "$4" "$WORK/web/$1"
}

setup() { # mN [--token L] [--scope S] [--workloads W] [--web web] [-- options]
    local m=$1 label="" scope=admin workloads="" web=web token=() rc=0 out key begin
    shift
    while [ $# -gt 0 ]; do
        case $1 in
        --token) label=$2; shift 2 ;;
        --scope) scope=$2; shift 2 ;;
        --workloads) workloads=$2; shift 2 ;;
        --web) web=$2; shift 2 ;;
        --) shift; break ;;
        *) die "setup: unknown option $1 (options of nca setup go after --)" ;;
        esac
    done
    if [ -n "$label" ]; then
        web_start "$web"
        token=("$(token_for "$web" "$label" "$scope" "$workloads")")
    fi
    out=$WORK/setup-$m.out
    umask 077
    begin=$(date +%s.%N)
    MX_TIMEOUT=${MX_TIMEOUT:-180} mx "$m" nca setup "${token[@]}" "$@" </dev/null >"$out" 2>&1 || rc=$?
    printf 'nca setup on %s: exit %s after %.2f s (load %s); output:\n' "$m" "$rc" \
        "$(echo "$(date +%s.%N) - $begin" | bc)" "$(cut -d' ' -f1 /proc/loadavg)"
    redact <"$out"
    key=$(grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$out" | head -1 || true)
    if [ -n "$key" ]; then
        if [ "$m" = m1 ]; then printf '%s\n' "$key" >"$KEY_FILE"; else printf '%s\n' "$key" >"$KEY_FILE.$m"; fi
    fi
    return "$rc"
}

join() { # mN [--peer m1] [--role worker] [--label K=V] [-- options]
    local m=$1 peer=m1 role=worker labels=() token rc=0
    shift
    while [ $# -gt 0 ]; do
        case $1 in
        --peer) peer=$2; shift 2 ;;
        --role) role=$2; shift 2 ;;
        --label) labels+=(--label "$2"); shift 2 ;;
        --) shift; break ;;
        *) die "join: unknown option $1 (options of nca join go after --)" ;;
        esac
    done
    token=$(nca_on "$peer" machine invite --role "$role" "${labels[@]}" </dev/null |
        python3 "$HERE/lj.py" get value) || die "no join token from $peer (see $LOG)"
    printf '%s\n' "$token" | MX_TIMEOUT=240 mx "$m" nca join --peer "$(ip_of "$peer"):7400" --token-stdin \
        --advertise "$(ip_of "$m"):7400" "$@" 2>&1 | redact || rc=$?
    return "$rc"
}

link() { # LABEL [--scope S] [--workloads W] [--web web]
    local label=$1 scope=admin workloads="" web=web
    shift
    while [ $# -gt 0 ]; do
        case $1 in
        --scope) scope=$2; shift 2 ;;
        --workloads) workloads=$2; shift 2 ;;
        --web) web=$2; shift 2 ;;
        *) die "link: unknown option $1" ;;
        esac
    done
    web_start "$web"
    token_for "$web" "$label" "$scope" "$workloads" | (
        eval "$(env_lines)"
        py 'from clients import Direct
a = Direct.from_env().request("POST", "/v3/links", {"token": sys.stdin.read().strip()})
print("POST /v3/links ->", a["status"], a["body"])'
    )
}

all_active() { # machines controllers
    nca_on m1 machines |
        python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != int(sys.argv[1]) or any(m["state"] != "active" for m in i))' "$1" &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx "$2"
}

up() {
    local controllers=3 workers=1 binary=() mode=() label="" scope=admin workloads="" ingress=""
    while [ $# -gt 0 ]; do
        case $1 in
        --controllers) controllers=$2; shift 2 ;;
        --workers) workers=$2; shift 2 ;;
        --binary) binary=(--binary "$2"); shift 2 ;;
        --mode) mode=(--mode "$2"); shift 2 ;;
        --token) label=$2; shift 2 ;;
        --scope) scope=$2; shift 2 ;;
        --workloads) workloads=$2; shift 2 ;;
        --ingress) ingress=$2; shift 2 ;;
        --) shift; break ;;
        *) die "up: unknown option $1" ;;
        esac
    done
    local total=$((controllers + workers)) i role flags token_args=()
    [ -n "$ingress" ] || { [ "$workers" = 0 ] || ingress=m$((controllers + 1)); }
    machines "$total" "${binary[@]}" "${mode[@]}"
    if [ -n "$label" ]; then
        token_args=(--token "$label" --scope "$scope")
        [ -z "$workloads" ] || token_args+=(--workloads "$workloads")
    fi
    stage "nca setup on m1"
    setup m1 "${token_args[@]}" -- "$@" || die "nca setup failed"
    [ -s "$KEY_FILE" ] || die "nca setup printed no API key"
    for i in $(seq 2 "$total"); do
        role=worker
        [ "$i" -gt "$controllers" ] || role=controller
        flags=()
        [[ " $ingress " != *" m$i "* ]] || flags=(--ingress)
        stage "nca join on m$i ($role ${flags[*]})"
        join "m$i" --role "$role" -- "${flags[@]}" || die "join of m$i failed (see $LOG)"
    done
    wait_until 180 "all machines active" all_active "$total" "$controllers" || die "the cluster did not form (see $LOG)"
    printf 'CONTROLLERS=%s\nWORKERS=%s\n' "$controllers" "$workers" >"$WORK/config"
    endpoints | tee "$WORK/machines.tsv"
    stage "ready; $(uptime)"
}

down() {
    docker ps -aq --filter "name=^$FIX_PREFIX-" | xargs -r docker rm -f -v >/dev/null
    if [ -f "$WORK/registry-push-ref" ]; then
        docker image rm "$(cat "$WORK/registry-push-ref")" >/dev/null 2>&1 || true
    fi
    docker volume ls -q | grep "^$FIX_PREFIX-" | xargs -r docker volume rm >/dev/null || true
    docker network rm "$NET" "$PLATFORM_NET" >/dev/null 2>&1 || true
    rm -rf "$KEY_FILE" "$WORK"/api_key.* "$WORK"/setup-*.out "$PKI" "$WORK/nca" "$WORK/images.tar" "$WORK"/web/*/secrets
    local left
    left=$({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } |
        grep "^$FIX_PREFIX-" || true)
    [ -z "$left" ] || die "left behind: $left"
    printf 'removed every %s-* object; the logs stay in %s\n' "$FIX_PREFIX" "$WORK"
}

# ── looking at it ───────────────────────────────────────────────────────────────────────────────

# The first running machine that answers: m1 may be the one a check stopped.
asked() { # nca args
    local m
    for m in $(machines_all); do
        MX_TIMEOUT=20 nca_on "$m" "$@" </dev/null && return 0
    done
    die "no machine answers nca $*"
}

endpoints() {
    asked machines | python3 -c '
import json, sys
for m in sorted(json.load(sys.stdin)["items"], key=lambda m: m["id"]):
    ip = m["address"].rsplit(":", 1)[0]
    print("m%d" % (int(ip.rsplit(".", 1)[1]) - 10), m["id"], m["role"], m.get("raft_role") or "-",
          "ingress" if m.get("ingress") else "-", m.get("state"), ip, sep="\t")'
}

leader() {
    local id
    id=$(asked cluster status | python3 "$HERE/lj.py" get leader_id) || die "no leader"
    endpoints | awk -F'\t' -v id="$id" '$2 == id { print $1 "\t" $2 "\t" $7 }'
}

caller() { # LABEL [web]
    py 'from website import Website
peer = Website(sys.argv[1]).state()["links"][sys.argv[2]]["last_peer"]
print("m%d" % (int(peer.rsplit(".", 1)[1]) - 10) if peer else "none")' "$(control "${2:-web}")" "$1"
}

env_lines() {
    local controllers="" i n=3
    # shellcheck disable=SC1091
    [ ! -f "$WORK/config" ] || n=$(. "$WORK/config" && echo "$CONTROLLERS")
    for i in $(seq "$n"); do controllers+="$(ip_of "m$i") "; done
    cat <<EOF
export FIX_PREFIX=$FIX_PREFIX FIX_SUBNET=$FIX_SUBNET FIX_WORK=$WORK FIX_HELPERS=$SHARED
export FIX_CONTROLLERS='${controllers% }'
export FIX_PLATFORM='${WEB_IP[web]} ${WEB_IP[web2]}'
export WEB=$(control web) WEB2=$(control web2)
export NCA_FIXTURE_IMAGE=$IMAGE
EOF
}

residue() {
    mx "$1" bash -s <<'MACHINE'
echo "units: $(ls /etc/systemd/system/nca* /usr/lib/systemd/system/nca* /lib/systemd/system/nca* 2>/dev/null | sort -u | tr '\n' ' ')"
for p in /etc/nca /var/lib/nca /run/nca; do [ -e "$p" ] && echo "$p: $(find "$p" | wc -l) entries" || echo "$p: absent"; done
echo "unit nca: $(systemctl is-active nca) $(systemctl is-enabled nca 2>/dev/null)"
echo "containers: $(docker ps -a --format '{{.Names}}' | sort | tr '\n' ' ')"
echo "docker networks: $(docker network ls --format '{{.Name}}' | sort | tr '\n' ' ')"
echo "nft tables: $(nft list tables | tr '\n' ';')"
echo "links: $(ip -o link show | awk -F': ' '{print $2}' | sort | tr '\n' ' ')"
MACHINE
}

listening() { # protocol, address, process; the port of Docker's own resolver (127.0.0.11) is random
    mx "$1" ss -lntup </dev/null | awk 'NR > 1 {
        who = "-"; if (match($0, /"[^"]+"/)) who = substr($0, RSTART + 1, RLENGTH - 2)
        sub(/^127\.0\.0\.11:.*/, "127.0.0.11:*", $5); print $1, $5, who }' | sort
}

databases() {
    mkdir -p "$2"
    local f
    for f in $(mx "$1" sh -c 'ls /var/lib/nca/*.db*' </dev/null); do docker cp "$(ctr "$1"):$f" "$2/"; done
    ls -l "$2"
}

# ── faults on machines ──────────────────────────────────────────────────────────────────────────

machine_start() {
    docker start "$(ctr "$1")" >/dev/null
    wait_until 60 "systemd on $1" mx "$1" systemctl is-active --quiet multi-user.target || die "$1 did not boot"
    wait_until 120 "inner Docker on $1" inner_docker_up "$1" || die "no Docker on $1"
}

daemon_of() {
    case $2 in
    stop | start | restart) mx "$1" systemctl "$2" nca </dev/null ;;
    kill) mx "$1" sh -c 'p=$(systemctl show nca -P MainPID); [ "$p" != 0 ] && kill -9 "$p" && echo "killed $p"' </dev/null ;;
    *) die "daemon mN stop|start|restart|kill" ;;
    esac
}

isolate() {
    mx "$1" nft -f - <<'EOF'
table inet fix_isolate {
    chain in { type filter hook input priority -300; iifname "eth0" drop; }
    chain out { type filter hook output priority -300; oifname "eth0" drop; }
    chain through { type filter hook forward priority -300; iifname "eth0" drop; oifname "eth0" drop; }
}
EOF
}

cut_from() {
    local m=$1 others="" o
    shift
    [ $# -gt 0 ] || die "cut mN mA..."
    for o in "$@"; do others+="$(ip_of "$o"), "; done
    mx "$m" nft -f - <<EOF
table inet fix_cut {
    chain in { type filter hook input priority -300; ip saddr { ${others%, } } drop; }
    chain out { type filter hook output priority -300; ip daddr { ${others%, } } drop; }
}
EOF
}

hide() {
    mx "$1" sh -ec 'p=$(command -v "$0"); mv "$p" "/var/lib/nca-live/hidden-$0"; echo "$p" >"/var/lib/nca-live/where-$0"; echo "hid $p"' "$2" </dev/null
}
unhide() {
    mx "$1" sh -ec 'mv "/var/lib/nca-live/hidden-$0" "$(cat "/var/lib/nca-live/where-$0")"' "$2" </dev/null
}

# ── the firewall ────────────────────────────────────────────────────────────────────────────────

address_of() { echo "${WEB_IP[$1]:-$1}"; }

fw() {
    local action=$1
    shift
    case $action in
    rules) docker exec "$FW" nft list table inet fix ;;
    cut) docker exec "$FW" nft add element inet fix cut "{ $(address_of "$1") }" ;;
    restore) docker exec "$FW" nft delete element inet fix cut "{ $(address_of "$1") }" ;;
    delay) # each direction: netem on what the firewall sends to either side
        docker exec "$FW" sh -ec '
            for i in $(ip -o -4 addr show | awk "\$2 != \"lo\" { print \$2 }"); do
                if [ "$0" = off ]; then tc qdisc del dev "$i" root 2>/dev/null || true
                else tc qdisc replace dev "$i" root netem delay "$0"ms limit 100000; fi
                tc qdisc show dev "$i"
            done' "$1"
        ;;
    capture)
        if [ "$1" = start ]; then
            docker exec -d "$FW" tcpdump -i any -nn -U -Z root -w "/cap/$2.pcap" ip
            wait_until 20 "capture $2" docker exec "$FW" test -s "/cap/$2.pcap"
        else
            docker exec "$FW" pkill -INT tcpdump || true
            sleep 1
        fi
        ;;
    flows)
        docker exec "$FW" tcpdump -nn -tt -r "/cap/$1.pcap" 2>/dev/null >"$WORK/out/$1.packets.txt"
        eval "$(env_lines)"
        python3 -I "$SHARED/clients.py" flows "$WORK/out/$1.packets.txt"
        ;;
    *) die "fw rules|cut|restore|delay|capture|flows" ;;
    esac
}

web() {
    case $1 in
    start) pki; web_start "$2" "${3:-at_once}" ;;
    ctl) local name=$2; shift 2; webpy ctl "$(control "$name")" "$@" ;;
    log) cat "$WORK/web/$2/calls.jsonl" ;;
    *) die "web start|ctl|log NAME" ;;
    esac
}

load() { # the clients of the 1.2.4 fixture (docs/testing/1.2.4/daemon/helpers/shared/clients.py)
    local action=$1 old=$ROOT/docs/testing/1.2.4/daemon/helpers/shared
    shift
    case $action in
    start)
        local name=$1 network=(--network "$NET") key=()
        shift
        if [ "$1" = --netns ]; then network=(--network "container:$FIX_PREFIX-$2"); shift 2; fi
        quiet_wait
        docker rm -f "$FIX_PREFIX-load-$name" >/dev/null 2>&1 || true
        rm -f "$WORK/out/$name.jsonl" "$WORK/out/$name.jsonl.summary.json"
        [ ! -s "$KEY_FILE" ] || key=(-v "$KEY_FILE:/key:ro")
        docker run -d --name "$FIX_PREFIX-load-$name" "${network[@]}" --user "$(id -u):$(id -g)" \
            -v "$ROOT/sdk/python:/sdk:ro" -v "$old:/fix124:ro" -v "$WORK/out:/out" "${key[@]}" \
            -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -e "NCA_ENDPOINT=https://$(ip_of m1):7400" \
            -e "NCA_FIXTURE_IMAGE=$IMAGE" "$CLIENT_IMAGE" python -u /fix124/clients.py "$@" --out "/out/$name.jsonl" \
            >/dev/null
        ;;
    stop)
        local names=("$@") n
        [ ${#names[@]} -gt 0 ] || mapfile -t names < <(docker ps -a --format '{{.Names}}' | sed -n "s/^$FIX_PREFIX-load-//p")
        for n in "${names[@]}"; do docker kill -s TERM "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true; done
        for n in "${names[@]}"; do
            timeout 120 docker wait "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true
            printf '== %s\n' "$n"
            cat "$WORK/out/$n.jsonl.summary.json" 2>/dev/null || docker logs --tail 30 "$FIX_PREFIX-load-$n" 2>&1
            docker rm -f "$FIX_PREFIX-load-$n" >/dev/null 2>&1 || true
        done
        ;;
    *) die "load start|stop" ;;
    esac
}

command=${1:-}
[ $# -eq 0 ] || shift
case $command in
up) up "$@" </dev/null ;;
machines) machines "$@" </dev/null ;;
add) add </dev/null ;;
setup) setup "$@" ;;
join) join "$@" ;;
link) link "$@" ;;
down) down </dev/null ;;
env) env_lines ;;
endpoints) endpoints ;;
leader) leader ;;
ip) ip_of "$1" ;;
caller) caller "$@" ;;
mx) mx "$@" ;;
cli) nca_on "$@" </dev/null ;;
stop) docker stop -t 20 "$(ctr "$1")" >/dev/null ;;
kill) docker kill "$(ctr "$1")" >/dev/null ;;
start) machine_start "$1" ;;
daemon) daemon_of "$@" ;;
isolate) isolate "$1" ;;
rejoin) mx "$1" nft delete table inet fix_isolate </dev/null ;;
cut) cut_from "$@" ;;
uncut) mx "$1" nft delete table inet fix_cut </dev/null ;;
hide) hide "$@" ;;
unhide) unhide "$@" ;;
residue) residue "$1" ;;
listening) listening "$1" ;;
databases) databases "$@" ;;
fw) fw "$@" ;;
web) web "$@" ;;
load) load "$@" ;;
*) sed -n '2,37p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac
