#!/usr/bin/env bash
# COR-004 second attempt: one missing host item, checked on one host (a GitHub-hosted runner, or for the
# Docker cases and wg a disposable machine container). Run as root with `nca` in PATH.
#
#   case.sh ITEM OUTDIR
#   ITEM: wireguard | br_netfilter | nf_tables | docker_stopped | docker_api | wg_missing
#   MODE (env): product (default) or control; the control must fail the checks (the script exits 1 as the product
#   would on a failure; the workflow turns that around for the control).
#
# The three kernel items unload a module and block it with /etc/modprobe.d. That is allowed only on a disposable
# GitHub-hosted runner: the script refuses to do it anywhere else (the kernel of a laptop or of WSL is shared).
# `nca init` writes the admin API key on stdout: it goes into `wc -c`, never into a file or a log.
set -u
export LC_ALL=C
ITEM=${1:?item}; OUT=${2:?outdir}; MODE=${MODE:-product}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$OUT"; : > "$OUT/results.txt"; : > "$OUT/case.log"
FAILS=0
BLOCK=/etc/modprobe.d/cor004-block.conf
PROXY_SOCK=/run/apiproxy.sock
REAL_SOCK=/var/run/docker.sock
UNIT=/etc/systemd/system/nca.service
PROBE_LINK=cor004probe

log() { printf '[%s load %s] %s\n' "$(date +%T)" "$(cut -d' ' -f1-3 /proc/loadavg)" "$*" | tee -a "$OUT/case.log"; }
expect() { # expect NAME STATUS DETAIL: status 0 is a pass
  if [ "$2" = 0 ]; then echo "CHECK PASS $1: $3" | tee -a "$OUT/results.txt" "$OUT/case.log"
  else echo "CHECK FAIL $1: $3" | tee -a "$OUT/results.txt" "$OUT/case.log"; FAILS=$((FAILS + 1)); fi
}

case $ITEM in
  wireguard) KIND=kernel; MOD=wireguard; PAT='WireGuard' ;;
  br_netfilter) KIND=kernel; MOD=br_netfilter; PAT='br_netfilter is not available' ;;
  nf_tables) KIND=kernel; MOD=nf_tables; PAT='nftables has no inet family' ;;
  docker_stopped) KIND=docker; PAT='Docker Engine is not reachable' ;;
  docker_api) KIND=docker; PAT='reports API 1\.24' ;;
  wg_missing) KIND=program; PAT='the program wg is missing' ;;
  *) echo "unknown item $ITEM" >&2; exit 2 ;;
esac
if [ "$KIND" = kernel ] && { [ "${GITHUB_ACTIONS:-}" != true ] || [ "${RUNNER_ENVIRONMENT:-}" != github-hosted ]; }; then
  echo "refusing to unload or block a kernel module outside a GitHub-hosted runner" >&2; exit 2
