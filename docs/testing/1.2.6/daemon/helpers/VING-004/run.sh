#!/usr/bin/env bash
# VING-004. run.sh OUT CADDY_NCA [OUR_NCA]    on the timed machine, as a user with sudo and Docker.
# CADDY_NCA is the release build of 1.2.5: a real daemon of a one-machine cluster drives Caddy and CoreDNS.
# OUR_NCA is the build under test, in a one-machine cluster of its own beside it. The two take turns.
# Each machine is a systemd container of scripts/live (image nca-live-machine:1); the client runs on the
# host inside the machine's network namespace. It records; judge.py decides.
#   RUNS=5 SECS=30 WARM=10 DOMAINS=10000 TESTS="..."   (shorter values: the control and the smoke run)
# (6) is measured on OUR_NCA with the Caddy machine stopped, or on Caddy when there is no OUR_NCA.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=$1 caddy_bin=$2 our_bin=${3:-}
RUNS=${RUNS:-5} SECS=${SECS:-30} WARM=${WARM:-10} DOMAINS=${DOMAINS-10000}
read -r -a TESTS <<<"${TESTS:-h1-max h1tls-max h2-max h2m10-max h1-rate h1tls-rate h2-rate newtls-max}"
mkdir -p "$out"
out=$(cd "$out" && pwd)
work=$(mktemp -d)
P=nca-128t-ving4
IMAGE=nginx:stable-alpine
ulimit -n 200000 2>/dev/null || ulimit -n "$(ulimit -Hn)"
say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$out/progress.log"; }
# Not `date +%s%3N`: uutils drops the leading zeros of the milliseconds.
now_ms() { local t=${EPOCHREALTIME/[.,]/}; echo $((t / 1000)); }
record() { printf '%s\n' "$1" | tee -a "$out/results.jsonl"; }

# Whole physical cores: one for the ingress, one for the pod, two for the client. The daemons go with the client.
mapfile -t cores < <(lscpu -p=CPU,CORE | grep -v '^#' | awk -F, '{c[$2] = ($2 in c) ? c[$2] "," $1 : $1} END {for (i in c) print i, c[i]}' | sort -n | cut -d' ' -f2)
[ "${#cores[@]}" -ge 4 ] || { echo "needs 4 physical cores"; exit 2; }
ING=${cores[0]} POD=${cores[1]} CLI=${cores[2]},${cores[3]}
THREADS=$(echo "$CLI" | tr ',' '\n' | wc -l)
say "ingress on CPUs $ING, pod on $POD, client on $CLI; $(uname -r); $(lscpu | sed -n 's/^Model name: *//p')"

systems=(caddy)
declare -A BIN=([caddy]=$caddy_bin)
[ -z "$our_bin" ] || { systems+=(ours); BIN[ours]=$our_bin; }

# The journals of the daemon and the ingress of the whole run, beside the results: a run whose logs are lost
# cannot be explained. They are not evidence and do not go into the repository.
journals() { # system
  [ "$(docker inspect -f '{{.State.Running}}' "$P-$1" 2>/dev/null)" = true ] || return 0
  timeout 300 docker exec "$P-$1" journalctl -u nca -u 'nca-ingress*' --no-pager -o short-iso-precise 2>&1 |
    sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g' | gzip >"$out/journal-$1.log.gz" || true
}

cleanup() {
  for s in caddy ours; do
    journals "$s"
    docker rm -f "$P-$s" >/dev/null 2>&1 || true
    docker volume rm "$P-$s-docker" >/dev/null 2>&1 || true
  done
  rm -rf "$work"
}
trap cleanup EXIT

say "tools"
sudo apt-get install -y -q wrk nghttp2-client golang-go >/dev/null
cp "$here/load.go" "$work/"
(cd "$work" && HOME=${HOME:-/root} CGO_ENABLED=0 go build -o load load.go) # no C headers on the machine
echo "127.0.0.1 plain.ving.test tls.ving.test" | sudo tee -a /etc/hosts >/dev/null
docker image inspect nca-live-machine:1 >/dev/null
docker save -o "$work/images.tar" "$IMAGE" caddy:2.11.3 coredns/coredns:1.13.1
# The same certificate for both, so that a handshake costs both the same.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 -subj /CN=tls.ving.test \
  -addext subjectAltName=DNS:tls.ving.test -addext basicConstraints=critical,CA:FALSE -keyout "$work/tls.key" -out "$work/tls.crt" 2>/dev/null

