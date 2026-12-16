#!/usr/bin/env python3
"""COR-127 on a live cluster: metrics report usage per pod, on every controller, in every view.

Runs on the WSL host against a cluster made by ``up.sh`` (controllers m1, m2, m4 and worker m3).
Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX).
Exit status 1 when a required check fails. The admin key is read by live.py and never printed.

Second attempt, on the release where the ``timestamp`` of a metrics reading is the time of the newest
sample in it (a usage sample, or a pushed or scraped custom value) and the time of the read only when it
holds none, and a pod's ``cpu_usage`` and ``memory_usage`` are ``null`` once the sample is older than 60 s
(docs/api/v3.md, the paragraph "The /metrics of an app or a machine ..."). The readings of metrics views
are taken raw (``timestamp`` as the integer milliseconds on the wire) so that equality is exact.

Expectations, fixed before the run (MiB = 2**20 bytes):

* Apps (busybox from the fixture registry, ``port=None``): ``met-burn`` with 2 pods, ``max_cpu=0.5``,
  each running ``dd`` (burns a core, held to 0.5 by the cgroup quota) and ``awk`` holding a 256 MiB string;
  ``met-idle`` with 1 sleeping pod; ``met-auto`` with 1 pod and ``Autoscale(min=1, max=1, rules=[cpu 90])``
  that does a few milliseconds of random work per second, so its reading changes; ``met-stale`` with 1 pod
  (a ``dd`` held to 0.2 core and a 128 MiB string) pinned to worker m3 by a machine label, which the stale
  test silences; ``met-zero`` with ``scale=0`` (declared, no pod).
* A. Within 90 s of the deploy being ready, on EACH controller (m1, m2, m4), ``apps.pods`` shows both burner pods
  with ``cpu_usage`` in [0.4, 0.6] and ``memory_usage`` in [240, 280] MiB, the ``met-idle`` pod below 0.05 core,
  and ``apps.metrics("met-burn")`` and ``cluster.metrics()`` carry a usage. Afterwards every reading of a burner
  in the polling window (about 125 s, one sweep of the three controllers per second) is counted against the
  same bounds.
* B. Independent measurement on the machine that hosts the container (cgroup ``cpu.stat usage_usec`` and
  ``memory.current - inactive_file``, once a second): the burners' mean over the polling window is in the same
  bounds (the load is real), and each API sample is recorded beside the cgroup value of the 3 s before it was
  first seen.
* C. Agreement within 10 % (floor 0.005 core, 1 MiB for values near zero): in 3 rounds per controller the
  app, machine and cluster readings are compared with the sums of the pod readings of the same sample set.
  Pairing: pods are read, then every view, then the pods again; the round counts only when both pod reads
  are identical (no new sample arrived in between), else it is repeated (at most 6 times). Then each view of
  one round is compared across the three controllers, and where a view has the same cpu and memory on all
  three controllers its ``timestamp`` must be the same too (the same sample set).
* D. Age, from the new ``timestamp``. For every reading of an app, machine or cluster view that holds a usage
  sample and no custom value, age = (end of the request) - ``timestamp``; the maximum per view and controller is
  kept for the whole run (poll, custom phase, scale to zero; not the stale test, which has its own bounds).
  Bounds: 60 s for every view; 15 s (the autoscale interval) for the ``met-auto`` app view. The age of a pod
  in ``apps.pods`` is taken from a view that holds that pod's sample alone (the app view of a one-pod app, or
  a machine view with one sampled pod) when the view's cpu and memory equal the pod's. No reading may carry a
  ``timestamp`` after the end of its request (more than 5 ms); a reading without usage and custom value carries
  the time of its own request; the ``met-idle`` view must show an age of at least 5 s at some reading (its
  samples are about 22.5 s apart, so a ``timestamp`` that always equals the read time fails); per view and
  controller the ``timestamp`` never decreases in the poll.
* E. Custom metrics, ``met-idle`` (one running pod) and ``met-zero`` (no pod), read every 200 ms from every
  controller. The push is made right after a new usage sample was seen, so that for about 22 s the newest
  sample of the reading is the push. (1) ``queue`` = 42 pushed through m4 with an explicit ``timestamp`` P:
  within 30 s on every controller, the first reading that contains it has ``timestamp`` == P exactly, all
  readings with it carry P until a newer usage sample arrives, afterwards a ``timestamp`` > P, at most the
  read time, never decreasing, equal on the three controllers. (2) ``queue2`` = 42 pushed through m2 without a
  timestamp: the same, with P the time the cluster received the push (between the client's clock before the
  call and after the answer, +-5 ms), equal on the three controllers. (3) ``queue`` = 43 through m2: 43 is the
  value, its first reading carries P'. (4) On ``met-zero``: a reading before any push carries the time of the
  read; ``probe`` = 7 pushed with a ``timestamp`` 20 s in the past: every reading carries that time exactly
  and keeps it; then ``now`` = 8 pushed without one: every reading carries the push time, the same on the
  three controllers, and keeps it 15 s later (no sample arrives, so the time does not move with the clock).
* F. ``cluster.deploy`` of ``met-burn`` with ``scale=0``: within 60 s of the call, on every controller, the
  burner pods carry no usage in ``apps.pods``, ``apps.metrics("met-burn")`` has no usage, ``cluster.metrics()``
  and ``machines.metrics(host)`` are within 10 % (+0.02 core, +1 MiB) of the sum of the remaining pods'
  readings read in the same sweep, and the other apps still report.
* G. A stale sample. ``met-stale``'s pod is on worker m3; after a fresh sample was seen, ``systemctl stop nca``
  on m3 (its pod then gets no new sample). S = the ``timestamp`` of its last sample, read from the app view.
  Every 0.5 s every controller is asked for the pod list, the ``met-stale`` app view, the m3 machine view and
  the cluster view. A view "holds the pod" when the pod's reading is not null (pod list), when its usage is not
  null (app view), or when its memory exceeds the sum of the other pods' non-null memory in its scope by more
  than half the pod's memory (machine and cluster views). Expected: (1) every reading that STARTED more than
  60 s after S does not hold the pod, in all four views on every controller (the first reading that does not
  is expected within about one poll period after S+60 s); (2) a reading that ENDED before S+60 s does hold it
  (a pod is not nulled early; not required); (3) while it is held, the app view's ``timestamp`` is S (it does
  not follow the clock); (4) once it is not, the app view carries the time of its read; (5) after
  ``systemctl start nca`` the pod's usage is back in all four views within 60 s of the start, on every
  controller, with a ``timestamp`` after the start.
* Order: load gate, deploy, A to D (poll), E, F, G. The one-minute load is read before the deploy; above 14 the
  run waits up to 15 minutes for a quieter moment.
"""
import gzip
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Autoscale, Cluster, Metric  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
CTRL = ["m1", "m2", "m4"]
MACH = ["m1", "m2", "m3", "m4"]
PODAPPS = ["met-burn", "met-idle", "met-auto", "met-stale"]
APPS = PODAPPS + ["met-zero"]
MIB = 1 << 20
BURN_CPU, BURN_MEM, IDLE_CPU = (0.4, 0.6), (240 * MIB, 280 * MIB), 0.05
POLL_S, ROUND_AT = 125.0, (60.0, 80.0, 100.0)
LOAD_LIMIT, LOAD_WAIT_S = 14.0, 900.0
DET = "m1"  # the controller watched for "a new sample arrived" (any would do; all hold every sample)
LABEL = ("cor127", "stale")
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
BURN = ["sh", "-c", 'trap "exit 0" TERM; dd if=/dev/zero of=/dev/null & '
        'awk \'BEGIN{a=sprintf("%268435456s","x"); while(1) system("sleep 3")}\' & wait']
BURN_SMALL = ["sh", "-c", 'trap "exit 0" TERM; dd if=/dev/zero of=/dev/null & '
              'awk \'BEGIN{a=sprintf("%134217728s","x"); while(1) system("sleep 3")}\' & wait']
