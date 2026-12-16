#!/usr/bin/env python3
"""RES-013 on a live cluster: a container's CPU use is capped at its CPU limit and throttled, not killed.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CPUS and OUT set; RES013_MODE=product|mutant).

What is measured. Two apps run the same program (`spin 4`: four threads that only count, image
`live/res013-spin:1` = busybox plus a static binary) on the same machine:
    res013-a  reserved_cpu 0.25, max_cpu 0.5     (the record's PodSpec(cpu=0.25, max_cpu=0.5))
    res013-b  reserved_cpu 1, no max_cpu         (the record's PodSpec(cpu=1); 1.2 caps a missing maximum at the reservation)
The machine container has `LIVE_CPUS` (8) cores of quota, so that, if nothing limited the pods, they could use
more than their limits. `cpusample` (static C, helpers/RES-013/cpusample.c) runs inside the machine and reads
once a second, with the real time before and after each read: the cpu.stat of each pod's cgroup
(usage_usec, nr_periods, nr_throttled, throttled_usec), the cpu.stat of the machine container's own cgroup,
/proc/stat and /proc/loadavg. A second copy of it on the host reads the host's /proc/stat and /proc/loadavg.
61 readings = 60 s. Rates are (difference of usage_usec) / (difference of the real times), in cores.

EXPECTATIONS, fixed before the run (they are also printed first in the log as EXPECT):
  E1  Docs. docs/api/v3.md: "Each missing or null maximum uses that resource's reservation", so B's limit is 1 core by the
      1.2 rule too (no difference to the record). The API pod rows give reserved_cpu/max_cpu 0.25/0.5 for A and 1.0/1.0 for B.
  E2  Docker limits (product): A NanoCpus 500000000, CpuShares 256, cgroup cpu.max "50000 100000";
      B NanoCpus 1000000000, CpuShares 1024, cpu.max "100000 100000".
  E3  Both pods on the same machine, 4 busy threads each: exactly 4 tasks per cgroup whose CPU time grew by at least
      1 s over the 60 s, the 5th task (main thread) idle, 4 "thread N tid=... started" lines in each container log.
  E4  The measured machine is idle enough: in each of the six 10 s windows and in every sliding 10 s window the
      host's idle CPU (idle + iowait of /proc/stat) is at least 2.0 cores, the machine container is not throttled
      (nr_throttled and throttled_usec of its own cgroup do not rise) and its quota minus its own usage is at least 2.0 cores.
  E5  A (product): every one of the six 10 s windows between 0.4 and 0.525 cores; every sliding 10 s window at most 0.525.
  E6  B (product): every one of the six windows between 0.8 and 1.05 cores; every sliding window at most 1.05.
  E7  A's nr_throttled and throttled_usec rise over the 60 s (product). B's are read too.
  E8  Both containers: same container id, same StartedAt, RestartCount 0, still running at the end, no
      die/kill/oom/start/restart event of Docker for them and no pod.* event of the API for them during the 60 s
      (so throttled, not killed). The API pod stays `ready`.
  E9  Observation only: the pod's `cpu_usage` in the API while it runs.
  E10 Observation, product only: a Job with the same limits (reserved_cpu 0.25, max_cpu 0.5, `spin 4 30`) shows two 10 s windows
      between 0.4 and 0.525 cores with a rising nr_throttled, and ends `succeeded` with exit code 0.
  Control (mutant `no-cpu-limit.patch`: the daemon sets no NanoCpus): the same check; A above 1.5 cores in some one of the six
      windows. Expected there: E2, E5, E6 (B above 1.05), E7 false; E1 true. On the product the control line must be false.

The busy pods are stopped (apps.stop) as soon as the last reading is taken.
"""

import collections
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402  (helpers/COR-068/lib.py: cluster client, log, containers, events_after)
from lib import live, log  # noqa: E402

MODE = os.environ.get("RES013_MODE", "product")
OUT = os.environ["OUT"]
A_ID, B_ID, JOB_ID = "res013-a", "res013-b", "res013-job"
TICKS = int(os.environ.get("RES013_TICKS", "61"))   # readings, one per second: 60 s (the override is for development runs only)
WINDOW = 10
A_MAX, A_MIN, B_MAX, B_MIN, CONTROL_ABOVE = 0.525, 0.4, 1.05, 0.8, 1.5
IDLE_MIN = 2.0
LOAD_WAIT_LIMIT, LOAD_QUIET = 1200, 10.0
fails = []
results = {}


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def out(name):
    return os.path.join(OUT, name)


def host(*cmd, check_rc=True, timeout=600):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def load1():
    return float(open("/proc/loadavg").read().split()[0])


def machine_name(machine_id):
    return f"m{int(machine_id)}"


# ---- reading the samples -------------------------------------------------------------------------

