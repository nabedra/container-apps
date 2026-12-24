#!/usr/bin/env bash
# The smoke run of VCERT-001..004, COR-079..084 and FT-026..028 on 1.2.6: the fixtures come up with the product, every
# observation of the 1.2.6 copies finds its field, and every control build starts. It runs no record's check, so it is
# no attempt of one.
# minutes: 60
# judged: no
# build: cor079 docs/testing/1.2.6/daemon/helpers/COR-079/ingress-init-only.patch
# build: cor080 docs/testing/1.2.6/daemon/helpers/COR-080/internal-as-true.patch
# build: cor081 docs/testing/1.2.2-backlog/helpers/COR-081/every-allocated.patch
# build: cor082 docs/testing/1.2.2-backlog/helpers/COR-082/sigkill-at-once.patch
# build: cor083 docs/testing/1.2.6/daemon/helpers/COR-083/forward-client-xff.patch
# build: cor084 docs/testing/1.2.6/daemon/helpers/COR-084/control.patch
# build: ft026 docs/testing/1.2.6/daemon/helpers/FT-026/empty-config-without-voter.patch
# build: ft028 docs/testing/1.2.6/daemon/helpers/FT-028/no-upstream-failure-handling.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
product=$NCA_BIN
out=$RECORD_OUT/smoke
mkdir -p "$out"
started=$SECONDS
part() { printf '== %s (at %ss)\n' "$*" "$((SECONDS - started))"; }
"$product" --version
sudo apt-get install -y -q python3-cryptography >/dev/null
docker pull -q python:3.11-slim-bookworm >/dev/null
errs=$(mktemp -d)

part "FT-026: five machines (up.sh), the app, the outbound rule"
cluster nca-bl-smoke 172.31.252
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
if timeout 900 bash "$OLD/FT-026/up.sh" "$out/up.log"; then
    echo "OK     fixture: five machines of 1.2.6"
    port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
    docker tag python:3.11-slim-bookworm "$port/live/py:3.11" && docker push "$port/live/py:3.11" >"$out/push.log" 2>&1
    inside() { # the egress copies' test in the ingress's namespaces, on m4
        bash -c "ctr() { printf '%s-%s' \"\$LIVE_PREFIX\" \"\$1\"; }; m=m4; $(grep -m1 'nsenter -t' "$OLD/FT-026/egress.sh" | sed 's/^ *//')"
    }
    echo "       before the rule, from the ingress's namespaces: $(inside)"
    timeout 300 bash "$OLD/FT-026/egress.sh" start "$out" >"$out/egress-start.log" 2>&1
    if [ -s "$out/egress-tests.txt" ] && ! grep -qE 'exit=0|no-ingress-process' "$out/egress-tests.txt"; then
        echo "OK     COR-080/FT-026/FT-027: egress.sh: $(wc -l <"$out/egress-tests.txt") test lines, none succeeds"
    else
        echo "BROKEN COR-080/FT-026/FT-027: egress.sh"; tail -n 12 "$out/egress-start.log" "$out/egress-tests.txt"
    fi
    echo "       with the rule, from the ingress's namespaces: $(inside)"
    if timeout 400 python3 "$OLD/FT-026/setup.py" 1 >"$out/setup.log" 2>&1; then
        echo "OK     FT-026: the app is served"
    else
        echo "BROKEN FT-026: setup.py"; tail -n 8 "$out/setup.log"
    fi
    sleep 10
    timeout 900 python3 "$COMMON/../../SMOKEA-1/observe.py" "$OLD" "$LIVE" "$out/observe"
    timeout 300 bash "$OLD/FT-026/egress.sh" stop "$out" >"$out/egress-stop.log" 2>&1
    echo "       egress.sh stop: $(zcat "$out/caddy-m4.log.gz" | wc -l) lines of ingress and daemon journal from m4"
else
    echo "BROKEN fixture: up.sh"; tail -n 20 "$out/up.log"