fi
ADV=${ADV:-$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p'):7400}

# ---------------------------------------------------------------- the item: break, restore, premise
docker_up() { timeout 10 docker info >/dev/null 2>&1; }
wait_docker() { for _ in $(seq 60); do docker_up && return 0; sleep 1; done; return 1; }
wait_socket() { for _ in $(seq 60); do [ -S /run/nca/nca.sock ] && timeout 10 nca status --json >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
wg_probe() { ip link del "$PROBE_LINK" 2>/dev/null; ip link add dev "$PROBE_LINK" type wireguard 2>"$OUT/premise.err"; local rc=$?; ip link del "$PROBE_LINK" 2>/dev/null; return $rc; }
nft_probe() { printf 'table inet cor004_check { chain forward { type filter hook forward priority 0; }; }\n' | nft --check -f - 2>"$OUT/premise.err"; }
br_probe() { [ -e /proc/sys/net/bridge/bridge-nf-call-iptables ] || modprobe br_netfilter 2>>"$OUT/premise.err"; [ -e /proc/sys/net/bridge/bridge-nf-call-iptables ]; }
present() { # the item is there (0) or not (1)
  case $ITEM in
    wireguard) wg_probe ;; br_netfilter) br_probe ;; nf_tables) nft_probe ;;
    docker_stopped) docker_up ;;
    docker_api) # what the socket named in the nca config reports: API 1.42 or newer
      local sock v
      sock=$(sed -n 's/.*"docker_socket": *"\([^"]*\)".*/\1/p' /etc/nca/config.json 2>/dev/null); sock=${sock:-$REAL_SOCK}
      v=$(curl -s --unix-socket "$sock" -i http://localhost/_ping | sed -n 's/^[Aa]pi-[Vv]ersion: *//p' | tr -d '\r')
      echo "socket $sock reports Api-Version $v" > "$OUT/premise.err"; [ "${v#1.}" -ge 42 ] 2>/dev/null ;;
    wg_missing) command -v wg >/dev/null ;;
  esac
}
unload_nf() {
  nft flush ruleset 2>/dev/null
  for _ in 1 2 3 4 5 6; do
    for m in $(lsmod | awk 'NR>1{print $1}' | grep -E '^(nft_|nf_tables|nf_nat|nf_conntrack|nf_defrag|nf_reject|nf_log|nfnetlink|xt_|x_tables|ip_tables|ip6_tables|iptable_|ip6table_|nf_socket|nf_tproxy|libcrc32c|nf_dup)' ); do rmmod "$m" 2>/dev/null; done
    grep -q '^nf_tables ' /proc/modules || return 0
  done
  return 1
}
break_item() {
  log "break $ITEM"
  case $ITEM in
    wireguard|br_netfilter|nf_tables)
      log "$MOD loaded before the unload: $(grep -c "^$MOD " /proc/modules)"
      echo "install $MOD /bin/false" > "$BLOCK"
      if [ "$ITEM" = nf_tables ]; then unload_nf; else rmmod "$MOD" 2>>"$OUT/case.log"; fi
      log "$MOD after the unload: loaded=$(grep -c "^$MOD " /proc/modules); $BLOCK says: $(cat "$BLOCK")" ;;
    docker_stopped) systemctl stop docker.service docker.socket ;;
    docker_api)
      if ! [ -S "$PROXY_SOCK" ]; then
        systemd-run --quiet --unit=cor004-apiproxy perl "$HERE/apiproxy.pl" "$PROXY_SOCK" "$REAL_SOCK"; sleep 2
      fi
      mkdir -p /etc/nca; printf '{"docker_socket":"%s"}\n' "$PROXY_SOCK" > /etc/nca/config.json
      systemctl is-active --quiet nca && { systemctl restart nca; wait_socket; } ;;
    wg_missing) : ;;
  esac
}
restore_item() {
  log "restore $ITEM"
  case $ITEM in
    wireguard|br_netfilter|nf_tables) rm -f "$BLOCK"; modprobe "$MOD" 2>>"$OUT/case.log" ;;
    docker_stopped) systemctl start docker.socket docker.service; wait_docker ;;
    docker_api)
      printf '{"docker_socket":"%s"}\n' "$REAL_SOCK" > /etc/nca/config.json
      systemctl is-active --quiet nca && { systemctl restart nca; wait_socket; } ;;
    wg_missing) eval "${WG_RESTORE_CMD:-DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends wireguard-tools}" >>"$OUT/case.log" 2>&1 ;;
  esac
}

