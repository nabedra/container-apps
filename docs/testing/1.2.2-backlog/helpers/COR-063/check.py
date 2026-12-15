#!/usr/bin/env python3
"""COR-063 on a live cluster: the output of a replaced container stays readable through ``apps.logs``.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Ten apps of one pod each, all placed on machine m3 (a worker) with ``requires``. Every process writes
2 MiB of numbered lines per start, 16384 lines of exactly 128 bytes:

    <app> R<run:02d> <token:8 hex> L<line:06d> <x padding>\\n

``run`` counts the starts of the container's process (a file in the container's writable layer),
``token`` is drawn from the kernel at each start, ``line`` runs 1..16384. A gap, a repeat, a
reordering or a second container that restarts the numbering shows in the (run, token, line) sequence.

  ex1..ex5  write 2 MiB and exit with code 1, three times; the fourth start writes and stays alive.
  lv1..lv5  write 2 MiB, then serve HTTP. Once 135 s have passed since the first start (the pod is then
            older than 2 minutes), ``?probe=live`` answers 500 in runs 1 and 2, so the machine restarts
            the container by its liveness probe twice; run 3 answers 200.

Reads: ``cluster.apps.logs(app, pod_id=pod.id)`` (``tail`` omitted: everything retained, the documented
default) and ``cluster.apps.logs(app, pod_id=pod.id, tail=24576)`` (24576 = 8192 lines of 128 bytes, the last
1 MiB of the previous run, plus 16384 lines, the whole current run), each through controller m1 and through
controller m4. The pod is on m3. After the reads: a redeploy with a new generation (ex*) and the removal of
every app, reading the old pod id each second until the cluster refuses it.

Usage: check.py OUT_DIR [--skip-replace]       (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json and prints one CHECK line per judged fact. Exit status 1 when a required check fails.
The admin key is read by live.py and never printed.
"""
import base64
import collections
import datetime
import hashlib
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = sys.argv[1]
SKIP_REPLACE = "--skip-replace" in sys.argv
WORKER = "m3"
LINES = 16384          # lines per run
LINE_BYTES = 128       # bytes per line with its newline
MIB_LINES = 8192       # 1 MiB of lines
TAIL = MIB_LINES + LINES
EXITS = 3              # ex*: exits before the process stays alive
FAIL_RUNS = 2          # lv*: runs that fail their live probe
LIVE_AFTER = 135       # seconds after the first start before ?probe=live fails
EX = [f"ex{i}" for i in range(1, 6)]
LV = [f"lv{i}" for i in range(1, 6)]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
RESULTS = {"checks": [], "apps": {}, "timeline": []}
T0 = time.monotonic()
LINE_RE = re.compile(r"^(?P<app>[a-z0-9]+) R(?P<run>\d\d) (?P<tok>[0-9a-f]{8}) L(?P<n>\d{6}) x*$")


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return str(value)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:400]}")


# ---------------------------------------------------------------- the processes

WRITER = r'''#!/bin/sh
n=$(cat /tmp/run 2>/dev/null || echo 0); n=$((n+1)); echo $n > /tmp/run
[ -f /tmp/first ] || date +%s > /tmp/first
tok=$(cut -c1-8 /proc/sys/kernel/random/uuid)
awk -v a="$APP" -v r=$n -v t=$tok 'BEGIN{p=sprintf("%0127d",0); gsub(/0/,"x",p);
  for(i=1;i<=16384;i++){s=sprintf("%s R%02d %s L%06d ",a,r,t,i); printf "%s%s\n", s, substr(p,1,127-length(s))}}'
'''

EXIT_TAIL = '''
if [ $n -le %d ]; then exit 1; fi
exec sleep 86400
'''

SERVE_TAIL = '''
mkdir -p /www/cgi-bin
echo %s | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h
exec httpd -f -p 8080 -h /www
'''

CGI = r'''#!/bin/sh
q="$QUERY_STRING"; c=200; run=$(cat /tmp/run); first=$(cat /tmp/first); now=$(date +%%s)
case "$q" in *probe=live*) if [ $run -le %d ] && [ $((now-first)) -ge %d ]; then c=500; fi;; esac
echo "$now $q $c run=$run" >> /tmp/probe.log
printf "Status: %%s X\r\n" "$c"
printf "Content-Type: text/plain\r\n\r\nok\r\n"
'''


