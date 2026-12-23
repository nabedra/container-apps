#!/usr/bin/env python3
"""VFAST-002: one run against a cluster that run.sh has brought up. Records; EXPECTED.md says what is expected.

    measure.py full|control OUTDIR

Environment: what `cluster.sh env` prints, plus SHARED (the fixture) and FIXTURE_HOME (the HOME the fixture's
commands get, see run.sh). `full` runs parts (1) to (3), `control` part (1). Writes OUTDIR/result.json and the raw
lines beside it.
"""
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../.."))
sys.path.insert(0, os.path.join(ROOT, "sdk/python/src"))

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

MODE, OUT = sys.argv[1], sys.argv[2]
PREFIX, SUBNET, WORK = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"], os.environ["FIX_WORK"]
SHARED, IMAGE = os.environ["SHARED"], os.environ["NCA_FIXTURE_IMAGE"]
MACHINES = ["m1", "m2", "m3"]
N, SLOT = 12, 32 * 1024 * 1024
SERVE = 'echo "ok $STAMP $(hostname)" > /tmp/index.html; httpd -f -p 8080 -h /tmp & p=$!; trap "exit 0" TERM; wait $p'
os.makedirs(OUT, exist_ok=True)
with open(os.path.join(WORK, "api_key")) as handle:
    KEY = handle.read().strip()

result = {"mode": MODE, "parts": {}, "preconditions": {}, "notes": []}


def client(timeout="30s"):
    return Cluster(f"https://{SUBNET}.11:7400", api_key=KEY, timeout=timeout)


def say(*words):
    print(time.strftime("%H:%M:%S"), *words, flush=True)


def save():
    with open(os.path.join(OUT, "result.json"), "w") as handle:
        json.dump(result, handle, indent=1, default=str)


class Lines:
    def __init__(self, name):
        self.file = open(os.path.join(OUT, name), "a")
        self.lock = threading.Lock()
        self.items = []

    def add(self, item):
        with self.lock:
            self.items.append(item)
            self.file.write(json.dumps(item, default=str) + "\n")
            self.file.flush()

    def all(self):
        with self.lock:
            return list(self.items)


def web(version):
    command = ["sh", "-c", "exit 1" if version == 3 else SERVE]
    return App("web", image=IMAGE, port=8080, scale=N, command=command, env={"STAMP": str(version)},
               routes=[Route("web.test", https=False)], reserved_cpu=0.05, max_cpu=1, reserved_memory="32Mi",
               max_memory="64Mi")


def run(args, timeout=60, check=True, env=None):
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    if check and done.returncode:
        raise RuntimeError(f"{args[:6]}: {done.returncode} {done.stderr[-500:]}")
    return done.stdout


def fixture(*args, timeout=200):
    env = dict(os.environ, DOCKER_CONFIG=os.path.join(os.environ["HOME"], ".docker"), FIX_WORK=WORK,
               HOME=os.environ["FIXTURE_HOME"])
    return run(["bash", os.path.join(SHARED, "cluster.sh"), *args], timeout=timeout, env=env)


# ── observers ───────────────────────────────────────────────────────────────────────────────────

docker_lines, event_lines, poll_lines = Lines("docker-events.jsonl"), Lines("events.jsonl"), Lines("polls.jsonl")
STOP = threading.Event()
processes = []