# ---------------------------------------------------------------- observations
snap() { # what is on the machine, without the sizes of local.db
  { find /etc/nca /var/lib/nca /run/nca "$UNIT" -printf '%p %y\n' 2>&1 | sort
    echo "enabled: $(systemctl is-enabled nca 2>&1)"
    echo "links: $(ip -br link | cut -d' ' -f1 | grep -E '^(nca|nca-wg|nca0)' | tr '\n' ' ')"
    echo "docker: $(timeout 10 docker ps -a --format '{{.Names}}' 2>&1 | head -c 200 | tr '\n' ' ')"
    echo "docker networks: $(timeout 10 docker network ls --format '{{.Name}}' 2>&1 | grep -E '^nca' | tr '\n' ' ')"
    echo "nft: $(nft list tables 2>&1 | grep -ci nca)"; }
}
runcmd() { # runcmd LABEL CMD...: exit status in RC, seconds in SECS, stderr in $OUT/LABEL.err, stdout only counted
  local label=$1; shift
  local t0=$EPOCHREALTIME
  "$@" 2>"$OUT/$label.err" | wc -c > "$OUT/$label.stdout-bytes"
  RC=${PIPESTATUS[0]}
  SECS=$(awk -v a="$t0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%.2f", b-a}')
  log "$label: exit $RC after $SECS s, stdout $(cat "$OUT/$label.stdout-bytes") bytes, stderr: $(tr '\n' '|' < "$OUT/$label.err" | head -c 700)"
}
refused() { # refused LABEL NAME: exit 1, one stderr line that names the item, nothing on stdout
  local label=$1 name=$2 lines
  lines=$(grep -c '' "$OUT/$label.err")
  expect "$name exits 1" $([ "$RC" = 1 ]; echo $?) "exit $RC after $SECS s"
  expect "$name stderr is one line starting with error:" $([ "$lines" = 1 ] && head -1 "$OUT/$label.err" | grep -q '^error: '; echo $?) "$lines line(s): $(head -c 600 "$OUT/$label.err")"
  expect "$name stderr names the item ($PAT)" $(grep -qE "$PAT" "$OUT/$label.err"; echo $?) "pattern $PAT"
  expect "$name writes nothing on stdout" $([ "$(cat "$OUT/$label.stdout-bytes")" = 0 ]; echo $?) "$(cat "$OUT/$label.stdout-bytes") bytes"
}
succeeded() { expect "$2 exits 0" $([ "$RC" = 0 ]; echo $?) "exit $RC after $SECS s"; }

{ echo "item $ITEM mode $MODE kind $KIND"; uname -r; cat /etc/os-release | head -3; echo "ImageOS=${ImageOS:-} ImageVersion=${ImageVersion:-}"
  sha256sum "$(command -v nca)"; nca version; docker --version; docker version --format 'server API {{.Server.APIVersion}}' 2>&1
  command -v wg nft ip perl; uptime; } > "$OUT/host.txt" 2>&1
if [ "$KIND" = kernel ]; then
  { echo "== $MOD: modinfo and modules.builtin"; modinfo -F filename "$MOD" 2>&1
    grep -E "/($MOD|nf_tables_inet)\.ko" "/lib/modules/$(uname -r)/modules.builtin" || echo "$MOD is not in modules.builtin"
    lsmod | grep -E "^($MOD|nf_tables|br_netfilter|wireguard) "; } > "$OUT/kernel-facts.txt" 2>&1
  cat "$OUT/kernel-facts.txt" | tee -a "$OUT/case.log"
  if modinfo -F filename "$MOD" 2>/dev/null | grep -q builtin || grep -qE "/$MOD\.ko" "/lib/modules/$(uname -r)/modules.builtin"; then
    log "$MOD is built into this kernel: it cannot be unloaded"; echo "RESULT $ITEM $MODE BUILTIN"; exit 3
  fi
fi
log "start: $ITEM ($MODE), advertise $ADV"
# the nca binary must not be installed yet; the unit, data and config must not exist
[ -e "$UNIT" ] && { log "unit already present"; exit 2; }

# ---------------------------------------------------------------- phase A: nca install
break_item
present; expect "premise: the item is missing before install" $([ $? != 0 ]; echo $?) "$(head -c 300 "$OUT/premise.err" 2>/dev/null | tr '\n' '|')"
snap > "$OUT/snap-install-before.txt"
runcmd install-refused nca install
if [ "$ITEM" = wg_missing ]; then
  succeeded install-refused "install (wg missing)"
  expect "install warns that wg is missing" $(grep -qE '^warning: the program wg is missing: install the package wireguard-tools' "$OUT/install-refused.err"; echo $?) "$(head -c 400 "$OUT/install-refused.err")"
  expect "install leaves the unit active" $([ "$(systemctl is-active nca)" = active ]; echo $?) "unit $(systemctl is-active nca)"