def command(script):
    b64 = base64.b64encode(script.encode()).decode()
    return ["sh", "-c", f"echo {b64} | base64 -d > /tmp/w.sh; exec sh /tmp/w.sh"]


def exit_app(name, gen):
    return App(name, image=IMAGE, port=None, command=command(WRITER + EXIT_TAIL % EXITS),
               env={"APP": name, "GEN": str(gen)}, requires={"vm": "3"},
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def live_app(name):
    cgi = base64.b64encode((CGI % (FAIL_RUNS, LIVE_AFTER)).encode()).decode()
    return App(name, image=IMAGE, port=8080, health="/cgi-bin/h", command=command(WRITER + SERVE_TAIL % cgi),
               env={"APP": name}, requires={"vm": "3"}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def declarations(gen):
    return [exit_app(n, gen) for n in EX] + [live_app(n) for n in LV]


# ---------------------------------------------------------------- the machine's containers

def containers():
    """The inner Docker's containers on the pod's machine: app -> list of rows."""
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|"
              "{{.RestartCount}}|{{.LogPath}}' $ids")
    rows = collections.defaultdict(list)
    for line in live.mx(WORKER, "sh", "-c", script).splitlines():
        cid, alloc, state, started, restarts, path = line.split("|")
        if alloc:
            rows[alloc.split("/")[0]].append({"id": cid, "state": state, "started_at": started,
                                              "restart_count": int(restarts), "log_path": path, "run": None})
    counters = live.mx(WORKER, "sh", "-c",
                       "for id in $(docker ps -q --no-trunc); do echo $id $(docker exec $id cat /tmp/run 2>/dev/null); done",
                       check=False)
    runs = {l.split()[0]: int(l.split()[1]) for l in counters.splitlines() if len(l.split()) == 2 and l.split()[1].isdigit()}
    for lst in rows.values():
        for r in lst:
            r["run"] = runs.get(r["id"])
    return rows


def log_files(path):
    out = live.mx(WORKER, "sh", "-c", f"ls -l {path}* 2>&1", check=False)
    return [" ".join(l.split()[4:5] + l.split()[8:]) for l in out.splitlines()]


# ---------------------------------------------------------------- reading and judging

def read(cluster, app, pod_id, tail=None):
    """One read exactly as a user makes it: apps.logs(app, pod_id=..., tail=...) iterated to its end."""
    t = time.monotonic()
    kwargs = {} if tail is None else {"tail": tail}
    with cluster.apps.logs(app, pod_id=pod_id, **kwargs) as stream:
        lines = [(r.stream, r.message, r.timestamp) for r in stream]
    return lines, round(time.monotonic() - t, 2)


def segments(app, lines):
    """Cut the lines into segments of one (run, token) with consecutive line numbers, in the order read."""
    segs, bad, seen, dup = [], [], set(), 0
    prev = None
    h = None
    for idx, (stream, msg, _ts) in enumerate(lines):
        m = LINE_RE.match(msg)
        if not m or m["app"] != app or len(msg) != LINE_BYTES - 1 or stream != "stdout":
            bad.append({"index": idx, "stream": stream, "message": msg[:80]})
            prev = None
            continue
        run, tok, n = int(m["run"]), m["tok"], int(m["n"])
        if (run, tok, n) in seen:
            dup += 1
        seen.add((run, tok, n))
        if prev and prev["run"] == run and prev["token"] == tok and n == prev["last"] + 1:
            prev["last"] = n
            prev["count"] += 1
            prev["_h"].update(msg.encode() + b"\n")
        else:
            prev = {"run": run, "token": tok, "first": n, "last": n, "count": 1, "start_index": idx,
                    "first_line": msg, "_h": hashlib.sha256(msg.encode() + b"\n")}
            segs.append(prev)
        prev["last_line"] = msg
    for s in segs:
        s["bytes"] = s["count"] * LINE_BYTES
        s["sha256"] = s.pop("_h").hexdigest()
    return segs, bad, dup


def stream_hash(lines):
    h = hashlib.sha256()
    for _s, msg, _t in lines:
        h.update(msg.encode() + b"\n")
    return h.hexdigest()


def judge(app, lines, runs, tail):
    """The facts of one read. ``runs`` is the number of starts the container has had (the current run)."""
    segs, bad, dup = segments(app, lines)
    cur = [s for s in segs if s["run"] == runs]
    prev = [s for s in segs if s["run"] == runs - 1]
    order = [s["run"] for s in segs]
    ts = [t for _s, _m, t in lines if t is not None]
    facts = {
        "lines": len(lines), "malformed": len(bad), "duplicates": dup,
        "segments": [{k: v for k, v in s.items() if k != "start_index"} for s in segs],
        "runs_returned": sorted(set(order)),
        "one_segment_per_run": len(order) == len(set(order)),
        "runs_ascending": order == sorted(order),
        "timestamps_non_decreasing": all(a <= b for a, b in zip(ts, ts[1:])),
        "current_whole": len(cur) == 1 and cur[0]["first"] == 1 and cur[0]["last"] == LINES,
        "previous_one_run": len(prev) == 1,
        "previous_ends_at_final_line": bool(prev) and prev[-1]["last"] == LINES,
        "previous_lines": prev[0]["count"] if prev else 0,
        "previous_bytes": prev[0]["bytes"] if prev else 0,
        "previous_at_least_1mib": bool(prev) and prev[0]["bytes"] >= 1 << 20,
        "previous_then_current": bool(prev and cur) and segs.index(cur[0]) == segs.index(prev[0]) + 1,
        "current_is_last": bool(cur) and segs[-1] is cur[0],
    }
    older = {s["run"]: {"count": s["count"], "bytes": s["bytes"], "first": s["first"], "last": s["last"]}
             for s in segs if s["run"] < runs - 1}
    facts["older_runs"] = older
    facts["older_bytes"] = sum(v["bytes"] for v in older.values())
    required = (facts["malformed"] == 0 and facts["duplicates"] == 0 and facts["one_segment_per_run"]
                and facts["runs_ascending"] and facts["current_whole"] and facts["previous_one_run"]
                and facts["previous_ends_at_final_line"] and facts["previous_at_least_1mib"]
                and facts["previous_then_current"] and facts["current_is_last"])
    if tail is not None:
        exact = len(lines) == tail and facts["previous_lines"] == MIB_LINES and facts["older_bytes"] == 0
        facts["tail_exact"] = exact
        required = required and exact
    facts["required_ok"] = bool(required)
    return facts


# ---------------------------------------------------------------- the run

def wait_settled(started):
    """Wait until every app's container has made its expected number of starts (its run counter) and the
    last start is 20 s old. Returns {app: {"runs": n, "started_at_seen": [...]}}."""
    want = {**{n: EXITS + 1 for n in EX}, **{n: FAIL_RUNS + 1 for n in LV}}
    seen = collections.defaultdict(dict)
    deadline = time.monotonic() + 1500
    last = 0
    while time.monotonic() < deadline:
        rows = containers()
        for app, lst in rows.items():
            for r in lst:
                if r["started_at"] not in seen[app]:
                    seen[app][r["started_at"]] = {"after_s": round(time.monotonic() - started, 1), "container": r["id"][:12], "run": r["run"]}
                    note("container start seen", app=app, container=r["id"][:12], started_at=r["started_at"], run=r["run"], state=r["state"])
        ok = True
        for app, w in want.items():
            lst = rows.get(app, [])
            if not lst or lst[0]["run"] != w or lst[0]["state"] != "running":
                ok = False
                break
            t = datetime.datetime.fromisoformat(lst[0]["started_at"].replace("Z", "")[:26] + "+00:00")
            if (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() < 20:
                ok = False
                break
        if ok:
            return {a: {"runs": want[a], "started_at_seen": v} for a, v in seen.items()}
        if time.monotonic() - last > 60:
            last = time.monotonic()
            note("waiting", runs={a: (rows[a][0]["run"] if rows.get(a) else None) for a in want},
                 load=open("/proc/loadavg").read().split()[:3])
        time.sleep(5)
    raise TimeoutError("apps did not reach their expected number of starts in 1500 s")


def main():
    os.makedirs(OUT, exist_ok=True)
    key = live.api_key()
    c1 = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=key)
    c4 = Cluster(f"https://{live.ip_of('m4')}:7400", api_key=key)
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""),
                       "load_start": open("/proc/loadavg").read().strip(), "image": IMAGE, "lines_per_run": LINES,
                       "line_bytes": LINE_BYTES, "tail": TAIL, "exits": EXITS, "fail_runs": FAIL_RUNS,
                       "live_after_s": LIVE_AFTER, "skip_replace": SKIP_REPLACE}
    wid = f"{int(WORKER[1:]):016d}"
    c1.machines.label(wid, {"vm": "3"})
    note("labelled m3 vm=3")

    started = time.monotonic()
    c1.deploy(*declarations(1))
    note("deployed 10 apps", exit_apps=EX, live_apps=LV)
    live.wait_until("10 pods listed", lambda: all(len(c1.apps.pods(a)) == 1 for a in EX + LV), 180, every=3)
    pods0 = {a: c1.apps.pods(a)[0] for a in EX + LV}
    for a, p in pods0.items():
        note("pod", app=a, pod=p.id, machine=p.machine_id, state=p.state, created_at=p.created_at)
        if p.machine_id != wid:
            note("pod is not on m3", app=a, machine=p.machine_id)
    check("all 10 pods are on machine m3", all(p.machine_id == wid for p in pods0.values()), machines={a: p.machine_id for a, p in pods0.items()})
    starts = wait_settled(started)
    RESULTS["starts"] = starts
    rows = containers()
    # fix each app's pod after the restarts: same pod id, same container?
    pods1 = {a: c1.apps.pods(a)[0] for a in EX + LV}
    RESULTS["load_settled"] = open("/proc/loadavg").read().strip()

    # probe logs of the liveness apps: when the first 500 was answered and how old the pod was
    for a in LV:
        cid = rows[a][0]["id"]
        probe = live.mx(WORKER, "docker", "exec", cid, "sh", "-c", "cat /tmp/probe.log; echo; cat /tmp/first /tmp/run", check=False).splitlines()
        first_500 = next((int(l.split()[0]) for l in probe if " 500 run=" in l), None)
        age = (first_500 - pods0[a].created_at.timestamp()) if first_500 else None
        RESULTS["apps"].setdefault(a, {})["first_500_age_s"] = round(age, 1) if age is not None else None
        RESULTS["apps"][a]["probe_log_sample"] = [l for l in probe if " 500 run=" in l][:3]
        check(f"{a}: first live 500 came when the pod was older than 2 minutes", age is not None and age >= 120, age_s=age)

    for a in EX + LV:
        info = RESULTS["apps"].setdefault(a, {})
        lst = rows[a]
        runs = starts[a]["runs"]
        info.update({"pod_ids": [pods0[a].id, pods1[a].id], "containers": [r["id"][:12] for r in lst], "starts": starts[a],
                     "runs": runs, "log_files": log_files(lst[0]["log_path"]) if lst else [],
                     "restart_counts": [r["restart_count"] for r in lst]})
        check(f"{a}: one pod id, one container id for all {runs} starts", pods0[a].id == pods1[a].id and len(lst) == 1,
              required=False, pod=pods1[a].id, containers=info["containers"])
        info["reads"] = {}
        outs = {}
        for ep, cl in (("m1", c1), ("m4", c4)):
            for tail in (None, TAIL):
                key_ = f"{ep}/{'default' if tail is None else 'tail=' + str(tail)}"
                lines, dt = read(cl, a, pods1[a].id, tail)
                facts = judge(a, lines, runs, tail)
                facts["seconds"] = dt
                facts["stream_sha256"] = stream_hash(lines)
                info["reads"][key_] = facts
                outs[key_] = facts
                check(f"{a} via {key_}: previous run last >= 1 MiB ending at its final line, then the whole current run, in order, no gap",
                      facts["required_ok"], lines=facts["lines"], runs_returned=facts["runs_returned"],
                      previous_bytes=facts["previous_bytes"], older_bytes=facts["older_bytes"],
                      malformed=facts["malformed"], duplicates=facts["duplicates"])
        same = outs["m1/default"]["stream_sha256"] == outs["m4/default"]["stream_sha256"]
        same_t = outs[f"m1/tail={TAIL}"]["stream_sha256"] == outs[f"m4/tail={TAIL}"]["stream_sha256"]
        check(f"{a}: m1 and m4 return byte-identical streams", same and same_t, required=False,
              default=same, tail=same_t)
        d = outs["m1/default"]
        note("read", app=a, runs=runs, lines=d["lines"], runs_returned=d["runs_returned"],
             previous_bytes=d["previous_bytes"], older_bytes=d["older_bytes"], ts_ok=d["timestamps_non_decreasing"])
        save()
    RESULTS["load_after_reads"] = open("/proc/loadavg").read().strip()

    if not SKIP_REPLACE:
        replace_and_remove(c1, pods1, wid)
    save()
    bad = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    n_ex = sum(1 for a in EX if all(r["required_ok"] for r in RESULTS["apps"][a]["reads"].values()))
    n_lv = sum(1 for a in LV if all(r["required_ok"] for r in RESULTS["apps"][a]["reads"].values()))
    print(f"SUMMARY exit repetitions passing {n_ex} of {len(EX)}; liveness repetitions passing {n_lv} of {len(LV)}; "
          f"required checks failing {len(bad)}")
    RESULTS["summary"] = {"exit_pass": n_ex, "liveness_pass": n_lv, "failing_required": len(bad)}
    save()
    return 1 if bad else 0


