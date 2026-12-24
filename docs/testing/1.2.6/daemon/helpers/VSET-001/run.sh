#!/usr/bin/env bash
# The 1.2.5 final/run.sh for 1.2.6 (docs/testing/1.2.6/READINGS.md, "Older records"): 1.2.6 has no `wg`
# program to miss, so (3) takes `nft` away. `residue` then has to call nft where the fixture put it.
# VSET-001, "Two commands build a cluster". Records what happens; decides nothing. EXPECTED.md holds
# what counts. This is the second check's run.sh, for the commit that ships: runner.sh calls it.
# Added: dockerconf, which only observes.
#   run.sh check   BINARY      the whole record on the build under test
#   run.sh control BINARY      (1) and (2) only, on the build of control.patch
# VSET_OUT: where the machines' journals go before the teardown.
# Docker prefix nca-s1, subnet 172.31.161 (FIX_PREFIX, FIX_SUBNET override). Removes what it made.
set -u -o pipefail
MODE=${1:?check or control} BINARY=${2:?the nca binary}
export FIX_PREFIX=${FIX_PREFIX:-nca-s1} FIX_SUBNET=${FIX_SUBNET:-172.31.161} PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE" && git rev-parse --show-toplevel)
S=$ROOT/docs/testing/1.2.5/daemon/helpers/shared
W=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX}
export FIX_WORK=$W
M1=$FIX_SUBNET.11 M2=$FIX_SUBNET.12 M3=$FIX_SUBNET.13
umask 077
mkdir -p "$W"
SEC=$W/vset-secrets
rm -rf "$SEC"; mkdir -p "$SEC"
TRANSCRIPT=$W/transcript-$MODE.txt
: >"$TRANSCRIPT"
exec > >(sed -uE 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g; s/nca_tok_[A-Za-z0-9_-]+/<bearer>/g' | tee "$TRANSCRIPT") 2>&1

fx() { bash "$S/cluster.sh" "$@"; }
now() { date +%s.%N; }
since() { python3 -c "import sys; print('%.2f' % (float(sys.argv[2]) - float(sys.argv[1])))" "$1" "$(now)"; }
obs() { printf 'OBS %s\n' "$*"; }
head_() { printf '\n======== %s  [%s, load %s]\n' "$*" "$(date -u +%H:%M:%SZ)" "$(cut -d' ' -f1-3 /proc/loadavg)"; }

# run mN CMD...: the command on a machine; OUT and RC, printed (the filter above replaces secrets).
run() {
    local m=$1 begin
    shift
    printf '[%s]$ %s\n' "$m" "$*"
    begin=$(now)
    OUT=$(MX_TIMEOUT=${MX_TIMEOUT:-180} fx mx "$m" "$@" </dev/null 2>&1)
    RC=$?
    TOOK=$(since "$begin")
    printf '%s\n' "$OUT"
    printf '[exit %s, %s s]\n' "$RC" "$TOOK"
}

wait_load() {
    local i
    for i in $(seq 60); do
        if awk '{ exit !($1 < 8) }' /proc/loadavg; then obs "load below 8 before the counted part: $(uptime)"; return 0; fi
        [ "$i" != 1 ] || echo "waiting for a 1-minute load below 8: $(uptime)"
        sleep 30
    done
    obs "load NOT below 8 after 30 minutes, running anyway: $(uptime)"
}

# What a failed command must not leave, and what else is compared.
residue() {
    fx mx "$1" bash -s <<'MACHINE'
echo "units: $(find /etc/systemd /usr/lib/systemd /lib/systemd /run/systemd -name 'nca*' 2>/dev/null | sort -u | tr '\n' ' ')"
for p in /etc/nca /var/lib/nca /run/nca; do [ -e "$p" ] && echo "$p: PRESENT $(find "$p" | wc -l) entries" || echo "$p: absent"; done
echo "containers: $(docker ps -a --format '{{.ID}}:{{.Names}}' | sort | tr '\n' ' ')"
echo "volumes: $(docker volume ls -q | sort | tr '\n' ' ')"
echo "docker networks: $(docker network ls --format '{{.Name}}' | sort | tr '\n' ' ')"
echo "nft tables: $("$(command -v nft || echo /var/lib/nca-live/hidden-nft)" list tables | sort | tr '\n' ';')"
echo "links: $(ip -o link show | awk -F': ' '{print $2}' | sed 's/@.*//' | sort | tr '\n' ' ')"
echo "files named nca: $( { find / -xdev -iname '*nca*' ! -path '/proc/*' ! -path '/var/lib/nca-live*' ! -path /usr/local/bin/nca; find /run -iname '*nca*'; } 2>/dev/null | sort -u | tr '\n' ' ')"
MACHINE
}

# Added for the commit that ships: its daemon writes a runtime, nca-runc, into Docker's configuration.
# Observed beside the record's "no unit, no data directory and no container"; part of no sentence.
# Docker goes on listing a runtime that left its file until Docker starts again.
dockerconf() {
    printf 'daemon.json: '
    fx mx "$1" cat /etc/docker/daemon.json </dev/null 2>/dev/null |
        python3 -c 'import json,sys; t=sys.stdin.read().strip(); print(json.dumps(json.loads(t), sort_keys=True) if t else "absent or empty")'
    printf 'runtimes Docker lists: '
    fx mx "$1" docker info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' </dev/null | tr ' ' '\n' | sed '/^$/d' | sort | tr '\n' ' '
    echo
}

# machine_on mN ADDRESS -> "id state address" of that address as mN's cluster lists it, and the count.
machine_at() {
    fx cli "$1" machines 2>/dev/null | python3 -c '
import json, sys
items = json.load(sys.stdin)["items"]
for m in items:
    if m["address"].rsplit(":", 1)[0] == sys.argv[1]:
        print(m["id"], m["state"], m["address"], len(items))' "$2"
}

join_token() { fx mx m1 nca machine invite </dev/null 2>"$SEC/invite.err" | tr -d '\r\n'; }

join_machine() { # mN token-file
    printf '[%s]$ nca join --peer %s:7400 --token-stdin   (token on stdin)\n' "$1" "$M1"
    local begin
    begin=$(now)
    OUT=$(MX_TIMEOUT=240 fx mx "$1" nca join --peer "$M1:7400" --token-stdin <"$2" 2>&1)
    RC=$?
    printf '%s\n[exit %s, %s s]\n' "$OUT" "$RC" "$(since "$begin")"
}

finish() {
    head_ "teardown"
    if [ -n "${VSET_OUT:-}" ]; then
        mkdir -p "$VSET_OUT/journals"
        for m in m1 m2 m3 m4 m5; do
            docker inspect "$FIX_PREFIX-$m" >/dev/null 2>&1 || continue
            timeout 60 docker exec "$FIX_PREFIX-$m" journalctl -u nca --no-pager -n 3000 2>&1 |
                sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' >"$VSET_OUT/journals/$MODE-$m.log"
        done
    fi
    fx down 2>&1 | tail -3
    rm -rf "$SEC"
    obs "left with prefix $FIX_PREFIX: containers [$(docker ps -a --format '{{.Names}}' | grep "^$FIX_PREFIX-" | tr '\n' ' ')] volumes [$(docker volume ls -q | grep "^$FIX_PREFIX-" | tr '\n' ' ')] networks [$(docker network ls --format '{{.Name}}' | grep "^$FIX_PREFIX-" | tr '\n' ' ')]"
    obs "end: $(date -u +%FT%TZ) $(uptime)"
    sleep 1
}

head_ "start ($MODE)"
obs "start: $(date -u +%FT%TZ) $(uptime)"
obs "clone commit $(git -C "$ROOT" rev-parse --short HEAD); product binary $(sha256sum "$BINARY" | cut -d' ' -f1)"
obs "nca version: $("$BINARY" version 2>&1)"
trap finish EXIT
fx down >/dev/null 2>&1 || true
fx machines 3 --binary "$BINARY" || { obs "HARNESS: the fixture did not come up"; exit 1; }
eval "$(fx env)"

fx mx m1 sh -c 'hostname vset-first && echo vset-first >/etc/hostname' </dev/null
for m in m1 m2 m3; do
    head_ "before anything, $m"
    residue "$m"
    dockerconf "$m" | tee "$SEC/dc.clean-$m"
done

# ── (1) ──────────────────────────────────────────────────────────────────────
head_ "(1) nca setup with no option on m1"
run m1 hostname
NAME=$OUT
run m1 ip -4 route get 192.0.2.1
SRC=$(printf '%s\n' "$OUT" | grep -oE 'src [0-9.]+' | cut -d' ' -f2)
obs "host name [$NAME]; source address of the default route [$SRC]"
run m1 ip -4 -o addr show
wait_load
echo "[m1]$ nca setup"
begin=$(now)
fx setup m1
RC=$?
TOOK=$(since "$begin")
obs "(1a) nca setup exit $RC after $TOOK s (host wall clock, the fixture's wrapper included)"
obs "(extra) occurrences of an admin key in the whole output of nca setup: $(grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$W/setup-m1.out" | wc -l)"
run m1 nca cluster status
CS=$OUT
obs "(1b) cluster status name line: $(printf '%s\n' "$OUT" | grep -iE '^ *name\b' | tr -s ' ')"
obs "(1c) lines of cluster status holding the address $SRC: $(printf '%s\n' "$OUT" | grep -cF "$SRC")"
run m1 nca --json cluster status
obs "(1c) keys of GET /v3/cluster/status: $(printf '%s' "$OUT" | python3 -c 'import json,sys; print(sorted(json.load(sys.stdin)))')"
run m1 nca machines
run m1 nca status
# This machine's ID as its own daemon says it, to tell whose address the line of cluster status is.
ID1=$(printf '%s\n' "$OUT" | awk '$1 == "machine" { print $2; exit }')
obs "(1c) this machine (m1) is machine [$ID1] by nca status; lines of nca cluster status (output for a person) holding '$ID1 at $SRC:7400': $(printf '%s\n' "$CS" | grep -cF -- "${ID1:-NO-ID} at $SRC:7400")"
obs "(1c) the line: $(printf '%s\n' "$CS" | grep -F "$SRC" | tr -s ' ')"
run m1 sh -c 'systemctl is-active nca; systemctl is-enabled nca'
echo "-- (extra) Docker's configuration on m1 after nca setup"
dockerconf m1