else
  refused install-refused "install"
  snap > "$OUT/snap-install-after.txt"
  expect "refused install wrote nothing" $(diff -q "$OUT/snap-install-before.txt" "$OUT/snap-install-after.txt" >/dev/null; echo $?) "$(diff "$OUT/snap-install-before.txt" "$OUT/snap-install-after.txt" | head -c 400 | tr '\n' '|')"
  expect "refused install left no unit, no /var/lib/nca, no /run/nca" $([ ! -e "$UNIT" ] && [ ! -e /var/lib/nca ] && [ ! -e /run/nca ]; echo $?) "unit=$([ -e "$UNIT" ] && echo yes || echo no) data=$([ -e /var/lib/nca ] && echo yes || echo no)"
  timeout 20 nca status --json > "$OUT/status-after-refused-install.json" 2> "$OUT/status-after-refused-install.err"
  log "nca status --json after the refused install: exit $?, $(head -c 200 "$OUT/status-after-refused-install.err")"
  restore_item
  present; expect "premise: the item is back before install" $?  "$ITEM present again"
  runcmd install-again nca install
  succeeded install-again "install with the item restored"
fi
wait_socket; expect "daemon answers on the socket after install" $? "socket $([ -S /run/nca/nca.sock ] && echo present || echo absent)"

# ---------------------------------------------------------------- phase B: nca init
break_item
present; expect "premise: the item is missing before init" $([ $? != 0 ]; echo $?) "$(head -c 300 "$OUT/premise.err" 2>/dev/null | tr '\n' '|')"
snap > "$OUT/snap-init-before.txt"
runcmd init-refused nca init --name cor004 --advertise "$ADV"
refused init-refused "init"
snap > "$OUT/snap-init-after.txt"
timeout 20 nca status --json > "$OUT/status-after-refused-init.json" 2>&1
log "nca status --json after the refused init: $(tr -d ' \n' < "$OUT/status-after-refused-init.json" | head -c 400)"
expect "after the refused init the machine is uninitialised, no cluster" $(grep -q '"initialised": false' "$OUT/status-after-refused-init.json" && grep -q '"cluster": null' "$OUT/status-after-refused-init.json"; echo $?) "status --json"
expect "refused init changed nothing on disk or in Docker" $(diff -q "$OUT/snap-init-before.txt" "$OUT/snap-init-after.txt" >/dev/null; echo $?) "$(diff "$OUT/snap-init-before.txt" "$OUT/snap-init-after.txt" | head -c 400 | tr '\n' '|')"
expect "no raft, tls or state directory after the refused init" $([ -z "$(find /var/lib/nca -mindepth 1 -not -name 'local.db*' 2>/dev/null)" ]; echo $?) "$(find /var/lib/nca -mindepth 1 -printf '%P ' 2>/dev/null)"
restore_item
present; expect "premise: the item is back before init" $? "$ITEM present again"
T0=$EPOCHREALTIME
runcmd init-again nca init --name cor004 --advertise "$ADV"
succeeded init-again "init with the item restored"
READY=no
for _ in $(seq 120); do
  nca machines --json > "$OUT/machines.json" 2>/dev/null
  if grep -q '"state": "active"' "$OUT/machines.json" && ! grep -E '"state": "' "$OUT/machines.json" | grep -vq '"active"'; then READY=yes; break; fi
  S=$(awk -v a="$T0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%d", b-a}'); [ "$S" -ge 60 ] && break
  sleep 0.5
done
WAITED=$(awk -v a="$T0" -v b="$EPOCHREALTIME" 'BEGIN{printf "%.1f", b-a}')
expect "the machine is active within 60 s of the init command" $([ "$READY" = yes ] && awk -v w="$WAITED" 'BEGIN{exit !(w<=60)}'; echo $?) "ready=$READY after $WAITED s from the start of init"
timeout 20 nca status --json > "$OUT/status-after-init.json" 2>&1
expect "status --json says initialised" $(grep -q '"initialised": true' "$OUT/status-after-init.json"; echo $?) "status --json"
snap > "$OUT/snap-final.txt"
journalctl -u nca --no-pager 2>/dev/null | tail -40 > "$OUT/journal-tail.txt"

echo "RESULT $ITEM $MODE fails=$FAILS" | tee -a "$OUT/results.txt" "$OUT/case.log"
[ "$FAILS" = 0 ]
