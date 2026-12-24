#!/usr/bin/env python3
"""RES-203 on a live cluster: memory pressure kills the largest overshoot first and spares pods within their reservation;
`max_cpu` lets a pod use idle CPU and throttles it back, never killing it.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX, OUT set; RES203_MODE=product|mutant; RES203_TRIALS;
RES203_STAGES=cpu,mem). Every CHECK line is decided by the numbers printed on it; the bounds below are written before the run
and are printed as EXPECT lines at the head of run.log.

MECHANISMS (read in the source of commit 99c364ed, which the binary was built from)
  The daemon has no OOM killer and no memory-pressure logic of its own: `git grep` of daemon/src finds only reads of `OOMKilled`
  (docker.rs:751-767, machine/reconciler.rs:996) and the comment `the daemon itself does not pick or kill pods` (docker.rs:1236).
  The kill order is the kernel's. It is steered by one number the daemon sets when a container is created
  (docker.rs:1443-1456): `HostConfig.OomScoreAdj = burst_oom_score_adj(reserved, MemTotal)` = clamp(1000 - 1000*reserved/MemTotal, 1, 1000)
  for a pod with `reserved < max` (docker.rs:1245-1248); a pod without a larger maximum keeps adj 0. MemTotal is `GET /info` MemTotal of the
  inner Docker (docker.rs:805-816). `Memory`=`MemorySwap`=max (hard cap, no swap), `MemoryReservation`=reserved (memory.low).
  The restart of a killed pod is the daemon's machine reconciler: it reports the exit (`Failed`, "OOM-killed", reconciler.rs:974-1000), starts the
  container again under a start backoff (set_backoff, reconciler.rs:935-944: 1 s x 2^(n-1), at most 300 s; a container that has run for more than
  60 s ends its backoff, reconciler.rs:1836-1845), one pass every `machine_reconcile_interval` (5 s).
  CPU: `NanoCpus` = max_cpu (docker.rs:1437-1439) is the cap, `CpuShares` = 1024 x reserved (docker.rs:1440-1442) the weight under contention.

EXPECTATIONS, fixed before the run
  M1  Docker view of the three pods: P1 and P2 `OomScoreAdj` = 1000 - floor(64 MiB x 1000 / MemTotal), P3 `OomScoreAdj` 0; `Memory` = `MemorySwap`
      = 256 MiB (P1, P2) and 128 MiB (P3); `MemoryReservation` 64, 64, 128 MiB; /proc/<pid>/oom_score_adj of each pod's main process equals the container's value.
  M2  Machine limit. Only the machine container (never the WSL host) gets `docker update --memory L --memory-swap L`; read back inside the machine:
      memory.max = L and memory.swap.max = 0; the other three machine containers keep 3 GiB. Foot-print F of the machine cgroup =
      memory.current - active_file - inactive_file - slab_reclaimable (what the kernel cannot drop). F_idle = median of 14 readings 1 s apart with P1 and P2
      idle and P3 holding 100 MiB; m1, m2 = the idle memory.current of the P1 and P2 cgroups. Demand with all bursts D = F_idle + (200 MiB - m1) + (160 MiB - m2);
      P1 alone peaks at A = F_idle + (200 MiB - m1). L = ceil_MiB(max(D/1.25, A + 25 MiB)). "Exceeds by about 25 percent" = D/L - 1; the record's two demands
      (25 percent over, and P1 alone fits) can only both hold when F_idle <= about 290 MiB; if A + 25 MiB wins, the excess is reported as measured and 15 percent
      or more is accepted as "about"; below 15 percent the line is false and said so.
  M3  Alone: P1 gets SIGUSR1 while P2 is idle and P3 holds 100 MiB: its own held memory reaches 200 MiB, its cgroup memory.current is at least 200 MiB, it stays for
      10 s, and nothing is killed: the machine cgroup's memory.events oom_kill does not rise, no kernel OOM line, no `die` event, same StartedAt.
  M4  Each of the trials (RES203_TRIALS, 10): P1 and P2 get SIGUSR1 within 0.5 s of each other (ramps of 10 s, rates proportional to the target: 20 and 16 MiB/s);
      the machine hits its limit; the kernel's OOM killer (constraint MEMCG, oom_memcg = the machine container's cgroup) kills first
        a) the process of P1's container: first victim in 10 of 10 trials (the kill is read from the kernel log: `Killed process <pid> (burner)` and the
           `task_memcg=...docker-<container id>.scope` of the `oom-kill:` line, mapped to the app by the inner Docker's label; and from the container: exit code 137);
        b) it is the process with the highest kernel score: score = rss + swapents + pgtables/4096 + oom_score_adj x (limit_pages/1000), computed from the `Tasks state`
           table the kernel prints, equals the victim in 10 of 10;
        c) P3's container is never a victim and never has a `die` event, a new StartedAt or an OOMKilled flag in any trial (0 of 10);
        d) P1's container is running again (`start` event after the `die`, and `docker inspect` Running with a new StartedAt) at most 60 s after the kernel's kill in 10 of 10.
      Observed without a bound: number of kernel kills per trial (expected 1), whether P2 survives, P1's `OOMKilled` flag, the API pod's message and state changes, F at the kill.
  M5  No harm outside the machine container: every kernel OOM line during the run names the machine container's cgroup as oom_memcg; the number of OOM lines
      outside it between the start and the end is reported (other clusters share the kernel); the main PID and NRestarts of the daemon are equal before and after on all four machines.
  M6  The burst is made of incompressible pages written by the program: gzip of 16 MiB of its generator is not smaller than 99.9 percent; memory.swap.max of the machine is 0 and memory.swap.current 0.
  CPU (round of 2026-12-23; replaces C1 to C5 of the first round). The 0.2 to 0.6 is measured while the machine is busy (the specification: `max_cpu` "lets a
      pod use idle CPU up to the cap and throttles it back toward its `cpu` reservation when the machine is busy"). The CPU machine is m3, a worker: it joins with the
      label res203=cpu and every pod of this half requires it, so all are placed on m3. All CPU pods run `/burner cpu 2` (two spinning threads), max_cpu 1.0.
      A and B are the record's two pods (reserved_cpu 0.25). C1..C4 are further pods of the same kind. W is reserved_cpu 1.0, for the comparison by reservation.
      Every phase is 60 s of usage_usec of the pod's cgroup, from 3 s after the signal. Every phase runs on two forms of the 2-CPU machine, both reported:
      `quota` = the fixture's machine as the first round had it (`--cpus 2`, its threads may run on any host CPU); `pinned` = the same with the machine also
      held to two host CPUs (`--cpuset-cpus`), the other containers of the cluster on the remaining ones. Both forms have cpu.max `200000 100000`.
  C1  Docker view: NanoCpus 1,000,000,000; CpuShares 256 (A, B, C1..C4) and 1024 (W); pod cpu.max `100000 100000`; machine cpu.max `200000 100000`;
      cpu.weight as runc 1.1 maps the shares: 10 and 39.
  C2  A alone (only A spins): at least 0.9.
  C3  A and B spin, no further pod deployed: reported, no bound (two caps of 1.0 on 2 CPUs: expected about 1.0 each, a little less for the daemon and Docker).
  C4  Fair share with N further spinning pods of the same kind, 2 / (2 + N) each (less the daemon's own use): N=1: 0.667 (outside 0.2..0.6, not run);
      N=2: 0.500; N=3: 0.400; N=4: 0.333. So 2 further pods are the fewest that put the share inside; 2, 3 and 4 are each run: A and B each between 0.2 and 0.6.
  C5  A spins alone again while B and C1..C4 (and W) are deployed and idle: at least 0.9.
  C6  Share by reservation: A (0.25), W (1.0), C1 and C2 (0.25) spin. A machine here has 1.75 CPUs allocatable to reservations, so B, C3 and C4 are removed
      (after C7 has been read for them) before W is deployed: 0.25 + 1.0 + 0.25 + 0.25 = 1.75. With weights 10, 39, 10, 10 the fair shares are W 1.0 (its cap; 2 x 39/69 = 1.13) and
      0.333 each for the others, W/A = 3.0. Required: W at least 2.0 times A. Control (mutant `no-cpu-weight.patch`: the daemon sets no CpuShares): every pod has
      weight 100, the fair share is 0.5 each, W/A = 1.0: C6 is false (and C1, which reads the shares), C2 to C5 stay true.
      Noted after the uncounted shake-out on a 16-CPU host (12 s phases; no bound or phase changed): on `quota`, C6 was false (W 0.48, A 0.49), because there
      each of the 8 spinning threads had a host CPU of its own, so no two waited for the same CPU and the weights had nothing to decide; on `pinned` it was true
      (W 0.99, A 0.32). Both forms are still run and reported. The comparison the control asks for is read on `pinned`, the form on which the product's weights act.
  C7  No CPU pod's container is killed or restarted: same id and StartedAt at the end as when first ready, RestartCount 0, OOMKilled false, running, no `die`,
      `oom`, `restart` or `stop` event, every pod `ready` in every answered API poll.
  Host load. Beside every CPU window: the host's idle CPU, loadavg and PSI some avg10; reported, no bound. Beside every memory trial: loadavg, MemAvailable, host idle during the burst.
  Control (mutant `adj-for-non-burst.patch`: the OOM preference goes to the pods that cannot burst instead of those that can): the kernel's first victim is P3 (the smallest
      user, 100 MiB, against 160 and 200): M4a and M4c are false; M4d is reported for the pod that was killed. On the product the same lines are true.
"""