head_ "(1d) the admin key from another machine (m4)"
fx add 2>&1 | tail -2
echo "[m4]$ nca context add remote --endpoint $M1:7400 --api-key-stdin   (printed key on stdin)"
OUT=$(fx mx m4 nca context add remote --endpoint "$M1:7400" --api-key-stdin <"$W/api_key" 2>&1); RC=$?
printf '%s\n[exit %s]\n' "$OUT" "$RC"
run m4 nca --context remote cluster status
obs "(1d) with the printed key, from m4: exit $RC"
run m4 nca --context remote machines
python3 - "$W/api_key" "$SEC/wrong_key" <<'PY'
import sys
key = open(sys.argv[1]).read().strip()
head, secret = key.rsplit(".", 1)
i = len(secret) // 2
secret = secret[:i] + ("A" if secret[i] != "A" else "B") + secret[i + 1:]
open(sys.argv[2], "w").write(head + "." + secret + "\n")
PY
echo "[m4]$ nca context add wrong ... (the key with one character changed)"
OUT=$(fx mx m4 nca context add wrong --endpoint "$M1:7400" --api-key-stdin <"$SEC/wrong_key" 2>&1); RC=$?
printf '%s\n[exit %s]\n' "$OUT" "$RC"
if [ "$RC" = 0 ]; then
    run m4 nca --context wrong cluster status
