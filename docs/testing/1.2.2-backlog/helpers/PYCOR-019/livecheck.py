#!/usr/bin/env python3
"""PYCOR-019, live part: python3 livecheck.py all|read OUTDIR      (WSL host; needs LIVE_PREFIX, LIVE_SUBNET_PREFIX)
``all``: deploy the apps and the job on the running cluster (``live prepare`` and ``live enroll`` done), wait until
they have written, then read. ``read``: read what ``all`` left (the control run uses it with a mutated SDK in
$NCA_SDK_SRC). Every read goes through each of the 3 controllers (m1, m2, m4); a pod's logs reach a controller
that does not host it through the peer path. SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone.

Programs and the bytes they must read back as: scripts.py. Expectations, fixed before the first run
 N  App pycor019-num, 2 pods, each writing "o <tag> <nnnn>" to stdout and "e <tag> <nnnn>" to stderr, n = 1..400:
    N1 apps.logs(app): 1,600 records; per pod_id, the stdout numbers are 1..400 and the stderr numbers 1..400 in order;
       2 distinct pods and 2 distinct tags, one tag per pod_id; stream matches the letter; app_id is the app's;
       timestamp aware UTC.
    N2 stream="stderr": 800 records, all stream "stderr" and letter e; per pod the numbers 1..400 (strictly increasing,
       no gap). stream="stdout": the same for o.
    N3 tail=10 with stream="stderr": per pod exactly 391..400 (20 records). tail=10 with stream "all": per pod 10
       records, equal to the last 10 records of that pod in the full read N1.
    N4 pod_id=P: only records with pod_id P and P's tag (800 records, 400 per stream, numbers 1..400); with
       stream="stderr", tail=10: P's 391..400. The other pod's lines never appear.
    N5 an unknown pod_id raises NotFoundError (docs/api/v2.md 13.2).
    N6 follow=True, tail=10, stream="stderr", pod_id=P yields P's 391..400 and then stays open (no 11th record and no
       end within 3 s); close() ends it.
 O  App pycor019-odd, 1 pod, writes the lines of scripts.ODD_APP: stdout messages equal scripts.ODD_STDOUT, stderr
    messages equal scripts.ODD_STDERR (empty line "", CRLF line without CR, invalid bytes U+FFFD, a 16 KiB line whole,
    the last line without terminator), 13 records in all; the same with stream="stdout" and "stderr".
 J  Job pycor019-job, one manual run that writes scripts.ODD_JOB and ends: the run is "succeeded"; jobs.runs.logs
    gives the same stdout and stderr messages, job_id, run_id, attempt 1, app_id None, one pod_id on all records.
 X  What each of the 3 controllers returns is the same: per (pod_id, stream) the same messages in the same order.
"""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or os.path.join(ROOT, "sdk", "python", "src"))
import live  # noqa: E402
import scripts  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster, Job  # noqa: E402

MODE = sys.argv[1]
OUT = os.path.abspath(sys.argv[2])
os.makedirs(OUT, exist_ok=True)
STATE = os.path.join(live.WORK, "pycor019-state.json")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
NUM, ODD, JOB = "pycor019-num", "pycor019-odd", "pycor019-job"
CONTROLLERS = ["m1", "m2", "m4"]
CHECKS: list[dict] = []
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + json.dumps(CHECKS[-1], sort_keys=True, default=str, ensure_ascii=True), flush=True)


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def short(text, n=60):
    return text if len(text) <= n else f"{text[:20]}...({len(text)} chars)...{text[-20:]}"