mx() { local s=$1; shift; timeout "${MX_TIMEOUT:-180}" docker exec -i "$P-$s" "$@"; }
pid_of() { docker inspect -f '{{.State.Pid}}' "$P-$1"; }
inside() { local s=$1; shift; sudo nsenter -t "$(pid_of "$s")" -n "$@"; }
client() { local s=$1; shift; inside "$s" prlimit --nofile=200000 taskset -c "$CLI" "$@"; }
until_ok() { # seconds command...
  local end=$((SECONDS + $1))
  shift
  until "$@" >/dev/null 2>&1; do [ $SECONDS -lt $end ] || return 1; sleep 1; done
}
served() { [ "$(inside "$1" curl -sk -m 2 -o /dev/null -w '%{http_code} %{size_download}' "$2")" = "200 1024" ]; }

# ── the clusters ────────────────────────────────────────────────────────────

spec() { # domains-file-of-extra-routes (may be empty) -> deploy batch
  python3 -I - "$IMAGE" "${1:-0}" "${2:-}" <<'PY'
import json, sys
image, many, added = sys.argv[1], int(sys.argv[2]), sys.argv[3]
server = ("server { listen 80; keepalive_requests 1000000000; keepalive_timeout 1h; "
          "location / { default_type text/plain; return 200 \"" + "x" * 1024 + "\"; } }\n")
main = ("worker_processes 2; error_log stderr warn; events { worker_connections 4096; }\n"
        "http { access_log off; include /etc/nginx/conf.d/*.conf; }\n")
routes = [{"domain": "plain.ving.test", "https": False}, {"domain": "tls.ving.test", "https": True}]
routes += [{"domain": f"d{i}.ving.test", "https": "internal"} for i in range(many)]
if added:
    routes.append({"domain": added, "https": "internal"})
# Without a maximum a pod is held to its reservation, a quarter of a CPU: the pod must never be the limit.
spec = {"id": "web", "image": image, "port": 80, "routes": routes, "reserved_cpu": 1, "max_cpu": 4,
        "reserved_memory": 268435456, "max_memory": 1073741824,
        "files": {"/etc/nginx/nginx.conf": main, "/etc/nginx/conf.d/default.conf": server}}
print(json.dumps({"resources": [{"kind": "app", "spec": spec}]}))
PY
}

deploy() { # system file
  docker cp "$2" "$P-$1:/root/deploy.json"
  MX_TIMEOUT=600 mx "$1" nca deploy -f /root/deploy.json </dev/null
}

up() {
  local s=$1
  say "$s: machine"
  docker run -d --name "$P-$s" --hostname m1 --privileged --cgroupns=private --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
    --ulimit nofile=1048576:1048576 -v "$P-$s-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro nca-live-machine:1 >/dev/null
  until_ok 90 mx "$s" systemctl is-active --quiet multi-user.target
  until_ok 120 mx "$s" docker version
  MX_TIMEOUT=600 mx "$s" docker load <"$work/images.tar" >/dev/null
  docker cp "${BIN[$s]}" "$P-$s:/usr/local/bin/nca"
  say "$s: nca setup, $(mx "$s" nca --version </dev/null), a program of $(stat -c %s "${BIN[$s]}") bytes"
  MX_TIMEOUT=300 mx "$s" nca setup </dev/null 2>&1 | sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g' >"$out/$s-setup.log"
  docker cp "$work/tls.crt" "$P-$s:/root/tls.crt"
  docker cp "$work/tls.key" "$P-$s:/root/tls.key"
  mx "$s" nca cert add /root/tls.crt /root/tls.key </dev/null >/dev/null
  mx "$s" rm -f /root/tls.key
  spec 0 >"$work/one.json"
  deploy "$s" "$work/one.json" >"$out/$s-deploy.log" 2>&1
  until_ok 240 served "$s" https://tls.ving.test/ || { say "$s: HTTPS never served"; mx "$s" nca app status web </dev/null; return 1; }
  until_ok 60 served "$s" http://plain.ving.test/ || { say "$s: HTTP never served"; return 1; }
}

pod_of() { mx "$1" docker ps -q --filter label=nca.alloc </dev/null | head -n 1; }

