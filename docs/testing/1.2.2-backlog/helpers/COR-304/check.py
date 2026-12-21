#!/usr/bin/env python3
"""COR-304 on a live cluster made by cluster.sh: joined machines report measured resources, and allocatable
after the reservation.

Runs on the WSL host. Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX,
LIVE_CLONE). Exit status 1 when a check fails. The admin key is held in memory only and never printed or written.

Machines (cluster.sh): m1 no limit on its container, nca init; m2 docker --cpus 2 --memory 2g, controller + ingress;
m3 worker, container 2 CPUs and 3g, joined with --reserve-cpu 0.5 --reserve-memory 1Gi --reserve-disk 5Gi;
m4 controller, container 2 CPUs and 3g, joined with --reserve-memory 1Gi only. No job, handler or app is declared.

EXPECTATIONS (fixed before the first run; "within 1 MiB" is 1,048,576 bytes; CPU is compared in millicores):
  H   Host figures are read inside each machine container: nproc (CPUs the daemon may run on), the count of CPUs in
      /sys/devices/system/cpu/online, MemTotal of /proc/meminfo, and `stat -f` blocks x fundamental block size of the
      directory /var/lib/nca (the data directory), and the cgroup limits the daemon runs under.
  C   The expected capacity of a machine is derived from the host figures and the docker limit of its container, not
      from the daemon: cpu = min(nproc, docker --cpus) (nproc when none), memory = min(MemTotal, docker --memory)
      (MemTotal when none), disk = size of the data filesystem.
        cpu: equal in millicores. memory and disk: within 1 MiB (the exact byte difference is also recorded).
  M1  m1 (no limit): capacity cpu == nproc, memory within 1 MiB of MemTotal, disk within 1 MiB of the data filesystem.
  M2  m2 (--cpus 2 --memory 2g on a larger host): capacity cpu == 2.0 and memory == 2 GiB (2,147,483,648, exact),
      and not the host's (nproc > 2 and MemTotal > 2 GiB inside the container).
  A   Default reservation, for the machines without an override (all of m1 and m2; the parts of m4 that carry no
      flag): cpu 0.25 exact; memory 512 MiB + floor(memory capacity / 20), within 1 MiB; disk ceil(10 % of disk
      capacity), within 1 MiB. allocatable == capacity - reservation, per part, from the REPORTED capacity.
  M3  m3: allocatable == capacity minus exactly 0.5 cores, 1 GiB (1,073,741,824) and 5 GiB (5,368,709,120): exact.
  M4  m4: cpu 0.25 and disk (10 %, within 1 MiB) as default, memory == capacity - 1 GiB exactly.
  R   (second attempt, on the release with #500: 5 restarts in place of 1.) Restart of m2's daemon 5 times, in this order,
      each after `docker update --cpus C --memory M --memory-swap 2M` on its container: (1.5 cpus, 1536m), (1, 1g),
      (2, 2g), (1.5, 1536m), (1, 1g) -- each limit differs from the one before, so the old value is never the new one.
      For each restart: the new capacity (cpu == C, memory == M exactly) is read on EACH OTHER controller (m1 and m4,
      each through its own API, polled every 0.5 s by its own thread) within 30 s of the restart command (timed from
      just before `systemctl restart nca` is started); allocatable follows A at the first sample showing the new value.
      All 5 x 2 timings are expected <= 30 s. Before each counted restart: wait until the 1-minute load average is
      below 8 (checked every 30 s, at most 30 min, then run anyway and say so); `uptime` before the limit change and
      after the last controller saw the value, and the load beside each timing. A restart that misses the bound is
      reported as it is and not repeated.
  S   cluster.resources() (SDK, through each of the three controllers) == the sums over the 4 machines of capacity and
      allocatable, exactly (decimal equality of the wire values, and equal integers in millicores and bytes), before and
      after the restart. The three controllers run no handlers (nothing declared): their allocatable is capacity minus
      the system reservation only, and responder_reserved is zero.
  V   The values are the same through machines.get() (SDK), `nca --json machine get ID` (every controller's CLI) and
      machines.list(); Machine.resources is what the 1.2 SDK has for `machines.resources()`.
  X   architecture reported by every machine is "amd64" (this laptop is x86_64); the arm64 mapping is checked by the
      in-process test, not here.
"""
import dataclasses
import decimal
import json
import math
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
RAW = os.path.join(OUT, "raw")
os.makedirs(RAW, exist_ok=True)
MIB = 1 << 20
GIB = 1 << 30
D = decimal.Decimal
CONTROLLERS = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
DATA_DIR = "/var/lib/nca"
RESTART_BOUND_S = 30.0