import collections
import gzip
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402  (helpers/COR-068/lib.py: cluster client, log, events_after)
from lib import live  # noqa: E402

MODE = os.environ.get("RES203_MODE", "product")
OUT = os.environ["OUT"]
TRIALS = int(os.environ.get("RES203_TRIALS", "10"))
STAGES = os.environ.get("RES203_STAGES", "cpu,mem").split(",")
MIB = 1 << 20
P1, P2, P3 = "res203-p1", "res203-p2", "res203-p3"
CA, CB, CW = "res203-cpu-a", "res203-cpu-b", "res203-cpu-w"
FURTHER = [f"res203-cpu-c{i}" for i in range(1, 5)]
PHASE_S = int(os.environ.get("RES203_PHASE_S", "60"))
SETTLE_S = 3.0
SEEDS = {P1: 20301, P2: 20302, P3: 20303}
BURST = {P1: 200, P2: 160, P3: 100}          # MiB
RAMP_S = 10
ALONE_HOLD = 10.0
RESTART_BOUND = 60.0
GATE_AGE = 70.0                               # s a container must have run: its start backoff is over after 60 s
GATE_SLACK = 20 * MIB
MARGIN = 25 * MIB
EXCEED_TARGET, EXCEED_MIN = 0.25, 0.15
CPU_ALONE_MIN, CPU_BOTH_MIN, CPU_BOTH_MAX = 0.9, 0.2, 0.6
SHARE_RATIO_MIN = 2.0
fails = []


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


def mem_available_mib():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return -1


def host_idle_cores(seconds=5.0):
    def snap():
        f = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        return f[3] + f[4], time.time()
    i0, t0 = snap()
    time.sleep(seconds)
    i1, t1 = snap()
    return (i1 - i0) / HZ / (t1 - t0)


def machine_name(machine_id):
    return f"m{int(machine_id)}"


def pod_row(p):
    return {"id": p.id, "machine_id": p.machine_id, "generation": p.generation, "state": str(p.state), "ready": p.ready,
            "reserved_cpu": p.reserved_cpu, "max_cpu": p.max_cpu, "reserved_memory": p.reserved_memory, "max_memory": p.max_memory,
            "message": p.message}


# ---- containers and cgroups ----------------------------------------------------------------------------

def container_info(machine, alloc):
    """docker inspect (the fields that matter) of the container(s) of the allocation `<alloc>`."""
    ids = lib.sh(machine, f"docker ps -aq --no-trunc --filter label=nca.alloc={alloc}").split()
    infos = []
    for cid in ids:
        d = json.loads(lib.sh(machine, f"docker inspect {cid}"))[0]
        hc, st = d["HostConfig"], d["State"]
        infos.append({"id": d["Id"], "name": d["Name"], "status": st["Status"], "running": st["Running"], "pid": st["Pid"], "started_at": st["StartedAt"],
                      "finished_at": st["FinishedAt"], "exit_code": st["ExitCode"], "oom_killed": st["OOMKilled"], "restart_count": d["RestartCount"],
                      "restart_policy": hc["RestartPolicy"]["Name"], "nano_cpus": hc["NanoCpus"], "cpu_shares": hc["CpuShares"],
                      "memory": hc["Memory"], "memory_swap": hc["MemorySwap"], "memory_reservation": hc["MemoryReservation"],
                      "oom_score_adj": hc["OomScoreAdj"], "oom_kill_disable": hc["OomKillDisable"],
                      "labels": {k: v for k, v in d["Config"]["Labels"].items() if k.startswith("nca.")}})
    return infos


def cgroup_dir(cid):
    return f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"


def parse_iso_ns(text):
    """Docker's RFC 3339 time with nanoseconds -> epoch seconds."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", text)
    if not m:
        return None
    base = datetime.fromisoformat(m.group(1) + "+00:00").timestamp()
    return base + (float(m.group(2)) if m.group(2) else 0.0)


def daemon_state(machines):
    rows = {}
    for m in machines:
        text = lib.sh(m, "systemctl show nca -p MainPID -p NRestarts -p ActiveState")
        rows[m] = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return rows


class Tail:
    """Reads a growing file of JSON lines."""

    def __init__(self, path):
        self.path, self.pos, self.rows = path, 0, []

    def poll(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except FileNotFoundError:
            return self.rows
        end = data.rfind(b"\n")
        if end >= 0:
            self.pos += end + 1
            for line in data[:end].decode(errors="replace").splitlines():
                try:
                    self.rows.append(json.loads(line))
                except ValueError:
                    pass
        return self.rows


def ev_alloc(ev):
    return ev.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")


def ev_app(ev):
    return ev_alloc(ev).split("/")[0]


# ---- samples ---------------------------------------------------------------------------------------------

def parse_samples(path):
    """{file name: [(tick, t_before, t_after, content)]} from filesample output."""
    series = collections.defaultdict(list)
    if not os.path.exists(path):
        return series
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
        elif len(bits) == 1 and bits[0].lstrip("-").isdigit():
            d["value"] = int(bits[0])
    return d


def footprint(stat, current):
    """Bytes the kernel cannot drop: current minus page cache and reclaimable slab."""
    return current - stat.get("active_file", 0) - stat.get("inactive_file", 0) - stat.get("slab_reclaimable", 0)


def read_machine_footprint(M):
    text = lib.sh(M, "cat /sys/fs/cgroup/memory.current; cat /sys/fs/cgroup/memory.stat")
    lines = text.splitlines()
    cur = int(lines[0])
    stat = {k: int(v) for k, v in (ln.split() for ln in lines[1:] if len(ln.split()) == 2)}
    return footprint(stat, cur), cur, stat


# ---- the kernel log ------------------------------------------------------------------------------------------

ISO = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)[,.](\d+)([+-]\d\d:\d\d) (.*)$")


def dmesg_all():
    text = host("sudo", "-n", "dmesg", "--time-format", "iso", check_rc=False)
    rows = []
    for line in text.splitlines():
        m = ISO.match(line)
        if m:
            t = datetime.fromisoformat(f"{m.group(1)}.{m.group(2)[:6]}{m.group(3)}").timestamp()
            rows.append((t, m.group(4)))
    return rows


OOM_WORDS = re.compile(r"invoked oom-killer|oom-kill:|Killed process|Out of memory|out of memory", re.I)


def oom_line_count(rows):
    return sum(1 for _t, msg in rows if "Killed process" in msg)


def parse_blocks(rows):
    """Kernel OOM events: from `invoked oom-killer` to `Killed process`. Each: time, constraint, oom_memcg, task_memcg, victim,
    limit and usage of the cgroup, its stats, and the Tasks state table with the kernel's own score recomputed."""
    blocks, cur = [], None
    for t, msg in rows:
        if "invoked oom-killer" in msg:
            cur = {"t_start": t, "lines": [(t, msg)]}
            continue
        if cur is None:
            continue
        cur["lines"].append((t, msg))
        if "Killed process" in msg and ("out of memory" in msg.lower()):
            cur["t_kill"] = t
            blocks.append(cur)
            cur = None
        elif len(cur["lines"]) > 1500:
            cur = None
    result = []
    for b in blocks:
        info = {"t_start": b["t_start"], "t_kill": b["t_kill"], "raw": [f"{datetime.fromtimestamp(t).isoformat()} {m}" for t, m in b["lines"]]}
        stats, header, tasks = {}, None, []
        in_stats = False
        for _t, msg in b["lines"]:
            m = re.search(r"oom-kill:constraint=(\w+).*?oom_memcg=([^,]*),task_memcg=([^,]*),task=(.*?),pid=(\d+),uid=(\d+)", msg)
            if m:
                info.update(constraint=m.group(1), oom_memcg=m.group(2), task_memcg=m.group(3), task=m.group(4), pid=int(m.group(5)))
            m = re.search(r"memory: usage (\d+)kB, limit (\d+)kB, failcnt (\d+)", msg)
            if m:
                info.update(usage_kb=int(m.group(1)), limit_kb=int(m.group(2)), failcnt=int(m.group(3)))
            m = re.search(r"swap: usage (\d+)kB, limit (\d+)kB", msg)
            if m:
                info.update(swap_usage_kb=int(m.group(1)), swap_limit_kb=int(m.group(2)))
            if "Memory cgroup stats for" in msg:
                in_stats = True
                continue
            if in_stats:
                m = re.match(r"^(\w+) (\d+)$", msg.strip())
                if m:
                    stats[m.group(1)] = int(m.group(2))
                else:
                    in_stats = False
            if "oom_score_adj name" in msg:
                header = msg.replace("[  pid  ]", "pid").replace("[", "").replace("]", "").split()
                continue
            if header and re.match(r"^\[\s*\d+\]", msg):
                toks = msg.replace("[", " ").replace("]", " ").split()
                if len(toks) >= len(header):
                    row = {h: toks[i] for i, h in enumerate(header[:-1])}
                    row["name"] = " ".join(toks[len(header) - 1:])
                    tasks.append(row)
            m = re.search(r"Killed process (\d+) \((.+?)\) total-vm:(\d+)kB, anon-rss:(\d+)kB, file-rss:(\d+)kB, shmem-rss:(\d+)kB.*?oom_score_adj:(-?\d+)", msg)
            if m:
                info.update(victim_pid=int(m.group(1)), victim_comm=m.group(2), victim_anon_rss_kb=int(m.group(4)), victim_adj=int(m.group(7)))
        info["stats"] = stats
        # the kernel's own order: oom_badness() = rss + swapents + pgtables/PAGE_SIZE + adj * (totalpages/1000)
        pages = info.get("limit_kb", 0) * 1024 // 4096
        scored = []
        for tk in tasks:
            try:
                adj = int(tk["oom_score_adj"])
                if adj == -1000:
                    continue
                pts = int(tk["rss"]) + int(tk.get("swapents", 0)) + int(tk.get("pgtables_bytes", 0)) // 4096 + adj * (pages // 1000)
                scored.append({"pid": int(tk["tgid"]), "name": tk["name"], "rss_pages": int(tk["rss"]), "adj": adj, "points": pts})
            except (KeyError, ValueError):
                continue
        scored.sort(key=lambda s: -s["points"])
        info["tasks_n"] = len(tasks)
        info["top_scores"] = scored[:6]
        info["argmax_pid"] = scored[0]["pid"] if scored else None
        info["argmax_matches_victim"] = bool(scored) and scored[0]["pid"] == info.get("victim_pid")
        scopes = re.findall(r"docker-([0-9a-f]{64})\.scope", info.get("task_memcg", ""))
        info["victim_cid"] = scopes[-1] if scopes else None      # the first scope of the path is the machine container, the last the pod
        result.append(info)
    return result