# The ingress processes of a system, as pids inside its machine.
ingress_pids() {
  if [ "$1" = caddy ]; then
    mx "$1" docker inspect -f '{{.State.Pid}}' nca-caddy nca-caddy-dns </dev/null
  else
    mx "$1" pgrep -f '(^|/)nca ingress --number' </dev/null
  fi
}

pin() {
  local s=$1 p u
  if [ "$s" = caddy ]; then
    # A restart, so that Go counts the CPUs it really has. It resumes the config the daemon posted.
    mx "$s" docker update --cpuset-cpus "$ING" nca-caddy nca-caddy-dns </dev/null >/dev/null
    mx "$s" docker restart nca-caddy-dns nca-caddy </dev/null >/dev/null
  else
    # The units of design C (to be confirmed against what ships): one process per nca-ingress@N, and
    # nca-ingress itself hands over to a new one, whose workers are then as many as its CPUs.
    mx "$s" mkdir -p "/run/systemd/system/nca-ingress@.service.d" </dev/null
    printf '[Service]\nCPUAffinity=%s\n' "${ING//,/ }" | mx "$s" sh -c 'cat >"/run/systemd/system/nca-ingress@.service.d/pin.conf"'
    mx "$s" sh -c 'systemctl daemon-reload && systemctl restart nca-ingress' </dev/null
    until_ok 60 mx "$s" sh -c '[ "$(pgrep -cf "[n]ca ingress --number")" = 1 ]' || say "$s: more than one ingress process"
  fi
  mx "$s" docker update --cpuset-cpus "$POD" "$(pod_of "$s")" </dev/null >/dev/null
  # The daemon, Docker and the rest of the machine stay off the ingress's and the pod's cores.
  mx "$s" sh -c "for n in nca dockerd containerd; do for p in \$(pgrep -x \$n); do
      grep -q -- ingress /proc/\$p/cmdline || taskset -a -p -c $CLI \$p >/dev/null; done; done" </dev/null || true
  until_ok 120 served "$s" https://tls.ving.test/
  until_ok 60 served "$s" http://plain.ving.test/
  for p in $(ingress_pids "$s"); do
    mx "$s" sh -c "printf '$s pid $p %s: CPUs %s, threads %s\n' \"\$(tr '\0' ' ' </proc/$p/cmdline | cut -c1-60)\" \
      \"\$(sed -n 's/^Cpus_allowed_list:\t//p' /proc/$p/status)\" \"\$(sed -n 's/^Threads:\t//p' /proc/$p/status)\"" </dev/null |
      tee -a "$out/pinning.txt"
  done
  mx "$s" docker top "$(pod_of "$s")" -eo pid,comm </dev/null >>"$out/pinning.txt" || true
  printf '%s pod: %s\n' "$s" "$(mx "$s" docker inspect -f 'cpuset {{.HostConfig.CpusetCpus}}, nano-cpus {{.HostConfig.NanoCpus}}' "$(pod_of "$s")" </dev/null)" |
    tee -a "$out/pinning.txt"
  if [ "$s" = ours ]; then
    {
      echo "ours: $(mx "$s" nca --version </dev/null); ingress.json: $(mx "$s" cat /var/lib/nca/ingress.json </dev/null)"
      echo "ours: containers $(mx "$s" docker ps -a --format '{{.Names}}' </dev/null | tr '\n' ' ')"
      mx "$s" ss -ltnpH '( sport = :80 or sport = :443 )' </dev/null
    } | tee -a "$out/pinning.txt"
    # A comparison of Caddy with Caddy would pass.
    [ -z "$(mx "$s" docker ps -aq --filter name=nca-caddy </dev/null)" ] || { say "ours: a Caddy container exists"; return 1; }
    [ -n "$(ingress_pids "$s")" ] || { say "ours: no ingress process"; return 1; }
  fi
  if [ "$s" = caddy ]; then
    mx "$s" docker logs nca-caddy 2>&1 </dev/null | grep -i -m3 'maxprocs\|memlimit' | cut -c1-300 >>"$out/pinning.txt" || true
    # What the daemon gave Caddy and CoreDNS, as they hold it.
    inside "$s" curl -s http://127.0.0.1:2019/config/ | python3 -I -c 'import json,sys
c = json.load(sys.stdin)
for app in c.get("apps", {}).get("tls", {}).get("certificates", {}).values(): pass
print(json.dumps(c, indent=1))' >"$out/caddy-config.json" || true
    mx "$s" cat /var/lib/nca/caddy/upstreams/Corefile /var/lib/nca/caddy/upstreams/hosts </dev/null >"$out/coredns-files.txt" || true
    mx "$s" docker inspect -f '{{.Config.Image}} {{.Config.Cmd}} net={{.HostConfig.NetworkMode}} cpus={{.HostConfig.CpusetCpus}}' nca-caddy nca-caddy-dns </dev/null >>"$out/pinning.txt"
  fi
}

