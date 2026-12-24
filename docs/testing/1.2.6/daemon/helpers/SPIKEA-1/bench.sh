#!/usr/bin/env bash
# bench.sh <nca> <dir with caddy and coredns> <out>   RUNS, SECS, WARM change the lengths.
set -euo pipefail
nca=$1 work=$2 out=$3
RUNS=${RUNS:-3} SECS=${SECS:-10} WARM=${WARM:-3}
mkdir -p "$out"; cd "$work"; rm -rf in; mkdir in
ulimit -n 65536

# Whole cores: one for the ingress, one for the pod, the rest for the client.
mapfile -t cores < <(lscpu -p=CPU,CORE | grep -v '^#' | awk -F, '{c[$2] = ($2 in c) ? c[$2] "," $1 : $1} END {for (i in c) print c[i]}' | sort -n)
ING=${ING:-${cores[0]}} POD=${POD:-${cores[1]}} CLI=${CLI:-$(IFS=,; echo "${cores[*]:2:2}")}
n() { echo "$1" | tr ',' '\n' | wc -l; }
echo "ingress on $ING, pod on $POD, client on $CLI; $(uname -r); $(lscpu | sed -n 's/^Model name: *//p')"
ls -l "$nca" | awk '{print "binary bytes", $5}'

"$nca" spike make in 127.0.0.1:19000 10000
sed -i 's/":80"/":18080"/; s/":443"/":18443"/; s#/certs/#'"$work"'/in/certs/#g' in/caddy.json
sed -i 's#/etc/nca-upstreams#'"$work"'/in/upstreams#' in/upstreams/Corefile
cp in/caddy.json in/upstreams/Corefile "$out/"
pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT
start() { local cpus=$1 log=$2; shift 2; taskset -c "$cpus" "$@" >"$out/$log.log" 2>&1 & pids+=($!); eval "${log//-/_}=$!"; }
export XDG_DATA_HOME=$work/in/data XDG_CONFIG_HOME=$work/in/config
start "$POD" pod "$nca" spike pod 19000 "$(n "$POD")"
start "$ING" coredns ./coredns -conf in/upstreams/Corefile
start "$ING" caddy ./caddy run --config in/caddy.json
start "$ING" multi "$nca" spike ingress 28080 28443 in/one.json "$(n "$ING")" multi
start "$ING" pinned "$nca" spike ingress 38080 38443 in/one.json "$(n "$ING")" pinned
sleep 3
declare -A P=([caddy]=18 [multi]=28 [pinned]=38)
for s in caddy multi pinned; do
  curl -s -o /dev/null -w "$s %{http_code} " http://plain.test:${P[$s]}080/
  curl -sk -o /dev/null -w "%{http_code} HTTP/%{http_version}\n" https://tls.test:${P[$s]}443/
done

busy() { # busy <cpus>: jiffies busy and all of them
  awk -v want=",$1," '$1 ~ /^cpu[0-9]/ {c = substr($1, 4); if (index(want, "," c ",")) {i += $5 + $6; for (f = 2; f <= 9; f++) t += $f}} END {print t - i, t}' /proc/stat; }
measure() { # measure <what> <command...>: prints one JSON line with the CPU of each party
  local what=$1; shift
  local a b c; a=$(busy "$ING") b=$(busy "$POD") c=$(busy "$CLI")
  "$@" >"$out/last.txt" 2>&1 || true
  { echo "== $what"; cat "$out/last.txt"; } >>"$out/raw.txt"
  python3 - "$what" "$out/last.txt" "$work/in/h2.log" "$a $(busy "$ING")" "$b $(busy "$POD")" "$c $(busy "$CLI")" <<'PY' | tee -a "$out/results.jsonl"
import json, re, sys
what, path, log, *cpu = sys.argv[1:]
t = open(path).read()
r = dict(zip(("system", "test", "run"), what.split()))
def pct(s):
    a, b, c, d = map(int, s.split()); return round(100 * (c - a) / max(1, d - b))
r["cpu_ingress_pod_client"] = [pct(c) for c in cpu]
if t.lstrip().startswith("{"):
    r.update(json.loads(t.strip().splitlines()[-1]))
if m := re.search(r"Requests/sec: *([\d.]+)", t):
    r["rps"] = round(float(m[1])); r["failed"] = sum(map(int, re.findall(r"(?:connect|read|write|timeout|responses:) (\d+)", t)))
    m = re.search(r"99% +([\d.]+)(us|ms|s)", t); r["p99_ms"] = round(float(m[1]) * {"us": .001, "ms": 1, "s": 1000}[m[2]], 3)
if m := re.search(r"finished in .*?, ([\d.]+) req/s", t):
    r["rps"] = round(float(m[1])); f = re.search(r"(\d+) failed, (\d+) errored, (\d+) timeout", t); r["failed"] = sum(map(int, f.groups()))
    ok = re.search(r"status codes: (\d+) 2xx, (\d+) 3xx, (\d+) 4xx, (\d+) 5xx", t); r["not_2xx"] = sum(map(int, ok.groups()[1:]))
    if "rate" in r["test"]:
        v = sorted(int(l.split()[2]) for l in open(log) if len(l.split()) >= 3)
        r["samples"] = len(v); r["p50_ms"], r["p99_ms"], r["p999_ms"] = (round(v[int(len(v) * q)] / 1000, 3) for q in (.5, .99, .999))
print(json.dumps(r))
PY
}
C=$(n "$CLI")
cli() { taskset -c "$CLI" "$@"; }
h2l() { rm -f in/h2.log; cli h2load -t"$C" -D "$SECS" --warm-up-time="$WARM" "$@"; }