fi
obs "(1d) changed key: exit $RC"

# ── (2) ──────────────────────────────────────────────────────────────────────
head_ "(2) invite and join m2, m3"
for m in m2 m3; do
    echo "-- $m before its join (no nca command has run on it)"
    residue "$m" | head -4
    tok=$SEC/join-$m
    echo "[m1]$ nca machine invite"
    join_token >"$tok"
    obs "invite for $m: $(wc -c <"$tok") bytes, starts $(cut -c1-5 "$tok")"
    join_machine "$m" "$tok"
    obs "(2a) nca join on $m exit $RC"
    run "$m" sh -c 'systemctl is-active nca; systemctl is-enabled nca'
done
for i in $(seq 40); do
    n=$(fx cli m1 machines 2>/dev/null | python3 -c 'import json,sys; print(sum(m["state"]=="active" for m in json.load(sys.stdin)["items"]))')
    [ "$n" = 3 ] && break
    sleep 3
done
run m1 nca machines

head_ "(2b) deploy with scale=3"
python3 - "$S" "$SEC/web.json" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1])
from clients import app, deploy
open(sys.argv[2], "w").write(json.dumps(deploy(app("web", scale=3))))
PY
cat "$SEC/web.json"; echo
docker cp "$SEC/web.json" "$FIX_PREFIX-m1:/root/web.json"
run m1 nca deploy -f /root/web.json --wait 120s
obs "(2b) nca deploy exit $RC"
run m1 nca apps
APP_ID=$(fx cli m1 apps 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["items"][0]["id"])')
obs "app id $APP_ID"
run m1 nca app pods "$APP_ID"
fx cli m1 app pods "$APP_ID" 2>/dev/null >"$SEC/pods.json"
fx cli m1 machines 2>/dev/null >"$SEC/machines.json"
python3 - "$SEC/pods.json" "$SEC/machines.json" <<'PY'
import json, sys
pods = json.load(open(sys.argv[1]))["items"]
machines = {m["id"]: m["address"] for m in json.load(open(sys.argv[2]))["items"]}
ready = sorted(machines.get(p["machine_id"], p["machine_id"]) for p in pods if p.get("ready"))
print("OBS (2b) %d pods, %d ready, ready pods on %d different machines: %s; machines: %d"
      % (len(pods), len(ready), len(set(ready)), ready, len(machines)))