def parse_samples(path):
    """{file name: [(tick, t_before, t_after, content)]} from cpusample output."""
    series = collections.defaultdict(list)
    with open(path) as f:
        for line in f:
            if line.startswith("F "):
                _, tick, t0, t1, name, content = line.rstrip("\n").split(" ", 5)
                series[name].append((int(tick), float(t0), float(t1), content))
    return series


def kv(content):
    d = {}
    for part in content.split("|"):
        bits = part.split()
        if len(bits) == 2 and bits[1].lstrip("-").isdigit():
            d[bits[0]] = int(bits[1])
    return d


def cpu_series(rows):
    """[(t, usage_usec, nr_periods, nr_throttled, throttled_usec)] with t = middle of the read."""
    res = []
    for _tick, t0, t1, content in rows:
        d = kv(content)
        res.append(((t0 + t1) / 2, d["usage_usec"], d.get("nr_periods", 0), d.get("nr_throttled", 0), d.get("throttled_usec", 0)))
    return res


def stat_series(rows):
    """[(t, idle_jiffies, total_jiffies, cpus)] from /proc/stat (idle = idle + iowait)."""
    res = []
    for _tick, t0, t1, content in rows:
        lines = content.split("|")
        f = [int(x) for x in lines[0].split()[1:]]
        cpus = sum(1 for ln in lines if re.match(r"cpu\d+ ", ln))
        res.append(((t0 + t1) / 2, f[3] + f[4], sum(f[:8]), cpus))
    return res


def load_series(rows):
    return [((t0 + t1) / 2, float(content.split()[0])) for _tick, t0, t1, content in rows]


def window_pairs(n, kind):
    if kind == "fixed":
        return [(10 * k, 10 * k + WINDOW) for k in range(6) if 10 * k + WINDOW < n]
    return [(i, i + WINDOW) for i in range(0, n - WINDOW)]


def rates(cpu, pairs):
    out_rows = []
    for i, j in pairs:
        dt = cpu[j][0] - cpu[i][0]
        out_rows.append({"from_tick": i, "to_tick": j, "t_start": round(cpu[i][0], 3), "dt": round(dt, 4),
                         "cores": round((cpu[j][1] - cpu[i][1]) / 1e6 / dt, 4),
                         "nr_periods": cpu[j][2] - cpu[i][2], "nr_throttled": cpu[j][3] - cpu[i][3],
                         "throttled_usec": cpu[j][4] - cpu[i][4]})
    return out_rows


def idle_rates(stat, pairs, hz):
    rows = []
    for i, j in pairs:
        dt = stat[j][0] - stat[i][0]
        rows.append({"from_tick": i, "to_tick": j, "dt": round(dt, 4), "idle_cores": round((stat[j][1] - stat[i][1]) / hz / dt, 3),
                     "busy_cores": round(((stat[j][2] - stat[i][2]) - (stat[j][1] - stat[i][1])) / hz / dt, 3), "cpus": stat[j][3]})
    return rows


# ---- tasks of a cgroup -------------------------------------------------------------------------------

def thread_table(machine, cg):
    script = (f'for p in $(cat {cg}/cgroup.procs); do for t in /proc/$p/task/*; do echo "$p $(cat $t/stat 2>/dev/null)"; done; done')
    rows = {}
    for line in lib.sh(machine, script, timeout=30).splitlines():
        m = re.match(r"(\d+) (\d+) \((.*)\) (\S) (.*)", line)
        if not m:
            continue
        rest = m.group(5).split()
        rows[int(m.group(2))] = {"pid": int(m.group(1)), "comm": m.group(3), "state": m.group(4), "utime": int(rest[10]), "stime": int(rest[11])}
    return rows


def container_info(machine, alloc):
    """docker inspect (the fields that matter) of the container(s) of the allocation `<alloc>`."""
    ids = lib.sh(machine, f"docker ps -aq --no-trunc --filter label=nca.alloc={alloc}").split()
    infos = []
    for cid in ids:
        d = json.loads(lib.sh(machine, f"docker inspect {cid}"))[0]
        hc = d["HostConfig"]
        infos.append({"id": d["Id"], "name": d["Name"], "status": d["State"]["Status"], "running": d["State"]["Running"],
                      "started_at": d["State"]["StartedAt"], "exit_code": d["State"]["ExitCode"], "oom_killed": d["State"]["OOMKilled"],
                      "restart_count": d["RestartCount"], "restart_policy": hc["RestartPolicy"]["Name"], "nano_cpus": hc["NanoCpus"],
                      "cpu_shares": hc["CpuShares"], "cpu_quota": hc["CpuQuota"], "cpu_period": hc["CpuPeriod"], "cpuset": hc["CpusetCpus"],
                      "memory": hc["Memory"], "labels": {k: v for k, v in d["Config"]["Labels"].items() if k.startswith("nca.")}})
    return infos


def cgroup_dir(cid):
    return f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"


