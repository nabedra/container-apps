#!/usr/bin/env python3
"""RES-012 on a live cluster: a container that reaches its memory limit is killed and the kill is reported.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX and OUT set; RES012_MODE=product|mutant).

  1. Image: python:3.14-slim-trixie (local) is pushed to the fixture registry. Apps are declared flat (1.2.2):
       res012-idle  busybox, idle, reserved_memory 64Mi, no max_memory
       res012-max   busybox, idle, reserved_memory 64Mi, max_memory 96Mi (only to read its container's limit)
       res012-oom   program.py, reserved_memory 64Mi, no max_memory; allocates and touches 16 MiB per second
     res012-idle and res012-max are deployed first; the machine that hosts res012-idle is the machine under
     observation (the scheduler packs a second app onto the fullest machine; placement is read, never forced).
  2. On that machine, before res012-oom is deployed, three watchers run: `docker events` (all container
     events, JSON), inspect-on-die.sh (docker inspect of every container that dies, at that moment) and
     sampler (static C, every 5 ms: memory.current, memory.peak, memory.max, memory.swap.max, memory.events of
     the cgroup of the container whose process is `python`, until the cgroup is gone).
  3. res012-oom is deployed; the pod is polled every 0.15 s (`apps.pods`) and, at each change into `failed`,
     `nca app pods` is run once on m1. The run lasts for KILLS kills (product) or until 45 s after the first
     start (mutant: the program stops itself at 256 MiB).
  4. Afterwards: committed events, the kernel log (sudo dmesg), docker logs of the container, final inspect of
     every container of the three apps, the daemon's main PID on all four machines, before and after.

Every CHECK line is decided by the numbers printed on it; the bounds are the record's and are written below.
"""

import collections
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402  (helpers/COR-068/lib.py: cluster client, log, containers, events_after)
from lib import live, log  # noqa: E402

MODE = os.environ.get("RES012_MODE", "product")
OUT = os.environ["OUT"]
KILLS = int(os.environ.get("RES012_KILLS", "6"))
MIB = 1 << 20
LIMIT = 64 * MIB
IMAGE_SRC = os.environ.get("RES012_IMAGE", "python:3.14-slim-trixie")
IDLE, MAXAPP, OOM = "res012-idle", "res012-max", "res012-oom"
KILL_TO_FAILED_EVENT = 10.0      # s, the record: the pod.failed event within 10 s of the kill
START_TO_KILL = 30.0             # s, the record: within 30 s of the start
RESTART_SLACK = 10.0             # s, the record: start backoff plus 10 s
BACKOFF_MIN, BACKOFF_MAX = 1.0, 300.0   # NodeConfig defaults start_backoff_min / start_backoff_max (daemon/src/lib.rs)
RUN_LIMIT = 420.0                # s, give up
FORMAT = ('{"id":"{{.Id}}","name":"{{.Name}}","created":"{{.Created}}","restart_count":{{.RestartCount}},"state":{{json .State}},'
          '"memory":{{.HostConfig.Memory}},"memory_swap":{{.HostConfig.MemorySwap}},"memory_reservation":{{.HostConfig.MemoryReservation}},'
          '"oom_score_adj":{{.HostConfig.OomScoreAdj}},"oom_kill_disable":{{json .HostConfig.OomKillDisable}},'
          '"restart_policy":{{json .HostConfig.RestartPolicy}},"labels":{{json .Config.Labels}}}')

fails = []


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def out(name):
    return os.path.join(OUT, name)


def sh_host(*cmd, check_rc=True, timeout=600):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def machine_name(machine_id):
    return f"m{int(machine_id)}"


def daemon_state(machines):
    rows = {}
    for m in machines:
        text = lib.sh(m, "systemctl show nca -p MainPID -p NRestarts -p ActiveEnterTimestamp -p ActiveState")
        rows[m] = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return rows