PY

if [ "$MODE" = control ]; then
    for m in m2 m3; do head_ "after, $m"; residue "$m" | head -5; done
    exit 0
fi

# ── (4) ──────────────────────────────────────────────────────────────────────
head_ "(4) nca uninstall on m2, then nca setup"
read -r ID_BEFORE STATE_BEFORE ADDR COUNT_BEFORE <<<"$(machine_at m1 "$M2")"
obs "m2 before: id $ID_BEFORE state $STATE_BEFORE address $ADDR, $COUNT_BEFORE machines"
run m2 nca status
containers_m2() { fx mx m2 sh -c 'docker ps -a -q --no-trunc | xargs -r docker inspect -f "{{.Id}} {{.State.StartedAt}} {{.State.Status}} {{.Name}}"' </dev/null | sort; }
containers_m2 >"$SEC/c.before"; cat "$SEC/c.before"
run m2 nca uninstall
obs "nca uninstall on m2 exit $RC"
echo "-- between the two commands"
residue m2
containers_m2 >"$SEC/c.between"; cat "$SEC/c.between"
begin=$(now)
for i in $(seq 90); do
    read -r _ st _ _ <<<"$(machine_at m1 "$M2")"
    [ "${st:-}" != active ] && break
    sleep 2
done
obs "m1 shows m2 as [$st] $(since "$begin") s after the uninstall returned"
wait_load
T0=$(now)
run m2 nca setup
obs "(4a) nca setup on m2 exit $RC after $TOOK s"
ST=none
for i in $(seq 120); do
    read -r ID_AFTER ST _ COUNT_AFTER <<<"$(machine_at m1 "$M2")"
    [ "$ST" = active ] && break
    sleep 1
