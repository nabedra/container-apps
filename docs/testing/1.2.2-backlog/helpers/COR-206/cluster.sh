#!/usr/bin/env bash
# COR-206 cluster: 3 Docker machines (m1, m2, m3), all three controllers and voters, m1 and m2 ingress; the fixture registry, and a
# second registry on <subnet>.28:5000 that refuses anonymous requests (htpasswd, a random password kept outside the repository).
#
#   LIVE_PREFIX=... LIVE_SUBNET_PREFIX=172.31.N LIVE_CLONE=tNN [NCA_BIN=binary] bash cluster.sh up LOG_FILE | down
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO" || exit 2
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)
AUTH=$LIVE_SUBNET_PREFIX.28:5000

three_active() {
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 3 or any(m["state"] != "active" for m in items))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}

auth_registry() {
    local port ref n repo config
    mkdir -p "$WORK/auth"
    python3 - "$WORK/auth" <<'PY' || return 1
import ctypes, ctypes.util, os, secrets, sys
d = sys.argv[1]
lib = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
lib.crypt.restype = ctypes.c_char_p
abc = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
salt = "$2b$05$" + "".join(secrets.choice(abc) for _ in range(21)) + "."
password = "".join(secrets.choice(abc[2:]) for _ in range(32))
hashed = lib.crypt(password.encode(), salt.encode())
if not hashed or not hashed.startswith(b"$2"):
    raise SystemExit("the C library has no bcrypt")
for name, text in (("password", password), ("htpasswd", "c206user:" + hashed.decode() + "\n")):
    fd = os.open(os.path.join(d, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, text.encode())
    os.close(fd)
PY
    docker run -d --name "$(ctr authreg)" --network "$LIVE_NET" --ip "${AUTH%:*}" -p 127.0.0.1::5000 \
        -v "$WORK/auth/htpasswd:/auth/htpasswd:ro" -e REGISTRY_AUTH=htpasswd -e REGISTRY_AUTH_HTPASSWD_REALM=c206 \
        -e REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd registry:2.8.3 >>"$LOG" || return 1
    port=$(docker port "$(ctr authreg)" 5000/tcp)
    wait_until 40 "auth registry answers 401" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' http://$port/v2/)\" = 401 ]" || return 1
    echo "auth registry: anonymous GET /v2/ answers $(curl -s -o /dev/null -w '%{http_code}' "http://$port/v2/")"
    config=$WORK/auth/dockercfg
    mkdir -p "$config"
    DOCKER_CONFIG=$config docker login "$port" -u c206user --password-stdin <"$WORK/auth/password" >>"$LOG" 2>&1 || return 1
    for n in v0 v1; do
        for repo in "$port/live/priv:$n" "$(docker port "$(ctr registry)" 5000/tcp)/live/c206:$n"; do
            printf 'FROM busybox:stable\nRUN echo "%s %s" > /c206-layer\n' "${repo#*/}" "$LIVE_PREFIX" |
                docker build -q -t "$repo" - >>"$LOG" 2>&1 || return 1
            DOCKER_CONFIG=$config docker push "$repo" >>"$LOG" 2>&1 || return 1
            docker image rm "$repo" >>"$LOG" 2>&1
        done
    done
    rm -rf "$config"
}

case ${1:-} in
down)
    docker rm -fv "$(ctr authreg)" >/dev/null 2>&1
    docker rm -fv "$(ctr registry)" >/dev/null 2>&1
    clean
    rm -rf "$LIVE_WORK"
    ;;
up)
    OUTLOG="$(realpath -m "${2:?usage: cluster.sh up LOG_FILE}")"
    echo "commit $(git rev-parse HEAD); binary sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}; load $(cut -d' ' -f1-3 /proc/loadavg)" >"$OUTLOG"
    prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
    install -m 700 "$NCA_BIN" "$WORK/nca"
    for machine in "${MACHINES[@]}"; do
        conf=$(mx "$machine" cat /etc/docker/daemon.json |
            python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"] = c.get("insecure-registries", []) + [sys.argv[1]]; print(json.dumps(c))' "$AUTH")
        printf '%s\n' "$conf" | mx "$machine" sh -ec 'cat > /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine" || exit 2
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
        mx "$machine" nca install >>"$LOG"
        wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
    done
    auth_registry >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
    (umask 077; nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE")
    join_machine m2 m1 controller --ingress
    join_machine m3 m2 controller
    wait_until 120 "three active machines, three voters" three_active || { echo "enrolment failed" >>"$OUTLOG"; exit 2; }
    echo "cluster up: ${MACHINES[*]}, 3 controllers; load $(cut -d' ' -f1-3 /proc/loadavg)" >>"$OUTLOG"
    ;;
*)
    echo "usage: cluster.sh up LOG_FILE | down" >&2
    exit 2
    ;;
esac