IDLE = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
LIGHT = ["sh", "-c", 'trap "exit 0" TERM; while :; do i=0; n=$((RANDOM % 30000)); '
         'while [ $i -lt $n ]; do i=$((i+1)); done; sleep 1 & wait $!; done']
RESULTS = {"checks": [], "notes": []}
T0 = time.monotonic()
RAW = {"sweeps": [], "rounds": [], "custom": [], "zero": [], "stale": []}
TALLY = {"on": True}
AGE = {}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s load {loadavg()}] {text}", flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["notes"].append({"note": name, "uptime": uptime(), **data})
    say(f"{name} {json.dumps(data, default=str)[:700]}")


def mid(m):
    return "%016d" % int(m[1:])


def host_of(machine_id):
    return "m" + str(int(machine_id))


def ms_dt(ms):
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)


def now_ms():
    return int(time.time() * 1000)


def burn_app(scale):
    return App("met-burn", image=IMG, port=None, scale=scale, reserved_cpu=0.1, max_cpu=0.5,
               reserved_memory="300Mi", max_memory="768Mi", command=BURN)


def small_apps():
    return [App("met-idle", image=IMG, port=None, scale=1, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="32Mi", max_memory="64Mi", command=IDLE),
            App("met-auto", image=IMG, port=None, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="32Mi", max_memory="64Mi", command=LIGHT,
                scale=Autoscale(min=1, max=1, rules=[Metric.cpu(target=90)])),
            App("met-stale", image=IMG, port=None, scale=1, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="160Mi", max_memory="384Mi", command=BURN_SMALL, requires={LABEL[0]: LABEL[1]}),
            App("met-zero", image=IMG, port=None, scale=0, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="32Mi", max_memory="64Mi", command=IDLE)]