done
obs "(4a) m1 shows m2 as [$ST] $(since "$T0") s after the start of nca setup"
obs "(4b) m2 id before $ID_BEFORE after $ID_AFTER; machines before $COUNT_BEFORE after $COUNT_AFTER"
run m1 nca machines
run m2 nca status
containers_m2 >"$SEC/c.after"; cat "$SEC/c.after"
obs "(4c) containers of m2, before against between: $(diff <(cat "$SEC/c.before") "$SEC/c.between" >/dev/null && echo equal || echo DIFFERENT); before against after: $(diff "$SEC/c.before" "$SEC/c.after" >/dev/null && echo equal || echo DIFFERENT)"
run m1 nca app pods "$APP_ID"

# ── (5), first half: the backup, while the cluster is as deployed ────────────
head_ "(5) backup and restore authority on m1"
run m1 nca cluster backup --out /root/vset.db
run m1 nca cluster restore-authority --out /root/vset.authority
SHA=$(printf '%s\n' "$OUT" | grep -oE '[0-9a-f]{64}' | head -1)
obs "restore authority SHA-256 $SHA"

# ── (3) ──────────────────────────────────────────────────────────────────────
head_ "(3) m3: nca uninstall --purge, then nca join with a used token, then nca setup without nft"
run m3 nca uninstall --purge
obs "nca uninstall --purge exit $RC"
residue m3 | tee "$SEC/r0"
dockerconf m3 | tee "$SEC/dc0"
obs "(extra) m3 after nca uninstall --purge, daemon.json against before anything: $([ "$(head -1 "$SEC/dc.clean-m3")" = "$(head -1 "$SEC/dc0")" ] && echo equal || echo DIFFERENT)"
echo "[m3]$ the token m2 joined with"
join_machine m3 "$SEC/join-m2"
obs "(3a) nca join with a used token: exit $RC, message: $OUT"
residue m3 | tee "$SEC/r1"
obs "(3c) after the join: $(diff "$SEC/r0" "$SEC/r1" >/dev/null && echo "nothing differs from before" || { echo DIFFERENT; diff "$SEC/r0" "$SEC/r1"; })"
dockerconf m3 | tee "$SEC/dc1"
obs "(extra) after the join, daemon.json against before: $([ "$(head -1 "$SEC/dc0")" = "$(head -1 "$SEC/dc1")" ] && echo equal || echo DIFFERENT)"
run m1 nca machines
fx hide m3 nft
run m3 sh -c 'command -v nft || echo "nft is not on the PATH"'
run m3 nca setup
obs "(3b) nca setup without nft: exit $RC, message: $OUT"
residue m3 | tee "$SEC/r2"
obs "(3c) after the setup: $(diff "$SEC/r0" "$SEC/r2" >/dev/null && echo "nothing differs from before" || { echo DIFFERENT; diff "$SEC/r0" "$SEC/r2"; })"
dockerconf m3 | tee "$SEC/dc2"
obs "(extra) after the setup, daemon.json against before: $([ "$(head -1 "$SEC/dc0")" = "$(head -1 "$SEC/dc2")" ] && echo equal || echo DIFFERENT)"
fx unhide m3 nft

head_ "(extra) --name and --advertise on m3"
run m3 ip addr add "$FIX_SUBNET.113/24" dev eth0
run m3 nca setup --name vset-override --advertise "$FIX_SUBNET.113:7400"
obs "(extra) exit $RC"
run m3 nca cluster status
run m3 nca machines
run m3 nca uninstall --purge
run m3 ip addr del "$FIX_SUBNET.113/24" dev eth0

# ── (5) and (6) on a clean machine ───────────────────────────────────────────
head_ "(6) the old names, on m5 (clean) and m1"
fx add 2>&1 | tail -2
residue m5 | tee "$SEC/m5.r0"
for m in m5 m1; do
    for cmd in "install" "init" "init --name x" "install --help" "help install" "help init"; do
        run "$m" nca $cmd
        obs "(6a) [$m] nca $cmd: exit $RC: $(printf '%s\n' "$OUT" | grep -m1 -i error)"
    done
