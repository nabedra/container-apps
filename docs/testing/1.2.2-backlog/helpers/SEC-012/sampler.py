#!/usr/bin/env python3
"""SEC-012, host side: sample the machine that holds a fork bomb, once a second and every 5 s.

    sampler.py --out DIR --seconds N [--machine m1] [--other m2] [--stop-at 6000] [--max-load 40]

Per second: the bomb container's cgroup pids.current, pids.peak, pids.max, pids.events (read inside the
machine), and that machine container's own pids.current and pids.max (the outer cap). Every 5 s: the time of
`nca --json status` on the machine, the leader from `nca cluster status` on another controller and from the
machine itself, the pods of web-a, web-b, grow and bomb (ready flag), a request to web-a and web-b from the
machine, the time of one `docker run --rm` of a busybox on the machine's own Docker, the host's load average
and the number of containers on the host. Every 30 s: the machine.* events. Output: DIR/samples.jsonl.

Every tick also records `tick` (the gap since the previous tick, ideally 1.0 s) and the host's /proc/pressure cpu and io.
The cgroup files are read from the host, so a machine that cannot start a process any more is still read.
Every 5 s also `cgroups`: the throttling, pressure and memory counters of each machine container.

Safety: a loop inside the machine writes 1 to the bomb cgroup's `cgroup.kill` as soon as pids.current reaches
--stop-at (default 6000, it polls every 20 ms; 0 starts no such loop), and this script stops, removing the app, when it fires, when
the host's load average passes --max-load, or when the time is up. The exit code is 0 for a normal end, 3 for
a load stop and 4 when the stop-at watchdog fired.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec012")
BUSYBOX = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.242") + ".29:5000/live/busybox:stable"
HERE = os.path.dirname(os.path.abspath(__file__))


def sh(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"no answer in {timeout} s"
    return r.returncode, r.stdout, r.stderr


def scope(machine):
    """The host's cgroup directory of a machine container."""
    full = sh(["docker", "inspect", "-f", "{{.Id}}", f"{PREFIX}-{machine}"])[1].strip()
    found = glob.glob(f"/sys/fs/cgroup/*/docker-{full}.scope") + glob.glob(f"/sys/fs/cgroup/docker/{full}")
    return found[0] if full and found else None