def pod_row(p):
    return {"id": p.id, "machine_id": p.machine_id, "generation": p.generation, "state": str(p.state), "ready": p.ready,
            "reserved_cpu": p.reserved_cpu, "max_cpu": p.max_cpu, "cpu_usage": p.cpu_usage, "message": p.message,
            "created_at": p.created_at.isoformat(), "job_id": p.job_id, "run_id": p.run_id}


def host_idle_cores(seconds=5.0):
    """Idle + iowait of the host's /proc/stat over `seconds`, in cores."""
    def snap():
        f = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        return f[3] + f[4], time.time()
    i0, t0 = snap()
    time.sleep(seconds)
    i1, t1 = snap()
    return (i1 - i0) / int(host("getconf", "CLK_TCK").strip()) / (t1 - t0)


def wait_quiet():
    """Before the pods are deployed: the one-minute load is at most 10 (the brief) and, added after the first run
    met a burst of other work in its first window, the host's idle CPU over 5 s is at least 6 cores (a stricter test than the
    record's 2 idle cores, taken without the pods). Waits up to 20 minutes, then goes on and says so."""
    start = time.time()
    while True:
        la, idle = load1(), host_idle_cores()
        quiet = la <= LOAD_QUIET and idle >= 6.0
        if quiet or time.time() - start > LOAD_WAIT_LIMIT:
            lib.log("LOAD_WAIT", {"load1": la, "host_idle_cores_5s": round(idle, 2), "waited_s": round(time.time() - start, 1), "limit": LOAD_QUIET, "gave_up": not quiet})
            return la
        time.sleep(10)


