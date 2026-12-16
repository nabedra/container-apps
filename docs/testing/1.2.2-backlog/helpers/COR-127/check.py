#!/usr/bin/env python3
"""COR-127 on a live cluster: metrics report usage per pod, on every controller, in every view.

Runs on the WSL host against a cluster made by ``up.sh`` (controllers m1, m2, m4 and worker m3).
Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX).
Exit status 1 when a required check fails. The admin key is read by live.py and never printed.

Expectations, fixed before the run (MiB = 2**20 bytes):

* Apps (busybox from the fixture registry, ``port=None``): ``met-burn`` with 2 pods, ``max_cpu=0.5``,
  each running ``dd`` (burns a core, held to 0.5 by the cgroup quota) and ``awk`` holding a 256 MiB string;
  ``met-idle`` with 1 sleeping pod; ``met-auto`` with 1 pod and ``Autoscale(min=1, max=1, rules=[cpu 90])``
  that does a few milliseconds of random work per second, so its reading changes.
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
  one round is compared across the three controllers.
* D. Freshness: ``Metrics.timestamp`` is the read time in 1.2.2, so a sample's age is not in any view. The age is
  estimated from the poll: for each (controller, pod) whose reading changed at least 3 times, the time since the
  current reading was first seen. Bounds: 60 s for ordinary pods, 15 s (the autoscale interval) for ``met-auto``.
  The estimate is short of the true age by at most the sweep period plus the transit of one report (about 1 s).
* E. Custom metric: ``apps.metrics_push("met-idle", "queue", 42)`` through m4 appears as ``custom["queue"] == 42``
  in ``apps.metrics("met-idle")`` on every controller within 30 s; a second push of 43 through m2 is the
  value on every controller within 30 s. Whether any view returns the push time is probed with a push that
  carries an explicit timestamp 20 s in the past.
* F. ``cluster.deploy`` of ``met-burn`` with ``scale=0``: within 60 s of the call, on every controller, the
  burner pods carry no usage in ``apps.pods``, ``apps.metrics("met-burn")`` has no usage, ``cluster.metrics()``
  and ``machines.metrics(host)`` are within 10 % (+0.02 core, +1 MiB) of the sum of the remaining pods'
  readings read in the same sweep, and the two other apps still report.
"""
import gzip
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Autoscale, Cluster, Metric  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
CTRL = ["m1", "m2", "m4"]
MACH = ["m1", "m2", "m3", "m4"]
APPS = ["met-burn", "met-idle", "met-auto"]
MIB = 1 << 20
BURN_CPU, BURN_MEM, IDLE_CPU = (0.4, 0.6), (240 * MIB, 280 * MIB), 0.05
POLL_S, ROUND_AT = 125.0, (60.0, 80.0, 100.0)
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
BURN = ["sh", "-c", 'trap "exit 0" TERM; dd if=/dev/zero of=/dev/null & '
        'awk \'BEGIN{a=sprintf("%268435456s","x"); while(1) system("sleep 3")}\' & wait']
IDLE = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
LIGHT = ["sh", "-c", 'trap "exit 0" TERM; while :; do i=0; n=$((RANDOM % 30000)); '
         'while [ $i -lt $n ]; do i=$((i+1)); done; sleep 1 & wait $!; done']
RESULTS = {"checks": [], "notes": []}
T0 = time.monotonic()
RAW = {"sweeps": [], "rounds": [], "custom": [], "zero": []}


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


def burn_app(scale):
    return App("met-burn", image=IMG, port=None, scale=scale, reserved_cpu=0.1, max_cpu=0.5,
               reserved_memory="300Mi", max_memory="768Mi", command=BURN)


def small_apps():
    return [App("met-idle", image=IMG, port=None, scale=1, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="32Mi", max_memory="64Mi", command=IDLE),
            App("met-auto", image=IMG, port=None, reserved_cpu=0.1, max_cpu=0.2,
                reserved_memory="32Mi", max_memory="64Mi", command=LIGHT,
                scale=Autoscale(min=1, max=1, rules=[Metric.cpu(target=90)]))]