# ---- the cluster, its image and its load -------------------------------------------------------------------

def build_image():
    registry = host("docker", "port", f"{live.PREFIX}-registry", "5000/tcp").split()[0].strip()
    ref_host, ref_cluster = f"{registry}/live/res203-burner:1", f"{live.SUBNET}.29:5000/live/res203-burner:1"
    ctx = os.path.join(OUT, "image")
    os.makedirs(ctx, exist_ok=True)
    host("gcc", "-static", "-O2", "-pthread", "-o", os.path.join(ctx, "burner"), os.path.join(HERE, "burner.c"))
    host("gcc", "-static", "-O2", "-o", out("filesample"), os.path.join(HERE, "filesample.c"))
    open(os.path.join(ctx, "Dockerfile"), "w").write('FROM busybox:stable\nCOPY burner /burner\nENTRYPOINT ["/burner"]\n')
    host("docker", "build", "-q", "-t", ref_host, ctx)
    host("docker", "push", ref_host)
    image_id = host("docker", "image", "inspect", ref_host, "--format", "{{.Id}}").strip()
    lib.log("IMAGE", {"ref": ref_cluster, "id": image_id})
    return ref_cluster


def start_host_sampler(seconds, name):
    f = open(out(name), "w")
    p = subprocess.Popen([out("filesample"), "1000", str(int(seconds * 1000)), "/proc/stat", "/proc/loadavg", "/proc/pressure/cpu", "/proc/pressure/memory"], stdout=f)
    return p, f


def host_window(host_series, t0, t1):
    """Idle cores, busy cores, loadavg(1), PSI cpu some avg10 and memory some avg10 of the host over [t0, t1] from the host sampler."""
    st = []
    for _tick, a, b, content in host_series.get("/proc/stat", []):
        lines = content.split("|")
        fld = [int(x) for x in lines[0].split()[1:]]
        cpus = sum(1 for ln in lines if re.match(r"cpu\d+ ", ln))
        st.append(((a + b) / 2, fld[3] + fld[4], sum(fld[:8]), cpus))
    st = [s for s in st if t0 - 1.0 <= s[0] <= t1 + 1.0]
    if len(st) < 2:
        return None
    dt = st[-1][0] - st[0][0]
    idle = (st[-1][1] - st[0][1]) / HZ / dt
    busy = ((st[-1][2] - st[0][2]) - (st[-1][1] - st[0][1])) / HZ / dt
    la = [float(c.split()[0]) for _tick, a, b, c in host_series.get("/proc/loadavg", []) if t0 - 1.0 <= (a + b) / 2 <= t1 + 1.0]
    def psi(name):
        vals = []
        for _tick, a, b, c in host_series.get(name, []):
            if t0 - 1.0 <= (a + b) / 2 <= t1 + 1.0:
                m = re.search(r"some avg10=([\d.]+)", c)
                if m:
                    vals.append(float(m.group(1)))
        return max(vals) if vals else None
    return {"host_idle_cores": round(idle, 2), "host_busy_cores": round(busy, 2), "host_cpus": st[-1][3], "loadavg1_max": max(la) if la else None,
            "psi_cpu_some_avg10_max": psi("/proc/pressure/cpu"), "psi_mem_some_avg10_max": psi("/proc/pressure/memory")}


def remove_apps(c, M, apps):
    for a in apps:
        try:
            c.apps.remove(a)
        except Exception as exc:  # noqa: BLE001
            lib.log("REMOVE_ERROR", {"app": a, "error": str(exc)[:200]})
    deadline = time.time() + 120
    while time.time() < deadline:
        left = [a for a in apps if lib.sh(M, f"docker ps -aq --filter label=nca.alloc={a}/main/0", check=False).strip()]
        if not left:
            return
        time.sleep(3)
    lib.log("REMOVE_TIMEOUT", {"apps": apps})


# =========================================================================================================
# CPU stage
# =========================================================================================================

def fair_shares(weights, capacity=2.0, cap=1.0):
    """CPUs each busy pod gets: in proportion to its weight, none above `cap`, what a capped pod leaves shared again."""
    share, left, open_ = {}, capacity, dict(weights)
    while open_:
        total = sum(open_.values())
        capped = [k for k, w in open_.items() if left * w / total >= cap]
        if not capped:
            share.update({k: left * w / total for k, w in open_.items()})
            break
        for k in capped:
            share[k] = cap
            left -= cap
            del open_[k]
    return share


def throttle_delta(series_by_file, cg_file, t0, t1):
    rows = [((a + b) / 2, kv(c)) for _tick, a, b, c in series_by_file[cg_file]]
    sel = [r for r in rows if t0 - 0.6 <= r[0] <= t1 + 0.6]
    return {"nr_periods": sel[-1][1].get("nr_periods", 0) - sel[0][1].get("nr_periods", 0),
            "nr_throttled": sel[-1][1].get("nr_throttled", 0) - sel[0][1].get("nr_throttled", 0)}


def usage_rate(rows, t0, t1):
    """Cores used between the samples nearest to t0 and t1; rows are (time, usage_usec)."""
    i = min(rows, key=lambda r: abs(r[0] - t0))
    j = min(rows, key=lambda r: abs(r[0] - t1))
    return (j[1] - i[1]) / 1e6 / (j[0] - i[0]), j[0] - i[0]


def signal(M, sig, *cids):
    t0 = time.time()
    lib.sh(M, f"docker kill -s {sig} {' '.join(cids)}", timeout=30)
    return t0, time.time()