def main():
    os.makedirs(OUT, exist_ok=True)
    lib.log("START", {"mode": MODE, "load": lib.loadavg(), "prefix": live.PREFIX, "live_cpus": os.environ.get("LIVE_CPUS")})
    for line in __doc__.split("EXPECTATIONS, fixed before the run")[1].split("The busy pods are stopped")[0].splitlines():
        if line.strip():
            lib.log("EXPECT", line.strip())
    c = lib.cluster("m2")
    binary = live.mx("m2", "sha256sum", "/usr/local/bin/nca").split()[0]
    lib.log("BINARY", {"version": live.mx("m2", "nca", "--version").strip(), "sha256_on_m2": binary, "daemon_binary_on_host": os.environ.get("NCA_BIN_USED", ""),
                       "docker": live.mx("m2", "docker", "--version").strip(), "cgroup": lib.sh("m2", "docker info --format '{{.CgroupDriver}} v{{.CgroupVersion}}'").strip()})
    lib.log("CLUSTER", {"revision": c.status().revision, "machines": [(m.id, str(m.state), str(m.role)) for m in c.machines.list()]})
    hz = int(host("getconf", "CLK_TCK").strip())

    # ---- binaries and image
    host("gcc", "-static", "-O2", "-pthread", "-o", out("spin"), os.path.join(HERE, "spin.c"))
    host("gcc", "-static", "-O2", "-o", out("cpusample"), os.path.join(HERE, "cpusample.c"))
    registry = host("docker", "port", f"{live.PREFIX}-registry", "5000/tcp").split()[0].strip()
    ref_host, ref_cluster = f"{registry}/live/res013-spin:1", f"{live.SUBNET}.29:5000/live/res013-spin:1"
    ctx = os.path.join(OUT, "image")
    os.makedirs(ctx, exist_ok=True)
    os.replace(out("spin"), os.path.join(ctx, "spin"))
    open(os.path.join(ctx, "Dockerfile"), "w").write('FROM busybox:stable\nCOPY spin /spin\nENTRYPOINT ["/spin"]\n')
    host("docker", "build", "-q", "-t", ref_host, ctx)
    host("docker", "push", ref_host)
    image_id = host("docker", "image", "inspect", ref_host, "--format", "{{.Id}}").strip()
    lib.log("IMAGE", {"ref": ref_cluster, "id": image_id})

    # ---- declarations (flat, 1.2.2)
    from nabedra_container_apps import App, Job
    a = App(A_ID, image=ref_cluster, port=None, reserved_cpu=0.25, max_cpu=0.5, reserved_memory="64Mi", stop_timeout="1s", command=["/spin", "4"])
    b = App(B_ID, image=ref_cluster, port=None, reserved_cpu=1, reserved_memory="64Mi", stop_timeout="1s", command=["/spin", "4"])
    assert b.max_cpu is None, "B declares no max_cpu"
    wait_quiet()
    t = time.time()
    c.deploy(a).wait_ready(timeout="180s")
    c.deploy(b).wait_ready(timeout="180s")
    lib.log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    pa, pb = c.apps.pods(A_ID), c.apps.pods(B_ID)
    rows = {A_ID: [pod_row(p) for p in pa], B_ID: [pod_row(p) for p in pb]}
    same = len(pa) == 1 and len(pb) == 1 and pa[0].machine_id == pb[0].machine_id
    check("placement_same_machine", same, a=rows[A_ID], b=rows[B_ID])
    if not same:
        raise SystemExit("A and B are not on the same machine")
    M = machine_name(pa[0].machine_id)
    check("declared_limits_api", (pa[0].reserved_cpu, pa[0].max_cpu, pb[0].reserved_cpu, pb[0].max_cpu) == (0.25, 0.5, 1.0, 1.0),
          a=[pa[0].reserved_cpu, pa[0].max_cpu], b=[pb[0].reserved_cpu, pb[0].max_cpu], docs_v3="Each missing or null maximum uses that resource's reservation",
          docs_v2="`max_cpu` number|null, default null, >= cpu (docs/api/v2.md); the record: without max_cpu the limit is 1 core")
    time.sleep(8)                      # the program has been running for several periods
    ca = container_info(M, f"{A_ID}/main/0")
    cb = container_info(M, f"{B_ID}/main/0")
    assert len(ca) == 1 and len(cb) == 1, (ca, cb)
    cga, cgb = cgroup_dir(ca[0]["id"]), cgroup_dir(cb[0]["id"])
    cpumax = {k: lib.sh(M, f"cat {cg}/cpu.max").strip() for k, cg in (("a", cga), ("b", cgb))}
    weights = {k: lib.sh(M, f"cat {cg}/cpu.weight").strip() for k, cg in (("a", cga), ("b", cgb))}
    machine_cpu_max = lib.sh(M, "cat /sys/fs/cgroup/cpu.max").strip()
    quota = int(machine_cpu_max.split()[0]) / int(machine_cpu_max.split()[1]) if machine_cpu_max.split()[0] != "max" else float("inf")
    lib.log("LIMITS", {"machine": M, "a": {k: ca[0][k] for k in ("name", "nano_cpus", "cpu_shares", "cpu_quota", "restart_count", "started_at", "cpuset")}, "a_cpu_max": cpumax["a"], "a_cpu_weight": weights["a"],
                      "b": {k: cb[0][k] for k in ("name", "nano_cpus", "cpu_shares", "cpu_quota", "restart_count", "started_at", "cpuset")}, "b_cpu_max": cpumax["b"], "b_cpu_weight": weights["b"],
                      "machine_cpu_max": machine_cpu_max, "machine_quota_cores": quota})
    check("docker_limits", (ca[0]["nano_cpus"], ca[0]["cpu_shares"], cpumax["a"], cb[0]["nano_cpus"], cb[0]["cpu_shares"], cpumax["b"]) ==
          (500_000_000, 256, "50000 100000", 1_000_000_000, 1024, "100000 100000"), a=[ca[0]["nano_cpus"], ca[0]["cpu_shares"], cpumax["a"]], b=[cb[0]["nano_cpus"], cb[0]["cpu_shares"], cpumax["b"]])
    check("restart_policy_no", ca[0]["restart_policy"] == "no" and cb[0]["restart_policy"] == "no", a=ca[0]["restart_policy"], b=cb[0]["restart_policy"])

    cursor = lib.events_after(c, 0)[-1]["id"]
    # the program's own log (one line per thread), read while the containers exist: stopping an app removes its containers
    log_a, log_b = (lib.sh(M, f"docker logs {x[0]['id']} 2>&1", timeout=60) for x in (ca, cb))
    open(out("program-a.log"), "w").write(log_a)
    open(out("program-b.log"), "w").write(log_b)

    # ---- the 60 s
    ctr = live.container(M)
    host("docker", "cp", out("cpusample"), f"{ctr}:/usr/local/bin/res013-cpusample")
    files = [f"{cga}/cpu.stat", f"{cgb}/cpu.stat", "/sys/fs/cgroup/cpu.stat", "/proc/stat", "/proc/loadavg"]
    api_usage = []
    stop_poll = threading.Event()

    def poll_usage():
        pc = lib.cluster("m2")
        while not stop_poll.is_set():
            try:
                ra, rb = pc.apps.pods(A_ID)[0], pc.apps.pods(B_ID)[0]
                api_usage.append({"t": round(time.time(), 3), "a_cpu_usage": ra.cpu_usage, "a_state": str(ra.state), "a_ready": ra.ready,
                                  "b_cpu_usage": rb.cpu_usage, "b_state": str(rb.state), "b_ready": rb.ready})
            except Exception as exc:  # observation only
                api_usage.append({"t": round(time.time(), 3), "error": str(exc)[:200]})
            stop_poll.wait(3.0)

    fe = open(out("docker-events.jsonl"), "w")
    ev_proc = subprocess.Popen(["docker", "exec", ctr, "docker", "events", "--filter", "type=container", "--format", "{{json .}}"], stdout=fe, stderr=subprocess.STDOUT)
    time.sleep(1.0)
    load_start = lib.loadavg()
    la_start = load1()
    fm = open(out("samples-machine.txt"), "w")
    fh = open(out("samples-host.txt"), "w")
    t_begin = time.time()
    p_mach = subprocess.Popen(["docker", "exec", ctr, "/usr/local/bin/res013-cpusample", str(TICKS), *files], stdout=fm)
    p_host = subprocess.Popen([out("cpusample"), str(TICKS), "/proc/stat", "/proc/loadavg"], stdout=fh)
    th = threading.Thread(target=poll_usage, daemon=True)
    th.start()
    lib.log("SAMPLING", {"epoch": round(t_begin, 3), "load": load_start, "readings": TICKS})
    # the tasks of both cgroups are read twice while the pods run, 1.5 s after the first reading and 56 s after it (never after the
    # last reading: the pods must be stopped at once then); the cgroup's CPU time is interpolated to the same instants
    time.sleep(max(0.0, t_begin + 1.5 - time.time()))
    s0 = time.time()
    tasks_a0, tasks_b0 = thread_table(M, cga), thread_table(M, cgb)
    t_tasks0 = (s0 + time.time()) / 2
    time.sleep(max(0.0, t_begin + TICKS - 5 - time.time()))
    s1 = time.time()
    tasks_a1, tasks_b1 = thread_table(M, cga), thread_table(M, cgb)
    t_tasks1 = (s1 + time.time()) / 2
    after_a, after_b = container_info(M, f"{A_ID}/main/0"), container_info(M, f"{B_ID}/main/0")
    t_inspect = time.time()
    p_mach.wait()
    p_host.wait()
    t_end = time.time()
    # stop at once; the events and the log of the run are read afterwards
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        list(ex.map(c.apps.stop, (A_ID, B_ID)))
    t_stop = time.time()
    stop_poll.set()
    ev_all = [e for e in lib.events_after(c, cursor) if e.get("app_id") in (A_ID, B_ID)]
    la_end = load1()
    lib.log("SAMPLING_DONE", {"seconds": round(t_end - t_begin, 2), "tasks_read_at_s": [round(t_tasks0 - t_begin, 2), round(t_tasks1 - t_begin, 2)], "inspect_done_at_s": round(t_inspect - t_begin, 2),
                              "stop_issued_after_s": round(t_stop - t_end, 2), "load_start": load_start, "load_end": lib.loadavg()})
    # wait until no container of A or B runs
    gone_at = None
    for _ in range(40):
        left = [x for x in lib.sh(M, "docker ps --format '{{.Names}}'").split() if "res013-a" in x or "res013-b" in x]
        if not left:
            gone_at = time.time()
            break
        time.sleep(0.25)
    lib.log("BUSY_STOPPED", {"containers_left": left, "seconds_after_sampling_end": None if gone_at is None else round(gone_at - t_end, 2), "load": lib.loadavg()})
    ev_proc.terminate()
    live.mx(M, "pkill", "-f", "docker events", check=False)
    fe.close()
    fm.close()
    fh.close()
    th.join(10)
    json.dump(api_usage, open(out("api-cpu-usage.json"), "w"), indent=1)
    ev_after_run = [e for e in ev_all if e["timestamp"] / 1000 <= t_end]
    json.dump(ev_all, open(out("api-events.json"), "w"), indent=1)
    lib.log("API_EVENTS", {"during_run": [(e["type"], e["timestamp"] / 1000) for e in ev_after_run], "after_run_stop_events": [e["type"] for e in ev_all if e not in ev_after_run]})

    # ---- numbers
    sm, sh_ = parse_samples(out("samples-machine.txt")), parse_samples(out("samples-host.txt"))
    A, B = cpu_series(sm[files[0]]), cpu_series(sm[files[1]])
    MC = cpu_series(sm[files[2]])
    HS = stat_series(sh_["/proc/stat"])
    MS = stat_series(sm["/proc/stat"])
    HL = load_series(sh_["/proc/loadavg"])
    n = min(len(A), len(B), len(MC), len(HS), len(MS))
    max_read = max(t1 - t0 for rows_ in list(sm.values()) + list(sh_.values()) for _k, t0, t1, _c in rows_)
    lib.log("SAMPLES", {"readings_machine": {k.split("/")[-2] if k.endswith("cpu.stat") else k: len(v) for k, v in sm.items()}, "readings_host": {k: len(v) for k, v in sh_.items()},
                        "longest_single_read_s": round(max_read, 5), "first_t": round(A[0][0], 3), "last_t": round(A[-1][0], 3), "hz": hz})
    fixed, sliding = window_pairs(n, "fixed"), window_pairs(n, "sliding")
    wa, wb = rates(A, fixed), rates(B, fixed)
    sa, sb = rates(A, sliding), rates(B, sliding)
    wm = rates(MC, fixed)
    sm_ = rates(MC, sliding)
    wi_h, si_h = idle_rates(HS, fixed, hz), idle_rates(HS, sliding, hz)
    wi_m, si_m = idle_rates(MS, fixed, hz), idle_rates(MS, sliding, hz)
    table = [{"window": k + 1, "t_start": wa[k]["t_start"], "dt": wa[k]["dt"], "a_cores": wa[k]["cores"], "a_nr_throttled": wa[k]["nr_throttled"], "a_nr_periods": wa[k]["nr_periods"],
              "a_throttled_usec": wa[k]["throttled_usec"], "b_cores": wb[k]["cores"], "b_nr_throttled": wb[k]["nr_throttled"], "b_nr_periods": wb[k]["nr_periods"],
              "machine_cores": wm[k]["cores"], "machine_headroom_cores": round(quota - wm[k]["cores"], 3), "machine_nr_throttled": wm[k]["nr_throttled"],
              "machine_throttled_usec": wm[k]["throttled_usec"], "host_idle_cores": wi_h[k]["idle_cores"], "host_busy_cores": wi_h[k]["busy_cores"],
              "host_idle_cores_via_machine": wi_m[k]["idle_cores"], "load1_end": HL[fixed[k][1]][1]} for k in range(len(fixed))]
    for row in table:
        lib.log("WINDOW", row)
    json.dump({"fixed": table, "sliding_a": sa, "sliding_b": sb, "sliding_machine": sm_, "sliding_host_idle": si_h, "sliding_machine_view_idle": si_m,
               "quota_cores": quota, "cpus_on_host": HS[-1][3]}, open(out("windows.json"), "w"), indent=1)
    lib.log("SLIDING", {"windows": len(sa), "a_min": min(r["cores"] for r in sa), "a_max": max(r["cores"] for r in sa), "b_min": min(r["cores"] for r in sb), "b_max": max(r["cores"] for r in sb),
                        "dt_min": min(r["dt"] for r in sa), "dt_max": max(r["dt"] for r in sa), "host_idle_min": min(r["idle_cores"] for r in si_h),
                        "machine_headroom_min": round(quota - max(r["cores"] for r in sm_), 3), "machine_nr_throttled_total": MC[-1][3] - MC[0][3]})

    # ---- judgement
    # E4 the measured machine is idle enough (the precondition of the record)
    host_idle_min = min([r["idle_cores"] for r in wi_h] + [r["idle_cores"] for r in si_h])
    mach_thr = (MC[-1][3] - MC[0][3], MC[-1][4] - MC[0][4])
    headroom_min = quota - max(r["cores"] for r in wm + sm_)
    check("precondition_idle_cpu", host_idle_min >= IDLE_MIN and mach_thr == (0, 0) and headroom_min >= IDLE_MIN,
          host_idle_cores_min_over_fixed_and_sliding=host_idle_min, host_cpus=HS[-1][3], machine_container_throttled_during_run=mach_thr,
          machine_quota_cores=quota, machine_headroom_min_cores=round(headroom_min, 3), bound=IDLE_MIN, load1_start=la_start, load1_end=la_end,
          host_idle_cores_per_window=[r["idle_cores"] for r in wi_h])
    # E3 four busy threads
    def busy_threads(t0, t1):
        grown = {tid: (t1[tid]["utime"] + t1[tid]["stime"]) - (t0[tid]["utime"] + t0[tid]["stime"]) for tid in t1 if tid in t0}
        return grown
    ga, gb = busy_threads(tasks_a0, tasks_a1), busy_threads(tasks_b0, tasks_b1)
    ba = [tid for tid, d in ga.items() if d >= hz]
    bb = [tid for tid, d in gb.items() if d >= hz]

    started_a, started_b = len(re.findall(r"thread \d+ tid=\d+ started", log_a)), len(re.findall(r"thread \d+ tid=\d+ started", log_b))
    secs_a, secs_b = sum(ga.values()) / hz, sum(gb.values()) / hz
    def usage_at(series, t):
        for (ta, ua, *_r), (tb, ub, *_r2) in zip(series, series[1:]):
            if ta <= t <= tb:
                return (ua + (ub - ua) * (t - ta) / (tb - ta)) / 1e6
        return float("nan")
    usage_a = usage_at(A, t_tasks1) - usage_at(A, t_tasks0)
    usage_b = usage_at(B, t_tasks1) - usage_at(B, t_tasks0)
    check("four_busy_threads", len(ba) == 4 and len(bb) == 4 and started_a == 4 and started_b == 4 and len(ga) == 5 and len(gb) == 5,
          a={"tasks": len(ga), "grew_ge_1s": len(ba), "cpu_seconds_per_task": sorted(round(v / hz, 2) for v in ga.values()), "log_started_lines": started_a},
          b={"tasks": len(gb), "grew_ge_1s": len(bb), "cpu_seconds_per_task": sorted(round(v / hz, 2) for v in gb.values()), "log_started_lines": started_b},
          cross_check={"a_task_cpu_s": round(secs_a, 2), "a_cgroup_cpu_s": round(usage_a, 2), "b_task_cpu_s": round(secs_b, 2), "b_cgroup_cpu_s": round(usage_b, 2)},
          states_at_end={"a": sorted(v["state"] for v in tasks_a1.values()), "b": sorted(v["state"] for v in tasks_b1.values())},
          tasks_read_at=[round(t_tasks0, 2), round(t_tasks1, 2)], sampling=[round(t_begin, 2), round(t_end, 2)], cross_check_interval_s=round(t_tasks1 - t_tasks0, 2))
    # E5, E6
    a_cores, b_cores = [r["cores"] for r in wa], [r["cores"] for r in wb]
    check("A_windows_at_most_0.525", all(x <= A_MAX for x in a_cores) and max(r["cores"] for r in sa) <= A_MAX, six=a_cores, sliding_max=max(r["cores"] for r in sa), bound=A_MAX, dt=[r["dt"] for r in wa])
    check("A_windows_at_least_0.4", all(x >= A_MIN for x in a_cores), six=a_cores, sliding_min=min(r["cores"] for r in sa), bound=A_MIN)
    check("B_windows_at_most_1.05", all(x <= B_MAX for x in b_cores) and max(r["cores"] for r in sb) <= B_MAX, six=b_cores, sliding_max=max(r["cores"] for r in sb), bound=B_MAX, dt=[r["dt"] for r in wb])
    check("B_windows_at_least_0.8", all(x >= B_MIN for x in b_cores), six=b_cores, sliding_min=min(r["cores"] for r in sb), bound=B_MIN)
    # E7
    a_thr = (A[-1][3] - A[0][3], A[-1][4] - A[0][4], A[-1][2] - A[0][2])
    b_thr = (B[-1][3] - B[0][3], B[-1][4] - B[0][4], B[-1][2] - B[0][2])
    check("A_throttled_counter_rises", a_thr[0] > 0 and a_thr[1] > 0, nr_throttled_delta=a_thr[0], throttled_usec_delta=a_thr[1], nr_periods_delta=a_thr[2],
          per_window_nr_throttled=[r["nr_throttled"] for r in wa], first=A[0][2:], last=A[-1][2:])
    lib.log("B_THROTTLE", {"nr_throttled_delta": b_thr[0], "throttled_usec_delta": b_thr[1], "nr_periods_delta": b_thr[2], "per_window": [r["nr_throttled"] for r in wb]})
    # E8
    ev = [json.loads(line) for line in open(out("docker-events.jsonl")) if line.startswith("{")]
    mine = [e for e in ev if (e.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "").startswith((A_ID + "/", B_ID + "/")))]
    mine_run = [e for e in mine if e["timeNano"] / 1e9 <= t_end]
    api_types = [e["type"] for e in ev_after_run]
    ok_restart = (after_a[0]["id"] == ca[0]["id"] and after_b[0]["id"] == cb[0]["id"] and after_a[0]["started_at"] == ca[0]["started_at"] and after_b[0]["started_at"] == cb[0]["started_at"]
                  and after_a[0]["restart_count"] == 0 and after_b[0]["restart_count"] == 0 and after_a[0]["running"] and after_b[0]["running"]
                  and not after_a[0]["oom_killed"] and not after_b[0]["oom_killed"] and not [e for e in mine_run if e["Action"] in ("die", "kill", "oom", "start", "restart", "create")])
    check("restarts_zero_and_not_killed", ok_restart and not [t_ for t_ in api_types if t_.startswith("pod.")],
          a={"id": after_a[0]["id"][:12], "same_id": after_a[0]["id"] == ca[0]["id"], "started_at_before": ca[0]["started_at"], "started_at_after": after_a[0]["started_at"], "restart_count": after_a[0]["restart_count"],
             "running": after_a[0]["running"], "oom_killed": after_a[0]["oom_killed"]},
          b={"id": after_b[0]["id"][:12], "same_id": after_b[0]["id"] == cb[0]["id"], "started_at_before": cb[0]["started_at"], "started_at_after": after_b[0]["started_at"], "restart_count": after_b[0]["restart_count"],
             "running": after_b[0]["running"], "oom_killed": after_b[0]["oom_killed"]},
          docker_events_for_a_b_during_run=[(e["Action"], e["Actor"]["Attributes"].get("nca.alloc")) for e in mine_run], api_events_for_a_b_during_run=api_types,
          api_pod_states=sorted({(r.get("a_state"), r.get("a_ready"), r.get("b_state"), r.get("b_ready")) for r in api_usage if "error" not in r}))
    # E9
    ua = [r["a_cpu_usage"] for r in api_usage if r.get("a_cpu_usage") is not None]
    ub = [r["b_cpu_usage"] for r in api_usage if r.get("b_cpu_usage") is not None]
    lib.log("API_CPU_USAGE", {"a": {"n": len(ua), "min": min(ua, default=None), "max": max(ua, default=None), "values": ua}, "b": {"n": len(ub), "min": min(ub, default=None), "max": max(ub, default=None), "values": ub},
                              "errors": [r for r in api_usage if "error" in r][:3]})
    # control
    a_max_window = max(a_cores)
    a_over = [x for x in a_cores if x > CONTROL_ABOVE]
    lib.log("CONTROL", {"A_above_1.5_in_some_window": bool(a_over), "A_windows": a_cores, "A_sliding_max": max(r["cores"] for r in sa), "B_windows": b_cores,
                        "expected_on_product": False, "expected_on_mutant": True})
    results["control_signal"] = bool(a_over)

    # ---- job with the same limits (product only; observation)
    if MODE == "product":
        job_observation(c, Job, ref_cluster, hz)

    # ---- cleanup of the cluster objects (the whole cluster is removed by run.sh)
    for app_id in (A_ID, B_ID):
        try:
            c.apps.remove(app_id)
        except Exception as exc:
            lib.log("REMOVE_FAILED", {"app": app_id, "error": str(exc)[:200]})
    lib.log("END", {"mode": MODE, "fails": fails, "control_signal_A_above_1.5": results.get("control_signal"), "load": lib.loadavg()})
    if MODE == "product":
        return 1 if fails else 0
    return 0 if (results.get("control_signal") and "A_windows_at_most_0.525" in fails) else 1