# ── measuring ───────────────────────────────────────────────────────────────

busy() { # cpus -> busy and all jiffies
  awk -v want=",$1," '$1 ~ /^cpu[0-9]/ {c = substr($1, 4); if (index(want, "," c ",")) {i += $5 + $6; for (f = 2; f <= 9; f++) t += $f}} END {print t - i, t}' /proc/stat
}

# Closed connections of the test before must not take part: a proxy that opened many to its pod has
# its ports in TIME_WAIT for a minute, and then answers 502.
waiting() { inside "$1" ss -Htan state time-wait | wc -l; }
settle() {
  local end=$((SECONDS + 100))
  while [ "$(waiting "$1")" -gt 2000 ] && [ $SECONDS -lt $end ]; do sleep 2; done
}

# one SYSTEM TEST RUN: warm up, then measure with the busy share of the three CPU sets over the measured time.
one() {
  local s=$1 test=$2 run=$3 a b c url h2=(h2load -t"$THREADS" -c64 --warm-up-time="$WARM" -D "$SECS")
  local raw=$work/last.txt delay=$WARM left
  settle "$s"
  case $test in
  h1-max) url=http://plain.ving.test/ ;;
  *) url=https://tls.ving.test/ ;;
  esac
  case $test in
  h1-max | h1tls-max) client "$s" wrk -t"$THREADS" -c64 -d"${WARM}s" "$url" >/dev/null; delay=0 ;;
  esac
  (sleep $((delay + 1)); a=$(busy "$ING") b=$(busy "$POD") c=$(busy "$CLI"); sleep $((SECS - 2))
    echo "$a $(busy "$ING") $b $(busy "$POD") $c $(busy "$CLI")" >"$work/cpu") &
  local sampler=$!
  case $test in
  h1-max | h1tls-max) client "$s" wrk -t"$THREADS" -c64 -d"${SECS}s" --latency "$url" >"$raw" 2>&1 || true ;;
  h2-max) client "$s" "${h2[@]}" -m1 "$url" >"$raw" 2>&1 || true ;;
  h2m10-max) client "$s" "${h2[@]}" -m10 "$url" >"$raw" 2>&1 || true ;;
  h1-rate) client "$s" "$work/load" rate -proto h1 -addr 127.0.0.1:80 -name plain.ving.test -warm "${WARM}s" -dur "${SECS}s" >"$raw" 2>&1 || true ;;
  h1tls-rate) client "$s" "$work/load" rate -proto h1tls -warm "${WARM}s" -dur "${SECS}s" >"$raw" 2>&1 || true ;;
  h2-rate) client "$s" "$work/load" rate -proto h2 -warm "${WARM}s" -dur "${SECS}s" >"$raw" 2>&1 || true ;;
  newtls-max) client "$s" "$work/load" shake -warm "${WARM}s" -dur "${SECS}s" >"$raw" 2>&1 || true ;;
  esac
  wait "$sampler"
  left=$(waiting "$s")
  { echo "== $s $test $run"; cat "$raw"; } >>"$out/raw.txt"
  record "$(python3 -I - "$s" "$test" "$run" "$raw" "$(cat "$work/cpu")" "$left" <<'PY'
import json, re, sys
system, test, run, path, cpu, left = sys.argv[1:]
text = open(path).read()
r = {"system": system, "test": test, "run": int(run), "time_wait_after": int(left)}
v = list(map(int, cpu.split()))
r["cpu_ingress_pod_client"] = [round(100 * (v[i + 2] - v[i]) / max(1, v[i + 3] - v[i + 1])) for i in (0, 4, 8)]
last = text.strip().splitlines()[-1] if text.strip() else ""
if last.startswith("{"):
    r.update(json.loads(last))