# ------------------------------------------------------------------------------------------------ deploy
def deploy():
    c = cluster_at("m1")
    kw = dict(port=None, reserved_cpu=0.1, reserved_memory="32Mi", max_memory="256Mi", stop_timeout="1s")
    say("deploy numbered app (2 pods)")
    c.deploy(App(NUM, image=IMAGE, command=["sh", "-c", scripts.NUM], scale=2, **kw)).wait_ready(timeout="240s")
    say("deploy odd app (1 pod)")
    c.deploy(App(ODD, image=IMAGE, command=["sh", "-c", scripts.ODD_APP], scale=1, **kw)).wait_ready(timeout="240s")
    say("deploy job")
    c.deploy(Job(JOB, image=IMAGE, command=["sh", "-c", scripts.ODD_JOB], reserved_cpu=0.1, reserved_memory="32Mi",
                 max_memory="256Mi", stop_timeout="1s")).wait_ready(timeout="240s")
    run = c.jobs.run(JOB)
    final = c.jobs.runs.wait(run.id, timeout="240s")
    say(f"run {run.id} {final.state}")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        err = len(list(c.apps.logs(NUM, stream="stderr")))
        odd = len(list(c.apps.logs(ODD, stream="stdout")))
        if err >= 800 and odd >= len(scripts.ODD_STDOUT):
            break
        time.sleep(2)
    say(f"written: numbered stderr records {err}, odd stdout records {odd}")
    with open(STATE, "w") as f:
        json.dump({"run_id": run.id}, f)
    pods = [(p.id, p.machine_id, str(p.state)) for p in c.apps.pods(NUM) + c.apps.pods(ODD)]
    say(f"pods {pods}")
    st = live.cli("m1", "cluster", "status")
    machines = live.cli("m1", "machines")["items"]
    say(f"cluster: voters {len(st['voter_ids'])} machines {st['machine_count']} quorum {st['quorum_available']}; "
        f"versions {sorted({m['daemon_version'] for m in machines})}")


# ------------------------------------------------------------------------------------------------ read
def numbers(records):
    """pod_id -> {"o": [...], "e": [...], "tags": set}, from messages "<o|e> <tag> <nnnn>"."""
    out = {}
    for r in records:
        letter, tag, n = r.message.split(" ")
        d = out.setdefault(r.pod_id, {"o": [], "e": [], "tags": set(), "bad_stream": 0})
        d[letter].append(int(n))
        d["tags"].add(tag)
        if r.stream != {"o": "stdout", "e": "stderr"}[letter]:
            d["bad_stream"] += 1
    return out


def per_pod_streams(records):
    out = {}
    for r in records:
        out.setdefault((r.pod_id, r.stream), []).append(r.message)
    return out