KEY = live.api_key()
CL = {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s") for m in CTRL}


def p_app(app):
    return f"/v3/apps/{app}/metrics"


def p_mach(x):
    return f"/v3/machines/{mid(x)}/metrics"


P_CLUSTER = "/v3/cluster/metrics"


def tally(m, name, r):
    """Age statistics of one raw reading (see D in the docstring)."""
    if r["custom"]:
        return
    a = AGE.setdefault((name, m), {"n": 0, "with_usage": 0, "max_age": None, "min_age": None, "no_sample": 0,
                                   "no_sample_bad": 0, "future": 0})
    a["n"] += 1
    ts = r["ts"] / 1000.0
    if r["cpu"] is None and r["mem"] is None:
        a["no_sample"] += 1
        if not (r["t0"] - 0.005 <= ts <= r["t1"] + 0.005):
            a["no_sample_bad"] += 1
        return
    a["with_usage"] += 1
    hi, lo = r["t1"] - ts, r["t0"] - ts
    a["max_age"] = hi if a["max_age"] is None else max(a["max_age"], hi)
    a["min_age"] = lo if a["min_age"] is None else min(a["min_age"], lo)
    if lo < -0.005:
        a["future"] += 1


def view(m, name, path, record=True):
    """One raw metrics reading through controller ``m``; the timestamp stays the integer milliseconds."""
    t0 = time.time()
    d = CL[m].apps._transport.request("GET", path)
    t1 = time.time()
    r = {"t0": t0, "t1": t1, "ts": int(d["timestamp"]), "cpu": d.get("cpu_usage"), "mem": d.get("memory_usage"),
         "custom": dict(d.get("custom") or {})}
    if record and TALLY["on"]:
        tally(m, name, r)
    return r


def pods_of(c, apps=PODAPPS):
    out = {}
    for app in apps:
        for p in c.apps.pods(app):
            out[p.id] = {"app": app, "slot": p.slot, "machine": p.machine_id, "state": p.state,
                         "cpu": p.cpu_usage, "mem": p.memory_usage, "max_cpu": p.max_cpu}
    return out


def all_views(m, record=True):
    v = {f"app:{a}": view(m, f"app:{a}", p_app(a), record) for a in PODAPPS}
    for x in MACH:
        v[f"machine:{x}"] = view(m, f"machine:{x}", p_mach(x), record)
    v["cluster"] = view(m, "cluster", P_CLUSTER, record)
    return v


def sweep(m):
    c = CL[m]
    t = time.time()
    row = {"t": t, "ctrl": m}
    try:
        row["pods"] = pods_of(c)
        row["views"] = all_views(m)
        row["read_end"] = time.time()
    except Exception as e:  # noqa: BLE001
        row["error"] = repr(e)[:300]
    return row


def in_bounds(row):
    """True when this controller's sweep shows the burners, idle and auto pods as expected."""
    pods = row.get("pods") or {}
    burn = [p for p in pods.values() if p["app"] == "met-burn"]
    idle = [p for p in pods.values() if p["app"] == "met-idle"]
    auto = [p for p in pods.values() if p["app"] == "met-auto"]
    if len(burn) != 2 or len(idle) != 1 or len(auto) != 1:
        return False
    for p in burn:
        if p["cpu"] is None or p["mem"] is None:
            return False
        if not (BURN_CPU[0] <= p["cpu"] <= BURN_CPU[1] and BURN_MEM[0] <= p["mem"] <= BURN_MEM[1]):
            return False
    if idle[0]["cpu"] is None or not idle[0]["cpu"] < IDLE_CPU:
        return False
    if auto[0]["cpu"] is None:
        return False
    return row["views"]["app:met-burn"]["cpu"] is not None and row["views"]["cluster"]["cpu"] is not None


def close(a, b, floor):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= max(0.10 * max(abs(a), abs(b)), floor)


def total(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


# ----------------------------------------------------------------------------- independent cgroup samples

SAMPLER = r"""#!/bin/sh
out=$1; shift
echo $$ > /tmp/c127-sampler.pid
while :; do
  t=$(date +%s.%N)
  for lp in "$@"; do
    l=${lp%%=*}; p=${lp#*=}
    c=$(sed -n 's/^usage_usec //p' /sys/fs/cgroup$p/cpu.stat 2>/dev/null)
    m=$(cat /sys/fs/cgroup$p/memory.current 2>/dev/null)
    i=$(sed -n 's/^inactive_file //p' /sys/fs/cgroup$p/memory.stat 2>/dev/null)
    a=$(sed -n 's/^anon //p' /sys/fs/cgroup$p/memory.stat 2>/dev/null)
    echo "$t $l ${c:--} ${m:--} ${i:--} ${a:--}"
  done >> $out
  sleep 1
done
"""
SAMPLED = {}  # machine -> {label: cgroup path}


def start_samplers(pods):
    by_machine = {}
    for pid, p in pods.items():
        by_machine.setdefault(host_of(p["machine"]), []).append(p)
    for m, plist in by_machine.items():
        args = []
        for p in plist:
            label = f"{p['app']}/main/{p['slot']}"
            cid = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={label}").split()
            if len(cid) != 1:
                note("container not found", machine=m, label=label, ids=cid)
                continue
            pid1 = live.mx(m, "docker", "inspect", "-f", "{{.State.Pid}}", cid[0]).strip()
            cg = live.mx(m, "sh", "-c", f"sed -n 's/^0:://p' /proc/{pid1}/cgroup").strip()
            args.append(f"{label}={cg}")
            SAMPLED.setdefault(m, {})[label] = cg
        live.mx(m, "sh", "-c", "cat > /tmp/c127-sampler.sh; : > /tmp/c127-cg.log", input=SAMPLER)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c127-sampler.sh", "/tmp/c127-cg.log", *args],
                       check=True)
    note("cgroup samplers started", cgroups=SAMPLED)


def stop_samplers():
    series = {}
    for m in SAMPLED:
        try:
            live.mx(m, "sh", "-c", "kill $(cat /tmp/c127-sampler.pid)", check=False)
            text = live.mx(m, "cat", "/tmp/c127-cg.log")
        except Exception as e:  # noqa: BLE001
            note("sampler read failed", machine=m, error=repr(e))
            continue
        for line in text.splitlines():
            f = line.split()
            if len(f) != 6 or "-" in f[2:5]:
                continue
            t, label, cpu, cur, inact, anon = f
            series.setdefault(label, []).append((float(t), int(cpu), int(cur), int(inact), int(anon)))
    return series


def cg_cpu(series, label, t1, t2):
    """Mean cores of the cgroup between the last sample at or before t1 and the last one at or before t2
    (the sampler is stopped a moment after the poll, so the last sample can lie before t2)."""
    s = series.get(label, [])
    lo = max((x for x in s if x[0] <= t1), key=lambda x: x[0], default=None)
    hi = max((x for x in s if x[0] <= t2), key=lambda x: x[0], default=None)
    if lo is None or hi is None or hi[0] - lo[0] < 0.8 * (t2 - t1):
        return None
    return (hi[1] - lo[1]) / 1e6 / (hi[0] - lo[0])


def cg_mem(series, label, t):
    s = [x for x in series.get(label, []) if x[0] <= t]
    if not s:
        return None
    x = s[-1]
    return x[2] - x[3], x[4]


# ----------------------------------------------------------------------------- agreement round

def agreement_round(m, label):
    c = CL[m]
    for attempt in range(1, 7):
        a = pods_of(c)
        views = {"apps": {app: view(m, f"app:{app}", p_app(app)) for app in APPS},
                 "machines": {x: view(m, f"machine:{x}", p_mach(x)) for x in MACH},
                 "cluster": view(m, "cluster", P_CLUSTER)}
        b = pods_of(c)
        same = {k: (v["cpu"], v["mem"]) for k, v in a.items()} == {k: (v["cpu"], v["mem"]) for k, v in b.items()}
        if same:
            break
        time.sleep(0.3)
    rec = {"ctrl": m, "round": label, "attempts": attempt, "paired": same, "t": time.time(), "pods": a, "views": views,
           "mismatches": []}
    if not same:
        return rec

    def cmp(name, v, plist):
        for field, floor in (("cpu", 0.005), ("mem", MIB)):
            want, got = total(p[field] for p in plist), v[field]
            if not close(want, got, floor):
                rec["mismatches"].append({"view": name, "field": field, "sum_of_pods": want, "view_value": got})

    for app in APPS:
        cmp(f"app:{app}", views["apps"][app], [p for p in a.values() if p["app"] == app])
    for x in MACH:
        cmp(f"machine:{x}", views["machines"][x], [p for p in a.values() if p["machine"] == mid(x)])
    cmp("cluster", views["cluster"], list(a.values()))
    return rec


def cross_controller(rounds):
    """Per round label, every view value across the three controllers within 10 %, and the same timestamp
    wherever the usage of a view is identical on all of them."""
    out = []
    for label in sorted({r["round"] for r in rounds}):
        rs = [r for r in rounds if r["round"] == label and r["paired"]]
        if len(rs) < len(CTRL):
            out.append({"round": label, "problem": f"only {len(rs)} paired controllers"})
            continue
        keys = [("pod", k, f) for k in rs[0]["pods"] for f in ("cpu", "mem")]
        keys += [("app", a, f) for a in APPS for f in ("cpu", "mem")]
        keys += [("machine", x, f) for x in MACH for f in ("cpu", "mem")]
        keys += [("cluster", "cluster", f) for f in ("cpu", "mem")]
        bad, identical, ts_bad, ts_same, ts_compared = [], 0, [], 0, 0

        def get(r, kind, k, f):
            if kind == "pod":
                return (r["pods"].get(k) or {}).get(f)
            if kind == "app":
                return r["views"]["apps"][k][f]
            if kind == "machine":
                return r["views"]["machines"][k][f]
            return r["views"]["cluster"][f]

        for kind, k, f in keys:
            vals = [get(r, kind, k, f) for r in rs]
            floor = 0.005 if f == "cpu" else MIB
            if all(close(vals[0], v, floor) for v in vals[1:]):
                identical += all(v == vals[0] for v in vals)
            else:
                bad.append({"view": f"{kind}:{k}", "field": f, "values": vals})
        for kind, k in [("app", a) for a in APPS] + [("machine", x) for x in MACH] + [("cluster", "cluster")]:
            cpus = [get(r, kind, k, "cpu") for r in rs]
            mems = [get(r, kind, k, "mem") for r in rs]
            if cpus[0] is None or any(v != cpus[0] for v in cpus) or any(v != mems[0] for v in mems):
                continue
            ts = [(r["views"]["apps"][k] if kind == "app" else r["views"]["machines"][k] if kind == "machine"
                   else r["views"]["cluster"])["ts"] for r in rs]
            ts_compared += 1
            if all(t == ts[0] for t in ts):
                ts_same += 1
            else:
                ts_bad.append({"view": f"{kind}:{k}", "timestamps_ms": ts})
        out.append({"round": label, "values": len(keys), "identical": identical, "disagree": bad,
                    "timestamps_compared": ts_compared, "timestamps_identical": ts_same, "timestamps_differ": ts_bad})
    return out


# ----------------------------------------------------------------------------- age and freshness from the poll

def freshness(sweeps):
    """Per (controller, pod) the time since the displayed reading was first seen, over the poll (pod view,
    which carries no timestamp)."""
    res = {}
    series = {}
    for row in sweeps:
        if "error" in row:
            continue
        for pid, p in (row.get("pods") or {}).items():
            series.setdefault((row["ctrl"], pid, p["app"]), []).append((row["t"], row["read_end"], p["cpu"], p["mem"]))
    for (ctrl, pid, app), s in series.items():
        first, last, changes, worst, gaps = None, None, 0, 0.0, []
        for t0, t1, cpu, mem in s:
            cur = (cpu, mem)
            if cur != last:
                if last is not None:
                    changes += 1
                    gaps.append(t0 - first)
                first, last = t0, cur
            if cur != (None, None):
                worst = max(worst, t1 - first)
        res[f"{ctrl} {pid}"] = {"app": app, "changes": changes, "max_unchanged_s": round(worst, 2),
                                "gaps_s": [round(g, 1) for g in gaps]}
    return res


def pod_ages(sweeps):
    """Age of the pod readings of ``apps.pods``: for each pod reading that equals the whole usage of a view that
    holds that pod's sample alone (app view of a one-sampled-pod app, or machine view with one sampled pod),
    age = end of that view's request - the view's timestamp. Per controller: max and the pairs counted."""
    res = {m: {"pairs": 0, "max_age": None, "per_pod": {}} for m in CTRL}
    for row in sweeps:
        if "error" in row:
            continue
        pods = row["pods"]
        for pid, p in pods.items():
            if p["cpu"] is None:
                continue
            cands = []
            same_app = [q for q in pods.values() if q["app"] == p["app"] and q["cpu"] is not None]
            if len(same_app) == 1:
                cands.append(row["views"][f"app:{p['app']}"])
            same_m = [q for q in pods.values() if q["machine"] == p["machine"] and q["cpu"] is not None]
            if len(same_m) == 1:
                cands.append(row["views"][f"machine:{host_of(p['machine'])}"])
            for v in cands:
                if v["cpu"] == p["cpu"] and v["mem"] == p["mem"] and not v["custom"]:
                    age = v["t1"] - v["ts"] / 1000.0
                    r = res[row["ctrl"]]
                    r["pairs"] += 1
                    r["max_age"] = age if r["max_age"] is None else max(r["max_age"], age)
                    pp = r["per_pod"].setdefault(pid, 0.0)
                    r["per_pod"][pid] = max(pp, age)
    return res


# ----------------------------------------------------------------------------- custom metrics

def wait_new_sample(app, timeout=60.0):
    """Returns when the app view's timestamp changes (a new usage sample reached controller DET)."""
    r0 = view(DET, f"app:{app}", p_app(app), record=False)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        r = view(DET, f"app:{app}", p_app(app), record=False)
        if r["ts"] != r0["ts"]:
            return r0, r
        time.sleep(0.05)
    return r0, None


def watch(app, seconds, every=0.2, extra=None):
    rows = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        s0 = time.monotonic()
        for m in CTRL:
            try:
                r = view(m, f"app:{app}", p_app(app))
            except Exception as e:  # noqa: BLE001
                rows.append({"ctrl": m, "error": repr(e)[:200]})
                continue
            rows.append({"ctrl": m, **r})
        time.sleep(max(0.0, every - (time.monotonic() - s0)))
    return rows


def push_phase(tag, app, name, value, via, explicit_ms=None, seconds=30.0, wait_sample=True):
    """Push (after a new sample was seen when ``wait_sample``), watch every controller, analyse. Returns analysis."""
    prev = None
    fresh = None
    if wait_sample:
        prev, fresh = wait_new_sample(app)
        if fresh is None:
            note(f"{tag}: no new usage sample within 60 s on {DET}; pushing anyway")
    lo = now_ms() - 2
    wall0 = time.time()
    m0 = time.monotonic()
    CL[via].apps.metrics_push(app, name, value, **({} if explicit_ms is None else {"timestamp": ms_dt(explicit_ms)}))
    ack = time.monotonic() - m0
    hi = now_ms() + 5
    rows = watch(app, seconds)
    if explicit_ms is not None:
        lo = hi = explicit_ms
    rec = {"tag": tag, "app": app, "name": name, "value": value, "via": via, "explicit_ms": explicit_ms, "push_wall": wall0,
           "lo": lo, "hi": hi, "ack_s": round(ack, 3), "previous_sample_ts": prev and prev["ts"],
           "new_sample_ts_seen_before_push": fresh and fresh["ts"], "rows": rows}
    RAW["custom"].append(rec)
    return analyse_push(rec)


def analyse_push(rec):
    name, value, lo, hi, wall0 = rec["name"], rec["value"], rec["lo"], rec["hi"], rec["push_wall"]
    res = {}
    for m in CTRL:
        rs = [r for r in rec["rows"] if r["ctrl"] == m and "error" not in r and r["custom"].get(name) == value]
        if not rs:
            res[m] = {"seen": False}
            continue
        at_push = [r for r in rs if lo <= r["ts"] <= hi]
        newer = [r for r in rs if r["ts"] > hi]
        older = [r for r in rs if r["ts"] < lo]
        first_newer = newer[0] if newer else None
        res[m] = {
            "seen": True, "first_seen_after_push_s": round(rs[0]["t1"] - wall0, 3), "first_ts": rs[0]["ts"],
            "first_is_push_time": lo <= rs[0]["ts"] <= hi, "readings": len(rs), "at_push_time": len(at_push),
            "newer": len(newer), "older": len(older), "push_time_ts_values": sorted({r["ts"] for r in at_push}),
            "monotone": all(a["ts"] <= b["ts"] for a, b in zip(rs, rs[1:])),
            "push_time_readings_before_newer": (not newer) or all(r["t0"] < first_newer["t0"] for r in at_push),
            "newer_not_in_future": all(r["ts"] <= r["t1"] * 1000 + 5 for r in newer),
            "first_newer_ts": first_newer["ts"] if first_newer else None,
            "first_newer_seen_after_push_s": round(first_newer["t1"] - wall0, 2) if first_newer else None,
            "newer_ts_values": sorted({r["ts"] for r in newer})[:5],
            "gap_previous_sample_to_newer_s": (round((first_newer["ts"] - rec["previous_sample_ts"]) / 1000.0, 2)
                                                if first_newer and rec["previous_sample_ts"] else None),
            "cpu_mem_at_first_newer": first_newer and [first_newer["cpu"], first_newer["mem"]],
        }
    return res


def check_push(tag, rec_res, explicit, expect_newer=True):
    tags = [r for r in rec_res.values() if r.get("seen")]
    check(f"E.{tag}.visible_on_every_controller_within_30s", len(tags) == len(CTRL),
          first_seen_after_push_s={m: v.get("first_seen_after_push_s") for m, v in rec_res.items()})
    check(f"E.{tag}.first_reading_carries_push_time", all(v.get("first_is_push_time") for v in rec_res.values()),
          first_ts={m: v.get("first_ts") for m, v in rec_res.items()})
    ts_set = {t for v in tags for t in v["push_time_ts_values"]}
    check(f"E.{tag}.push_time_is_one_value_on_every_controller", len(ts_set) == 1 and all(v["older"] == 0 for v in tags),
          push_time_values=sorted(ts_set), older={m: v.get("older") for m, v in rec_res.items()})
    check(f"E.{tag}.push_time_kept_until_a_newer_sample", all(v["push_time_readings_before_newer"] and v["monotone"]
                                                              for v in tags),
          at_push_time={m: v.get("at_push_time") for m, v in rec_res.items()})
    if expect_newer:
        check(f"E.{tag}.later_readings_carry_a_newer_usage_sample_time",
              len(tags) == len(CTRL) and all(v["newer"] > 0 and v["newer_not_in_future"] for v in tags),
              newer={m: v.get("newer") for m, v in rec_res.items()},
              first_newer_seen_after_push_s={m: v.get("first_newer_seen_after_push_s") for m, v in rec_res.items()})
        newer_set = {v["first_newer_ts"] for v in tags if v["first_newer_ts"]}
        check(f"E.{tag}.newer_sample_time_equal_on_every_controller", len(newer_set) == 1, first_newer_ts=sorted(newer_set))
        gaps = {m: v.get("gap_previous_sample_to_newer_s") for m, v in rec_res.items()}
        check(f"E.{tag}.newer_time_is_about_one_sampling_period_after_the_previous", all(
            g is not None and 20.0 <= g <= 26.0 for g in gaps.values()), required=False, gaps_s=gaps)


def custom_phase():
    note("custom metric phase")
    # (1) value 42, explicit timestamp, through m4
    w = wait_new_sample("met-idle")
    p_ms = now_ms()
    prev, fresh = w
    lo = p_ms
    wall0 = time.time()
    m0 = time.monotonic()
    CL["m4"].apps.metrics_push("met-idle", "queue", 42, timestamp=ms_dt(p_ms))
    ack = time.monotonic() - m0
    rows = watch("met-idle", 30.0)
    rec = {"tag": "explicit", "app": "met-idle", "name": "queue", "value": 42, "via": "m4", "explicit_ms": p_ms,
           "push_wall": wall0, "lo": lo, "hi": p_ms, "ack_s": round(ack, 3), "previous_sample_ts": prev["ts"],
           "new_sample_ts_seen_before_push": fresh and fresh["ts"], "rows": rows}
    RAW["custom"].append(rec)
    res1 = analyse_push(rec)
    note("push 42 with explicit timestamp", ack_s=rec["ack_s"], P_ms=p_ms, previous_sample_ts=prev["ts"],
         new_sample_seen=bool(fresh), analysis=res1)
    check_push("explicit_timestamp_42", res1, True)
    check("E.explicit_timestamp_42.push_time_equals_requested_ms", all(
        v.get("push_time_ts_values") == [p_ms] for v in res1.values()), requested_ms=p_ms,
        values={m: v.get("push_time_ts_values") for m, v in res1.items()})
    # (2) value 42 under another name, no timestamp, through m2
    res2 = push_phase("default_timestamp_42", "met-idle", "queue2", 42, "m2", None, 30.0)
    note("push 42 without timestamp", analysis=res2)
    check_push("default_timestamp_42", res2, False, expect_newer=True)
    rec2 = RAW["custom"][-1]
    check("E.default_timestamp_42.push_time_inside_the_call", all(
        v.get("push_time_ts_values") and rec2["lo"] <= v["push_time_ts_values"][0] <= rec2["hi"] for v in res2.values()
        if v.get("seen")) and any(v.get("seen") for v in res2.values()), lo_ms=rec2["lo"], hi_ms=rec2["hi"],
        values={m: v.get("push_time_ts_values") for m, v in res2.items()})
    # (3) value 43 (the latest value wins), through m2, no timestamp, short watch
    res3 = push_phase("latest_43", "met-idle", "queue", 43, "m2", None, 6.0, wait_sample=False)
    note("push 43", analysis=res3)
    tags3 = [v for v in res3.values() if v.get("seen")]
    check("E.latest_43.visible_on_every_controller", len(tags3) == len(CTRL),
          first_seen_after_push_s={m: v.get("first_seen_after_push_s") for m, v in res3.items()})
    rec3 = RAW["custom"][-1]
    check("E.latest_43.first_reading_ts_at_least_push_time_and_not_in_future", all(
        rec3["lo"] <= v["first_ts"] for v in tags3), required=True, first_ts={m: v.get("first_ts") for m, v in res3.items()})
    time.sleep(3)
    again = {m: view(m, "app:met-idle", p_app("met-idle"), record=False)["custom"] for m in CTRL}
    check("E.latest_stays_43_and_42_of_queue2_stays", all(v.get("queue") == 43 and v.get("queue2") == 42
                                                          for v in again.values()), values=again)
    others = {m: [view(m, "app:met-burn", p_app("met-burn"), record=False)["custom"],
                  view(m, "cluster", P_CLUSTER, record=False)["custom"],
                  view(m, "machine:m1", p_mach("m1"), record=False)["custom"]] for m in CTRL}
    check("E.custom_only_in_its_app_view", all(all("queue" not in d for d in v) for v in others.values()), required=False,
          other_views=others)

    # (4) an app with no running pod
    note("custom metric phase, app without a pod")
    pre = {m: view(m, "app:met-zero", p_app("met-zero"), record=False) for m in CTRL}
    check("E.nopod.reading_before_any_push_carries_the_read_time", all(
        v["cpu"] is None and not v["custom"] and v["t0"] * 1000 - 5 <= v["ts"] <= v["t1"] * 1000 + 5 for v in pre.values()),
        readings={m: {"ts": v["ts"], "t0_ms": round(v["t0"] * 1000), "t1_ms": round(v["t1"] * 1000)} for m, v in pre.items()})
    p_past = now_ms() - 20000
    wall0 = time.time()
    CL["m4"].apps.metrics_push("met-zero", "probe", 7, timestamp=ms_dt(p_past))
    rows_a = watch("met-zero", 8.0)
    ra = {"tag": "nopod_past", "app": "met-zero", "name": "probe", "value": 7, "via": "m4", "explicit_ms": p_past, "push_wall": wall0,
          "lo": p_past, "hi": p_past, "previous_sample_ts": None, "rows": rows_a}
    RAW["custom"].append(ra)
    an_a = analyse_push(ra)
    note("no-pod app, push with a timestamp 20 s in the past", P_ms=p_past, analysis=an_a)
    seen_a = [v for v in an_a.values() if v.get("seen")]
    check("E.nopod_past.every_reading_carries_the_pushed_time", len(seen_a) == len(CTRL) and all(
        v["push_time_ts_values"] == [p_past] and v["at_push_time"] == v["readings"] for v in seen_a),
        requested_ms=p_past, values={m: v.get("push_time_ts_values") for m, v in an_a.items()},
        readings={m: v.get("readings") for m, v in an_a.items()})
    lo2 = now_ms() - 2
    wall1 = time.time()
    CL["m2"].apps.metrics_push("met-zero", "now", 8)
    hi2 = now_ms() + 5
    rows_b = watch("met-zero", 15.0)
    rb = {"tag": "nopod_now", "app": "met-zero", "name": "now", "value": 8, "via": "m2", "explicit_ms": None, "push_wall": wall1,
          "lo": lo2, "hi": hi2, "previous_sample_ts": None, "rows": rows_b}
    RAW["custom"].append(rb)
    an_b = analyse_push(rb)
    note("no-pod app, push without a timestamp", analysis=an_b)
    seen_b = [v for v in an_b.values() if v.get("seen")]
    vals_b = {t for v in seen_b for t in v["push_time_ts_values"]}
    check("E.nopod_now.every_reading_carries_the_push_time_and_keeps_it_15s", len(seen_b) == len(CTRL) and len(vals_b) == 1 and all(
        v["at_push_time"] == v["readings"] for v in seen_b),
        window_ms=[lo2, hi2], values=sorted(vals_b), readings={m: v.get("readings") for m, v in an_b.items()},
        first_seen_after_push_s={m: v.get("first_seen_after_push_s") for m, v in an_b.items()})
    # the older probe sample is still in the map but the newest sample is `now`; the app has no usage
    check("E.nopod_now.no_usage_in_the_reading", all(r["cpu"] is None and r["mem"] is None for r in rows_b if "error" not in r),
          required=True)


# ----------------------------------------------------------------------------- stale sample (worker daemon stopped)

def holds_pod(kind, row, stale_pid, mem_stale, host):
    """Whether view ``kind`` of this poll row holds the stale pod's usage; (held, t0, t1)."""
    pods = row["pods"]
    if kind == "pod":
        p = pods.get(stale_pid) or next((q for q in pods.values() if q["app"] == "met-stale"), None)
        if p is None:
            return False, row["tp0"], row["tp1"]
        return (p["cpu"] is not None or p["mem"] is not None), row["tp0"], row["tp1"]
    if kind == "app":
        v = row["views"]["app:met-stale"]
        return (v["cpu"] is not None or v["mem"] is not None), v["t0"], v["t1"]
    v = row["views"][f"machine:{host}"] if kind == "machine" else row["views"]["cluster"]
    scope = [q for q in pods.values() if q["app"] != "met-stale" and (kind == "cluster" or q["machine"] == mid(host))]
    others = sum(q["mem"] or 0 for q in scope)
    return (v["mem"] or 0) - others >= 0.5 * mem_stale, v["t0"], v["t1"]


def stale_phase():
    note("stale phase: stop the daemon of the worker")
    TALLY["on"] = False
    pods = pods_of(CL["m2"])
    sp = [(pid, p) for pid, p in pods.items() if p["app"] == "met-stale"]
    stale_pid, stale = sp[0]
    host = host_of(stale["machine"])
    alive = [m for m in CTRL if m != host]
    containers_before = live.mx(host, "docker", "ps", "-q").split()
    r0, fresh = wait_new_sample("met-stale")
    before_stop = view(DET, "app:met-stale", p_app("met-stale"), record=False)
    t_stop = time.time()
    live.mx(host, "systemctl", "stop", "nca", timeout=120)
    t_stopped = time.time()
    containers_after = live.mx(host, "docker", "ps", "-q").split()
    note("daemon stopped", host=host, stop_call_s=round(t_stopped - t_stop, 2), pod=stale_pid, pod_state=stale["state"],
         last_view_before_stop=before_stop, containers_before=len(containers_before), containers_after=len(containers_after))
    rows = []
    settle = t_stopped + 3.0
    s_ms = None
    end_poll = None
    try:
        while True:
            s0 = time.monotonic()
            for m in alive:
                tp0 = time.time()
                try:
                    pds = pods_of(CL[m])
                    tp1 = time.time()
                    v = {"app:met-stale": view(m, "app:met-stale", p_app("met-stale"), record=False),
                         f"machine:{host}": view(m, f"machine:{host}", p_mach(host), record=False),
                         "cluster": view(m, "cluster", P_CLUSTER, record=False)}
                except Exception as e:  # noqa: BLE001
                    rows.append({"ctrl": m, "error": repr(e)[:200], "tp0": tp0})
                    continue
                rows.append({"ctrl": m, "tp0": tp0, "tp1": tp1, "pods": pds, "views": v})
                a = v["app:met-stale"]
                if tp0 >= settle and a["cpu"] is not None:
                    s_ms = max(s_ms or 0, a["ts"])
            if s_ms is not None and end_poll is None:
                end_poll = s_ms / 1000.0 + 75.0
            if end_poll is not None and time.time() > end_poll:
                break
            if time.time() > t_stopped + 200:
                break
            time.sleep(max(0.0, 0.5 - (time.monotonic() - s0)))
    finally:
        pass
    t_start = time.time()
    live.mx(host, "systemctl", "start", "nca", timeout=120)
    note("daemon started", host=host, start_call_s=round(time.time() - t_start, 2))
    ret = {m: {} for m in alive}
    ret_rows = []
    first_back = {}
    mem_stale = max((q["mem"] for r in rows if "pods" in r for q in r["pods"].values()
                     if q["app"] == "met-stale" and q["mem"]), default=0)
    while time.time() - t_start < 120 and not all(len(ret[m]) == 4 for m in alive):
        s0 = time.monotonic()
        for m in alive:
            tp0 = time.time()
            try:
                pds = pods_of(CL[m])
                tp1 = time.time()
                v = {"app:met-stale": view(m, "app:met-stale", p_app("met-stale"), record=False),
                     f"machine:{host}": view(m, f"machine:{host}", p_mach(host), record=False),
                     "cluster": view(m, "cluster", P_CLUSTER, record=False)}
            except Exception as e:  # noqa: BLE001
                continue
            row = {"ctrl": m, "tp0": tp0, "tp1": tp1, "pods": pds, "views": v}
            ret_rows.append(row)
            for kind in ("pod", "app", "machine", "cluster"):
                held, a0, a1 = holds_pod(kind, row, stale_pid, mem_stale, host)
                if held and kind not in ret[m]:
                    ret[m][kind] = round(a1 - t_start, 2)
            if v["app:met-stale"]["cpu"] is not None:
                first_back.setdefault(m, v["app:met-stale"]["ts"])
        time.sleep(max(0.0, 1.0 - (time.monotonic() - s0)))
    RAW["stale"] = {"host": host, "pod": stale_pid, "t_stop": t_stop, "t_stopped": t_stopped, "t_start": t_start,
                    "S_ms": s_ms, "rows": rows, "return_rows": ret_rows}
    TALLY["on"] = True
    # ---- analysis
    S = (s_ms or 0) / 1000.0
    out = {"S_ms": s_ms, "host": host, "pod": stale_pid, "mem_stale": mem_stale, "controllers": alive}
    series = {}
    for m in alive:
        rm = [r for r in rows if r["ctrl"] == m and "pods" in r]
        for kind in ("pod", "app", "machine", "cluster"):
            ser = []
            for r in rm:
                held, a0, a1 = holds_pod(kind, r, stale_pid, mem_stale, host)
                ser.append((a0, a1, held))
            series[(m, kind)] = ser
    summary = {}
    for (m, kind), ser in series.items():
        after = [s for s in ser if s[0] > S + 60.0]
        late = [s for s in after if s[2]]
        early = [s for s in ser if s[1] <= S + 60.0 and s[0] >= settle and not s[2]]
        held_before = [s for s in ser if s[0] >= settle and s[1] <= S + 60.0 and s[2]]
        first_not = next((s for s in ser if s[0] >= settle and not s[2]), None)
        last_held = max((s for s in ser if s[2]), key=lambda s: s[1], default=None)
        summary[f"{m} {kind}"] = {
            "readings": len(ser), "readings_started_after_S+60": len(after), "of_which_hold_the_pod": len(late),
            "readings_ended_before_S+60_without_the_pod": len(early), "readings_before_with_the_pod": len(held_before),
            "first_reading_without_the_pod_ended_s_after_S": None if first_not is None else round(first_not[1] - S, 2),
            "last_reading_with_the_pod_started_s_after_S": None if last_held is None else round(last_held[0] - S, 2)}
        check(f"G.usage_visible_before_the_pod_goes_stale[{m} {kind}]", bool(held_before), required=True,
              readings_with_the_pod=len(held_before))
        check(f"G.null_no_later_than_60s_after_the_sample[{m} {kind}]", bool(after) and not late and first_not is not None,
              required=True, **summary[f"{m} {kind}"])
        check(f"G.not_null_earlier_than_60s[{m} {kind}]", not early, required=False,
              early=len(early))
    out["summary"] = summary
    # timestamp of the app view: frozen at S while held, the read time once not held
    tsr = {}
    for m in alive:
        rm = [r for r in rows if r["ctrl"] == m and "pods" in r]
        held_rows = [r for r in rm if r["views"]["app:met-stale"]["cpu"] is not None and r["tp0"] >= settle]
        free_rows = [r for r in rm if r["views"]["app:met-stale"]["t0"] > S + 60.0
                     and r["views"]["app:met-stale"]["cpu"] is None]
        frozen = all(r["views"]["app:met-stale"]["ts"] == s_ms for r in held_rows)
        read_time = all(r["views"]["app:met-stale"]["t0"] * 1000 - 5 <= r["views"]["app:met-stale"]["ts"]
                        <= r["views"]["app:met-stale"]["t1"] * 1000 + 5 for r in free_rows)
        tsr[m] = {"held_readings": len(held_rows), "ts_values_while_held": sorted({r["views"]["app:met-stale"]["ts"]
                                                                                for r in held_rows})[:5],
                  "free_readings": len(free_rows), "free_ts_follow_read_time": read_time}
        check(f"G.timestamp_is_the_last_sample_time_while_the_sample_is_used[{m}]", bool(held_rows) and frozen, required=True,
              S_ms=s_ms, **tsr[m])
        check(f"G.timestamp_is_the_read_time_when_no_sample_remains[{m}]", bool(free_rows) and read_time, required=True,
              **tsr[m])
    out["timestamps"] = tsr
    out["return_after_start_s"] = ret
    for m in alive:
        for kind in ("pod", "app", "machine", "cluster"):
            v = ret[m].get(kind)
            check(f"G.usage_returns_within_60s_of_the_daemon_start[{m} {kind}]", v is not None and v <= 60.0, required=True,
                  seconds_after_start=v)
        back = first_back.get(m)
        check(f"G.returned_sample_is_newer_than_the_start[{m}]", back is not None and back > t_start * 1000, required=True,
              first_ts_after_return=back, start_ms=round(t_start * 1000))
    note("stale phase analysed", **{k: v for k, v in out.items() if k != "summary"})
    with open(os.path.join(OUT, "stale-summary.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)


# ----------------------------------------------------------------------------- main

def wait_load():
    t = time.monotonic()
    first = float(loadavg())
    while float(loadavg()) > LOAD_LIMIT and time.monotonic() - t < LOAD_WAIT_S:
        say(f"load gate: waiting, one-minute load {loadavg()} > {LOAD_LIMIT}")
        time.sleep(30)
    note("load gate", first_load=first, load_at_release=float(loadavg()), waited_s=round(time.monotonic() - t, 1),
         limit=LOAD_LIMIT)


def main():
    st = CL["m2"].status()
    worker = None
    try:
        worker = repr(Cluster(f"https://{live.ip_of('m3')}:7400", api_key=KEY, timeout="8s").metrics())[:200]
    except Exception as e:  # noqa: BLE001
        worker = repr(e)[:200]
    note("start", host_cpus=os.cpu_count(), leader=st.leader_id, voters=st.voter_ids, worker_m3_answer=worker)
    CL["m2"].machines.label(mid("m3"), {LABEL[0]: LABEL[1]})
    wait_load()
    # ------------------------------------------------------------------ deploy
    deploy = CL["m2"].deploy(burn_app(2), *small_apps())
    deploy.wait_ready(timeout="5m")
    t_ready, wall_ready = time.monotonic(), time.time()
    note("deployed and ready", batch=str(getattr(deploy, "id", "")))
    pods0 = pods_of(CL["m2"])
    note("placement", pods={k: {"app": v["app"], "machine": v["machine"], "max_cpu": v["max_cpu"], "state": v["state"]}
                            for k, v in pods0.items()})
    start_samplers(pods0)
    # ------------------------------------------------------------------ poll (A, C, D)
    sweeps, rounds, first_ok = [], [], {}
    pending = list(ROUND_AT)
    while time.monotonic() - t_ready < POLL_S:
        s0 = time.monotonic()
        for m in CTRL:
            row = sweep(m)
            row["since_ready"] = round(time.monotonic() - t_ready, 2)
            sweeps.append(row)
            if m not in first_ok and "error" not in row and in_bounds(row):
                first_ok[m] = row["since_ready"]
                note("first complete in-bounds reading", ctrl=m, since_ready_s=first_ok[m])
        if pending and time.monotonic() - t_ready >= pending[0]:
            label = f"t+{int(pending.pop(0))}s"
            for m in CTRL:
                try:
                    rounds.append(agreement_round(m, label))
                except Exception as e:  # noqa: BLE001
                    rounds.append({"ctrl": m, "round": label, "paired": False, "error": repr(e)[:300], "mismatches": []})
            note("agreement round", label=label)
        time.sleep(max(0.0, 1.0 - (time.monotonic() - s0)))
    t_poll_end = time.time()
    RAW["sweeps"], RAW["rounds"] = sweeps, rounds
    note("poll finished", sweeps=len(sweeps))

    # ------------------------------------------------------------------ A: bounds
    for m in CTRL:
        check(f"A.first_in_bounds_within_90s[{m}]", m in first_ok and first_ok[m] <= 90.0, since_ready_s=first_ok.get(m))
    burn_reads = [(r["ctrl"], p) for r in sweeps if "error" not in r for p in r["pods"].values()
                  if p["app"] == "met-burn" and r["since_ready"] >= max(first_ok.values(), default=0)]
    out_of_bounds = [(c, p["cpu"], p["mem"]) for c, p in burn_reads
                     if p["cpu"] is None or p["mem"] is None or not (BURN_CPU[0] <= p["cpu"] <= BURN_CPU[1]
                                                                    and BURN_MEM[0] <= p["mem"] <= BURN_MEM[1])]
    check("A.burner_readings_after_first_in_bounds", not out_of_bounds, required=False, reads=len(burn_reads),
          outside=len(out_of_bounds), examples=out_of_bounds[:8])
    idle_reads = [p["cpu"] for r in sweeps if "error" not in r for p in r["pods"].values()
                  if p["app"] == "met-idle" and p["cpu"] is not None]
    check("A.idle_below_0.05", bool(idle_reads) and max(idle_reads) < IDLE_CPU, reads=len(idle_reads),
          max_cpu=max(idle_reads, default=None))
    errors = [r for r in sweeps if "error" in r]
    check("A.sweeps_without_error", not errors, required=False, errors=len(errors), first=errors[:2])

    # ------------------------------------------------------------------ B: independent measurement
    series = stop_samplers()
    steady_from = wall_ready + 20.0
    indep = {}
    for label in sorted(series):
        cpu = cg_cpu(series, label, steady_from, t_poll_end)
        mems = [x[2] - x[3] for x in series[label] if x[0] >= steady_from]
        anons = [x[4] for x in series[label] if x[0] >= steady_from]
        indep[label] = {"cpu_mean_cores": None if cpu is None else round(cpu, 4),
                        "mem_minus_inactive_min_max_MiB": [round(min(mems) / MIB, 1), round(max(mems) / MIB, 1)] if mems else None,
                        "anon_max_MiB": round(max(anons) / MIB, 1) if anons else None, "samples": len(series[label])}
    note("independent measurement over the polling window (from ready+20 s)", values=indep)
    for label, v in indep.items():
        if label.startswith("met-burn"):
            ok = (v["cpu_mean_cores"] is not None and BURN_CPU[0] <= v["cpu_mean_cores"] <= BURN_CPU[1]
                  and v["mem_minus_inactive_min_max_MiB"] and BURN_MEM[0] / MIB <= v["mem_minus_inactive_min_max_MiB"][0]
                  and v["mem_minus_inactive_min_max_MiB"][1] <= BURN_MEM[1] / MIB)
            check(f"B.load_is_real[{label}]", ok, **v)
    pairs, prev = [], {}
    for r in sweeps:
        if "error" in r:
            continue
        for pid, p in r["pods"].items():
            if p["app"] != "met-burn" or p["cpu"] is None:
                continue
            key = (r["ctrl"], pid)
            if prev.get(key) != (p["cpu"], p["mem"]):
                prev[key] = (p["cpu"], p["mem"])
                label = f"{p['app']}/main/{p['slot']}"
                cg = cg_cpu(series, label, r["read_end"] - 3.0, r["read_end"])
                mem = cg_mem(series, label, r["read_end"])
                pairs.append({"ctrl": r["ctrl"], "pod": pid, "seen_at": round(r["read_end"], 2), "api_cpu": p["cpu"],
                              "cgroup_cpu_3s": None if cg is None else round(cg, 3), "api_mem_MiB": round(p["mem"] / MIB, 2),
                              "cgroup_mem_MiB": None if mem is None else round(mem[0] / MIB, 2)})
    with open(os.path.join(OUT, "pairs.json"), "w") as f:
        json.dump(pairs, f, indent=1)
    rel = [abs(x["api_cpu"] - x["cgroup_cpu_3s"]) / max(x["api_cpu"], x["cgroup_cpu_3s"]) for x in pairs
           if x["cgroup_cpu_3s"] and x["api_cpu"] and x["seen_at"] > wall_ready + 20]
    relm = [abs(x["api_mem_MiB"] - x["cgroup_mem_MiB"]) / max(x["api_mem_MiB"], x["cgroup_mem_MiB"]) for x in pairs
            if x["cgroup_mem_MiB"] and x["seen_at"] > wall_ready + 20]
    check("B.api_vs_cgroup_cpu_within_10pct", bool(rel) and sorted(rel)[len(rel) // 2] <= 0.10, required=False, samples=len(rel),
          median_rel_diff=round(sorted(rel)[len(rel) // 2], 3) if rel else None, max_rel_diff=round(max(rel), 3) if rel else None)
    check("B.api_vs_cgroup_mem_within_10pct", bool(relm) and max(relm) <= 0.10, required=False, samples=len(relm),
          max_rel_diff=round(max(relm), 4) if relm else None)

    # ------------------------------------------------------------------ C: agreement
    for r in rounds:
        check(f"C.views_agree[{r['ctrl']} {r['round']}]", r.get("paired") and not r["mismatches"], attempts=r.get("attempts"),
              paired=r.get("paired"), mismatches=r["mismatches"][:6], error=r.get("error"))
    cross = cross_controller(rounds)
    for x in cross:
        check(f"C.controllers_agree[{x['round']}]", not x.get("problem") and not x.get("disagree"),
              **{k: v for k, v in x.items() if k not in ("timestamps_compared", "timestamps_identical", "timestamps_differ")})
        check(f"C.timestamps_agree_where_usage_is_identical[{x['round']}]", not x.get("problem") and not x.get("timestamps_differ")
              and x.get("timestamps_compared", 0) > 0, timestamps_compared=x.get("timestamps_compared"),
              timestamps_identical=x.get("timestamps_identical"), differ=x.get("timestamps_differ"))

    # ------------------------------------------------------------------ D (poll part): monotone timestamps, pod ages
    fresh = freshness(sweeps)
    with open(os.path.join(OUT, "freshness.json"), "w") as f:
        json.dump(fresh, f, indent=1)
    pa = pod_ages(sweeps)
    with open(os.path.join(OUT, "pod-ages.json"), "w") as f:
        json.dump(pa, f, indent=1)
    decreases = {}
    last_ts = {}
    for r in sweeps:
        if "error" in r:
            continue
        for name, v in r["views"].items():
            k = (r["ctrl"], name)
            if k in last_ts and v["ts"] < last_ts[k]:
                decreases.setdefault(f"{k[0]} {k[1]}", []).append([last_ts[k], v["ts"]])
            last_ts[k] = max(last_ts.get(k, 0), v["ts"])
    check("D.timestamps_never_decrease_in_the_poll", not decreases, decreases=decreases)

    # ------------------------------------------------------------------ E: custom metrics
    custom_phase()
    # ------------------------------------------------------------------ F: scale to zero
    note("scale to zero phase")
    host_burn = sorted({host_of(p["machine"]) for p in pods0.values() if p["app"] == "met-burn"})
    z0 = time.monotonic()
    CL["m1"].deploy(burn_app(0))
    call_s = time.monotonic() - z0
    gone = {m: {} for m in CTRL}
    last = {}
    while time.monotonic() - z0 < 65:
        s0 = time.monotonic()
        for m in CTRL:
            c = CL[m]
            try:
                pods = pods_of(c)
                app_view = view(m, "app:met-burn", p_app("met-burn"))
                cl = view(m, "cluster", P_CLUSTER)
                mach = {x: view(m, f"machine:{x}", p_mach(x)) for x in host_burn}
            except Exception as e:  # noqa: BLE001
                RAW["zero"].append({"ctrl": m, "error": repr(e)[:200]})
                continue
            t = round(time.monotonic() - z0, 2)
            rem = [p for p in pods.values() if p["app"] != "met-burn"]
            burn = [p for p in pods.values() if p["app"] == "met-burn"]
            rc, rm = total(p["cpu"] for p in rem) or 0.0, total(p["mem"] for p in rem) or 0
            conds = {"pods_listed_no_usage": all(p["cpu"] is None and p["mem"] is None for p in burn),
                     "pods_not_listed": not burn,
                     "app_view": app_view["cpu"] is None and app_view["mem"] is None,
                     "cluster_view": ((cl["cpu"] or 0.0) <= rc * 1.1 + 0.02 and (cl["mem"] or 0) <= rm * 1.1 + MIB)}
            for x in host_burn:
                rcx = total(p["cpu"] for p in rem if p["machine"] == mid(x)) or 0.0
                rmx = total(p["mem"] for p in rem if p["machine"] == mid(x)) or 0
                v = mach[x]
                conds[f"machine_view:{x}"] = ((v["cpu"] or 0.0) <= rcx * 1.1 + 0.02 and (v["mem"] or 0) <= rmx * 1.1 + MIB)
            for k, v in conds.items():
                if v and k not in gone[m]:
                    gone[m][k] = t
            last[m] = {"t": t, "conds": conds, "burn_pods": [(p["state"], p["cpu"], p["mem"]) for p in burn],
                       "cluster": [cl["cpu"], cl["mem"]], "remaining_pods_sum": [rc, rm],
                       "remaining_apps_report": all(p["cpu"] is not None for p in rem)}
            RAW["zero"].append({"ctrl": m, "t": t, "conds": conds, "cluster": cl, "app": app_view, "machines": mach,
                                "burn": [(p["state"], p["cpu"], p["mem"]) for p in burn]})
        time.sleep(max(0.0, 1.0 - (time.monotonic() - s0)))
    note("scale to zero finished", deploy_call_s=round(call_s, 2), gone=gone)
    needed = ["pods_listed_no_usage", "app_view", "cluster_view"] + [f"machine_view:{x}" for x in host_burn]
    for m in CTRL:
        ok = all(k in gone[m] and gone[m][k] <= 60.0 for k in needed)
        check(f"F.entries_gone_within_60s[{m}]", ok, since_call_s=gone[m], deploy_call_s=round(call_s, 2),
              final=last.get(m))
        check(f"F.stayed_gone_and_others_still_report[{m}]",
              bool(last.get(m)) and all(last[m]["conds"].get(k) for k in needed) and last[m]["remaining_apps_report"],
              required=True, final=last.get(m))

    # ------------------------------------------------------------------ D (whole run), then G
    ages = {f"{name} {m}": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in a.items()}
            for (name, m), a in sorted(AGE.items())}
    with open(os.path.join(OUT, "ages.json"), "w") as f:
        json.dump(ages, f, indent=1)

    def kind_max(m, prefix, exclude=()):
        vals = [a["max_age"] for (name, c), a in AGE.items() if c == m and name.startswith(prefix) and name not in exclude
                and a["max_age"] is not None]
        return round(max(vals), 3) if vals else None

    for m in CTRL:
        check(f"D.max_age_app_views_within_60s[{m}]", (kind_max(m, "app:", ("app:met-auto",)) or 1e9) <= 60.0,
              max_age_s=kind_max(m, "app:", ("app:met-auto",)))
        check(f"D.max_age_machine_views_within_60s[{m}]", (kind_max(m, "machine:") or 1e9) <= 60.0, max_age_s=kind_max(m, "machine:"))
        check(f"D.max_age_cluster_view_within_60s[{m}]", (kind_max(m, "cluster") or 1e9) <= 60.0, max_age_s=kind_max(m, "cluster"))
        check(f"D.max_age_autoscaled_app_view_within_15s[{m}]", (kind_max(m, "app:met-auto") or 1e9) <= 15.0,
              max_age_s=kind_max(m, "app:met-auto"))
        check(f"D.max_age_pods_within_60s[{m}]", pa[m]["max_age"] is not None and pa[m]["max_age"] <= 60.0,
              max_age_s=pa[m]["max_age"], pairs=pa[m]["pairs"])
        check(f"D.timestamp_is_not_the_read_time[{m}]", (AGE.get(("app:met-idle", m), {}).get("max_age") or 0) >= 5.0,
              met_idle_max_age_s=(AGE.get(("app:met-idle", m), {}).get("max_age")))
    check("D.no_timestamp_after_the_end_of_its_request", all(a["future"] == 0 for a in AGE.values()),
          future={k: a["future"] for k, a in ((f"{n} {c}", a) for (n, c), a in AGE.items()) if a["future"]})
    check("D.reading_without_sample_carries_the_time_of_the_read", all(a["no_sample_bad"] == 0 for a in AGE.values()),
          readings_without_sample=sum(a["no_sample"] for a in AGE.values()),
          bad={k: a["no_sample_bad"] for k, a in ((f"{n} {c}", a) for (n, c), a in AGE.items()) if a["no_sample_bad"]})
    note("ages over the whole run (poll, custom, scale to zero)", ages=ages)

    stale_phase()

    # ------------------------------------------------------------------ record and clean up
    for name, data in RAW.items():
        with gzip.open(os.path.join(OUT, "raw", f"{name}.json.gz"), "wt") as f:
            json.dump(data, f, default=str)
    with gzip.open(os.path.join(OUT, "raw", "cgroup-series.json.gz"), "wt") as f:
        json.dump(series, f)
    note("done")


def finish():
    for app in APPS:
        try:
            CL["m2"].apps.remove(app)
        except Exception as e:  # noqa: BLE001
            say(f"remove {app}: {e!r}"[:200])
    try:
        CL["m2"].machines.label(mid("m3"), {LABEL[0]: None})
    except Exception as e:  # noqa: BLE001
        say(f"unlabel m3: {e!r}"[:200])
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)
    failed = [c["check"] for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    say(f"required checks failed: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        RESULTS["harness_error"] = repr(exc)
        for name, data in RAW.items():
            try:
                with gzip.open(os.path.join(OUT, "raw", f"{name}.json.gz"), "wt") as f:
                    json.dump(data, f, default=str)
            except Exception:  # noqa: BLE001
                pass
        try:
            subprocess.run(["docker", "exec", live.container("m3"), "systemctl", "start", "nca"], timeout=60)
        except Exception:  # noqa: BLE001
            pass
    finish()