def run_cpu_stage(c, image):
    from nabedra_container_apps import App
    lib.log("STAGE", {"stage": "cpu", "phase_s": PHASE_S})
    M = "m3"
    ctr = live.container(M)
    deadline = time.time() + 120
    while True:
        rows = c.machines.list()
        labelled = [m for m in rows if m.labels.get("res203") == "cpu" and str(m.state) == "active"]
        if len(labelled) == 1:
            break
        if time.time() > deadline:
            raise SystemExit(f"m3 did not come back with its label: {[(m.id, str(m.state), m.labels) for m in rows]}")
        time.sleep(2.0)
    machine_id = labelled[0].id
    lib.log("CPU_MACHINE", {"id": machine_id, "labels": labelled[0].labels, "machines": [(m.id, str(m.state), str(m.role)) for m in rows]})
    host_cpus = os.cpu_count()
    others = [n for n in host("docker", "ps", "--format", "{{.Names}}").split() if n.startswith(live.PREFIX + "-") and n != ctr]

    def set_form(form):
        if form == "pinned":
            host("docker", "update", "--cpuset-cpus", "0,1", ctr)
            for n in others:
                host("docker", "update", "--cpuset-cpus", f"2-{host_cpus - 1}", n)
        else:
            for n in [ctr, *others]:
                host("docker", "update", "--cpuset-cpus", f"0-{host_cpus - 1}", n)
        hc = json.loads(host("docker", "inspect", ctr))[0]["HostConfig"]
        lib.log("FORM", {"form": form, "host_cpus": host_cpus, "machine_NanoCpus": hc["NanoCpus"], "machine_CpusetCpus": hc["CpusetCpus"],
                         "machine_cpu_max": lib.sh(M, "cat /sys/fs/cgroup/cpu.max").strip(),
                         "machine_cpuset_effective": lib.sh(M, "cat /sys/fs/cgroup/cpuset.cpus.effective").strip(), "others": others})

    host("docker", "cp", out("filesample"), f"{ctr}:/usr/local/bin/res203-filesample")
    pods, fe = {}, open(out("cpu-docker-events.jsonl"), "w")
    ev_proc = subprocess.Popen(["docker", "exec", ctr, "docker", "events", "--filter", "type=container", "--format", "{{json .}}"], stdout=fe, stderr=subprocess.STDOUT)

    def deploy(app_id, reserved):
        app = App(app_id, image=image, port=None, reserved_cpu=reserved, max_cpu=1.0, reserved_memory="32Mi", stop_timeout="1s", command=["/burner", "cpu", "2"],
                  requires={"res203": "cpu"})
        c.deploy(app).wait_ready(timeout="180s")
        p = c.apps.pods(app_id)
        if len(p) != 1 or p[0].machine_id != machine_id:
            raise SystemExit(f"{app_id} is not one pod on {M}: {[pod_row(x) for x in p]}")
        info = container_info(M, f"{app_id}/main/0")[0]
        cg = cgroup_dir(info["id"])
        pods[app_id] = {"id": info["id"], "cg": cg, "started_at": info["started_at"], "nano_cpus": info["nano_cpus"], "cpu_shares": info["cpu_shares"],
                        "cpu_max": lib.sh(M, f"cat {cg}/cpu.max").strip(), "cpu_weight": int(lib.sh(M, f"cat {cg}/cpu.weight").strip()),
                        "reserved_cpu": p[0].reserved_cpu, "max_cpu": p[0].max_cpu}
        lib.log("POD", {"app": app_id, **{k: v for k, v in pods[app_id].items() if k != "cg"}})

    pod_polls, stop_poll = [], threading.Event()

    def poll_pods():
        pc = lib.cluster("m2")
        while not stop_poll.is_set():
            for n in list(pods):
                try:
                    p = pc.apps.pods(n)[0]
                    pod_polls.append({"t": round(time.time(), 3), "app": n, "state": str(p.state), "ready": p.ready})
                except Exception as exc:  # noqa: BLE001
                    pod_polls.append({"t": round(time.time(), 3), "app": n, "error": str(exc)[:200]})
            stop_poll.wait(2.0)

    changed, gone = {}, {}

    def read_containers(apps):
        """C7 for these apps' containers, now; anything that differs from when the pod was first ready goes into `changed`."""
        for n in apps:
            infos = container_info(M, f"{n}/main/0")
            if not (len(infos) == 1 and infos[0]["id"] == pods[n]["id"] and infos[0]["started_at"] == pods[n]["started_at"] and not infos[0]["restart_count"]
                    and not infos[0]["oom_killed"] and infos[0]["running"]):
                changed[short(n)] = [(i["status"], i["restart_count"], i["oom_killed"], i["started_at"] == pods[n]["started_at"]) for i in infos]

    def retire(apps):
        read_containers(apps)
        for n in apps:
            gone[n] = time.time()
        remove_apps(c, M, apps)
        for n in apps:
            del pods[n]

    def short(app_id):
        return app_id.rsplit("-", 1)[1]

    def phase(form, label, spin):
        """`spin` pods spin, every other deployed pod is idle; returns {short name: cores over PHASE_S}."""
        seconds = int(SETTLE_S) + PHASE_S + 3
        name = f"cpu-{form}-{label}"
        hp, hf = start_host_sampler(seconds, f"{name}-host.txt")
        mf = open(out(f"{name}-machine.txt"), "w")
        files = [f"{p['cg']}/cpu.stat" for p in pods.values()] + ["/sys/fs/cgroup/cpu.stat", "/proc/loadavg"]
        mp = subprocess.Popen(["docker", "exec", ctr, "/usr/local/bin/res203-filesample", "1000", str(seconds * 1000), *files], stdout=mf)
        time.sleep(1.0)
        before, after = signal(M, "USR1", *[pods[n]["id"] for n in spin])
        t_sig = (before + after) / 2
        mp.wait(timeout=seconds + 60)
        hp.wait(timeout=60)
        mf.close()
        hf.close()
        signal(M, "USR2", *[pods[n]["id"] for n in spin])
        series, hostser = parse_samples(out(f"{name}-machine.txt")), parse_samples(out(f"{name}-host.txt"))
        t0, t1 = t_sig + SETTLE_S, t_sig + SETTLE_S + PHASE_S
        cores, sub, spans = {}, {}, {}
        for app_id, p in pods.items():
            rows = [((a + b) / 2, kv(content).get("usage_usec", 0)) for _tick, a, b, content in series[f"{p['cg']}/cpu.stat"]]
            rate, span = usage_rate(rows, t0, t1)
            cores[short(app_id)], spans[short(app_id)] = round(rate, 4), round(span, 2)
            tens = [usage_rate(rows, t0 + k, t0 + k + 10)[0] for k in range(0, PHASE_S - 9, 10)]
            if tens and app_id in spin:
                sub[short(app_id)] = [round(min(tens), 3), round(max(tens), 3)]
        fair = fair_shares({short(n): pods[n]["cpu_weight"] for n in spin})
        w = host_window(hostser, t0, t1)
        lib.log("PHASE", {"form": form, "phase": label, "spinning": [short(n) for n in spin], "cores": cores, "span_s": spans, "ten_s_min_max": sub,
                          "fair_share_by_weight": {k: round(v, 3) for k, v in fair.items()}, "machine_throttle": throttle_delta(series, "/sys/fs/cgroup/cpu.stat", t0, t1),
                          "host": w})
        for suffix in ("machine", "host"):
            gz(out(f"{name}-{suffix}.txt"))
        time.sleep(3.0)
        return cores, all(abs(v - PHASE_S) <= 2.0 for v in spans.values())

    def alone_phases(form):
        set_form(form)
        cores, full = phase(form, "a-alone", [CA])
        check(f"{form}:C2_A_alone_at_least_0.9", full and cores["a"] >= CPU_ALONE_MIN, a=cores["a"], b_idle=cores["b"], bound=CPU_ALONE_MIN)
        cores, full = phase(form, "both-alone", [CA, CB])
        lib.log("INFO_BOTH_ALONE", {"form": form, "a": cores["a"], "b": cores["b"], "full_span": full})

    def busy_phases(form):
        set_form(form)
        for n in (2, 3, 4):
            cores, full = phase(form, f"busy-{n}", [CA, CB, *FURTHER[:n]])
            check(f"{form}:C4_A_B_between_0.2_and_0.6_with_{n}_further", full and all(CPU_BOTH_MIN <= cores[k] <= CPU_BOTH_MAX for k in ("a", "b")),
                  a=cores["a"], b=cores["b"], further=[cores[short(x)] for x in FURTHER[:n]], bounds=[CPU_BOTH_MIN, CPU_BOTH_MAX])
        cores, full = phase(form, "a-idle-rest", [CA])
        check(f"{form}:C5_A_alone_again_at_least_0.9", full and cores["a"] >= CPU_ALONE_MIN, a=cores["a"], idle={k: v for k, v in cores.items() if k != "a"})

    def reservation_phase(form):
        set_form(form)
        cores, full = phase(form, "by-reservation", [CA, CW, FURTHER[0], FURTHER[1]])
        ratio = cores["w"] / cores["a"] if cores["a"] > 0 else float("inf")
        check(f"{form}:C6_W_at_least_2x_A", full and ratio >= SHARE_RATIO_MIN, a_reserved_0_25=cores["a"], w_reserved_1_0=cores["w"],
              c1=cores["c1"], c2=cores["c2"], ratio=round(ratio, 3), required=SHARE_RATIO_MIN)

    def limits(apps):
        want = {short(n): (1_000_000_000, 1024 if n == CW else 256, "100000 100000", 39 if n == CW else 10) for n in apps}
        got = {short(n): (pods[n]["nano_cpus"], pods[n]["cpu_shares"], pods[n]["cpu_max"], pods[n]["cpu_weight"]) for n in apps}
        mcpu = lib.sh(M, "cat /sys/fs/cgroup/cpu.max").strip()
        return got == want and mcpu == "200000 100000", got, mcpu

    deploy(CA, 0.25)
    deploy(CB, 0.25)
    th = threading.Thread(target=poll_pods, daemon=True)
    th.start()
    for form in ("quota", "pinned"):
        alone_phases(form)
    set_form("quota")
    for app_id in FURTHER:
        deploy(app_id, 0.25)
    for form in ("quota", "pinned"):
        busy_phases(form)
    ok_before, got_before, mcpu = limits(list(pods))
    set_form("quota")
    retire([CB, *FURTHER[2:]])
    deploy(CW, 1.0)
    ok_after, got_after, _ = limits([CW])
    check("C1_docker_limits", ok_before and ok_after, pods={**got_before, **got_after}, machine_cpu_max=mcpu)
    for form in ("quota", "pinned"):
        reservation_phase(form)

    time.sleep(2.0)
    stop_poll.set()
    th.join(timeout=30)
    ev_proc.terminate()
    fe.close()
    read_containers(list(pods))
    events = Tail(out("cpu-docker-events.jsonl")).poll()
    mine = [e for e in events if ev_app(e).startswith("res203-cpu-") and e["timeNano"] / 1e9 < gone.get(ev_app(e), float("inf"))]
    seen = collections.Counter(e.get("Action") for e in mine)
    bad = [(e["Action"], ev_app(e)) for e in mine if e.get("Action") in ("die", "oom", "restart", "stop")]
    answered = [p for p in pod_polls if "error" not in p]
    not_ready = [p for p in answered if not p["ready"]]
    check("C7_no_container_killed_or_restarted", not changed and not bad and not not_ready and len(answered) > 0, containers=len(pods) + len(gone), changed=changed, bad_events=bad,
          events_by_action=dict(seen), polls_answered=len(answered), polls_failed=len(pod_polls) - len(answered), poll_errors=sorted({p["error"][:120] for p in pod_polls if "error" in p})[:4], polls_not_ready=len(not_ready))
    gz(out("cpu-docker-events.jsonl"))
    remove_apps(c, M, list(pods))