def cat(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def counters(directory):
    out = {}
    for name in ("cpu.stat", "memory.events"):
        for line in (cat(f"{directory}/{name}") or "").splitlines():
            k, v = line.split()
            if name == "memory.events" or k in ("usage_usec", "nr_throttled", "throttled_usec"):
                out[f"{name.split('.')[0]}_{k}"] = int(v)
    for name in ("cpu", "io", "memory"):
        for line in (cat(f"{directory}/{name}.pressure") or "").splitlines():
            kind, *kv = line.split()
            d = dict(x.split("=") for x in kv)
            out[f"{name}_{kind}_avg10"] = float(d["avg10"])
            out[f"{name}_{kind}_total_us"] = int(d["total"])
    out["memory_current"] = cat(f"{directory}/memory.current")
    out["pids_current"] = cat(f"{directory}/pids.current")
    return out


def mx(machine, *cmd, timeout=60):
    return sh(["docker", "exec", f"{PREFIX}-{machine}", *cmd], timeout)


def nca(machine, *args, timeout=30):
    t0 = time.perf_counter()
    rc, out, err = mx(machine, "nca", "--json", *args, timeout=timeout)
    dt = time.perf_counter() - t0
    try:
        return dt, rc, json.loads(out)
    except ValueError:
        return dt, rc, None


def psi():
    """The host's own pressure counters (the WSL VM that runs every cluster): avg10 and total of cpu 'some', io 'some' and io 'full'."""
    out = {}
    for name in ("cpu", "io"):
        try:
            with open(f"/proc/pressure/{name}") as f:
                for line in f:
                    kind, *kv = line.split()
                    d = dict(x.split("=") for x in kv)
                    out[f"{name}_{kind}_avg10"] = float(d["avg10"])
                    out[f"{name}_{kind}_total_us"] = int(d["total"])
        except OSError:
            pass
    return out


def load():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=int, required=True)
    ap.add_argument("--machine", default="m1")
    ap.add_argument("--other", default="m2")
    ap.add_argument("--stop-at", type=int, default=6000)
    ap.add_argument("--max-load", type=float, default=40.0)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    log = open(os.path.join(a.out, "samples.jsonl"), "w")
    start = time.monotonic()

    def rec(kind, **data):
        data.update(kind=kind, t=round(time.monotonic() - start, 2))
        log.write(json.dumps(data, sort_keys=True) + "\n")
        log.flush()

    # The bomb's cgroup, as the machine sees it.
    cg = None
    for _ in range(60):
        rc, out, _ = mx(a.machine, "sh", "-c",
                        "n=$(docker ps -q --filter name=nca-bomb-main-0 | head -1) && [ -n \"$n\" ] && "
                        "p=$(docker inspect -f '{{.State.Pid}}' $n) && [ \"$p\" -gt 0 ] && cut -d: -f3 /proc/$p/cgroup")
        if rc == 0 and out.strip():
            cg = out.strip()
            break
        time.sleep(1)
    if cg is None:
        rec("fatal", error="bomb container not found")
        return 2
    rec("cgroup", path=cg)
    scopes = {m: scope(m) for m in ("m1", "m2", "m3", "m4")}
    host = scopes.get(a.machine)
    if host is None or cat(host + cg + "/pids.current") is None:
        rec("fatal", error="the bomb's cgroup is not readable from the host", scope=host)
        return 2
    start = time.monotonic()  # the clock starts when the bomb container exists

    # The in-machine watchdog: a hard stop at --stop-at, 20 ms resolution, no forking but the sleep.
    wd = (f"P=/sys/fs/cgroup{cg}; while :; do read n < $P/pids.current || break; "
          f"if [ \"$n\" -ge {a.stop_at} ]; then echo 1 > $P/cgroup.kill; echo \"$n\" > /tmp/watchdog-fired; break; fi; "
          f"sleep 0.02; done")
    mx(a.machine, "rm", "-f", "/tmp/watchdog-fired")
    if a.stop_at:
        subprocess.Popen(["docker", "exec", "-d", f"{PREFIX}-{a.machine}", "sh", "-c", wd])

    def read():
        """rc, and one line: current peak max events... M machine_current machine_max."""
        values = [cat(f"{host}{cg}/{n}") for n in ("pids.current", "pids.peak", "pids.max", "pids.events")]
        values += ["M", cat(f"{host}/pids.current"), cat(f"{host}/pids.max")]
        if None in values:
            return 1, ""
        return 0, " ".join(" ".join(values).split())
    next_5, next_30, n_probe, code = 0, 0, 0, 0
    base_containers = int(sh(["docker", "ps", "-q"])[1].count("\n"))
    rec("baseline", host_containers=base_containers, load=load())
    last_tick = time.monotonic()
    while True:
        now = time.monotonic() - start
        if now >= a.seconds:
            break
        t0 = time.monotonic()
        # the gap between two ticks of this loop is the laptop's own stall (the loop sleeps 1 s minus its work)
        rec("tick", gap=round(t0 - last_tick, 3), utc=round(time.time(), 2), **psi())
        last_tick = t0
        rc, out = read()
        f = out.split()
        if rc == 0 and len(f) >= 8 and "M" in f:
            rec("pids", current=int(f[0]), peak=int(f[1]), max=f[2], events=" ".join(f[3:f[3:].index("M") + 3]),
                machine_current=int(f[-2]), machine_max=f[-1])
        else:
            rec("pids", error=f"rc={rc} out={out.strip()[:100]}")
        if now >= next_5:
            next_5 += 5
            ld = load()
            rec("load", load=ld, host_containers=int(sh(["docker", "ps", "-q"])[1].count("\n")))
            rec("cgroups", machines={m: counters(d) for m, d in scopes.items() if d}, utc=round(time.time(), 2))
            if float(ld[0]) > a.max_load:
                rec("stop", reason="load", load=ld)
                code = 3
                break
            dt, rc, st = nca(a.machine, "status")
            rec("nca_status", seconds=round(dt, 3), rc=rc, leader=(st or {}).get("local", {}).get("leader"),
                voter=(st or {}).get("local", {}).get("voter"), daemon=(st or {}).get("daemon"))
            dt, rc, cs = nca(a.other, "cluster", "status")
            rec("cluster_status", seconds=round(dt, 3), rc=rc, leader=(cs or {}).get("leader_id"),
                quorum=(cs or {}).get("quorum_available"), machines=(cs or {}).get("machine_count"))
            ready = {}
            for app in ("web-a", "web-b", "grow", "bomb"):
                dt, rc, ps = nca(a.other, "app", "pods", app)
                items = (ps or {}).get("items", [])
                ready[app] = [{"id": p["id"], "ready": p["ready"], "state": p["state"], "machine": p["machine_id"]} for p in items]
                if app in ("web-a", "web-b") and items and items[0].get("addresses"):
                    t1 = time.perf_counter()
                    rc, out, _ = mx(a.machine, "curl", "-s", "-m", "2", "-o", "/dev/null", "-w", "%{http_code}",
                                    f"http://{items[0]['addresses'][0]}:8080/", timeout=10)
                    ready[app + "_http"] = {"code": out.strip(), "seconds": round(time.perf_counter() - t1, 3)}
            rec("pods", pods=ready)
            n_probe += 1
            t1 = time.perf_counter()
            rc, out, err = mx(a.machine, "docker", "run", "--rm", "--pull", "never", "--name",
                              f"{PREFIX}-probe-{n_probe}", BUSYBOX, "true", timeout=60)
            rec("docker_run", seconds=round(time.perf_counter() - t1, 3), rc=rc, err=err.strip()[:120])
        if now >= next_30:
            next_30 += 30
            dt, rc, ev = nca(a.other, "events", "--types", "machine.*", "--limit", "500")
            types = {}
            for e in (ev or {}).get("items", []):
                types[e["type"]] = types.get(e["type"], 0) + 1
            rec("events", seconds=round(dt, 3), machine_events=types)
        if a.stop_at and sh(["docker", "exec", f"{PREFIX}-{a.machine}", "test", "-e", "/tmp/watchdog-fired"])[0] == 0:
            rec("stop", reason="watchdog", value=mx(a.machine, "cat", "/tmp/watchdog-fired")[1].strip())
            code = 4
            break
        time.sleep(max(0.0, 1.0 - (time.monotonic() - t0)))
    if code:
        # a safety stop: take the bomb away before it is restarted
        nca(a.other, "app", "remove", "bomb")
        rec("removed_bomb")
    # Last readings before the bomb goes away, and the final events.
    rc, out = read()
    rec("final_pids", raw=out.strip(), rc=rc)
    dt, rc, ev = nca(a.other, "events", "--types", "machine.*", "--limit", "500")
    types = {}
    for e in (ev or {}).get("items", []):
        types[e["type"]] = types.get(e["type"], 0) + 1
    rec("events", seconds=round(dt, 3), machine_events=types, final=True)
    rec("end", code=code)
    return code


sys.exit(main())