# What the client and the pod can do without an ingress between them.
measure "none h1-max 0" cli wrk -t"$C" -c64 -d"${SECS}s" --latency http://127.0.0.1:19000/
measure "none h1-h2load-max 0" h2l -c64 --h1 http://127.0.0.1:19000/
for run in $(seq "$RUNS"); do
  for s in caddy multi pinned; do
    h=http://plain.test:${P[$s]}080/ t=https://tls.test:${P[$s]}443/
    cli wrk -t"$C" -c64 -d"${WARM}s" $h >/dev/null
    measure "$s h1-max $run" cli wrk -t"$C" -c64 -d"${SECS}s" --latency $h
    cli wrk -t"$C" -c64 -d"${WARM}s" $t >/dev/null
    measure "$s h1tls-max $run" cli wrk -t"$C" -c64 -d"${SECS}s" --latency $t
    measure "$s h2-max $run" h2l -c64 -m1 $t
    measure "$s h2m10-max $run" h2l -c64 -m10 $t
    measure "$s h1-rate $run" h2l -c50 --rps=40 --h1 --log-file=in/h2.log $h
    measure "$s h1tls-rate $run" h2l -c50 --rps=40 --h1 --log-file=in/h2.log $t
    measure "$s h2-rate $run" h2l -c50 --rps=40 -m1 --log-file=in/h2.log $t
    measure "$s newtls-max $run" cli "$nca" spike shake 127.0.0.1:${P[$s]}443 64 "$SECS" "$C"
  done
done
for s in caddy coredns multi pinned; do
  awk -v s=$s '/VmHWM|VmRSS/ {v[$1] = $2} END {printf "{\"system\": \"%s\", \"rss_kb\": %d, \"peak_rss_kb\": %d}\n", s, v["VmRSS:"], v["VmHWM:"]}' /proc/${!s}/status | tee -a "$out/results.jsonl"
done

# 10,000 domains, each with its own certificate and route.
start "$ING" many "$nca" spike ingress 48080 48443 in/many.json "$(n "$ING")" multi
for _ in $(seq 300); do curl -sk -o /dev/null --connect-to ::127.0.0.1:48443 https://d9999.many.test/ && break; sleep .1; done
measure "many spread-rate 1" cli "$nca" spike spread 127.0.0.1:48443 10000 2000 $((SECS * 2)) "$C"
python3 - <<'PY' | tee -a "$out/results.jsonl"
import json, os, subprocess, time
f = json.load(open("in/many.json"))
f["table"]["routes"].append({**f["table"]["routes"][1], "domain": "added.many.test"})
f["table"]["domains"]["added.many.test"] = {"certificate": "one"}
json.dump(f, open("in/next.json", "w"))
os.rename("in/next.json", "in/many.json"); began = time.time()
while True:
    r = subprocess.run("curl -sk -o /dev/null -w %{http_code} --connect-to ::127.0.0.1:48443 https://added.many.test/".split(), capture_output=True, text=True)
    if r.stdout == "200": break
print(json.dumps({"system": "many", "test": "one more domain", "ms": round(1000 * (time.time() - began))}))
PY
measure "many spread-rate 2" cli "$nca" spike spread 127.0.0.1:48443 10000 2000 "$SECS" "$C"
awk '/VmHWM|VmRSS/ {v[$1] = $2} END {printf "{\"system\": \"many\", \"rss_kb\": %d, \"peak_rss_kb\": %d}\n", v["VmRSS:"], v["VmHWM:"]}' /proc/$many/status | tee -a "$out/results.jsonl"
cat "$out/many.log"; tail -n 2 "$out/multi.log" "$out/pinned.log"