LOGF = open(os.path.join(OUT, "run.log"), "w")
RESULTS = []


def say(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def dump(name, obj):
    with open(os.path.join(RAW, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def check(cid, text, ok, detail=""):
    RESULTS.append({"id": cid, "text": text, "ok": bool(ok), "detail": str(detail)})
    say("PASS" if ok else "FAIL", cid, text, "|", detail)


def sh(*cmd, timeout=120, check_rc=True):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{cmd}: exit {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def uptime():
    return sh("uptime").strip()


def mid(m):
    return f"{int(m[1:]):016d}"


# ------------------------------------------------------------------ host figures (inside each machine container)
def host_figures(m):
    ctr = live.container(m)
    nproc = int(live.mx(m, "nproc").strip())
    online = live.mx(m, "cat", "/sys/devices/system/cpu/online").strip()
    n_online = 0
    for part in online.split(","):
        a, _, b = part.partition("-")
        n_online += (int(b) - int(a) + 1) if b else 1
    memtotal_kb = int([l for l in live.mx(m, "cat", "/proc/meminfo").splitlines() if l.startswith("MemTotal:")][0].split()[1])
    blocks, frsize = (int(x) for x in live.mx(m, "stat", "-f", "-c", "%b %S", DATA_DIR).split())
    df_size = int(live.mx(m, "df", "-B1", "--output=size", DATA_DIR).split()[1])
    insp = json.loads(sh("docker", "inspect", ctr))[0]["HostConfig"]
    pid = live.mx(m, "systemctl", "show", "-p", "MainPID", "--value", "nca").strip()
    cg = live.mx(m, "cat", f"/proc/{pid}/cgroup").strip()
    cg_files = {}
    for name in ("cpu.max", "memory.max"):
        for d in ("/sys/fs/cgroup", "/sys/fs/cgroup" + cg.split("::")[-1]):
            try:
                cg_files[f"{d}/{name}"] = live.mx(m, "cat", f"{d}/{name}", check=True).strip()
            except Exception as e:  # noqa: BLE001
                cg_files[f"{d}/{name}"] = f"unreadable: {e}"
    return {
        "nproc": nproc, "cpus_online_count": n_online, "memtotal_bytes": memtotal_kb * 1024,
        "data_fs_bytes_stat": blocks * frsize, "data_fs_bytes_df": df_size,
        "docker_nano_cpus": insp["NanoCpus"], "docker_memory": insp["Memory"], "docker_memory_swap": insp["MemorySwap"],
        "daemon_pid": pid, "daemon_cgroup": cg, "cgroup_files": cg_files,
        "uname_m": live.mx(m, "uname", "-m").strip(),
    }


def expected_capacity(h):
    cpu_milli = h["nproc"] * 1000
    if h["docker_nano_cpus"]:
        cpu_milli = min(cpu_milli, h["docker_nano_cpus"] // 1_000_000)
    mem = h["memtotal_bytes"]
    if h["docker_memory"]:
        mem = min(mem, h["docker_memory"])
    return {"cpu_milli": cpu_milli, "memory": mem, "disk": h["data_fs_bytes_stat"]}


# ------------------------------------------------------------------ API readings
def milli(x):
    return int((D(str(x)) * 1000).to_integral_value())


def q_milli(q):
    return {"cpu_milli": milli(q["cpu"]), "memory": int(q["memory"]), "disk": int(q["disk"])}


def sdk_clients():
    key = live.api_key()
    return {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=key) for m in CONTROLLERS}


def quantity_wire(q):
    return {"cpu": q.cpu, "memory": q.memory, "disk": q.disk}


def machine_wire(machine):  # SDK Machine -> plain dict of the quantities
    r = machine.resources
    return {k: quantity_wire(getattr(r, k)) for k in ("capacity", "allocatable", "allocated", "available")} | {
        "responder_reserved": None if r.responder_reserved is None else quantity_wire(r.responder_reserved),
        "responder_allocated": None if r.responder_allocated is None else quantity_wire(r.responder_allocated),
        "architecture": machine.architecture, "role": machine.role, "state": machine.state, "address": machine.address,
    }


def cli_machine(via, m):
    out = live.mx(via, "nca", "--json", "machine", "get", mid(m))
    return json.loads(out, parse_float=D), out


def read_all(clients, tag):
    """Every machine through every controller: SDK get, SDK list, CLI get; and cluster.resources() through each."""
    res = {"tag": tag, "uptime": uptime(), "time": time.time(), "sdk_get": {}, "sdk_list": {}, "cli_get": {}, "cluster": {}}
    for via, c in clients.items():
        res["sdk_get"][via] = {m: machine_wire(c.machines.get(mid(m))) for m in MACHINES}
        res["sdk_list"][via] = {x.address.split(":")[0]: machine_wire(x) for x in c.machines.list()}
        res["cli_get"][via] = {}
        for m in MACHINES:
            parsed, _ = cli_machine(via, m)
            res["cli_get"][via][m] = json.loads(json.dumps(parsed, default=str))
        r = c.resources()
        res["cluster"][via] = {k: quantity_wire(getattr(r, k)) for k in ("capacity", "allocatable", "allocated", "available")} | {
            "responder_reserved": None if r.responder_reserved is None else quantity_wire(r.responder_reserved)}
        res["cluster"][via + "_status"] = dataclasses.asdict(c.status())
    dump(f"api-{tag}.json", res)
    return res


# ------------------------------------------------------------------ the checks
def parts(label, q):
    return f"cpu={q['cpu']} memory={q['memory']} disk={q['disk']} ({label})"


def default_reserve(cap_milli):
    return {"cpu_milli": 250, "memory": 512 * MIB + cap_milli["memory"] // 20, "disk": -(-cap_milli["disk"] * 10 // 100)}


def judge_machine(tag, m, wire, h, reserve_override):
    """wire: SDK machine dict (via leader). reserve_override: dict of exact reserves per part or None."""
    cap = q_milli(wire["capacity"])
    alloc = q_milli(wire["allocatable"])
    exp = expected_capacity(h)
    dm = abs(cap["memory"] - exp["memory"])
    dd = abs(cap["disk"] - exp["disk"])
    check(f"{tag}.{m}.C.cpu", f"{m} capacity cpu equals min(nproc {h['nproc']}, docker cpus) in millicores", cap["cpu_milli"] == exp["cpu_milli"],
          f"reported {cap['cpu_milli']} m, expected {exp['cpu_milli']} m")
    check(f"{tag}.{m}.C.memory", f"{m} capacity memory within 1 MiB of min(MemTotal, docker memory)", dm <= MIB,
          f"reported {cap['memory']}, expected {exp['memory']}, difference {dm} bytes (MemTotal {h['memtotal_bytes']}, docker memory {h['docker_memory']})")
    check(f"{tag}.{m}.C.disk", f"{m} capacity disk within 1 MiB of the data filesystem", dd <= MIB,
          f"reported {cap['disk']}, expected {exp['disk']}, difference {dd} bytes (df {h['data_fs_bytes_df']})")
    dflt = default_reserve(cap)
    r = dict(dflt)
    if reserve_override:
        r.update(reserve_override)
    got = {k: cap[k] - alloc[k] for k in ("cpu_milli", "memory", "disk")}
    check(f"{tag}.{m}.A.cpu", f"{m} allocatable cpu == capacity - {r['cpu_milli']} m", got["cpu_milli"] == r["cpu_milli"],
          f"capacity {cap['cpu_milli']} m, allocatable {alloc['cpu_milli']} m, reserved {got['cpu_milli']} m")
    tol_mem = 0 if reserve_override and "memory" in reserve_override else MIB
    tol_disk = 0 if reserve_override and "disk" in reserve_override else MIB
    check(f"{tag}.{m}.A.memory", f"{m} allocatable memory == capacity - {r['memory']} (tolerance {tol_mem} bytes)", abs(got["memory"] - r["memory"]) <= tol_mem,
          f"capacity {cap['memory']}, allocatable {alloc['memory']}, reserved {got['memory']}, expected {r['memory']}, difference {got['memory'] - r['memory']}")
    check(f"{tag}.{m}.A.disk", f"{m} allocatable disk == capacity - {r['disk']} (tolerance {tol_disk} bytes)", abs(got["disk"] - r["disk"]) <= tol_disk,
          f"capacity {cap['disk']}, allocatable {alloc['disk']}, reserved {got['disk']}, expected {r['disk']}, difference {got['disk'] - r['disk']}")
    check(f"{tag}.{m}.X.arch", f"{m} reports architecture amd64 (uname -m {h['uname_m']})", wire["architecture"] == "amd64" and h["uname_m"] == "x86_64",
          f"architecture {wire['architecture']}")
    return cap, alloc


def judge_same_values(tag, res):
    """V: the same figures through every controller and every route."""
    ok = True
    detail = []
    base = res["sdk_get"]["m1"]
    for via in CONTROLLERS:
        for m in MACHINES:
            w = res["sdk_get"][via][m]
            same_keys = ("capacity", "allocatable")
            if any(w[k] != base[m][k] for k in same_keys):
                ok = False
                detail.append(f"sdk get {via}/{m} differs from m1/{m}")
            lst = res["sdk_list"][via][live.ip_of(m)]
            if any(lst[k] != base[m][k] for k in same_keys):
                ok = False
                detail.append(f"sdk list {via}/{m} differs")
            cli = res["cli_get"][via][m]["resources"]
            for k in same_keys:
                a = {"cpu": D(str(cli[k]["cpu"])), "memory": int(cli[k]["memory"]), "disk": int(cli[k]["disk"])}
                b = {"cpu": D(str(base[m][k]["cpu"])), "memory": base[m][k]["memory"], "disk": base[m][k]["disk"]}
                if a != b:
                    ok = False
                    detail.append(f"cli get {via}/{m}/{k} {a} != sdk {b}")
    check(f"{tag}.V", "capacity and allocatable equal through machines.get(), machines.list() and nca machine get, on each of the 3 controllers",
          ok, "; ".join(detail) or f"{len(CONTROLLERS) * len(MACHINES)} machine reads x 3 routes equal")


def judge_sums(tag, res, expect_m2=None):
    """S: cluster.resources() equals the sums over the four machines (and every controller reads the same)."""
    base = res["sdk_get"]["m1"]
    for k in ("capacity", "allocatable"):
        tot_cpu = sum(D(str(base[m][k]["cpu"])) for m in MACHINES)
        tot_mem = sum(base[m][k]["memory"] for m in MACHINES)
        tot_disk = sum(base[m][k]["disk"] for m in MACHINES)
        tot_milli = sum(milli(base[m][k]["cpu"]) for m in MACHINES)
        for via in CONTROLLERS:
            c = res["cluster"][via][k]
            same = D(str(c["cpu"])) == tot_cpu and c["memory"] == tot_mem and c["disk"] == tot_disk
            same_i = milli(c["cpu"]) == tot_milli
            check(f"{tag}.S.{k}.{via}", f"cluster.resources() {k} through {via} equals the sum over the 4 machines, exactly",
                  same and same_i,
                  f"cluster cpu={c['cpu']} memory={c['memory']} disk={c['disk']}; sum cpu={tot_cpu} memory={tot_mem} disk={tot_disk}")
    # controllers run no handlers: allocatable is capacity - system reservation only; nothing reserved for responders
    for m in CONTROLLERS:
        w = base[m]
        rr = w["responder_reserved"]
        check(f"{tag}.S.noresp.{m}", f"controller {m} (no handler declared) holds no responder reserve", rr is None or (milli(rr["cpu"]) == 0 and rr["memory"] == 0 and rr["disk"] == 0),
              f"responder_reserved {rr}")
        av, al, ac = w["available"], w["allocatable"], w["allocated"]
        check(f"{tag}.S.avail.{m}", f"{m} available == allocatable - allocated",
              milli(av["cpu"]) == milli(al["cpu"]) - milli(ac["cpu"]) and av["memory"] == al["memory"] - ac["memory"] and av["disk"] == al["disk"] - ac["disk"],
              f"allocatable {al}, allocated {ac}, available {av}")
    cs = res["cluster"]["m1_status"]
    check(f"{tag}.S.count", "the cluster counts 4 machines", cs["machine_count"] == 4, f"machine_count {cs['machine_count']}, leader {cs['leader_id']}")


RESTARTS = [(1.5, "1536m", 1536 * MIB), (1, "1g", 1 * GIB), (2, "2g", 2 * GIB), (1.5, "1536m", 1536 * MIB), (1, "1g", 1 * GIB)]
LOAD_GATE = 8.0
GATE_EVERY_S = 30
GATE_MAX_S = 1800


def load1():
    return float(open("/proc/loadavg").read().split()[0])


def wait_quiet(label):
    """Wait until the 1-minute load average is below LOAD_GATE; check every 30 s for up to 30 min, then go on."""
    t = time.monotonic()
    while True:
        l1 = load1()
        if l1 < LOAD_GATE:
            say(f"load gate {label}: load1 {l1} < {LOAD_GATE} after {time.monotonic() - t:.0f} s")
            return {"gate": "open", "load1": l1, "waited_s": round(time.monotonic() - t)}
        if time.monotonic() - t >= GATE_MAX_S:
            say(f"load gate {label}: load1 {l1} still >= {LOAD_GATE} after {GATE_MAX_S} s, running anyway")
            return {"gate": "timeout", "load1": l1, "waited_s": round(time.monotonic() - t)}
        time.sleep(GATE_EVERY_S)


def poll_controller(via, client, cpus_milli, mem_b, t0, stop, out, deadline_s=90.0):
    """Every 0.5 s read m2 through `via` until its capacity is the new value (or `stop`/deadline)."""
    samples = []
    seen = None
    first = None
    nxt = time.monotonic()
    while not stop.is_set():
        t = time.monotonic() - t0
        if t > deadline_s:
            break
        try:
            w = machine_wire(client.machines.get(mid("m2")))
            capq, alq = q_milli(w["capacity"]), q_milli(w["allocatable"])
            samples.append({"t": round(t, 2), "cpu_milli": capq["cpu_milli"], "memory": capq["memory"], "state": w["state"]})
            if capq["cpu_milli"] == cpus_milli and capq["memory"] == mem_b:
                seen = round(t, 2)
                first = {"capacity": capq, "allocatable": alq, "t": seen}
                break
        except Exception as e:  # noqa: BLE001
            samples.append({"t": round(t, 2), "error": str(e)[:100]})
        nxt += 0.5
        time.sleep(max(0.0, nxt - time.monotonic()))
    out[via] = {"seen_s": seen, "first_new": first, "n_samples": len(samples), "samples": samples}


def restart_once(n, cpus, mem_s, mem_b, clients):
    import threading
    cpus_milli = int(round(cpus * 1000))
    others = ["m1", "m4"]
    gate = wait_quiet(f"restart {n}")
    ctr2 = live.container("m2")
    u0 = uptime()
    # baseline: both controllers show the value of the former limit before the change
    base = {v: q_milli(machine_wire(clients[v].machines.get(mid("m2")))["capacity"]) for v in others}
    sh("docker", "update", "--cpus", str(cpus), "--memory", mem_s, "--memory-swap", f"{2 * mem_b // MIB}m", ctr2)
    insp = json.loads(sh("docker", "inspect", ctr2))[0]["HostConfig"]
    say(f"restart {n}: m2 container limits now nano_cpus {insp['NanoCpus']} memory {insp['Memory']}; baseline {base}; uptime {u0}")
    stop = threading.Event()
    out = {}
    t0_wall = time.time()
    t0 = time.monotonic()
    threads = [threading.Thread(target=poll_controller, args=(v, clients[v], cpus_milli, mem_b, t0, stop, out)) for v in others]
    for th in threads:
        th.start()
    live.mx("m2", "systemctl", "restart", "nca", timeout=120)
    t_restarted = time.monotonic() - t0
    say(f"restart {n}: systemctl restart nca returned after {t_restarted:.2f} s")
    for th in threads:
        th.join(timeout=120)
    u1 = uptime()
    l_end = load1()
    for v in others:
        r = out.get(v, {})
        seen = r.get("seen_s")
        check(f"restart{n}.R.{v}", f"restart {n} (cpus {cpus}, memory {mem_s}): m2's new capacity (cpu {cpus}, memory {mem_b}) is reported through {v} within {RESTART_BOUND_S:.0f} s of the restart command",
              seen is not None and seen <= RESTART_BOUND_S,
              f"seen after {seen} s; {r.get('n_samples')} samples; load1 at start {gate['load1']} (gate {gate['gate']}, waited {gate['waited_s']} s), at end {l_end}")
        fn = r.get("first_new")
        if fn:
            cap, al = fn["capacity"], fn["allocatable"]
            d = default_reserve(cap)
            got = {k: cap[k] - al[k] for k in ("cpu_milli", "memory", "disk")}
            check(f"restart{n}.A.{v}", f"restart {n}: at the first sample with the new capacity through {v}, m2's allocatable is capacity minus the default reservation",
                  got["cpu_milli"] == d["cpu_milli"] and abs(got["memory"] - d["memory"]) <= MIB and abs(got["disk"] - d["disk"]) <= MIB,
                  f"reserved cpu {got['cpu_milli']} m (expected {d['cpu_milli']}), memory {got['memory']} (expected {d['memory']}), disk {got['disk']} (expected {d['disk']})")
    # settle: m2 active again, then 5 s
    dl = time.monotonic() + 60
    while time.monotonic() < dl:
        try:
            if all(m.state == "active" for m in clients["m1"].machines.list()):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    time.sleep(5)
    hf = host_figures("m2")
    return {"n": n, "cpus": cpus, "memory": mem_s, "gate": gate, "uptime_before": u0, "uptime_after_seen": u1, "load1_end": l_end,
            "restart_command_started_epoch": t0_wall, "restart_returned_s": round(t_restarted, 2), "baseline": base,
            "controllers": out, "m2_cgroup_files": hf["cgroup_files"], "m2_daemon_cgroup": hf["daemon_cgroup"]}


def main():
    say("COR-304 start; uptime:", uptime())
    clients = sdk_clients()
    status = clients["m1"].status()
    say("leader", status.leader_id, "voters", status.voter_ids)
    dump("cluster-status.json", dataclasses.asdict(status))
    cli_ver = live.mx("m1", "nca", "--version").strip()
    say("nca", cli_ver)

    # ---- first reading
    hosts = {m: host_figures(m) for m in MACHINES}
    dump("host-measurements-before.json", hosts)
    for m in MACHINES:
        say("host", m, json.dumps({k: v for k, v in hosts[m].items() if k != "cgroup_files"}))
    res = read_all(clients, "before")
    wire = res["sdk_get"]["m1"]
    judge_machine("before", "m1", wire["m1"], hosts["m1"], None)
    cap2, _ = judge_machine("before", "m2", wire["m2"], hosts["m2"], None)
    check("before.M2.exact", "m2 capacity is cpu 2.0 and memory exactly 2 GiB", cap2["cpu_milli"] == 2000 and cap2["memory"] == 2 * GIB,
          f"reported cpu {cap2['cpu_milli']} m, memory {cap2['memory']} (2 GiB = {2 * GIB})")
    check("before.M2.larger", "m2's host is larger than its cap (nproc > 2 and MemTotal > 2 GiB inside the container)",
          hosts["m2"]["nproc"] > 2 and hosts["m2"]["memtotal_bytes"] > 2 * GIB,
          f"nproc {hosts['m2']['nproc']}, MemTotal {hosts['m2']['memtotal_bytes']}")
    cap1 = q_milli(wire["m1"]["capacity"])
    check("before.M1.nolimit", "m1 has no limit (docker cpus 0, memory 0) and reports the host's nproc and MemTotal",
          hosts["m1"]["docker_nano_cpus"] == 0 and hosts["m1"]["docker_memory"] == 0 and cap1["cpu_milli"] == hosts["m1"]["nproc"] * 1000
          and abs(cap1["memory"] - hosts["m1"]["memtotal_bytes"]) <= MIB,
          f"nproc {hosts['m1']['nproc']}, reported {cap1['cpu_milli']} m; MemTotal {hosts['m1']['memtotal_bytes']}, reported {cap1['memory']}")
    judge_machine("before", "m3", wire["m3"], hosts["m3"], {"cpu_milli": 500, "memory": 1 * GIB, "disk": 5 * GIB})
    judge_machine("before", "m4", wire["m4"], hosts["m4"], {"memory": 1 * GIB})
    judge_same_values("before", res)
    judge_sums("before", res)
    say("uptime after the first part:", uptime())

    # ---- 5 restarts of m2's daemon, each with a changed cgroup limit (second attempt)
    restart_runs = []
    for n, (cpus, mem_s, mem_b) in enumerate(RESTARTS, 1):
        restart_runs.append(restart_once(n, cpus, mem_s, mem_b, clients))
    dump("restart-samples.json", restart_runs)
    # let m2 settle, then read everything again
    live_deadline = time.monotonic() + 60
    while time.monotonic() < live_deadline:
        try:
            if all(m.state == "active" for m in clients["m1"].machines.list()):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    clients = sdk_clients()
    hosts2 = {m: host_figures(m) for m in MACHINES}
    dump("host-measurements-after.json", hosts2)
    res2 = read_all(clients, "after")
    wire2 = res2["sdk_get"]["m1"]
    cap2b, _ = judge_machine("after", "m2", wire2["m2"], hosts2["m2"], None)
    check("after.R.exact", "m2 capacity after the restart is cpu 1.0 and memory exactly 1 GiB", cap2b["cpu_milli"] == 1000 and cap2b["memory"] == 1 * GIB,
          f"reported cpu {cap2b['cpu_milli']} m, memory {cap2b['memory']}")
    for m in ("m1", "m3", "m4"):
        same = wire2[m]["capacity"] == wire[m]["capacity"] and wire2[m]["allocatable"] == wire[m]["allocatable"]
        check(f"after.unchanged.{m}", f"{m} reports the same capacity and allocatable after m2's restart", same, "")
    judge_same_values("after", res2)
    judge_sums("after", res2)
    say("uptime at the end:", uptime())

    n_fail = sum(1 for r in RESULTS if not r["ok"])
    dump("results.json", RESULTS)
    say(f"{len(RESULTS) - n_fail} of {len(RESULTS)} checks hold, {n_fail} fail")
    for r in RESULTS:
        if not r["ok"]:
            say("FAILED:", r["id"], r["text"], "|", r["detail"])
    return 1 if n_fail else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR", repr(e))
        LOGF.write(traceback.format_exc())
        rc = 3
    sys.exit(rc)