fi
timeout 300 bash "$OLD/FT-026/up.sh" --clean >/dev/null 2>&1
[ "${1:-}" = main ] && { part end; exit 0; }  # the five machines and their observations alone
# `aws.sh fixtures`: the fixtures and observations alone, to look again after a fix of the check
if [ "${1:-}" != fixtures ]; then
part "control builds start"
cluster nca-bl-ctl 172.31.244
# start MACHINE NAME BINARY: a one-machine cluster of that build, its daemon and its ingress.
start() {
    local m=$LIVE_PREFIX-$1 name=$2 ip
    ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$m")
    docker cp "$3" "$m:/usr/local/bin/nca"
    # the output of setup holds the key: it is dropped
    if ! timeout 300 docker exec "$m" nca --json setup --name "c-$name" --advertise "$ip:7400" >/dev/null 2>"$errs/$name"; then
        echo "BROKEN control $name: nca setup: $(tail -n 2 "$errs/$name" | cut -c1-200)"; return
    fi
    for _ in $(seq 30); do
        code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://$ip:80/")
        [ "$code" != 000 ] && break
        sleep 2
    done
    units=$(docker exec "$m" systemctl list-units --plain --no-legend --state=running 'nca-ingress@*' | awk '{print $1}' | tr '\n' ' ')
    if [ "$code" != 000 ] && [ -n "$units" ]; then
        echo "OK     control $name: $(docker exec "$m" nca --version), port 80 answers $code, $units"
    else
        echo "BROKEN control $name: port 80 gives $code, units '$units'"
        docker exec "$m" journalctl -u nca --no-pager -o cat | tail -n 5 | cut -c1-200
    fi
}
for names in "cor079 cor080 cor081 cor082" "cor083 cor084 ft026 ft028"; do
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
    if ! "$HOME/nca123/bin/live" prepare >"$out/prepare-ctl.log" 2>&1; then echo "BROKEN live prepare"; tail -n 10 "$out/prepare-ctl.log"; break; fi
    n=1
    for name in $names; do
        bin=NCA_BIN_$name
        start "m$n" "$name" "${!bin}"
        n=$((n + 1))
    done
done
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi

part "the other enrollment copies"
prefixes=(cor079:172.31.244 cor082:172.31.253 cor083:172.31.244 cor080:172.31.253 ft027:172.31.244)
for p in "${prefixes[@]}"; do
    rec=${p%:*}
    dir=COR-${rec#cor}
    [ "$rec" = ft027 ] && dir=FT-027
    [ $((SECONDS - started)) -lt 2700 ] || { echo "       $dir enroll.sh: not reached"; continue; }
    cluster "nca-bl-$rec" "${p#*:}"
    if round "$out/enroll-$rec" "$product" "$OLD/$dir/enroll.sh" docker exec "$LIVE_PREFIX-m1" sh -c \
        'sleep 5; pgrep -f "nca ingress --numbe[r]" >/dev/null && echo ingress-running' >"$out/enroll-$rec.log" 2>&1 &&
        grep -q ingress-running "$out/enroll-$rec.log"; then
        echo "OK     $dir: enroll.sh, the ingress runs on m1: $(grep -a '^machines:' "$out/enroll-$rec/enroll.log" | cut -c1-200)"
    else
        echo "BROKEN $dir: enroll.sh"; tail -n 8 "$out/enroll-$rec.log"
    fi
done

[ "${1:-}" = fixtures ] && { part end; exit 0; }
part "VCERT: vcert.py --bootstrap-only (its own three machines)"
export LIVE_PREFIX=nca-vcert LIVE_SUBNET_PREFIX=172.31.240
if [ $((SECONDS - started)) -lt 2900 ]; then
    timeout 600 python3 "$LIVE/vcert.py" "$product" "$out/vcert" --bootstrap-only >"$out/vcert.log" 2>&1
    status=$?
    [ $status = 0 ] && echo "OK     VCERT: the copy of vcert.py brings its cluster up and serves" || { echo "BROKEN VCERT: vcert.py --bootstrap-only exit $status"; }
    grep -aiE 'fail|pass' "$out/vcert.log" | tail -n 8 | cut -c1-250
else
    echo "       not reached"
fi
part end
exit 0