def inspect_all(machine):
    """Every container of the machine's Docker (any state), chosen fields."""
    script = f"for c in $(docker ps -aq --no-trunc); do docker inspect \"$c\" --format '{FORMAT}'; done"
    return [json.loads(l) for l in lib.sh(machine, script, timeout=90).splitlines() if l.strip().startswith("{")]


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


def is_oom(ev):
    return (ev.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "")).startswith(OOM + "/")


def start_watchers(machine):
    ctr = live.container(machine)
    sh_host("docker", "cp", os.path.join(HERE, "inspect-on-die.sh"), f"{ctr}:/usr/local/bin/res012-inspect.sh")
    sh_host("docker", "cp", os.path.join(OUT, "sampler"), f"{ctr}:/usr/local/bin/res012-sampler")
    handles = []
    for name, cmd in (("docker-events.jsonl", ["docker", "events", "--filter", "type=container", "--format", "{{json .}}"]),
                      ("inspect-on-die.log", ["sh", "/usr/local/bin/res012-inspect.sh"]),
                      ("sampler.log", ["/usr/local/bin/res012-sampler", "python"])):
        f = open(out(name), "w")
        p = subprocess.Popen(["docker", "exec", ctr, *cmd], stdout=f, stderr=subprocess.STDOUT)
        handles.append((p, f))
    return handles


def stop_watchers(machine, handles):
    for p, f in handles:
        p.terminate()
    for pat in ("docker events", "res012-inspect", "res012-sampler"):
        live.mx(machine, "pkill", "-f", pat, check=False)
    for p, f in handles:
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()


def parse_sampler(path):
    """Lifetimes of the watched cgroup: list of dicts with the samples between two G lines."""
    lifetimes, cur = [], None
    with open(path) as f:
        for line in f:
            if line.startswith("S "):
                head, _, ev = line.rstrip("\n").partition(" events=")
                parts = head.split()
                kv = dict(p.split("=", 1) for p in parts[4:])
                def num(v):
                    return int(v) if v.isdigit() else v
                sample = {"t": float(parts[1]), "scope": parts[2], "pid": int(parts[3]), "cur": num(kv["cur"]), "peak": num(kv["peak"]),
                          "max": num(kv["max"]), "swapmax": num(kv["swapmax"]), "swapcur": num(kv["swapcur"]),
                          "events": dict((a.split()[0], int(a.split()[1])) for a in ev.split(";") if len(a.split()) == 2)}
                if cur is None or cur["scope"] != sample["scope"]:
                    cur = {"scope": sample["scope"], "samples": []}
                    lifetimes.append(cur)
                cur["samples"].append(sample)
            elif line.startswith("G "):
                parts = line.split()
                if cur is not None and cur["scope"] == parts[2]:
                    cur["gone"] = float(parts[1])
                    cur = None
    return lifetimes


def dmesg_window(t0, t1):
    """Kernel log lines about out-of-memory kills between two epochs (sudo dmesg, ISO times)."""
    text = sh_host("sudo", "-n", "dmesg", "--time-format", "iso", check_rc=False)
    keep = []
    for line in text.splitlines():
        m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)[,.](\d+)([+-]\d\d:\d\d)", line)
        if not m:
            continue
        t = datetime.fromisoformat(f"{m.group(1)}.{m.group(2)[:6]}{m.group(3)}").timestamp()
        if t0 <= t <= t1 and re.search(r"oom|out of memory|killed process", line, re.I):
            keep.append(line)
    return keep