KEY = live.api_key()
CL = {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s") for m in CTRL}


def pods_of(c):
    out = {}
    for app in APPS:
        for p in c.apps.pods(app):
            out[p.id] = {"app": app, "slot": p.slot, "machine": p.machine_id, "state": p.state,
                         "cpu": p.cpu_usage, "mem": p.memory_usage, "max_cpu": p.max_cpu}
    return out


def mt(r):
    return {"cpu": r.cpu_usage, "mem": r.memory_usage, "ts": r.timestamp.timestamp(), "custom": dict(r.custom)}


def sweep(m):
    c = CL[m]
    t = time.time()
    row = {"t": t, "ctrl": m}
    try:
        row["pods"] = pods_of(c)
        row["burn"] = mt(c.apps.metrics("met-burn"))
        row["cluster"] = mt(c.metrics())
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
    return row["burn"]["cpu"] is not None and row["cluster"]["cpu"] is not None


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
        views = {"apps": {app: mt(c.apps.metrics(app)) for app in APPS},
                 "machines": {x: mt(c.machines.metrics(mid(x))) for x in MACH}, "cluster": mt(c.metrics())}
        b = pods_of(c)
        same = {k: (v["cpu"], v["mem"]) for k, v in a.items()} == {k: (v["cpu"], v["mem"]) for k, v in b.items()}
        if same:
            break
        time.sleep(0.3)
    rec = {"ctrl": m, "round": label, "attempts": attempt, "paired": same, "t": time.time(), "pods": a, "views": views,
           "mismatches": []}
    if not same:
        return rec

    def cmp(name, view, plist):
        for field, floor in (("cpu", 0.005), ("mem", MIB)):
            want, got = total(p[field] for p in plist), view[field]
            if not close(want, got, floor):
                rec["mismatches"].append({"view": name, "field": field, "sum_of_pods": want, "view_value": got})

    for app in APPS:
        cmp(f"app:{app}", views["apps"][app], [p for p in a.values() if p["app"] == app])
    for x in MACH:
        cmp(f"machine:{x}", views["machines"][x], [p for p in a.values() if p["machine"] == mid(x)])
    cmp("cluster", views["cluster"], list(a.values()))
    return rec


def cross_controller(rounds):
    """Per round label, every view value across the three controllers within 10 %."""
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
        bad, identical = [], 0
        for kind, k, f in keys:
            vals = []
            for r in rs:
                if kind == "pod":
                    vals.append((r["pods"].get(k) or {}).get(f))
                elif kind == "app":
                    vals.append(r["views"]["apps"][k][f])
                elif kind == "machine":
                    vals.append(r["views"]["machines"][k][f])
                else:
                    vals.append(r["views"]["cluster"][f])
            floor = 0.005 if f == "cpu" else MIB
            if all(close(vals[0], v, floor) for v in vals[1:]):
                identical += all(v == vals[0] for v in vals)
            else:
                bad.append({"view": f"{kind}:{k}", "field": f, "values": vals})
        out.append({"round": label, "values": len(keys), "identical": identical, "disagree": bad})
    return out


# ----------------------------------------------------------------------------- freshness from the poll

def freshness(sweeps):
    """Per (controller, pod) the time since the displayed reading was first seen, over the poll."""
    res = {}
    series = {}
    for row in sweeps:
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


def main():
    st = CL["m2"].status()
    worker = None
    try:
        worker = repr(Cluster(f"https://{live.ip_of('m3')}:7400", api_key=KEY, timeout="8s").metrics())[:200]
    except Exception as e:  # noqa: BLE001
        worker = repr(e)[:200]
    note("start", host_cpus=os.cpu_count(), leader=st.leader_id, voters=st.voter_ids, worker_m3_answer=worker)
    # ------------------------------------------------------------------ deploy
    deploy = CL["m2"].deploy(burn_app(2), *small_apps())
    deploy.wait_ready(timeout="5m")
    t_ready, wall_ready = time.monotonic(), time.time()
    note("deployed and ready", batch=str(getattr(deploy, "id", "")))
    pods0 = pods_of(CL["m2"])
    note("placement", pods={k: {"machine": v["machine"], "max_cpu": v["max_cpu"], "state": v["state"]} for k, v in pods0.items()})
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
    # each API sample next to the cgroup value of the 3 s before it was first seen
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
        check(f"C.controllers_agree[{x['round']}]", not x.get("problem") and not x.get("disagree"), **x)

    # ------------------------------------------------------------------ D: freshness
    fresh = freshness(sweeps)
    with open(os.path.join(OUT, "freshness.json"), "w") as f:
        json.dump(fresh, f, indent=1)
    for kind, bound in (("ordinary", 60.0), ("autoscaled", 15.0)):
        sel = {k: v for k, v in fresh.items() if (v["app"] == "met-auto") == (kind == "autoscaled") and v["changes"] >= 3}
        worst = max((v["max_unchanged_s"] for v in sel.values()), default=None)
        check(f"D.age_estimate_{kind}_within_{int(bound)}s", worst is not None and worst <= bound, pods_measured=len(sel),
              max_unchanged_s=worst, skipped_constant=[k for k, v in fresh.items()
                                                       if (v["app"] == "met-auto") == (kind == "autoscaled") and v["changes"] < 3])

    # ------------------------------------------------------------------ E: custom metric
    def push_and_watch(via, value, name="queue", **kw):
        wall0 = time.time()
        m0 = time.monotonic()
        CL[via].apps.metrics_push("met-idle", name, value, **kw)
        ack = time.monotonic() - m0
        seen = {}
        while time.monotonic() - m0 < 30 and len(seen) < len(CTRL):
            for m in CTRL:
                if m in seen:
                    continue
                r = CL[m].apps.metrics("met-idle")
                if r.custom.get(name) == value:
                    seen[m] = {"after_push_s": round(time.monotonic() - m0, 3), "reading_timestamp": r.timestamp.timestamp(),
                               "read_wall": time.time(), "custom": dict(r.custom)}
            time.sleep(0.2)
        RAW["custom"].append({"via": via, "value": value, "name": name, "push_wall": wall0, "ack_s": round(ack, 3), "seen": seen})
        return wall0, ack, seen

    note("custom metric phase")
    w1, ack1, seen1 = push_and_watch("m4", 42)
    check("E.custom_42_on_every_controller_within_30s", len(seen1) == len(CTRL), ack_s=round(ack1, 3),
          seen={m: v["after_push_s"] for m, v in seen1.items()})
    time.sleep(3)
    again = {m: CL[m].apps.metrics("met-idle").custom.get("queue") for m in CTRL}
    check("E.custom_42_still_there_3s_later", all(v == 42 for v in again.values()), values=again)
    others = {m: [dict(CL[m].apps.metrics("met-burn").custom), dict(CL[m].metrics().custom),
                  dict(CL[m].machines.metrics(mid("m1")).custom)] for m in CTRL}
    check("E.custom_only_in_its_app_view", all(all("queue" not in d for d in v) for v in others.values()), required=False,
          other_views=others)
    w2, ack2, seen2 = push_and_watch("m2", 43)
    check("E.second_push_43_latest_on_every_controller_within_30s", len(seen2) == len(CTRL), ack_s=round(ack2, 3),
          seen={m: v["after_push_s"] for m, v in seen2.items()})
    time.sleep(3)
    again = {m: CL[m].apps.metrics("met-idle").custom.get("queue") for m in CTRL}
    check("E.latest_stays_43", all(v == 43 for v in again.values()), values=again)
    # is the push time returned by any view? push with an explicit timestamp 20 s in the past
    from datetime import datetime, timezone
    past = datetime.fromtimestamp(time.time() - 20, tz=timezone.utc)
    w3, ack3, seen3 = push_and_watch("m4", 5, name="probe", timestamp=past)
    tdiff = {m: round(v["read_wall"] - v["reading_timestamp"], 3) for m, v in seen3.items()}
    check("E.reading_timestamp_is_push_time", bool(seen3) and all(abs(v["reading_timestamp"] - past.timestamp()) < 1.0
                                                                   for v in seen3.values()), required=False,
          explicit_push_timestamp=past.timestamp(), reading_minus_read_wall_s=tdiff,
          reading_timestamps={m: v["reading_timestamp"] for m, v in seen3.items()})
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
                app_view = mt(c.apps.metrics("met-burn"))
                cl = mt(c.metrics())
                mach = {x: mt(c.machines.metrics(mid(x))) for x in host_burn}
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
    finish()