def read_num(m, c, results):
    full_range = list(range(1, scripts.LINES + 1))
    pods = sorted(p.id for p in c.apps.pods(NUM))
    a = list(c.apps.logs(NUM))
    na = numbers(a)
    tag_of = {p: next(iter(d["tags"])) for p, d in na.items() if len(d["tags"]) == 1}
    aware = all(r.timestamp is not None and r.timestamp.utcoffset().total_seconds() == 0 for r in a)
    check(f"{m}-N1-full-read", len(a) == 2 * 2 * scripts.LINES and sorted(na) == pods and len(pods) == 2
          and all(d["o"] == full_range and d["e"] == full_range and len(d["tags"]) == 1 and d["bad_stream"] == 0
                  for d in na.values())
          and len(set(tag_of.values())) == 2 and all(r.app_id == NUM for r in a) and aware,
          records=len(a), pods=pods, per_pod={p: [len(d["o"]), len(d["e"])] for p, d in na.items()}, aware_utc=aware)
    results["full"] = a

    for letter, stream in (("e", "stderr"), ("o", "stdout")):
        r = list(c.apps.logs(NUM, stream=stream))
        n = numbers(r)
        other = "o" if letter == "e" else "e"
        check(f"{m}-N2-stream-{stream}", len(r) == 2 * scripts.LINES and all(x.stream == stream for x in r)
              and sorted(n) == pods and all(d[letter] == full_range and d[other] == [] for d in n.values()),
              records=len(r), streams=sorted({x.stream for x in r}), pods=sorted(n))
        results[stream] = r

    t = list(c.apps.logs(NUM, stream="stderr", tail=10))
    nt = numbers(t)
    last10 = list(range(scripts.LINES - 9, scripts.LINES + 1))
    check(f"{m}-N3-tail10-stderr", len(t) == 20 and sorted(nt) == pods and all(d["e"] == last10 and d["o"] == [] for d in nt.values()),
          records=len(t), per_pod={p: d["e"] for p, d in nt.items()})
    ta = list(c.apps.logs(NUM, tail=10))
    by_full = {}
    for r in a:
        by_full.setdefault(r.pod_id, []).append((r.stream, r.message))
    by_tail = {}
    for r in ta:
        by_tail.setdefault(r.pod_id, []).append((r.stream, r.message))
    check(f"{m}-N3-tail10-all-streams", len(ta) == 20 and sorted(by_tail) == pods
          and all(by_tail[p] == by_full[p][-10:] for p in pods),
          records=len(ta), per_pod_tail={p: [s[0] + " " + x.split(" ")[2] for s, x in by_tail[p]] for p in by_tail})

    for p in pods:
        r = list(c.apps.logs(NUM, pod_id=p))
        n = numbers(r)
        check(f"{m}-N4-pod_id-{p}", len(r) == 2 * scripts.LINES and all(x.pod_id == p for x in r) and list(n) == [p]
              and n[p]["tags"] == {tag_of[p]} and n[p]["o"] == full_range and n[p]["e"] == full_range,
              records=len(r), tag=tag_of[p], other_tags=sorted(set(tag_of.values()) - {tag_of[p]}))
        rt = list(c.apps.logs(NUM, pod_id=p, stream="stderr", tail=10))
        nrt = numbers(rt)
        check(f"{m}-N4-pod_id-{p}-stderr-tail10", len(rt) == 10 and list(nrt) == [p] and nrt[p]["e"] == last10
              and nrt[p]["tags"] == {tag_of[p]}, records=len(rt), numbers=nrt.get(p, {}).get("e"))
    try:
        list(c.apps.logs(NUM, pod_id=f"{NUM}:0:1"))
        outcome = "no error"
    except nca.errors.NotFoundError:
        outcome = "NotFoundError"
    except Exception as exc:  # noqa: BLE001
        outcome = f"{type(exc).__name__}: {str(exc)[:100]}"
    check(f"{m}-N5-unknown-pod", outcome == "NotFoundError", outcome=outcome)

    p = pods[0]
    got, extra, ended = [], [], []
    with c.apps.logs(NUM, follow=True, tail=10, stream="stderr", pod_id=p) as s:
        t_open = time.monotonic()
        for _ in range(10):
            got.append(next(s))
        t10 = time.monotonic() - t_open

        def more():
            try:
                extra.append(next(s))
            except StopIteration:
                ended.append("end")
            except Exception as exc:  # noqa: BLE001
                ended.append(type(exc).__name__)

        th = threading.Thread(target=more, daemon=True)
        th.start()
        th.join(3.0)
        still_open = th.is_alive() and not extra and not ended
        s.close()
        th.join(2.0)
    nf = numbers(got)
    check(f"{m}-N6-follow-tail10", [x.message.split(" ")[2] for x in got] == [f"{n:04d}" for n in last10] and list(nf) == [p]
          and still_open and not th.is_alive(), first_10_after_s=round(t10, 3), still_open_after_3s=still_open,
          ended=ended, extra=len(extra))


def parts(records):
    out = {"stdout": [], "stderr": []}
    for r in records:
        out.setdefault(r.stream, []).append(r.message)
    return out


def read_odd(m, c, results):
    r = list(c.apps.logs(ODD))
    p = parts(r)
    check(f"{m}-O-odd-app", p["stdout"] == scripts.ODD_STDOUT and p["stderr"] == scripts.ODD_STDERR and len(r) == 13
          and len({x.pod_id for x in r}) == 1 and all(x.app_id == ODD for x in r),
          records=len(r), stdout=[short(x) for x in p["stdout"]], stderr=p["stderr"],
          stdout_diff=[(i, short(a), short(b)) for i, (a, b) in enumerate(zip(p["stdout"], scripts.ODD_STDOUT)) if a != b][:4])
    results["odd"] = r
    for stream, want in (("stdout", scripts.ODD_STDOUT), ("stderr", scripts.ODD_STDERR)):
        one = list(c.apps.logs(ODD, stream=stream))
        check(f"{m}-O-odd-app-stream-{stream}", [x.message for x in one] == want and all(x.stream == stream for x in one),
              records=len(one))
    follow, end = [], time.monotonic() + 5
    with c.apps.logs(ODD, follow=True) as s:
        def drain():
            try:
                for x in s:
                    follow.append(x.message)
            except Exception:  # noqa: BLE001
                pass
        th = threading.Thread(target=drain, daemon=True)
        th.start()
        th.join(5.0)
        s.close()
        th.join(2.0)
    say(f"{m} informational: follow of the odd app yielded {len(follow)} records in 5 s, last-no-terminator "
        f"{'present' if 'last-no-terminator' in follow else 'absent'}")
    results["odd_follow"] = follow