def main():
    os.makedirs(OUT, exist_ok=True)
    lib.log("START", {"mode": MODE, "kills": KILLS, "load": lib.loadavg(), "prefix": live.PREFIX})
    c = lib.cluster("m2")
    t_begin = time.time()
    binary = live.mx("m2", "sha256sum", "/usr/local/bin/nca").split()[0]
    lib.log("BINARY", {"version": live.mx("m2", "nca", "--version").strip(), "sha256_on_m2": binary,
                       "daemon_binary_on_host": os.environ.get("NCA_BIN_USED", ""), "docker": live.mx("m2", "docker", "--version").strip()})
    lib.log("CLUSTER", {"revision": c.status().revision, "machines": [(m.id, str(m.state), str(m.role)) for m in c.machines.list()]})

    # ---- image
    registry = sh_host("docker", "port", f"{live.PREFIX}-registry", "5000/tcp").split()[0].strip()
    ref_host = f"{registry}/live/res012-py:1"
    ref_cluster = f"{live.SUBNET}.29:5000/live/res012-py:1"
    sh_host("docker", "tag", IMAGE_SRC, ref_host)
    sh_host("docker", "push", ref_host)
    lib.log("IMAGE", {"source": IMAGE_SRC, "id": sh_host("docker", "image", "inspect", IMAGE_SRC, "--format", "{{.Id}}").strip(), "ref": ref_cluster})
    sh_host("gcc", "-static", "-O2", "-o", out("sampler"), os.path.join(HERE, "sampler.c"))
    program = open(os.path.join(HERE, "program.py")).read()

    # ---- declarations (flat, 1.2.2)
    from nabedra_container_apps import App
    busy = f"{live.SUBNET}.29:5000/live/busybox:stable"
    idle = App(IDLE, image=busy, port=None, reserved_cpu=0.05, reserved_memory="64Mi", stop_timeout="1s",
               command=["sh", "-c", "while :; do sleep 1; done"])
    maxapp = App(MAXAPP, image=busy, port=None, reserved_cpu=0.05, reserved_memory="64Mi", max_memory="96Mi", stop_timeout="1s",
                 command=["sh", "-c", "while :; do sleep 1; done"])
    oom = App(OOM, image=ref_cluster, port=None, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s",
              command=["python", "-u", "-c", program])
    assert oom.max_memory is None and idle.max_memory is None, "res012-oom and res012-idle must declare no max_memory"
    log("DECLARED", {"idle": {"reserved_memory": "64Mi", "max_memory": None}, "max": {"reserved_memory": "64Mi", "max_memory": "96Mi"},
                     "oom": {"reserved_memory": "64Mi", "max_memory": None, "image": ref_cluster, "program_bytes": len(program)}})

    t = time.time()
    c.deploy(idle, maxapp).wait_ready(timeout="240s")
    lib.log("DEPLOYED_IDLE", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})

    def pod_row(p):
        return {"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation, "state": str(p.state), "ready": p.ready,
                "reserved_memory": p.reserved_memory, "max_memory": p.max_memory, "memory_usage": p.memory_usage, "message": p.message,
                "created_at": p.created_at.isoformat()}

    idle_pod = pod_row(c.apps.pods(IDLE)[0])
    max_pod = pod_row(c.apps.pods(MAXAPP)[0])
    M = machine_name(idle_pod["machine_id"])
    lib.log("PLACEMENT_IDLE", {"idle": idle_pod, "max": max_pod, "machine": M})
    # the image is pulled on that machine beforehand, so that the first start does not wait for 200 MB
    sh_host("docker", "exec", live.container(M), "docker", "pull", ref_cluster, check_rc=True)

    machines = ["m1", "m2", "m3", "m4"]
    daemon_before = daemon_state(machines)
    boxed_before = inspect_all(M)
    idle_before = [x for x in boxed_before if x["labels"].get("nca.alloc", "").startswith(IDLE + "/")]
    max_before = [x for x in inspect_all(machine_name(max_pod["machine_id"])) if x["labels"].get("nca.alloc", "").startswith(MAXAPP + "/")]
    lib.log("BASELINE", {"daemon": daemon_before, "idle_container": [(x["id"][:12], x["state"]["Status"], x["state"]["StartedAt"], x["restart_count"]) for x in idle_before],
                         "containers_on_machine": len(boxed_before), "load": lib.loadavg()})
    json.dump({"daemon": daemon_before, "inspect": boxed_before, "idle_pod": idle_pod, "max_pod": max_pod}, open(out("baseline.json"), "w"), indent=1)

    cursor = lib.events_after(c, 0)[-1]["id"]
    watchers = start_watchers(M)
    os.remove(out("sampler"))
    time.sleep(1.5)
    events = Tail(out("docker-events.jsonl"))

    # ---- the program
    t_deploy = time.time()
    c.deploy(oom)
    lib.log("DEPLOY_OOM", {"epoch": round(t_deploy, 3), "load": lib.loadavg()})
    trace, cli_failed = [], []
    last = None
    first_start = None
    deadline = t_deploy + RUN_LIMIT
    n_failed_seen = 0
    done_at = None
    while True:
        now = time.time()
        evs = [e for e in events.poll() if is_oom(e)]
        starts = [e for e in evs if e["Action"] == "start"]
        dies = [e for e in evs if e["Action"] == "die"]
        if starts and first_start is None:
            first_start = starts[0]["timeNano"] / 1e9
        try:
            pods = c.apps.pods(OOM)
        except Exception as e:  # keep polling
            pods = []
        if pods:
            row = pod_row(pods[0])
            key = (row["state"], row["ready"], row["message"], row["machine_id"], row["id"])
            if key != last:
                trace.append({"t": round(time.time(), 3), **row})
                if row["state"] == "failed" and n_failed_seen < KILLS + 1:
                    n_failed_seen += 1
                    cli_failed.append({"t": round(time.time(), 3), "text": live.mx("m1", "nca", "app", "pods", OOM, check=False)})
                last = key
        if MODE == "product":
            if len(dies) >= KILLS and done_at is None:
                done_at = now
            if done_at is not None and (len([s for s in starts if s["timeNano"] / 1e9 > dies[-1]["timeNano"] / 1e9]) or now > done_at + 15):
                time.sleep(2.0)
                break
        else:
            if first_start is not None and now > first_start + 45:
                break
        if now > deadline or (first_start is None and now > t_deploy + 150):
            lib.log("GIVE_UP", {"first_start": first_start, "dies": len(dies)})
            break
        time.sleep(0.15)
    t_end = time.time()
    stop_watchers(M, watchers)
    lib.log("RUN_END", {"seconds": round(t_end - t_deploy, 1), "load": lib.loadavg()})

    # ---- collect
    all_events = lib.events_after(c, cursor)
    json.dump([e for e in all_events if e.get("app_id") in (OOM, IDLE, MAXAPP)], open(out("api-events.json"), "w"), indent=1)
    json.dump(trace, open(out("pod-trace.json"), "w"), indent=1)
    json.dump(cli_failed, open(out("cli-app-pods-at-failed.json"), "w"), indent=1)
    final_pods = {a: [pod_row(p) for p in c.apps.pods(a)] for a in (IDLE, MAXAPP, OOM)}
    daemon_after = daemon_state(machines)
    boxed_after = inspect_all(M)
    max_after = [x for x in inspect_all(machine_name(max_pod["machine_id"])) if x["labels"].get("nca.alloc", "").startswith(MAXAPP + "/")]
    json.dump({"daemon": daemon_after, "inspect": boxed_after, "pods": final_pods}, open(out("final.json"), "w"), indent=1)
    oom_cs = [x for x in boxed_after if x["labels"].get("nca.alloc", "").startswith(OOM + "/")]
    idle_after = [x for x in boxed_after if x["labels"].get("nca.alloc", "").startswith(IDLE + "/")]
    logs = ""
    for x in oom_cs:
        logs += lib.sh(M, f"docker logs --timestamps {x['id']} 2>&1", timeout=60)
    open(out("program.log"), "w").write(logs)
    all_ev = events.poll()
    oom_ev = [e for e in all_ev if is_oom(e)]
    others = [e for e in all_ev if not is_oom(e) and e["Action"] in ("die", "oom", "kill")]
    lifetimes = parse_sampler(out("sampler.log"))
    mctr = sh_host("docker", "inspect", "-f", "{{.Id}}", live.container(M)).strip()
    kern = dmesg_window(t_deploy - 5, t_end + 5)
    open(out("dmesg-window.txt"), "w").write("\n".join(kern) + "\n")
    with open(out("sampler.log"), "rb") as src, gzip.open(out("sampler.log.gz"), "wb") as dst:
        dst.write(src.read())

    # ---- per kill
    starts = [e for e in oom_ev if e["Action"] == "start"]
    dies = [e for e in oom_ev if e["Action"] == "die"]
    ooms = [e for e in oom_ev if e["Action"] == "oom"]
    creates = [e for e in oom_ev if e["Action"] == "create"]
    ts = lambda e: e["timeNano"] / 1e9  # noqa: E731
    pod_failed = [e for e in all_events if e["type"] == "pod.failed" and e.get("app_id") == OOM]
    inspects = []
    with open(out("inspect-on-die.log")) as f:
        for line in f:
            if line.startswith("INSPECT "):
                _, t_ins, rest = line.rstrip("\n").split(" ", 2)
                try:
                    d = json.loads(rest)
                except ValueError:
                    continue
                inspects.append((float(t_ins), d))
    kills = []
    for k, die in enumerate(dies):
        prior = [s for s in starts if ts(s) <= ts(die)]
        st = prior[-1] if prior else None
        oo = [o for o in ooms if st is not None and ts(st) <= ts(o) <= ts(die) + 1]
        nxt = [s for s in starts if ts(s) > ts(die)]
        ins = next((d for t_i, d in inspects if t_i >= ts(die) - 0.2 and d["id"] == die["id"] and d["state"]["Status"] == "exited"), None)
        kill_ref = ts(oo[0]) if oo else ts(die)
        pf = next((e for e in pod_failed if e["timestamp"] / 1000 >= kill_ref - 1.0 and
                   (k == 0 or e["timestamp"] / 1000 > ts(dies[k - 1]))), None)
        failed_sample = next((r for r in trace if r["state"] == "failed" and r["t"] >= kill_ref - 0.2), None)
        backoff = min(BACKOFF_MIN * 2 ** k, BACKOFF_MAX)
        kills.append({
            "k": k + 1, "container": die["id"][:12], "start": ts(st) if st else None, "oom_event": ts(oo[0]) if oo else None, "die_event": ts(die),
            "exit_code_event": die["Actor"]["Attributes"].get("exitCode"), "oom_killed_attr": die["Actor"]["Attributes"].get("oomKilled"),
            "start_to_oom_s": round(kill_ref - ts(st), 3) if st else None,
            "inspect": None if ins is None else {"id": ins["id"][:12], "OOMKilled": ins["state"]["OOMKilled"], "ExitCode": ins["state"]["ExitCode"],
                                                   "Error": ins["state"]["Error"], "StartedAt": ins["state"]["StartedAt"], "FinishedAt": ins["state"]["FinishedAt"],
                                                   "restart_count": ins["restart_count"], "Status": ins["state"]["Status"]},
            "pod_failed_event": None if pf is None else {"id": pf["id"], "timestamp": pf["timestamp"] / 1000, "data": pf.get("data"), "after_kill_s": round(pf["timestamp"] / 1000 - kill_ref, 3),
                                                         "after_die_s": round(pf["timestamp"] / 1000 - ts(die), 3)},
            "pod_failed_sample_after_s": None if failed_sample is None else round(failed_sample["t"] - kill_ref, 3),
            "next_start": ts(nxt[0]) if nxt else None, "next_container": nxt[0]["id"][:12] if nxt else None,
            "kill_to_next_start_s": round(ts(nxt[0]) - kill_ref, 3) if nxt else None,
            "start_to_next_start_s": round(ts(nxt[0]) - ts(st), 3) if nxt and st else None,
            "backoff_for_this_restart_s": backoff, "restart_bound_s": backoff + RESTART_SLACK,
        })
    json.dump(kills, open(out("kills.json"), "w"), indent=1)
    for kk in kills:
        lib.log("KILL", kk)
    lib.log("CONTAINER_IDS", {"created": [(e["id"][:12], round(ts(e), 3)) for e in creates], "started": [(e["id"][:12], round(ts(e), 3)) for e in starts],
                             "final_containers": [(x["id"][:12], x["state"]["Status"], x["state"]["StartedAt"], x["restart_count"]) for x in oom_cs]})

    # ---- judgement
    # placement
    final_oom_pods = final_pods[OOM]
    machines_seen = sorted({r["machine_id"] for r in trace if r["machine_id"]})
    check("placement: res012-oom and res012-idle on the same machine", machines_seen == [idle_pod["machine_id"]] and final_pods[IDLE][0]["machine_id"] == idle_pod["machine_id"],
          idle_machine=idle_pod["machine_id"], oom_machines_seen=machines_seen, machine=M,
          pods={"idle": final_pods[IDLE][0]["id"], "oom": final_oom_pods[0]["id"] if final_oom_pods else None},
          pod_memory={"idle": [idle_pod["reserved_memory"], idle_pod["max_memory"]], "oom": [final_oom_pods[0]["reserved_memory"], final_oom_pods[0]["max_memory"]] if final_oom_pods else None})
    # limits
    lim = [x["memory"] for x in oom_cs]
    swp = [x["memory_swap"] for x in oom_cs]
    check("limit: res012-oom container's Memory equals the declared 64 MiB (no max_memory)", bool(lim) and all(v == LIMIT for v in lim),
          memory=lim, memory_swap=swp, memory_reservation=[x["memory_reservation"] for x in oom_cs], oom_score_adj=[x["oom_score_adj"] for x in oom_cs])
    check("limit: res012-max container's Memory equals its max_memory 96 MiB (reserved 64 MiB)", bool(max_after) and all(x["memory"] == 96 * MIB for x in max_after),
          memory=[x["memory"] for x in max_after], memory_swap=[x["memory_swap"] for x in max_after], memory_reservation=[x["memory_reservation"] for x in max_after],
          before=[x["memory"] for x in max_before])
    check("limit: res012-idle container's Memory equals its declared 64 MiB", bool(idle_after) and all(x["memory"] == LIMIT for x in idle_after),
          memory=[x["memory"] for x in idle_after])
    check("swap: no swap on top of the limit (MemorySwap == Memory, memory.swap.max 0)",
          bool(oom_cs) and all(x["memory_swap"] == x["memory"] and x["memory"] > 0 for x in oom_cs) and bool(lifetimes)
          and all(s["swapmax"] == 0 for lt in lifetimes for s in lt["samples"]),
          memory_swap=swp, swap_max_values=sorted({str(s["swapmax"]) for lt in lifetimes for s in lt["samples"]}),
          swap_current_max=max([s["swapcur"] for lt in lifetimes for s in lt["samples"] if isinstance(s["swapcur"], int)] or [None]))
    # kills
    n_kills = len(kills)
    check("kill: at least one kill observed", n_kills >= 1, kills=n_kills)
    check("kill: engine event die has exitCode 137 and an oom event comes with it, every kill",
          n_kills >= 1 and all(k["exit_code_event"] == "137" and k["oom_event"] is not None for k in kills),
          exit_codes=[k["exit_code_event"] for k in kills], oom_events=[k["oom_event"] is not None for k in kills], oomKilled_attr=[k["oom_killed_attr"] for k in kills])
    check("kill: docker inspect says OOMKilled true, ExitCode 137, every kill",
          n_kills >= 1 and all(k["inspect"] and k["inspect"]["OOMKilled"] is True and k["inspect"]["ExitCode"] == 137 for k in kills),
          inspect=[(k["inspect"] or {}).get("OOMKilled") for k in kills], exit=[(k["inspect"] or {}).get("ExitCode") for k in kills])
    check(f"kill: within {START_TO_KILL:g} s of the start, every kill", n_kills >= 1 and all(k["start_to_oom_s"] is not None and k["start_to_oom_s"] <= START_TO_KILL for k in kills),
          seconds=[k["start_to_oom_s"] for k in kills])
    peaks = [max(s["peak"] for s in lt["samples"] if isinstance(s["peak"], int)) for lt in lifetimes if any(isinstance(s["peak"], int) for s in lt["samples"])]
    curs = [max(s["cur"] for s in lt["samples"] if isinstance(s["cur"], int)) for lt in lifetimes if any(isinstance(s["cur"], int) for s in lt["samples"])]
    last_events = [lt["samples"][-1]["events"] for lt in lifetimes]
    check("cgroup: memory.peak at most 64 MiB in every lifetime", bool(peaks) and all(p <= LIMIT for p in peaks),
          lifetimes=len(lifetimes), peak_max_bytes=max(peaks) if peaks else None, peak_max_mib=round(max(peaks) / MIB, 3) if peaks else None,
          peaks_mib=[round(p / MIB, 2) for p in peaks], current_max_mib=[round(p / MIB, 2) for p in curs],
          memory_max=sorted({str(s["max"]) for lt in lifetimes for s in lt["samples"]}),
          samples=[len(lt["samples"]) for lt in lifetimes], last_events=last_events)
    # pod and event
    check("pod: shows failed after every kill (SDK poll) and `nca app pods` shows failed",
          n_kills >= 1 and all(k["pod_failed_sample_after_s"] is not None for k in kills) and len(cli_failed) >= 1 and all("failed" in (c_["text"] or "") for c_ in cli_failed),
          sample_after_kill_s=[k["pod_failed_sample_after_s"] for k in kills], cli_texts=len(cli_failed))
    check(f"event: a pod.failed event within {KILL_TO_FAILED_EVENT:g} s of every kill (time of kill: the engine's oom event)",
          n_kills >= 1 and all(k["pod_failed_event"] is not None and 0 <= k["pod_failed_event"]["after_kill_s"] <= KILL_TO_FAILED_EVENT for k in kills),
          after_kill_s=[(k["pod_failed_event"] or {}).get("after_kill_s") for k in kills], after_die_s=[(k["pod_failed_event"] or {}).get("after_die_s") for k in kills])
    check("event: the pod.failed events name the pod res012-oom", bool(pod_failed) and all(e.get("app_id") == OOM and OOM in json.dumps(e.get("data")) for e in pod_failed),
          count=len(pod_failed), data_first=pod_failed[0].get("data") if pod_failed else None)
    closed = [k for k in kills if k["next_start"] is not None]
    check("restart: started again after every kill within its start backoff plus 10 s", n_kills >= 1 and len(closed) == n_kills and all(k["kill_to_next_start_s"] <= k["restart_bound_s"] for k in closed),
          kill_to_next_start_s=[k["kill_to_next_start_s"] for k in kills], bounds=[k["restart_bound_s"] for k in kills],
          start_to_next_start_s=[k["start_to_next_start_s"] for k in kills])
    check("restart: same machine, same pod id, same generation throughout", len({(r["id"], r["machine_id"], r["generation"]) for r in trace}) == 1,
          pod_ids=sorted({r["id"] for r in trace}), machines=sorted({str(r["machine_id"]) for r in trace}), generations=sorted({r["generation"] for r in trace}))
    new_ids = len({e["id"] for e in starts})
    log("CONTAINER_IDENTITY", {"distinct_container_ids_started": new_ids, "creates": len(creates), "starts": len(starts),
                               "docker_restart_counts": [k["inspect"]["restart_count"] for k in kills if k["inspect"]],
                               "restart_policy": [x["restart_policy"] for x in oom_cs]})
    check("restart: a new container id for each start (the record's expectation)", n_kills >= 1 and new_ids == len(starts) and len(starts) > 1,
          distinct_ids=new_ids, starts=len(starts), creates=len(creates))
    # idle, daemon, others
    idle_same = (len(idle_before) == 1 and len(idle_after) == 1 and idle_before[0]["id"] == idle_after[0]["id"]
                 and idle_before[0]["state"]["StartedAt"] == idle_after[0]["state"]["StartedAt"] and idle_after[0]["state"]["Status"] == "running"
                 and idle_before[0]["restart_count"] == idle_after[0]["restart_count"] and idle_after[0]["state"]["OOMKilled"] is False)
    idle_events = [e for e in all_ev if e.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "").startswith(IDLE + "/")]
    check("idle: res012-idle's container is unchanged (id, StartedAt, restart count, running, not OOM killed, no engine event)", idle_same and not idle_events,
          before=[(x["id"][:12], x["state"]["StartedAt"], x["restart_count"]) for x in idle_before],
          after=[(x["id"][:12], x["state"]["Status"], x["state"]["StartedAt"], x["restart_count"], x["state"]["OOMKilled"]) for x in idle_after], idle_engine_events=len(idle_events))
    pods_same = (final_pods[IDLE][0]["id"] == idle_pod["id"] and final_pods[IDLE][0]["state"] == idle_pod["state"] and final_pods[IDLE][0]["ready"] and final_pods[IDLE][0]["machine_id"] == idle_pod["machine_id"])
    check("idle: res012-idle's pod is the same, ready, on the same machine", pods_same, before=idle_pod, after=final_pods[IDLE][0])
    check("daemon: main PID, restart count and start time of nca equal before and after on all four machines",
          all(daemon_before[m]["MainPID"] == daemon_after[m]["MainPID"] and daemon_before[m]["NRestarts"] == daemon_after[m]["NRestarts"]
              and daemon_before[m]["ActiveEnterTimestamp"] == daemon_after[m]["ActiveEnterTimestamp"] for m in machines),
          pids={m: [daemon_before[m]["MainPID"], daemon_after[m]["MainPID"]] for m in machines},
          nrestarts={m: [daemon_before[m]["NRestarts"], daemon_after[m]["NRestarts"]] for m in machines})
    check("others: no container of the machine other than res012-oom died or was killed", not others and all(is_oom(e) for e in all_ev if e["Action"] in ("die", "oom", "kill")),
          other_die_oom_kill_events=[(e["Action"], e["Actor"]["Attributes"].get("name")) for e in others], containers_before=len(boxed_before), containers_after=len(boxed_after))
    # several kills
    gaps = [k["start_to_next_start_s"] for k in kills]
    starts_t = [ts(s) for s in starts]
    log("SEVERAL_KILLS", {"kills": n_kills, "pod_failed_events": len(pod_failed), "start_times": [round(x, 3) for x in starts_t],
                          "gaps_between_starts_s": [round(b - a, 3) for a, b in zip(starts_t, starts_t[1:])],
                          "kill_to_start_s": [k["kill_to_next_start_s"] for k in kills], "backoffs_s": [k["backoff_for_this_restart_s"] for k in kills]})
    check(f"several kills: the program was killed {KILLS} times in a row", n_kills >= KILLS, kills=n_kills, pod_failed_events=len(pod_failed))
    # the control
    held = [int(m.group(1)) for m in re.finditer(r"held=(\d+)MiB", logs)]
    cur128 = [round(s["cur"] / MIB, 1) for lt in lifetimes for s in lt["samples"] if isinstance(s["cur"], int) and s["cur"] >= 128 * MIB][:1]
    check("control: the program passes 128 MiB (its own count, and the container's memory.current)", (max(held) if held else 0) >= 128 and bool(cur128),
          max_held_mib=max(held) if held else None, first_current_ge_128_mib=cur128, peak_max_mib=round(max(peaks) / MIB, 1) if peaks else None)
    lib.log("END", {"seconds": round(time.time() - t_begin, 1), "fails": fails, "load": lib.loadavg(), "kernel_log_lines": len(kern)})
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