def docker_events(machine, since):
    process = subprocess.Popen(
        ["docker", "exec", f"{PREFIX}-{machine}", "docker", "events", "--since", str(since), "--filter",
         "type=container", "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    processes.append(process)

    def read():
        for line in process.stdout:
            event = json.loads(line)
            labels = event.get("Actor", {}).get("Attributes", {})
            alloc = labels.get("nca.alloc", "")
            if not alloc.startswith("web/") or event.get("Action") not in ("start", "kill", "die"):
                continue
            docker_lines.add({"machine": machine, "id": event["Actor"]["ID"], "action": event["Action"],
                              "signal": labels.get("signal"), "exit": labels.get("exitCode"), "alloc": alloc,
                              "generation": labels.get("nca.generation"), "t": event["timeNano"] / 1e9,
                              "seen": time.time()})

    threading.Thread(target=read, daemon=True).start()


def watch_events():
    cluster = client()
    stream = cluster.watch(events=["pod.*", "app.*"])

    def read():
        try:
            for event in stream:
                event_lines.add({"seen": time.time(), "at": event.timestamp.timestamp(), "cursor": event.cursor,
                                 "type": event.type, "data": event.data})
        except Exception as failure:  # recorded; a broken watch is a harness fault
            if not STOP.is_set():
                event_lines.add({"seen": time.time(), "type": "watch.error", "data": repr(failure)})

    threading.Thread(target=read, daemon=True).start()
    return stream


def poll_pods():
    def read():
        cluster = client("5s")
        due = time.monotonic()
        while not STOP.is_set():
            begin = time.time()
            try:
                pods = cluster.apps.pods("web")
                poll_lines.add({"t": begin, "end": time.time(), "pods": [
                    [p.id, p.generation, p.state, p.ready, p.machine_id, p.message] for p in pods]})
            except Exception as failure:
                poll_lines.add({"t": begin, "end": time.time(), "error": repr(failure)[:300]})
            due = max(due + 0.2, time.monotonic())
            STOP.wait(max(0.0, due - time.monotonic()))

    threading.Thread(target=read, daemon=True).start()


def ps():
    """The running `web` containers of all machines: {id: {machine, alloc, generation}}, and when."""
    def one(machine):
        text = run(["docker", "exec", f"{PREFIX}-{machine}", "docker", "ps", "--no-trunc", "--filter",
                    "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}'])
        return machine, text.split("\n"), time.time()

    begin, found, ends = time.time(), {}, []
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for machine, lines, end in pool.map(one, MACHINES):
            ends.append(end)
            for line in lines:
                words = line.split()
                if len(words) >= 2 and words[1].startswith("web/"):
                    found[words[0]] = {"machine": machine, "alloc": words[1], "generation": words[2:] and words[2]}
    return {"began": begin, "ended": max(ends), "containers": found}


def host_state():
    others = run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"], timeout=90)
    jobs = subprocess.run(["pgrep", "-af", "cargo|rustc"], capture_output=True, text=True).stdout.strip()
    return {"uptime": run(["uptime"]).strip(), "compile_jobs": jobs.split("\n") if jobs else [],
            "others": sorted(x for x in others.split("\n") if x and not x.startswith(PREFIX + "-")),
            "own": sorted(x for x in others.split("\n") if x.startswith(PREFIX + "-"))}


def wait_for_load():
    begin = time.time()
    while os.getloadavg()[0] >= 8 and time.time() - begin < 1800:
        say("load", os.getloadavg()[0], "waiting")
        time.sleep(30)
    return {"waited_s": round(time.time() - begin, 1), "load1": os.getloadavg()[0]}


# ── reading what was observed ───────────────────────────────────────────────────────────────────

def pod_counts(t_from, t_to):
    polls = [p for p in poll_lines.all() if t_from <= p["t"] <= t_to]
    good = [p for p in polls if "pods" in p]
    gaps = [b["t"] - a["t"] for a, b in zip(good, good[1:])]
    ready = [sum(1 for x in p["pods"] if x[3]) for p in good]
    placed = [sum(1 for x in p["pods"] if x[4]) for p in good]
    total = [len(p["pods"]) for p in good]
    waiting = sorted({x[5] for p in good for x in p["pods"] if not x[4] and x[5]})
    return {"polls": len(good), "poll_errors": len(polls) - len(good), "longest_gap_s": round(max(gaps, default=0), 3),
            "min_ready": min(ready, default=None), "polls_below_12_ready": sum(1 for r in ready if r < N),
            "max_pods_on_a_machine": max(placed, default=None), "max_pod_rows": max(total, default=None),
            "rows_without_machine_messages": waiting[:5]}


def running_maximum(t_from, t_to):
    running, most, when = set(), 0, None
    for e in sorted(docker_lines.all(), key=lambda e: e["t"]):
        if e["t"] > t_to:
            break
        if e["action"] == "start":
            running.add(e["id"])
        elif e["action"] == "die":
            running.discard(e["id"])
        if e["t"] >= t_from and len(running) > most:
            most, when = len(running), round(e["t"] - t_from, 3)
    return {"max_running_containers": most, "first_at_s": when}


def old_containers(old, t0, t_to):
    events = [e for e in docker_lines.all() if e["id"] in old and t0 <= e["t"] <= t_to]
    died = {e["id"]: e["t"] for e in events if e["action"] == "die"}
    term = {}
    for e in events:
        if e["action"] == "kill" and e["signal"] == "15":
            term.setdefault(e["id"], e["t"])
    stops = [died[i] - term[i] for i in died if i in term]
    return {"old": len(old), "died": len(died), "first_died_s": round(min(died.values()) - t0, 3) if died else None,
            "last_died_s": round(max(died.values()) - t0, 3) if died else None, "sigterm_to_die": len(stops),
            "sigterm_to_die_max_s": round(max(stops), 3) if stops else None,
            "killed": sum(1 for e in events if e["action"] == "kill" and e["signal"] != "15"),
            "die_or_kill_events": len([e for e in events if e["action"] in ("die", "kill")])}


def ready_times(t0, generation):
    seen, at = {}, {}
    for e in event_lines.all():
        if e["type"] == "pod.ready" and e["data"].get("generation") == generation and e["seen"] >= t0:
            seen.setdefault(e["data"]["pod_id"], e["seen"])
            at.setdefault(e["data"]["pod_id"], e["at"])
    by_watch = sorted(round(v - t0, 3) for v in seen.values())
    by_poll = None
    for p in poll_lines.all():
        if p["t"] >= t0 and sum(1 for x in p.get("pods", []) if x[1] == generation and x[3]) >= N:
            by_poll = round(p["end"] - t0, 3)
            break
    return {"events": len(by_watch), "at_the_watch_s": by_watch,
            "all_12_at_the_watch_s": by_watch[N - 1] if len(by_watch) >= N else None,
            "all_12_event_time_s": round(sorted(at.values())[N - 1] - t0, 3) if len(at) >= N else None,
            "all_12_by_poll_s": by_poll}


def generations():
    for p in reversed(poll_lines.all()):
        if p.get("pods"):
            return max(x[1] for x in p["pods"])
    return 0


def machine_rooms(cluster, names):
    rooms = {}
    for m in cluster.machines.list():
        r = m.resources
        rooms[names[m.id]] = {"id": m.id, "ingress": m.ingress, "version": m.daemon_version,
                              "allocatable_memory": r.allocatable.memory, "allocated_memory": r.allocated.memory,
                              "allocatable_cpu": r.allocatable.cpu, "allocated_cpu": r.allocated.cpu}
    return rooms


def slots(room, extra=0):
    free = room["allocatable_memory"] - room["allocated_memory"] + extra * SLOT
    return min(free // SLOT, int((room["allocatable_cpu"] - room["allocated_cpu"]) / 0.05 + 1e-6) + extra)


def rollout(cluster, version, limit_s):
    """Deploy `version` and follow it until ready and no container of before runs. Returns the part."""
    before = ps()
    old = dict(before["containers"])
    cluster.status()
    at_25 = {}
    timer_done = threading.Event()
    t0 = time.time()
    deployment = cluster.deploy(web(version))
    returned = time.time()

    def later():
        time.sleep(max(0.0, t0 + 25 - time.time()))
        snapshot = ps()
        at_25.update(began_s=round(snapshot["began"] - t0, 3), ended_s=round(snapshot["ended"] - t0, 3),
                     old_running=len(set(snapshot["containers"]) & set(old)), running=len(snapshot["containers"]))
        timer_done.set()

    threading.Thread(target=later, daemon=True).start()
    state, ready_at, gone_at, states = None, None, None, []
    while time.time() - t0 < limit_s:
        status = deployment.status()
        if status.state != state:
            state = status.state
            states.append([round(time.time() - t0, 3), state, status.message])
        if state == "ready" and ready_at is None:
            ready_at = time.time()
        dead = {e["id"] for e in docker_lines.all() if e["action"] == "die"}
        if ready_at and gone_at is None and set(old) <= dead:
            gone_at = time.time()
        if gone_at or state in ("failed", "superseded", "stopped"):
            break
        time.sleep(0.2)
    timer_done.wait(max(0.0, t0 + 25 - time.time()) + 30)
    return {"t0": t0, "call_returned_s": round(returned - t0, 3), "action": deployment.action, "states": states,
            "deployment_ready_s": ready_at and round(ready_at - t0, 3),
            "old_gone_seen_s": gone_at and round(gone_at - t0, 3), "old_ids": sorted(old), "before": before,
            "ps_at_25s": at_25}


def finish_rollout(part, version_generation, t_end):
    t0, old = part["t0"], set(part["old_ids"])
    end = ps()
    containers = end["containers"]
    part.update(
        window_s=round(t_end - t0, 3), generation=version_generation, ready=ready_times(t0, version_generation),
        old=old_containers(old, t0, t_end), pods=pod_counts(t0, t_end), running=running_maximum(t0, t_end),
        at_end={"running": len(containers), "old_running": len(set(containers) & old),
                "generations": sorted({str(c["generation"]) for c in containers.values()}),
                "per_machine": {m: sum(1 for c in containers.values() if c["machine"] == m) for m in MACHINES},
                "ids": sorted(containers)})


def ingress_answers(count=240):
    """Which pods answer through the ingress, asked from the fixture's client container."""
    code = ("import urllib.request,collections,json\n"
            "c=collections.Counter()\n"
            f"for i in range({count}):\n"
            f"  try: c[urllib.request.urlopen(urllib.request.Request('http://{SUBNET}.11/',headers={{'Host':'web.test'}}),"
            "timeout=2).read().decode().strip()]+=1\n"
            "  except Exception as e: c[type(e).__name__]+=1\n"
            "print(json.dumps(c))\n")
    return json.loads(run(["docker", "exec", f"{PREFIX}-client", "python3", "-c", code], timeout=120))


# ── the run ─────────────────────────────────────────────────────────────────────────────────────

def main():
    started = int(time.time()) - 1
    cluster = client()
    names = {m.id: "m%d" % (int(m.address.rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10) for m in cluster.machines.list()}
    for machine in MACHINES:
        docker_events(machine, started)
    stream = watch_events()

    say("deploy version 1")
    first = cluster.deploy(web(1))
    first.wait_ready(timeout="180s")
    poll_pods()
    for _ in range(60):
        try:
            if "ok 1" in "".join(ingress_answers(3)):
                break
        except Exception:
            pass
        time.sleep(1)
    fixture("load", "start", "app", "requests", "--url", f"http://{SUBNET}.11/", "--host", "web.test", "--rate", "50")
    time.sleep(20)

    rooms = machine_rooms(cluster, names)
    initial = ps()
    result["preconditions"] = {
        "machines": rooms, "slots_free": {m: slots(r) for m, r in rooms.items()},
        "containers": len(initial["containers"]),
        "per_machine": {m: sum(1 for c in initial["containers"].values() if c["machine"] == m) for m in MACHINES},
        "pod_ready_events": sum(1 for e in event_lines.all() if e["type"] == "pod.ready"),
        "docker_start_events": sum(1 for e in docker_lines.all() if e["action"] == "start"),
        "last_poll_ready": sum(1 for x in poll_lines.all()[-1].get("pods", []) if x[3]),
        "ingress": ingress_answers(48),
        "image": {m: run(["docker", "exec", f"{PREFIX}-{m}", "docker", "image", "inspect", "-f", "{{.Id}}", IMAGE]).strip()
                  for m in MACHINES},
        "nca": {m: run(["docker", "exec", f"{PREFIX}-{m}", "sh", "-c",
                        "nca version; sha256sum /usr/local/bin/nca"]).strip() for m in MACHINES},
    }
    save()
    p = result["preconditions"]
    bad = (p["containers"] != N or p["pod_ready_events"] < N or p["docker_start_events"] < N
           or p["last_poll_ready"] != N or sum(p["slots_free"].values()) < N
           or not all(k.startswith("ok 1 ") for k in p["ingress"]))
    if bad:
        raise SystemExit("preconditions not met: " + json.dumps(p, default=str)[:3000])

    result["load_wait"] = wait_for_load()
    result["host_before"] = host_state()
    save()

    # ── (1) ──
    say("part 1: deploy version 2")
    g1 = generations()
    part = rollout(cluster, 2, 600)
    t_end = max(part["t0"] + 30, time.time() + 5)
    time.sleep(max(0.0, t_end - time.time()))
    g2 = generations()
    finish_rollout(part, g2, t_end)
    part["generation_before"] = g1
    part["uptime"] = [result["host_before"]["uptime"], run(["uptime"]).strip()]
    result["parts"]["1"] = part
    save()
    say("part 1:", json.dumps({k: part[k] for k in ("deployment_ready_s", "old_gone_seen_s", "ps_at_25s", "old", "pods",
                                                     "running")}), "ready", part["ready"]["all_12_at_the_watch_s"])

    if MODE == "full":
        time.sleep(20)
        # ── (2) ──
        say("part 2: deploy version 3 (exits at once)")
        before = ps()
        v2 = set(before["containers"])
        uptime = run(["uptime"]).strip()
        cluster.status()
        t0 = time.time()
        deployment = cluster.deploy(web(3))
        state, failed_at, states = None, None, []
        while time.time() - t0 < 180:
            status = deployment.status()
            if status.state != state:
                state = status.state
                states.append([round(time.time() - t0, 3), state, status.message])
            if state == "failed":
                failed_at = time.time()
                break
            if state in ("superseded", "stopped"):
                break
            time.sleep(0.2)
        say("part 2: states", states)
        t_end = (failed_at or time.time()) + 60
        time.sleep(max(0.0, t_end - time.time()))
        end = ps()
        app = cluster.apps.status("web")
        g3 = generations()
        result["parts"]["2"] = {
            "t0": t0, "states": states, "failed_s": failed_at and round(failed_at - t0, 3),
            "final_state": deployment.status().state, "app_status": [app.state, app.message, app.ready_pods],
            "window_s": round(t_end - t0, 3), "v2_containers": len(v2),
            "v2_still_running": len(v2 & set(end["containers"])),
            "v2_events": old_containers(v2, t0, t_end), "pods": pod_counts(t0, t_end),
            "running": running_maximum(t0, t_end), "generation": g3,
            "new_pods_ready_events": ready_times(t0, g3)["events"],
            "uptime": [uptime, run(["uptime"]).strip()],
        }
        result["parts"]["2"]["answers_after_window"] = ingress_answers()
        rows = cluster.apps.pods("web")
        result["parts"]["2"]["pods_at_end"] = [[x.id, x.generation, x.state, x.ready, names.get(x.machine_id), x.message]
                                               for x in rows]
        save()

        # ── (3) ──
        say("part 3: fill the machines")
        for m in MACHINES:
            machine_id = next(i for i, n in names.items() if n == m)
            fixture("cli", "m1", "machine", "label", machine_id, f"fix={m}")
        g2_now = max(x.generation for x in rows if x.ready)
        failed_pods = [x for x in rows if x.generation != g2_now]
        held = {m: sum(1 for x in failed_pods if names.get(x.machine_id) == m) for m in MACHINES}
        rooms = machine_rooms(cluster, names)
        extra = {m: 0 for m in MACHINES}
        holders = [m for m in MACHINES if held[m]]
        for m in (holders[:1] + [m for m in MACHINES if m not in holders])[:2]:
            extra[m] = 1
        sizes = {m: rooms[m]["allocatable_memory"] - rooms[m]["allocated_memory"] + held[m] * SLOT - extra[m] * SLOT
                 - SLOT // 2 for m in MACHINES}
        fillers = [App(f"fill-{m}", image=IMAGE, port=None, scale=1, requires={"fix": m},
                       command=["sh", "-c", 'trap "exit 0" TERM; sleep 1000000 & wait $!'], reserved_cpu=0.05,
                       reserved_memory=sizes[m], max_memory=sizes[m]) for m in MACHINES]
        cluster.deploy(*fillers).wait_ready(timeout="180s")
        time.sleep(5)
        after = machine_rooms(cluster, names)
        left = {m: slots(after[m], held[m]) for m in MACHINES}
        part3 = {"rooms_before_fillers": rooms, "filler_bytes": sizes, "failed_pods_of_v3": held, "extra_wanted": extra,
                 "rooms_after_fillers": after, "slots_left_counting_the_failed_pod_as_free": left}
        result["parts"]["3"] = part3
        save()
        say("part 3: slots left", left)
        if sum(left.values()) != 2:
            raise SystemExit("part 3 not run: the room is not 2 pods: %s" % left)
        uptime = run(["uptime"]).strip()
        say("part 3: deploy version 4")
        part3.update(rollout(cluster, 4, 600))
        t_end = time.time() + 10
        time.sleep(10)
        finish_rollout(part3, generations(), t_end)
        part3["uptime"] = [uptime, run(["uptime"]).strip()]
        rows = cluster.apps.pods("web")
        part3["pods_at_end"] = [[x.id, x.generation, x.state, x.ready, names.get(x.machine_id), x.message] for x in rows]
        part3["answers_after_window"] = ingress_answers()
        save()
        say("part 3:", json.dumps({k: part3[k] for k in ("deployment_ready_s", "old_gone_seen_s", "pods", "running")}))

    # ── the requests ──
    say("stop the load")
    result["load_summary_text"] = fixture("load", "stop", "app")
    shutil.copy(os.path.join(WORK, "out", "app.jsonl"), os.path.join(OUT, "requests.jsonl"))
    with open(os.path.join(OUT, "requests.jsonl")) as handle:
        requests = [json.loads(line) for line in handle]
    windows = {}
    for name, part in result["parts"].items():
        if "t0" not in part:
            continue
        inside = [r for r in requests if part["t0"] <= r["wall"] <= part["t0"] + part["window_s"]]
        failed = [r for r in inside if not r["ok"]]
        windows[name] = {"sent": len(inside), "failed": len(failed), "per_second": round(len(inside) / part["window_s"], 2),
                         "max_ms": max((r["ms"] for r in inside), default=None),
                         "max_late_ms": max((r["late_ms"] for r in inside), default=None), "failures": failed[:20]}
    result["requests"] = {"windows": windows, "all_sent": len(requests),
                          "all_failed": sum(1 for r in requests if not r["ok"]),
                          "all_failures": [r for r in requests if not r["ok"]][:40]}
    result["host_after"] = host_state()
    STOP.set()
    stream.close()
    for process in processes:
        process.kill()
    save()
    say("requests", json.dumps({k: {x: v[x] for x in ("sent", "failed", "per_second")} for k, v in windows.items()}),
        "all", result["requests"]["all_sent"], "failed", result["requests"]["all_failed"])


try:
    main()
finally:
    save()
