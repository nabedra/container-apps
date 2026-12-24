#!/usr/bin/env bash
# minutes: 60
# timed: yes
# build: old 5deee38c
# build: control 573ac3c5
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
ALL=$RECORD_OUT
H=docs/testing/1.2.6/daemon/helpers
SHARED=docs/testing/1.2.5/daemon/helpers/shared

echo "=== PERF-018: three short runs of each, then 1.2.5 to see the 502 answers"
export FIX_PREFIX=nca-p18 FIX_SUBNET=172.31.164 FIX_WORK=$HOME/nca127/live-nca-p18
docker pull -q python:3.11-slim-bookworm >/dev/null
curl -sSfL --max-time 300 -o "$HOME/oha" https://github.com/hatoo/oha/releases/download/v1.9.0/oha-linux-amd64 && chmod 755 "$HOME/oha"
sed -e 's/range(1, 6)/range(1, 4)/' -e 's/oha(30, \*extra)/oha(15, *extra)/' $H/PERF-018/run.py >$H/PERF-018/smoke-run.py
sed '/^cluster = mode("cluster", found)$/q' $H/PERF-018/smoke-run.py >$H/PERF-018/smoke-old.py
for build in product old; do
    binary=$NCA_BIN
    [ $build = product ] || binary=$NCA_BIN_old
    mkdir -p "$ALL/p18-$build"
    bash "$SHARED/cluster.sh" up --binary "$binary" --controllers 3 --workers 0 </dev/null >"$ALL/p18-$build/up.log" 2>&1 || tail -5 "$ALL/p18-$build/up.log"
    for m in m2 m3; do
        address=$(bash "$SHARED/cluster.sh" ip "$m"):7400
        id=$(bash "$SHARED/cluster.sh" cli m1 machines </dev/null | python3 "$ROOT/scripts/live/lj.py" machine-id "$address")
        bash "$SHARED/cluster.sh" cli m1 machine label "$id" pods=yes </dev/null >/dev/null
    done
    eval "$(bash "$SHARED/cluster.sh" env)"
    if [ $build = product ]; then
        timeout 900 python3 -B $H/PERF-018/smoke-run.py "$ALL/p18-$build" "$HOME/oha"
        echo "-- warnings and errors of the ingress processes on m1:"
        docker exec nca-p18-m1 journalctl -u 'nca-ingress*' -p warning -o cat --no-pager | sort | uniq -c | sort -rn | head -15
    else
        timeout 900 python3 -B $H/PERF-018/smoke-old.py "$ALL/p18-$build" "$HOME/oha"
        echo "-- error lines of Caddy on m1 (1.2.5), by message, error and status:"
        docker exec nca-p18-m1 docker logs nca-caddy 2>&1 | python3 -c '
import collections, json, re, sys
seen = collections.Counter()
for line in sys.stdin:
    try:
        j = json.loads(line)
    except ValueError:
        continue
    if j.get("level") == "error":
        seen[(j.get("msg"), re.sub(r"\d+\.\d+\.\d+\.\d+:\d+", "ADDR", str(j.get("error", j.get("err", ""))))[:140], j.get("status"))] += 1
for key, n in seen.most_common(10):
    print(n, key)
'
    fi
    bash "$SHARED/cluster.sh" down >/dev/null 2>&1
done
rm -f $H/PERF-018/smoke-run.py $H/PERF-018/smoke-old.py

echo "=== PERF-019: one warm-up and one change on NCA"
export FIX_PREFIX=nca-p19 FIX_SUBNET=172.31.163 FIX_WORK=$HOME/nca127/live-nca-p19
for v in a b; do printf 'FROM busybox:stable\nRUN echo %s >/id\n' "$v" | docker build -q -t "p19:$v" - >/dev/null; done
bash "$SHARED/cluster.sh" up --binary "$NCA_BIN" --controllers 3 --workers 0 </dev/null >"$ALL/p19-up.log" 2>&1 || tail -5 "$ALL/p19-up.log"
eval "$(bash "$SHARED/cluster.sh" env)"
sed -e 's/range(8)/range(2)/' -e 's/(("nca", nca), ("k3s", k3s))/(("nca", nca),)/' $H/PERF-019/run.py >$H/PERF-019/smoke-run.py
mkdir -p "$ALL/p19"
timeout 900 python3 -B $H/PERF-019/smoke-run.py "$ALL/p19"
rm -f $H/PERF-019/smoke-run.py
bash "$SHARED/cluster.sh" down >/dev/null 2>&1

echo "=== VFAST-005: 3 and 2 repetitions, and the control's 3"
unset FIX_PREFIX FIX_SUBNET FIX_WORK
V=docs/testing/1.2.5/daemon/helpers/VFAST-005
sed -e 's/range(1, 41)/range(1, 4)/' -e 's/range(1, 21)/range(1, 3)/' $V/check.py >$V/smoke-check.py
sed 's#"$HERE/check.py"#"$HERE/smoke-check.py"#' $V/run.sh >$V/smoke-run.sh
sed 's#"$OLD/run.sh"#"$OLD/smoke-run.sh"#g' $H/VFAST-005/aws.sh >"$HOME/vfast-smoke.sh"
RECORD_OUT=$ALL/vfast bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/vfast-smoke.sh"' | grep -E "^(PASS|FAIL|NOT|SUMMARY|INFO)|exited|RESULT|control source" | cut -c1-300
rm -f $V/smoke-check.py $V/smoke-run.sh