def read_job(m, c, results, run_id):
    run = c.jobs.runs.get(run_id)
    r = list(c.jobs.runs.logs(run_id))
    p = parts(r)
    check(f"{m}-J-job-run-logs", run.state == "succeeded" and p["stdout"] == scripts.ODD_STDOUT and p["stderr"] == scripts.ODD_STDERR
          and len(r) == 13 and all(x.job_id == JOB and x.run_id == run_id and x.attempt == 1 and x.app_id is None for x in r)
          and len({x.pod_id for x in r}) == 1 and all(x.pod_id for x in r),
          state=str(run.state), records=len(r), stdout=[short(x) for x in p["stdout"]], stderr=p["stderr"],
          fields=sorted({(x.job_id, x.run_id, x.attempt, x.app_id, x.pod_id) for x in r}, key=str)[:2],
          stdout_diff=[(i, short(a), short(b)) for i, (a, b) in enumerate(zip(p["stdout"], scripts.ODD_STDOUT)) if a != b][:4])
    results["job"] = r


def read():
    with open(STATE) as f:
        run_id = json.load(f)["run_id"]
    allr = {}
    for m in CONTROLLERS:
        say(f"read through {m}")
        c = cluster_at(m)
        res = {}
        read_num(m, c, res)
        read_odd(m, c, res)
        read_job(m, c, res, run_id)
        allr[m] = res
    for key in ("full", "stderr", "stdout", "odd", "job"):
        norm = {m: per_pod_streams(allr[m][key]) for m in CONTROLLERS}
        order = {m: [(r.pod_id, r.stream, r.message) for r in allr[m][key]] for m in CONTROLLERS}
        same = all(norm[m] == norm["m1"] for m in CONTROLLERS)
        check(f"X-same-through-3-controllers-{key}", same, per_pod_stream_equal=same,
              merged_order_identical=all(order[m] == order["m1"] for m in CONTROLLERS),
              records={m: len(allr[m][key]) for m in CONTROLLERS})
    with gzip.open(os.path.join(OUT, "num-full-read-m1.tsv.gz"), "wt") as f:
        f.write("pod_id\tstream\ttimestamp\tmessage\n")
        for r in allr["m1"]["full"]:
            f.write(f"{r.pod_id}\t{r.stream}\t{r.timestamp.isoformat()}\t{r.message}\n")
    with open(os.path.join(OUT, "odd-and-job-m1.json"), "w") as f:
        json.dump({"odd_app": [(r.stream, short(r.message, 80), len(r.message)) for r in allr["m1"]["odd"]],
                   "job_run": [(r.stream, short(r.message, 80), len(r.message)) for r in allr["m1"]["job"]],
                   "odd_follow_5s": [short(x, 80) for x in allr["m1"]["odd_follow"]]}, f, indent=1)


def main():
    up0 = uptime()
    print("uptime start:", up0)
    print("python", sys.version.split()[0], "sdk", nca.__file__)
    if MODE == "all":
        deploy()
    read()
    up1 = uptime()
    print("uptime end:", up1)
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    print(f"live part: {len(CHECKS)} checks, {len(failed)} failed")
    for name in failed:
        print("FAILED", name)
    with open(os.path.join(OUT, f"live-{MODE}.json"), "w") as f:
        json.dump({"uptime_start": up0, "uptime_end": up1, "checks": CHECKS}, f, indent=1, default=str)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