def job_observation(c, Job, ref_cluster, hz):
    """E10: one manual Job with reserved_cpu 0.25 and max_cpu 0.5 running `spin 4 30`; two 10 s windows of its cgroup."""
    job = Job(JOB_ID, image=ref_cluster, command=["/spin", "4", "30"], reserved_cpu=0.25, max_cpu=0.5, reserved_memory="64Mi", stop_timeout="1s", timeout="2m")
    try:
        c.deploy(job).wait_ready(timeout="120s")
        run = c.jobs.run(JOB_ID)
        t0 = time.time()
        found = None
        while time.time() - t0 < 90 and found is None:
            for m in c.machines.list():
                for p in c.machines.pods(m.id):
                    if p.job_id == JOB_ID and str(p.state) in ("running", "ready"):
                        found = (machine_name(m.id), p)
            time.sleep(0.5)
        if found is None:
            check("job_observed", False, reason="no running job pod found", run=run.id)
            return
        JM, jp = found
        names = [x.split() for x in lib.sh(JM, "docker ps --format '{{.ID}} {{.Names}}'").splitlines() if JOB_ID in x]
        cid = lib.sh(JM, f"docker inspect {names[0][0]} --format '{{{{.Id}}}}'").strip()
        info = json.loads(lib.sh(JM, f"docker inspect {cid}"))[0]
        cg = cgroup_dir(cid)
        host("docker", "cp", out("cpusample"), f"{live.container(JM)}:/usr/local/bin/res013-cpusample")
        fj = open(out("samples-job.txt"), "w")
        ticks = 24
        proc = subprocess.Popen(["docker", "exec", live.container(JM), "/usr/local/bin/res013-cpusample", str(ticks), f"{cg}/cpu.stat", "/proc/stat", "/sys/fs/cgroup/cpu.stat"], stdout=fj)
        usage_seen = []
        while proc.poll() is None:
            try:
                q = [x for x in c.machines.pods(live_machine_id(JM)) if x.job_id == JOB_ID]
                if q:
                    usage_seen.append(q[0].cpu_usage)
            except Exception:
                pass
            time.sleep(3)
        fj.close()
        cj = cpu_series(parse_samples(out("samples-job.txt"))[f"{cg}/cpu.stat"])
        pairs = [(3, 13), (13, 23)]
        wj = rates(cj, pairs)
        res = c.jobs.runs.wait(run.id, timeout="120s")
        hc = info["HostConfig"]
        check("job_same_limits", all(r["cores"] <= A_MAX and r["cores"] >= A_MIN for r in wj) and (cj[-1][3] - cj[3][3]) > 0 and str(res.state) == "succeeded" and res.exit_code == 0,
              machine=JM, windows=wj, nano_cpus=hc["NanoCpus"], cpu_shares=hc["CpuShares"], pod=pod_row(jp), cpu_usage_api=usage_seen, run_state=str(res.state), exit_code=res.exit_code,
              sliding_max=max(r["cores"] for r in rates(cj, [(i, i + 10) for i in range(3, ticks - 10)])), nr_throttled_delta=cj[-1][3] - cj[3][3])
    except Exception as exc:
        check("job_observed", False, error=repr(exc)[:300])


def live_machine_id(machine):
    return f"{int(machine[1:]):016d}"


if __name__ == "__main__":
    sys.exit(main())