elif m := re.search(r"Requests/sec: *([\d.]+)", text):
    r["rps"] = float(m[1])
    r["failed"] = sum(int(n) for n in re.findall(r"(?:connect|read|write|timeout) (\d+)", text))
    r["failed"] += sum(int(n) for n in re.findall(r"Non-2xx or 3xx responses: (\d+)", text))
    m = re.search(r"99% +([\d.]+)(us|ms|s)", text)
    r["p99_ms"] = float(m[1]) * {"us": .001, "ms": 1, "s": 1000}[m[2]]
elif m := re.search(r"finished in .*?, ([\d.]+) req/s", text):
    r["rps"] = float(m[1])
    f = re.search(r"(\d+) failed, (\d+) errored, (\d+) timeout", text)
    ok = re.search(r"status codes: (\d+) 2xx, (\d+) 3xx, (\d+) 4xx, (\d+) 5xx", text)
    r["failed"] = int(f[1]) + sum(int(n) for n in ok.groups()[1:])
    r["protocol"] = (re.search(r"Application protocol: (\S+)", text) or [None, "?"])[1]
else:
    r["error"] = text[-300:]
print(json.dumps(r))
PY
)"
}

memory() { # system label: VmHWM of each ingress process
  local s=$1 p
  for p in $(ingress_pids "$s"); do
    record "$(mx "$s" sh -c "printf '{\"system\": \"$s\", \"test\": \"memory\", \"when\": \"$2\", \"process\": \"%s\", \"peak_rss_kb\": %s, \"rss_kb\": %s}' \
      \"\$(cat /proc/$p/comm)\" \"\$(awk '/^VmHWM/ {print \$2}' /proc/$p/status)\" \"\$(awk '/^VmRSS/ {print \$2}' /proc/$p/status)\"" </dev/null)"
  done
}