def outcome(cluster, app, pod_id):
    """What apps.logs(app, pod_id=...) gives right now, cheaply (tail=1)."""
    try:
        lines, _dt = read(cluster, app, pod_id, 1)
        return {"ok": True, "lines": len(lines), "last": lines[-1][1][:60] if lines else None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": type(e).__name__, "message": str(e)[:200]}


def poll_until_refused(cluster, apps_pods, label, limit=240):
    """Poll every app's old pod id each second; record the changes; return {app: first refusal}."""
    t0 = time.monotonic()
    state = {a: None for a in apps_pods}
    refused = {}
    readable_for = {a: None for a in apps_pods}
    while time.monotonic() - t0 < limit and len(refused) < len(apps_pods):
        for a, pid in apps_pods.items():
            if a in refused:
                continue
            o = outcome(cluster, a, pid)
            at = round(time.monotonic() - t0, 1)
            if o["ok"]:
                readable_for[a] = at
            sig = (o["ok"], o.get("error"), o.get("message"))
            if sig != state[a]:
                state[a] = sig
                note(f"{label}: old pod read", app=a, pod=pid, after_s=at, **o)
            if not o["ok"]:
                refused[a] = {"after_s": at, **o}
        time.sleep(1)
    return refused, readable_for


def replace_and_remove(cluster, pods1, wid):
    # 1. new generation of the ex* apps: the old pods are replaced
    note("redeploy ex* with a new generation")
    full_before = {}
    for a in EX:
        o = outcome(cluster, a, pods1[a].id)
        full_before[a] = o
    cluster.deploy(*declarations(2))
    old = {a: pods1[a].id for a in EX}
    refused, readable_for = poll_until_refused(cluster, old, "replaced")
    new = {}
    for a in EX:
        pods = cluster.apps.pods(a)
        new[a] = [p.id for p in pods]
        info = RESULTS["apps"][a]
        info["replaced"] = {"old_pod": old[a], "new_pods": new[a], "readable_for_s": readable_for[a], "refused": refused.get(a),
                            "before_deploy": full_before[a]}
        check(f"{a}: the old pod id was readable until the pod was replaced, then refused", a in refused and old[a] not in new[a],
              required=False, readable_for_s=readable_for[a], refused=refused.get(a), new_pods=new[a])
    # the new generation's pod holds only its own container's output
    live.wait_until("new pods running", lambda: all(any(p.state in ("running", "ready") for p in cluster.apps.pods(a)) for a in EX), 180, every=3)
    time.sleep(60)
    for a in EX:
        pid = max(cluster.apps.pods(a), key=lambda p: p.generation).id
        lines, _ = read(cluster, a, pid, None)
        segs, bad, dup = segments(a, lines)
        RESULTS["apps"][a]["new_generation_read"] = {"pod": pid, "lines": len(lines), "malformed": len(bad),
                                                     "segments": [{k: v for k, v in s.items() if k != "start_index"} for s in segs]}
        note("new generation read", app=a, pod=pid, lines=len(lines), runs=[s["run"] for s in segs], tokens=[s["token"] for s in segs])
    # 2. removal of all ten apps
    current = {a: max(cluster.apps.pods(a), key=lambda p: p.generation).id for a in EX + LV}
    before = {a: read(cluster, a, current[a], 1)[0] for a in EX + LV}
    for a in EX + LV:
        cluster.apps.remove(a)
    note("removed 10 apps")
    refused, readable_for = poll_until_refused(cluster, current, "removed")
    for a in EX + LV:
        RESULTS["apps"][a]["removed"] = {"pod": current[a], "readable_for_s": readable_for[a], "refused": refused.get(a),
                                         "last_line_before": before[a][-1][1][:60] if before[a] else None}
        check(f"{a}: after the app is removed the pod id is refused", a in refused, required=False,
              readable_for_s=readable_for[a], refused=refused.get(a))


if __name__ == "__main__":
    sys.exit(main())