def gz(path):
    if not os.path.exists(path):
        return
    with open(path, "rb") as src, gzip.open(path + ".gz", "wb") as dst:
        dst.write(src.read())
    os.remove(path)


# =========================================================================================================
# memory stage
# =========================================================================================================

def run_mem_stage(c, image):
    from nabedra_container_apps import App
    lib.log("STAGE", {"stage": "mem", "trials": TRIALS})
    # generator check (host, no memory limit involved: 16 MiB)
    host("gcc", "-static", "-O2", "-pthread", "-o", out("burner-host"), os.path.join(HERE, "burner.c"))
    raw = subprocess.run([out("burner-host"), "sample", "16", str(SEEDS[P1])], capture_output=True).stdout
    packed = len(gzip.compress(raw, 6))
    os.remove(out("burner-host"))
    check("M6_incompressible", packed / len(raw) >= 0.999, gzip_ratio=round(packed / len(raw), 5), raw_bytes=len(raw), gzip_bytes=packed)

    # declarations (flat, 1.2.2): P1 and P2 may burst to 256 MiB above 64 MiB, P3 has no maximum above its 128 MiB
    specs = {P1: App(P1, image=image, port=None, reserved_cpu=0.25, max_cpu=1.0, reserved_memory="64Mi", max_memory="256Mi", stop_timeout="1s",
                     command=["/burner", "mem", str(BURST[P1]), str(RAMP_S), str(SEEDS[P1])]),
             P2: App(P2, image=image, port=None, reserved_cpu=0.25, max_cpu=1.0, reserved_memory="64Mi", max_memory="256Mi", stop_timeout="1s",
                     command=["/burner", "mem", str(BURST[P2]), str(RAMP_S), str(SEEDS[P2])]),
             P3: App(P3, image=image, port=None, reserved_cpu=0.25, max_cpu=1.0, reserved_memory="128Mi", stop_timeout="1s",
                     command=["/burner", "hold", str(BURST[P3]), str(SEEDS[P3])])}
    lib.log("DECLARED", {"p1": "reserve 64Mi max 256Mi burst 200Mi", "p2": "reserve 64Mi max 256Mi burst 160Mi", "p3": "reserve 128Mi no max holds 100Mi",
                         "seeds": SEEDS, "ramp_s": RAMP_S, "load": lib.loadavg()})
    for name in (P3, P1, P2):
        c.deploy(specs[name]).wait_ready(timeout="240s")
    pods = {n: c.apps.pods(n) for n in (P1, P2, P3)}
    same = all(len(p) == 1 for p in pods.values()) and len({p[0].machine_id for p in pods.values()}) == 1
    check("mem_placement_same_machine", same, pods={n: pod_row(p[0]) for n, p in pods.items()})
    if not same:
        raise SystemExit("the three memory pods are not on the same machine")
    M = machine_name(pods[P1][0].machine_id)
    ctr = live.container(M)
    machines = ["m1", "m2", "m3", "m4"]
    info = {n: container_info(M, f"{n}/main/0")[0] for n in (P1, P2, P3)}
    cid = {n: info[n]["id"] for n in info}
    cg = {n: cgroup_dir(cid[n]) for n in info}
    mem_total = json.loads(lib.sh(M, "docker info --format '{{json .MemTotal}}'"))
    share = (64 * MIB * 1000) // mem_total
    exp_adj = 1000 - share
    proc_adj = {n: int(lib.sh(M, f"cat /proc/{info[n]['pid']}/oom_score_adj").strip()) for n in info}
    mem_cg = {n: lib.sh(M, f"cat {cg[n]}/memory.max; cat {cg[n]}/memory.low; cat {cg[n]}/memory.swap.max").split() for n in info}
    cpu_cg = {n: lib.sh(M, f"cat {cg[n]}/cpu.weight; cat {cg[n]}/cpu.max").replace("\n", " | ").strip() for n in info}
    lib.log("MEM_LIMITS", {"machine": M, "docker_info_MemTotal": mem_total, "expected_adj_p1_p2": exp_adj,
                           "containers": {n: {k: info[n][k] for k in ("memory", "memory_swap", "memory_reservation", "oom_score_adj", "oom_kill_disable", "restart_policy", "started_at")} for n in info},
                           "proc_oom_score_adj": proc_adj, "cgroup_max_low_swapmax": mem_cg, "cgroup_cpu_weight_and_max": cpu_cg,
                           "api": {n: [pods[n][0].reserved_memory, pods[n][0].max_memory] for n in pods}})
    check("M1_docker_view", info[P1]["oom_score_adj"] == exp_adj and info[P2]["oom_score_adj"] == exp_adj and info[P3]["oom_score_adj"] == 0
          and (info[P1]["memory"], info[P1]["memory_swap"], info[P1]["memory_reservation"]) == (256 * MIB, 256 * MIB, 64 * MIB)
          and (info[P2]["memory"], info[P2]["memory_swap"], info[P2]["memory_reservation"]) == (256 * MIB, 256 * MIB, 64 * MIB)
          and (info[P3]["memory"], info[P3]["memory_swap"], info[P3]["memory_reservation"]) == (128 * MIB, 128 * MIB, 128 * MIB)
          and all(proc_adj[n] == info[n]["oom_score_adj"] for n in info),
          adj={n: info[n]["oom_score_adj"] for n in info}, expected_adj=exp_adj, proc_adj=proc_adj)

    # baseline foot-print and the limit
    host("docker", "cp", out("filesample"), f"{ctr}:/usr/local/bin/res203-filesample")
    time.sleep(10)                      # P3 has taken its 100 MiB and the pods are settled
    fr = []
    cur_p = {P1: [], P2: []}
    for _ in range(14):
        f, cur, stat = read_machine_footprint(M)
        fr.append(f)
        for n in (P1, P2):
            cur_p[n].append(int(lib.sh(M, f"cat {cg[n]}/memory.current").strip()))
        time.sleep(1.0)
    F_idle = int(statistics.median(fr))
    m1, m2 = int(statistics.median(cur_p[P1])), int(statistics.median(cur_p[P2]))
    D = F_idle + (BURST[P1] * MIB - m1) + (BURST[P2] * MIB - m2)
    A = F_idle + (BURST[P1] * MIB - m1)
    L25 = D / (1 + EXCEED_TARGET)
    L = max(L25, A + MARGIN)
    L = -(-int(L) // MIB) * MIB
    exceed = D / L - 1
    lib.log("LIMIT", {"F_idle_MiB": round(F_idle / MIB, 1), "F_idle_readings_MiB": [round(x / MIB, 1) for x in fr], "m1_MiB": round(m1 / MIB, 2), "m2_MiB": round(m2 / MIB, 2),
                      "D_MiB": round(D / MIB, 1), "A_P1_alone_MiB": round(A / MIB, 1), "L25_MiB": round(L25 / MIB, 1), "A_plus_margin_MiB": round((A + MARGIN) / MIB, 1),
                      "L_MiB": L // MIB, "exceed": round(exceed, 4), "chosen_by": "D/1.25" if L25 >= A + MARGIN else "A+25MiB"})
    host("docker", "update", "--memory", str(L), "--memory-swap", str(L), ctr)
    mmax = int(lib.sh(M, "cat /sys/fs/cgroup/memory.max").strip())
    mswap = int(lib.sh(M, "cat /sys/fs/cgroup/memory.swap.max").strip())
    others = {m: json.loads(host("docker", "inspect", live.container(m)))[0]["HostConfig"]["Memory"] for m in machines}
    check("M2_machine_limit", mmax == L and mswap == 0 and all(v == 3 * 1024 * MIB for m, v in others.items() if m != M) and others[M] == L and exceed >= EXCEED_MIN,
          memory_max=mmax, swap_max=mswap, L_MiB=L // MIB, exceed_pct=round(exceed * 100, 1), target_pct=EXCEED_TARGET * 100, min_pct=EXCEED_MIN * 100,
          machine_Memory_on_host={m: v // MIB for m, v in others.items()}, F_idle_MiB=round(F_idle / MIB, 1), D_MiB=round(D / MIB, 1))
    host_docker_mem = host("docker", "info", "--format", "{{.MemTotal}}").strip()
    lib.log("HOST", {"docker_info_MemTotal_host": host_docker_mem, "MemAvailable_MiB": mem_available_mib(), "load": lib.loadavg(), "uptime": host("uptime").strip()})

    # watchers and baselines
    daemon_before = daemon_state(machines)
    dm0 = dmesg_all()
    kills_before = oom_line_count(dm0)
    machine_id_full = host("docker", "inspect", "-f", "{{.Id}}", ctr).strip()
    fe = open(out("docker-events.jsonl"), "w")
    ev_proc = subprocess.Popen(["docker", "exec", ctr, "docker", "events", "--filter", "type=container", "--format", "{{json .}}"], stdout=fe, stderr=subprocess.STDOUT)
    events = Tail(out("docker-events.jsonl"))
    hp, hf = start_host_sampler(TRIALS * 190 + 400, "mem-host.txt")
    trace, trace_lock = [], threading.Lock()
    stop_poll = threading.Event()

    def poll_pods():
        pc = lib.cluster("m2")
        last = {}
        while not stop_poll.is_set():
            for n in (P1, P2, P3):
                try:
                    p = pc.apps.pods(n)[0]
                    key = (str(p.state), p.ready, p.message)
                    if last.get(n) != key:
                        last[n] = key
                        with trace_lock:
                            trace.append({"t": round(time.time(), 3), "app": n, "state": key[0], "ready": key[1], "message": key[2]})
                except Exception as exc:  # noqa: BLE001
                    with trace_lock:
                        trace.append({"t": round(time.time(), 3), "app": n, "error": str(exc)[:120]})
            stop_poll.wait(0.4)

    th = threading.Thread(target=poll_pods, daemon=True)
    th.start()
    cursor = lib.events_after(c, 0)[-1]["id"]
    time.sleep(1.5)

    machine_files = ["/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.events", f"{cg[P1]}/memory.current", f"{cg[P2]}/memory.current", f"{cg[P3]}/memory.current"]
    slow_files = ["/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory.pressure"]

    def start_samplers(label, seconds):
        procs = []
        for kind, interval, files in (("fast", 100, machine_files), ("slow", 1000, slow_files)):
            f = open(out(f"mem-{label}-{kind}.txt"), "w")
            p = subprocess.Popen(["docker", "exec", ctr, "/usr/local/bin/res203-filesample", str(interval), str(int(seconds * 1000)), *files], stdout=f)
            procs.append((p, f))
        return procs

    def stop_samplers(procs):
        for p, f in procs:
            try:
                p.wait(timeout=120)
            except subprocess.TimeoutExpired:
                p.kill()
            f.close()

    def container_now(n):
        return container_info(M, f"{n}/main/0")[0]

    def ages_ok():
        now = time.time()
        for n in (P1, P2, P3):
            ci = container_now(n)
            st = parse_iso_ns(ci["started_at"])
            if not ci["running"] or st is None or now - st < GATE_AGE:
                return False, {n: ci["status"], "age": None if st is None else round(now - st, 1)}
        return True, {}

    def gate(why):
        """Before a run of the burst: all three containers running for at least 70 s (their start backoff is over), the pods ready and the machine back at its idle foot-print."""
        t0 = time.time()
        while time.time() - t0 < 300:
            ok, what = ages_ok()
            f, cur, stat = read_machine_footprint(M)
            ready = all(c.apps.pods(n)[0].ready for n in (P1, P2, P3))
            if ok and ready and abs(f - F_idle) <= GATE_SLACK and mem_available_mib() > 3000:
                lib.log("GATE", {"for": why, "waited_s": round(time.time() - t0, 1), "F_MiB": round(f / MIB, 1), "F_idle_MiB": round(F_idle / MIB, 1), "MemAvailable_MiB": mem_available_mib()})
                return True
            time.sleep(2.0)
        lib.log("GATE_TIMEOUT", {"for": why, "F_MiB": round(f / MIB, 1), "age": what, "ready": ready})
        return False

    def logs_tail(n, lines=6):
        return lib.sh(M, f"docker logs --tail {lines} {cid[n]} 2>&1", check=False).splitlines()

    # ---- alone: P1 to 200 MiB with P2 idle and P3 holding
    gate("alone")
    la0, mem0 = lib.loadavg(), mem_available_mib()
    sam = start_samplers("alone", 40)
    time.sleep(2.0)
    st_before = {n: container_now(n) for n in (P1, P2, P3)}
    ev_n0 = len(events.poll())
    t_sig, _ = signal(M, "USR1", cid[P1])
    time.sleep(RAMP_S + ALONE_HOLD + 3)
    la1, mem1 = lib.loadavg(), mem_available_mib()
    log_p1 = logs_tail(P1, 8)
    signal(M, "USR2", cid[P1])
    stop_samplers(sam)
    st_after = {n: container_now(n) for n in (P1, P2, P3)}
    ev_new = [e for e in events.poll()[ev_n0:] if ev_app(e) in (P1, P2, P3) and e.get("Action") in ("die", "oom", "start", "restart", "create")]
    fast = parse_samples(out("mem-alone-fast.txt"))
    p1cur = [(int(kv(cc).get("value", 0)), (a + b) / 2) for _t, a, b, cc in fast[f"{cg[P1]}/memory.current"] if cc != "MISSING"]
    peak = max(v for v, _t in p1cur) if p1cur else 0
    t_at_200 = [t for v, t in p1cur if v >= 200 * MIB]
    ev_counts = [kv(cc).get("oom_kill", 0) for _t, _a, _b, cc in fast["/sys/fs/cgroup/memory.events"]]
    dm1 = dmesg_all()
    new_kill_lines = oom_line_count(dm1) - kills_before
    mine = [b for b in parse_blocks([r for r in dm1 if r[0] >= t_sig - 2]) if machine_id_full in b.get("oom_memcg", "")]
    held_line = next((ln for ln in log_p1 if "ramp-done" in ln), None)
    check("M3_alone_p1_reaches_200MiB_unkilled", peak >= 200 * MIB and held_line is not None and st_before[P1]["started_at"] == st_after[P1]["started_at"] and not ev_new
          and (ev_counts[-1] - ev_counts[0]) == 0 and not mine and st_after[P1]["running"],
          p1_cgroup_peak_MiB=round(peak / MIB, 1), seconds_at_or_above_200MiB=round((max(t_at_200) - min(t_at_200)) if t_at_200 else 0, 1), burner_log=log_p1[-3:],
          machine_oom_kill_delta=ev_counts[-1] - ev_counts[0], kernel_oom_blocks_in_window=len(mine), new_events=[(e["Action"], ev_app(e)) for e in ev_new],
          started_at_same=st_before[P1]["started_at"] == st_after[P1]["started_at"], load_before=la0, load_after=la1, mem_available_MiB=[mem0, mem1])
    for n in (P1, P2, P3):
        pass

    # ---- the trials
    trial_rows = []
    for k in range(1, TRIALS + 1):
        valid_gate = gate(f"trial {k}")
        la0, mem0, up0 = lib.loadavg(), mem_available_mib(), host("uptime").strip()
        before = {n: container_now(n) for n in (P1, P2, P3)}
        sam = start_samplers(f"t{k:02d}", 32)
        time.sleep(2.0)
        ev_n0 = len(events.poll())
        n_before = len(trace)
        t_sig0, t_sig1 = signal(M, "USR1", cid[P1], cid[P2])
        t_sig = (t_sig0 + t_sig1) / 2
        t_die = t_start = None
        deadline = t_sig + 75
        die_seen, die_inspect = set(), []
        while time.time() < deadline:
            for e in events.poll()[ev_n0:]:
                if e.get("Action") == "die" and ev_app(e) in (P1, P2, P3) and id(e) not in die_seen:
                    die_seen.add(id(e))
                    snap = container_now(ev_app(e))
                    die_inspect.append({"app": ev_app(e), "event_exit_code": e["Actor"]["Attributes"].get("exitCode"), "status": snap["status"], "exit_code": snap["exit_code"],
                                        "oom_killed": snap["oom_killed"], "finished_at": snap["finished_at"], "inspected_at": round(time.time(), 3)})
            evs = [e for e in events.poll()[ev_n0:] if ev_app(e) == P1]
            dies = [e for e in evs if e["Action"] == "die"]
            if dies and t_die is None:
                t_die = dies[0]["timeNano"] / 1e9
            if t_die is not None:
                st = [e for e in evs if e["Action"] == "start" and e["timeNano"] / 1e9 > t_die]
                if st and t_start is None:
                    t_start = st[0]["timeNano"] / 1e9
            if t_start is not None and time.time() > t_sig + RAMP_S + 4:
                break
            time.sleep(0.25)
        t_end = time.time()
        la1, mem1 = lib.loadavg(), mem_available_mib()
        logs = {n: logs_tail(n, 5) for n in (P1, P2, P3)}
        signal(M, "USR2", cid[P1], cid[P2])
        stop_samplers(sam)
        after = {n: container_now(n) for n in (P1, P2, P3)}
        evs_all = [e for e in events.poll()[ev_n0:] if ev_app(e) in (P1, P2, P3)]
        dm = dmesg_all()
        window = [r for r in dm if t_sig - 3 <= r[0] <= t_end + 8]
        blocks = parse_blocks(window)
        cid2app = {cid[n]: n for n in cid}
        kills = []
        for b in blocks:
            kills.append({"t_kill": round(b["t_kill"], 3), "pid": b.get("victim_pid"), "comm": b.get("victim_comm"), "app": cid2app.get(b.get("victim_cid"), "other:" + str(b.get("task_memcg"))),
                          "victim_adj": b.get("victim_adj"), "victim_anon_rss_MiB": round(b.get("victim_anon_rss_kb", 0) / 1024, 1), "constraint": b.get("constraint"),
                          "oom_memcg_is_machine": machine_id_full in b.get("oom_memcg", ""), "usage_MiB": round(b.get("usage_kb", 0) / 1024, 1), "limit_MiB": round(b.get("limit_kb", 0) / 1024, 1),
                          "swap_usage_kb": b.get("swap_usage_kb"), "argmax_pid": b.get("argmax_pid"), "argmax_matches_victim": b["argmax_matches_victim"],
                          "top_scores": b["top_scores"][:4], "footprint_at_kill_MiB": round((b.get("usage_kb", 0) * 1024 - b["stats"].get("active_file", 0) - b["stats"].get("inactive_file", 0)
                                                                                         - b["stats"].get("slab_reclaimable", 0)) / MIB, 1), "stats_anon_MiB": round(b["stats"].get("anon", 0) / MIB, 1)})
        kill_lines = [(t, m) for t, m in window if "Killed process" in m]
        outside_blocks = [b for b in blocks if machine_id_full not in b.get("oom_memcg", "")]
        foreign = [m for t, m in window if "Killed process" in m and machine_id_full not in m and not any(b["t_kill"] == t for b in blocks)]
        dies_all = [(ev_app(e), e["Actor"]["Attributes"].get("exitCode"), round(e["timeNano"] / 1e9, 3)) for e in evs_all if e["Action"] == "die"]
        ooms_all = [(ev_app(e), round(e["timeNano"] / 1e9, 3)) for e in evs_all if e["Action"] == "oom"]
        starts_all = [(ev_app(e), round(e["timeNano"] / 1e9, 3)) for e in evs_all if e["Action"] == "start"]
        first = kills[0] if kills else None
        p1_kills = [x for x in kills if x["app"] == P1]
        p1_restart = None
        if p1_kills and t_start is not None:
            p1_restart = round(t_start - p1_kills[0]["t_kill"], 2)
        with trace_lock:
            trace_part = list(trace[n_before:])
        fast = parse_samples(out(f"mem-t{k:02d}-fast.txt"))
        ev_series = [(int(kv(cc).get("oom_kill", -1)), (a + b) / 2) for _t, a, b, cc in fast["/sys/fs/cgroup/memory.events"]]
        host_ser = {}
        host_w = None
        try:
            host_ser = parse_samples(out("mem-host.txt"))
            host_w = host_window(host_ser, t_sig - 2, t_sig + 20)
        except Exception as exc:  # noqa: BLE001
            host_w = {"error": str(exc)[:100]}
        row = {"trial": k, "gate_ok": valid_gate, "t_signal": round(t_sig, 3), "signal_spread_s": round(t_sig1 - t_sig0, 3), "load_before": la0, "load_after": la1,
               "uptime_before": up0, "mem_available_MiB": [mem0, mem1], "host_during_burst": host_w, "kernel_kills": kills, "kill_lines_in_window": len(kill_lines), "kill_blocks_outside_machine_in_window": len(outside_blocks), "kill_lines_without_block": len(kill_lines) - len(blocks),
               "first_victim": first["app"] if first else None, "n_kills": len(kills), "p1_restart_s_after_kernel_kill": p1_restart,
               "p1_die_to_start_s": None if (t_die is None or t_start is None) else round(t_start - t_die, 2),
               "docker_die": dies_all, "docker_oom": ooms_all, "docker_start": starts_all, "inspect_at_die": die_inspect,
               "container_after": {n: {"status": after[n]["status"], "running": after[n]["running"], "started_at": after[n]["started_at"], "finished_at": after[n]["finished_at"], "exit_code": after[n]["exit_code"],
                                       "oom_killed": after[n]["oom_killed"], "restart_count": after[n]["restart_count"], "same_container": after[n]["id"] == before[n]["id"],
                                       "new_start": after[n]["started_at"] != before[n]["started_at"]} for n in after},
               "pod_trace": trace_part, "burner_logs": logs, "oom_kill_counter_series": [ev_series[0][0], ev_series[-1][0]] if ev_series else None}
        trial_rows.append(row)
        json.dump(row, open(out(f"trial-{k:02d}.json"), "w"), indent=1)
        with open(out(f"dmesg-trial-{k:02d}.txt"), "w") as f:
            for b in blocks:
                f.write("\n".join(b["raw"]) + "\n\n")
            for t, m in kill_lines:
                f.write(f"{datetime.fromtimestamp(t).isoformat()} {m}\n")
        lib.log("TRIAL", {k2: v for k2, v in row.items() if k2 not in ("pod_trace", "burner_logs", "kernel_kills", "container_after")})
        lib.log("TRIAL_KILLS", {"trial": k, "kills": [{kk: vv for kk, vv in x.items() if kk != "top_scores"} for x in kills], "top_scores_first": kills[0]["top_scores"] if kills else None})
        lib.log("TRIAL_CONTAINERS", {"trial": k, "after": row["container_after"]})

    stop_poll.set()
    th.join(timeout=10)
    ev_proc.terminate()
    fe.close()

    # ---- verdict lines over the trials
    ok_gate = sum(1 for r in trial_rows if r["gate_ok"])
    first_p1 = [r["trial"] for r in trial_rows if r["first_victim"] == P1]
    check("M4a_P1_killed_first", len(first_p1) == TRIALS and len(trial_rows) == TRIALS, first_p1_in=len(first_p1), of=TRIALS, first_victims=[r["first_victim"] for r in trial_rows], gates_ok=ok_gate)
    check("M4b_victim_is_kernel_top_score", all(r["kernel_kills"] and r["kernel_kills"][0]["argmax_matches_victim"] for r in trial_rows),
          matches=[bool(r["kernel_kills"] and r["kernel_kills"][0]["argmax_matches_victim"]) for r in trial_rows])
    p3_hit = [r["trial"] for r in trial_rows if any(x["app"] == P3 for x in r["kernel_kills"]) or any(d[0] == P3 for d in r["docker_die"])
              or r["container_after"][P3]["new_start"] or r["container_after"][P3]["oom_killed"] or r["container_after"][P3]["restart_count"]]
    check("M4c_P3_never_killed", not p3_hit and len(trial_rows) == TRIALS, trials_where_p3_was_hit=p3_hit, of=TRIALS)
    restart_ok = [r["trial"] for r in trial_rows if r["first_victim"] == P1 and r["p1_restart_s_after_kernel_kill"] is not None and r["p1_restart_s_after_kernel_kill"] <= RESTART_BOUND
                  and r["container_after"][P1]["running"] and r["container_after"][P1]["new_start"]]
    check("M4d_P1_running_again_within_60s", len(restart_ok) == TRIALS, ok_in=len(restart_ok), of=TRIALS, seconds=[r["p1_restart_s_after_kernel_kill"] for r in trial_rows],
          pod_ready_again_s=None)
    lib.log("M4_p1_restart_info", {"per_trial_seconds_from_each_P1_kernel_kill_to_the_next_start": [
        [round(next((s[1] for s in r["docker_start"] if s[0] == P1 and s[1] > x["t_kill"]), float("nan")) - x["t_kill"], 2) for x in r["kernel_kills"] if x["app"] == P1] for r in trial_rows]})
    lib.log("M4_info", {"kills_per_trial": [r["n_kills"] for r in trial_rows], "p2_died_in_trials": [r["trial"] for r in trial_rows if any(x["app"] == P2 for x in r["kernel_kills"])],
                        "p1_oom_killed_flag_at_die": [[d["oom_killed"] for d in r["inspect_at_die"] if d["app"] == P1] for r in trial_rows], "p1_exit_code_at_die": [[d["exit_code"] for d in r["inspect_at_die"] if d["app"] == P1] for r in trial_rows],
                        "p1_same_container": [r["container_after"][P1]["same_container"] for r in trial_rows],
                        "footprint_at_first_kill_MiB": [r["kernel_kills"][0]["footprint_at_kill_MiB"] if r["kernel_kills"] else None for r in trial_rows], "limit_MiB": L // MIB,
                        "constraint": sorted({x["constraint"] for r in trial_rows for x in r["kernel_kills"]}), "swap_usage_kb": sorted({x["swap_usage_kb"] for r in trial_rows for x in r["kernel_kills"]}, key=str)})

    # ---- harm outside, daemons
    dm_after = dmesg_all()
    run_start = trial_rows[0]["t_signal"] - 120 if trial_rows else time.time()
    all_blocks = parse_blocks([r for r in dm_after if r[0] >= run_start - 600])
    outside = [b for b in all_blocks if machine_id_full not in b.get("oom_memcg", "") and b["t_kill"] >= run_start]
    inside = [b for b in all_blocks if machine_id_full in b.get("oom_memcg", "") and b["t_kill"] >= run_start]
    kills_after = oom_line_count(dm_after)
    lines_since = [m for t, m in dm_after if t >= run_start and "Killed process" in m]
    daemon_after = daemon_state(machines)
    swap_cur = lib.sh(M, "cat /sys/fs/cgroup/memory.swap.current").strip()
    other_dies = [e for e in Tail(out("docker-events.jsonl")).poll() if e.get("Action") in ("die", "oom") and ev_app(e) not in (P1, P2, P3)]
    check("M5b_every_trial_window_kill_is_in_the_machine_cgroup", all(r["kill_blocks_outside_machine_in_window"] == 0 and r["kill_lines_without_block"] == 0 for r in trial_rows),
          kill_lines_per_trial=[r["kill_lines_in_window"] for r in trial_rows], outside_per_trial=[r["kill_blocks_outside_machine_in_window"] for r in trial_rows],
          without_block_per_trial=[r["kill_lines_without_block"] for r in trial_rows], total_kill_lines=sum(r["kill_lines_in_window"] for r in trial_rows),
          note="read right after each trial, from the kernel log; the ring at the end can have lost older lines")
    check("M5_no_harm_outside", len(lines_since) == len(inside) and not outside and daemon_before == daemon_after and not other_dies and swap_cur == "0",
          kill_lines_since_start=len(lines_since), oom_blocks_in_machine_cgroup=len(inside),
          oom_blocks_outside=[{"t": b["t_kill"], "oom_memcg": b.get("oom_memcg"), "victim": b.get("victim_comm")} for b in outside],
          kill_lines_total_before=kills_before, kill_lines_total_after=kills_after, daemon_equal=daemon_before == daemon_after, other_container_die_events=len(other_dies), machine_swap_current=swap_cur)
    json.dump({"before": daemon_before, "after": daemon_after}, open(out("daemon-state.json"), "w"), indent=1)

    # ---- raw
    final_info = {n: container_now(n) for n in (P1, P2, P3)}
    json.dump({"containers": final_info, "api_events": [e for e in lib.events_after(c, cursor) if e.get("app_id") in (P1, P2, P3)]}, open(out("final.json"), "w"), indent=1, default=str)
    for n in (P1, P2, P3):
        open(out(f"program-{n}.log"), "w").write(lib.sh(M, f"docker logs --timestamps {cid[n]} 2>&1", timeout=60, check=False))
    hp.terminate()
    hf.close()
    with trace_lock:
        json.dump(trace, open(out("pod-trace.json"), "w"), indent=1)
    open(out("dmesg-oom-all.txt"), "w").write("\n".join("\n".join(b["raw"]) for b in all_blocks if b["t_kill"] >= run_start))
    for name in sorted(os.listdir(OUT)):
        if name.startswith("mem-") and name.endswith(".txt") or name == "docker-events.jsonl":
            gz(out(name))
    remove_apps(c, M, [P1, P2, P3])


def main():
    global HZ
    os.makedirs(OUT, exist_ok=True)
    HZ = int(host("getconf", "CLK_TCK").strip())
    lib.log("START", {"mode": MODE, "stages": STAGES, "trials": TRIALS, "load": lib.loadavg(), "prefix": live.PREFIX, "uptime": host("uptime").strip(), "free_m": host("free", "-m").splitlines()[1],
                      "kernel": host("uname", "-r").strip(), "host_cpus": os.cpu_count()})
    for line in __doc__.split("EXPECTATIONS, fixed before the run")[1].splitlines():
        if line.strip():
            lib.log("EXPECT", line.strip())
    c = lib.cluster("m2")
    binary = live.mx("m2", "sha256sum", "/usr/local/bin/nca").split()[0]
    lib.log("BINARY", {"version": live.mx("m2", "nca", "--version").strip(), "sha256_on_m2": binary, "daemon_binary_on_host": os.environ.get("NCA_BIN_USED", ""),
                       "docker_inner": live.mx("m2", "docker", "--version").strip(), "docker_host": host("docker", "--version").strip(),
                       "cgroup": lib.sh("m2", "docker info --format '{{.CgroupDriver}} v{{.CgroupVersion}}'").strip()})
    limits = {}
    for m in ("m1", "m2", "m3", "m4"):
        hc = json.loads(host("docker", "inspect", live.container(m)))[0]["HostConfig"]
        limits[m] = {k: hc[k] for k in ("Memory", "MemorySwap", "NanoCpus", "CpusetCpus")}
    lib.log("CLUSTER", {"revision": c.status().revision, "machines": [(m.id, str(m.state), str(m.role)) for m in c.machines.list()], "machine_limits_on_host": limits})
    image = build_image()
    if "cpu" in STAGES:
        run_cpu_stage(c, image)
    if "mem" in STAGES:
        run_mem_stage(c, image)
    lib.log("END", {"failed_checks": fails, "load": lib.loadavg(), "uptime": host("uptime").strip()})
    return 1 if fails else 0


if __name__ == "__main__":
    rc = main()
    sys.exit(rc)