# The daemon ends an ingress process that does not answer three questions in a row and logs it; systemd
# starts it again. Load alone must never do that. Taken after each load phase on each machine: the lines
# since the machine began, and [process number, NRestarts, pid] of each nca-ingress@N. No log is kept.
watch() { # system phase run
  record "$(mx "$1" sh -c '
    log=$(journalctl -u nca --no-pager -o cat 2>/dev/null)
    units=$(for u in $(systemctl list-units --all --plain --no-legend "nca-ingress@*" | awk "{print \$1}"); do
      n=${u#nca-ingress@}
      printf "[%s,%s,%s]," "${n%.service}" "$(systemctl show -p NRestarts --value "$u")" "$(systemctl show -p MainPID --value "$u")"
    done)
    printf "{\"system\": \"%s\", \"test\": \"watch\", \"phase\": \"%s\", \"run\": %s, \"journal_lines\": %s, \"hang_lines\": %s, \"processes\": [%s]}" \
      "$1" "$2" "$3" "$(printf "%s" "$log" | grep -c "")" "$(printf "%s\n" "$log" | grep -c "the ingress does not answer; it is started again")" "${units%,}"
  ' sh "$1" "$2" "$3" </dev/null)"
}

for s in "${systems[@]}"; do up "$s"; pin "$s"; done
for s in "${systems[@]}"; do watch "$s" start 0; done
for s in "${systems[@]}"; do
  say "$s: TLS as negotiated: $(echo | inside "$s" openssl s_client -connect 127.0.0.1:443 -servername tls.ving.test -alpn h2 -brief 2>&1 | grep -i 'protocol version\|ciphersuite\|group\|temp key\|ALPN' | tr '\n' ' ')"
done

say "the client and the pod without an ingress between them"
s0=${systems[0]}
podip=$(mx "$s0" docker inspect -f '{{index .Config.Labels "nca.ip"}} {{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$(pod_of "$s0")" </dev/null | grep -oE '([0-9]+\.){3}[0-9]+' | head -n 1)
direct=$(client "$s0" wrk -t"$THREADS" -c64 -d10s "http://$podip/" 2>&1 | awk '/Requests\/sec/ {print $2}')
record "{\"system\": \"none\", \"test\": \"direct\", \"rps\": ${direct:-0}}"

for run in $(seq "$RUNS"); do
  for test in "${TESTS[@]}"; do
    # Turns, and who goes first changes with each run.
    if [ $((run % 2)) = 1 ]; then order=("${systems[@]}"); else order=($(printf '%s\n' "${systems[@]}" | tac)); fi
    for s in "${order[@]}"; do
      say "run $run $test $s (load $(cut -d' ' -f1 /proc/loadavg))"
      one "$s" "$test" "$run"
      for m in "${systems[@]}"; do watch "$m" "$test" "$run"; done
    done
  done
done
for s in "${systems[@]}"; do memory "$s" after-1-to-4; done
# Why Caddy failed a request, when it did: its own words, the most frequent first.
mx caddy docker logs nca-caddy </dev/null 2>&1 | grep '"level":"error"' | grep -oE '"error":"[^"]{0,160}' |
  sed -E 's/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(:[0-9]+)?/ADDRESS/g' | sort | uniq -c | sort -rn | head -5 | tee "$out/caddy-errors.txt" || true

# ── (6) ─────────────────────────────────────────────────────────────────────

scale() {
  local s=$1 before after line
  say "$s: (6) deploy with $DOMAINS domains"
  spec "$DOMAINS" >"$work/many.json"
  before=$(now_ms)
  if ! deploy "$s" "$work/many.json" >"$out/$s-deploy-many.log" 2>&1; then
    record "{\"system\": \"$s\", \"test\": \"scale-deploy\", \"ok\": false}"
    tail -n 5 "$out/$s-deploy-many.log"
    return 0
  fi
  record "{\"system\": \"$s\", \"test\": \"scale-deploy\", \"ok\": true, \"ms\": $(($(now_ms) - before)), \"file_bytes\": $(stat -c %s "$work/many.json")}"
  watch "$s" scale-deploy 0
  line=$(MX_TIMEOUT=900 client "$s" "$work/load" sweep -domains "$DOMAINS" -deadline 7m)
  record "$(python3 -I -c 'import json,sys; print(json.dumps({"system": sys.argv[1], "test": "scale-sweep", **json.loads(sys.argv[2])}))' "$s" "$line")"
  watch "$s" scale-sweep 0
  say "$s: (6) one more domain"
  spec "$DOMAINS" added.ving.test >"$work/next.json"
  docker cp "$work/next.json" "$P-$s:/root/next.json"
  client "$s" "$work/load" until -name added.ving.test -deadline 3m >"$work/until" &
  local waiting=$!
  sleep 1
  before=$(now_ms)
  MX_TIMEOUT=600 mx "$s" nca deploy -f /root/next.json </dev/null >"$out/$s-deploy-next.log" 2>&1 || say "$s: the deploy of one more failed"
  after=$(now_ms)
  wait "$waiting" || true
  record "$(python3 -I -c 'import json,sys
s, before, after, line = sys.argv[1:]
r = json.loads(line); at = r["served_at_unix_ms"]
print(json.dumps({"system": s, "test": "scale-one-more", "deploy_ms": int(after) - int(before),
  "served_ms_after_deploy_began": at - int(before) if at > 0 else -1,
  "served_ms_after_deploy_returned": at - int(after) if at > 0 else -1}))' "$s" "$before" "$after" "$(cat "$work/until")")"
  watch "$s" scale-one-more 0
  say "$s: (6) 2,000 requests a second over all domains"
  line=$(client "$s" "$work/load" spread -domains "$DOMAINS" -extra added.ving.test -dur "${SECS}s")
  record "$(python3 -I -c 'import json,sys; print(json.dumps({"system": sys.argv[1], "test": "scale-spread", **json.loads(sys.argv[2])}))' "$s" "$line")"
  watch "$s" scale-spread 0
  memory "$s" after-6
}

if [ "${DOMAINS:-0}" -gt 0 ]; then
  s=caddy
  if [ -n "$our_bin" ]; then
    # Caddy's machine would go on working on the ingress's cores.
    s=ours
    journals caddy
    docker stop -t 10 "$P-caddy" >/dev/null
  fi
  (scale "$s") || say "$s: (6) could not be measured"
fi
# A line for a hang that began at the end of the last phase comes after it: the daemon asks every 5 s, then
# every second, waits 3 s for each answer and gives a busy process ten questions, 45 s at most.
sleep 60
for m in "${systems[@]}"; do
  [ "$(docker inspect -f '{{.State.Running}}' "$P-$m")" != true ] || watch "$m" end 0
done
say "done"