done
run m5 nca --help
printf '%s\n' "$OUT" >"$SEC/help.txt"
obs "(6b) lines of nca --help holding install or init:"
grep -niE 'install|init' "$SEC/help.txt" | sed 's/^/OBS (6b)     /'
obs "(6b) occurrences of 'nca install' or 'nca init' in nca --help: $(grep -ciE 'nca (install|init)' "$SEC/help.txt")"
obs "(6b) command names listed: $(sed -n '/^Commands:/,/^Options:/p' "$SEC/help.txt" | awk '/^  [a-z]/ {print $1}' | tr '\n' ' ')"
for cmd in setup join uninstall status; do run m5 nca "$cmd" --help; done
strings -n 4 "$BINARY" >"$SEC/strings.txt"
obs "(6c) strings: $(wc -l <"$SEC/strings.txt") lines; matches of 'nca (install|init)' not followed by a letter or '-': $(grep -oE 'nca (install|init)([^A-Za-z-]|$)' "$SEC/strings.txt" | wc -l); matches of the bare pattern: $(grep -oE 'nca (install|init)' "$SEC/strings.txt" | wc -l)"
grep -oE '.{0,80}nca (install|init).{0,60}' "$SEC/strings.txt" | sed 's/^/OBS (6c) match: /'
obs "(6c) other forms: 'nca-install|nca-init|nca_init' $(grep -cE 'nca[-_](install|init)' "$SEC/strings.txt") lines"
grep -E 'nca[-_](install|init)' "$SEC/strings.txt" | cut -c1-200 | head -10 | sed 's/^/OBS (6c) other: /'

head_ "(5) restore on m5"
(cd "$SEC" && docker cp "$FIX_PREFIX-m1:/root/vset.db" . && docker cp "$FIX_PREFIX-m1:/root/vset.authority" .)
docker cp "$SEC/vset.db" "$FIX_PREFIX-m5:/root/vset.db"
docker cp "$SEC/vset.authority" "$FIX_PREFIX-m5:/root/vset.authority"
fx mx m5 sh -c 'chmod 600 /root/vset.db /root/vset.authority; chown root:root /root/vset.db /root/vset.authority' </dev/null
echo "-- (extra) first with a wrong SHA-256: the daemon is installed, then the restore is refused"
residue m5 >"$SEC/m5.r1"
dockerconf m5 | tee "$SEC/m5.dc1"
run m5 nca setup --restore /root/vset.db --restore-authority /root/vset.authority --restore-authority-sha256 "$(printf '0%.0s' $(seq 64))"
obs "(extra) wrong SHA-256: exit $RC, message: $OUT"
residue m5 | tee "$SEC/m5.r2"
obs "(extra) after it: $(diff "$SEC/m5.r1" "$SEC/m5.r2" >/dev/null && echo "nothing differs from before" || { echo DIFFERENT; diff "$SEC/m5.r1" "$SEC/m5.r2"; })"
dockerconf m5 | tee "$SEC/m5.dc2"
obs "(extra) after it, daemon.json against before: $([ "$(head -1 "$SEC/m5.dc1")" = "$(head -1 "$SEC/m5.dc2")" ] && echo equal || echo DIFFERENT)"
echo "[m5]$ nca setup --restore /root/vset.db --restore-authority /root/vset.authority --restore-authority-sha256 $SHA"
begin=$(now)
OUT=$(MX_TIMEOUT=240 fx mx m5 nca setup --restore /root/vset.db --restore-authority /root/vset.authority --restore-authority-sha256 "$SHA" </dev/null 2>&1); RC=$?
printf '%s\n[exit %s, %s s]\n' "$OUT" "$RC" "$(since "$begin")"
obs "(5) restore exit $RC"
run m5 nca apps
obs "(5) apps on m5 with id $APP_ID: $(printf '%s\n' "$OUT" | grep -c -- "$APP_ID") line(s)"
run m5 nca cluster status
exit 0
