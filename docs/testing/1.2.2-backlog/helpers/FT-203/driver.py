#!/usr/bin/env python3
"""FT-203 driver. Runs on the Docker host, against the live cluster of `live prepare && live enroll`.

Usage: driver.py OUT_DIR product|shake|control IMAGE_REFERENCE

Deploys the apps, waits until every pod is well past the start-up grace, switches the pods' faults on
and off with `docker exec`, and records: the Docker events of every machine (a live stream, proven
whole by a marker container at both ends), `apps.pods` of each app, the cluster's event stream, what
each machine's Docker holds, and each container's log. One JSON object per line in
OUT_DIR/data.jsonl; `analyze.py` judges it.
"""

import fcntl
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime

from nabedra_container_apps import App, Cluster, UnavailableError

OUT_DIR, MODE, IMAGE = sys.argv[1:4]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = os.environ["LIVE_WORK"]
MACHINES = ["m1", "m2", "m3", "m4"]
MARKER_IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"

GRACE_AGE = {"product": 330, "control": 330, "shake": 45}[MODE]
FAIL_A = {"product": 600, "control": 600, "shake": 100}[MODE]
BATCH = 150  # one batch of seeds: faults on from its start, all cleared BATCH - 5 s later
SEEDS = list(range(1, 21)) if MODE != "shake" else [2]
BATCHES = [SEEDS[i:i + 5] for i in range(0, len(SEEDS), 5)]
CASES = {"product": ["a", "atcp", "b", "d", "c"], "shake": ["a", "atcp", "b", "d", "c"], "control": ["a", "c"]}[MODE]
B_SLOT = random.Random("ft203-b").randrange(3)


def draw(seed):
    """The failure set of a seed: pod count, the failing slots and when each starts to fail."""
    count = (2, 3, 5)[(seed - 1) % 3]
    rng = random.Random(203000 + seed)
    size = rng.randint(1, count)
    members = sorted(rng.sample(range(count), size))
    offsets = [0.0] * size if seed % 2 == 0 else [round(rng.uniform(0, 30), 1) for _ in members]
    return count, members, offsets


OUT = open(os.path.join(OUT_DIR, "data.jsonl"), "w")
LOCK = threading.Lock()


def emit(kind, **fields):
    line = json.dumps({"k": kind, "t": round(time.time(), 3), **fields}, separators=(",", ":"), default=str)
    with LOCK:
        OUT.write(line + "\n")
        OUT.flush()


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {text} | load {load()}", flush=True)


def load():
    with open("/proc/loadavg") as file:
        return " ".join(file.read().split()[:3])


with open(os.path.join(WORK, "api_key")) as file:
    KEY = file.read().strip()
LOCAL = threading.local()


def cluster():
    if not hasattr(LOCAL, "client"):
        LOCAL.client = Cluster(f"https://{SUBNET}.11:7400", api_key=KEY)
    return LOCAL.client


def api(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except UnavailableError as error:
            if "leader" in str(error) and time.time() - start < 30:
                emit("retry", what=what, error=str(error))
                time.sleep(1)
                continue
            raise


def mx(machine, *command, timeout=120):
    return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *command],
                          capture_output=True, text=True, timeout=timeout)


def parallel(jobs):
    threads = [threading.Thread(target=job) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


# Docker events of every machine, streamed for the whole run.
ACTIONS = {"create", "start", "kill", "die", "stop", "restart", "destroy", "oom", "pause", "unpause"}
STREAMS = {}
MARKERS = set()


def stream(machine):
    process = subprocess.Popen(
        ["docker", "exec", f"{PREFIX}-{machine}", "docker", "events", "--filter", "type=container",
         "--format", "{{json .}}"], stdout=subprocess.PIPE, text=True)
    STREAMS[machine] = process
    for line in process.stdout:
        event = json.loads(line)
        action = event.get("Action")
        if action not in ACTIONS:
            continue
        attributes = event.get("Actor", {}).get("Attributes", {})
        name = attributes.get("name", "")
        if name.startswith("ft203-marker-"):
            MARKERS.add((machine, name, action))
        elif "nca.alloc" not in attributes:
            continue
        emit("e", m=machine, at=event["timeNano"] / 1e9, action=action, cid=event["Actor"]["ID"][:16],
             alloc=attributes.get("nca.alloc"), name=name, signal=attributes.get("signal"),
             code=attributes.get("exitCode"))


def marker(tag):
    """A container created and removed on every machine; its events must be in every stream."""
    name = f"ft203-marker-{tag}"
    for machine in MACHINES:
        made = mx(machine, "docker", "create", "--name", name, MARKER_IMAGE, "true")
        mx(machine, "docker", "rm", name)
        if made.returncode:
            emit("fault", where="marker", m=machine, error=made.stderr.strip()[:200])
    deadline = time.time() + 30
    want = {(machine, name, "destroy") for machine in MACHINES}
    while time.time() < deadline and not want <= MARKERS:
        time.sleep(0.2)
    emit("marker", tag=tag, seen=sorted(m for m, n, a in want & MARKERS),
         alive=sorted(m for m, p in STREAMS.items() if p.poll() is None))
    return want <= MARKERS


def snapshot(when, record=True):
    """Every workload container of every machine: ID, pod, state and start time."""
    rows = []

    def one(machine):
        listed = mx(machine, "docker", "ps", "-aq", "--no-trunc", "--filter", "label=nca.alloc")
        ids = listed.stdout.split()
        if listed.returncode:
            emit("fault", where="snapshot", m=machine, error=listed.stderr.strip()[:200])
        if not ids:
            return
        seen = mx(machine, "docker", "inspect", "-f",
                  '{{.Id}} {{index .Config.Labels "nca.alloc"}} {{.State.Status}} {{.State.StartedAt}}', *ids)
        for line in seen.stdout.splitlines():
            cid, alloc, state, started = line.split()
            rows.append([machine, cid[:16], alloc, state, started])

    parallel([lambda m=m: one(m) for m in MACHINES])
    if record:
        emit("snap", when=when, rows=sorted(rows))
    return rows


def epoch(started):
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", started.replace("Z", "+00:00"))).timestamp()


def pods(app):
    listed = api("pods", lambda: cluster().apps.pods(app))
    return sorted([p.id, p.slot, p.ready, p.state, p.message, str(p.machine_id or "")[-2:], p.generation]
                  for p in listed)


def poll(app, period, stop, phase):
    last = None
    start, tick = time.time(), 0
    while not stop.is_set():
        asked = time.time()
        try:
            rows = pods(app)
            if rows == last:
                emit("p", a=app, at=round(asked, 3), ph=phase, same=1)
            else:
                emit("p", a=app, at=round(asked, 3), ph=phase, pods=rows)
                last = rows
        except Exception as error:  # counted by the analysis
            emit("error", a=app, where="poll", error=f"{type(error).__name__}: {error}")
        tick += 1
        delay = start + tick * period - time.time()
        if delay > 0:
            stop.wait(delay)
        else:
            tick = int((time.time() - start) / period)


def watch():
    try:
        for event in cluster().watch(cursor=0):
            emit("ev", type=event.type, cursor=event.cursor, at=event.timestamp.timestamp(),
                 app=event.app_id, data=event.data)
    except Exception as error:
        emit("error", where="watch", error=f"{type(error).__name__}: {error}")


def sample_load(stop):
    while not stop.is_set():
        emit("load", load=load())
        stop.wait(5)


def flag(app, slot, container, action, name="fail-live"):
    """Switches one pod's fault on (`touch`) or off (`rm -f`)."""
    machine, cid = container
    command = ["touch"] if action == "on" else ["rm", "-f"]
    sent = time.time()
    done = mx(machine, "docker", "exec", cid, *command, f"/tmp/{name}")
    emit("flag", a=app, slot=slot, cid=cid, action=action, flag=name, sent=round(sent, 3),
         returned=round(time.time(), 3), ok=done.returncode == 0, error=done.stderr.strip()[:160])


def at(moment):
    time.sleep(max(0.0, moment - time.time()))


def declaration(name, scale, **extra):
    fields = dict(image=IMAGE, scale=scale, reserved_cpu=0.02, max_cpu=0.5, reserved_memory="16Mi",
                  max_memory="64Mi", health="/cgi-bin/health")
    fields.update(extra)
    return App(name, **fields)


def main():
    emit("start", mode=MODE, image=IMAGE, seeds={s: draw(s) for s in SEEDS}, b_slot=B_SLOT,
         fail_a=FAIL_A, grace_age=GRACE_AGE, batch=BATCH, load=load())
    for machine in MACHINES:
        threading.Thread(target=stream, args=(machine,), daemon=True).start()
    time.sleep(3)
    marked = marker("begin")

    apps, scale = [], {}
    if "a" in CASES:
        apps.append(declaration("a", 3))
        scale["a"] = 3
    if "atcp" in CASES:
        apps.append(declaration("atcp", 3, health=None, env={"MODE": "tcp"}))
        scale["atcp"] = 3
    if "b" in CASES:
        apps.append(declaration("b", 3))
        scale["b"] = 3
    if "d" in CASES:
        apps.append(declaration("d", 1))
        scale["d"] = 1
    for seed in SEEDS:
        apps.append(declaration(f"c{seed:02d}", draw(seed)[0]))
        scale[f"c{seed:02d}"] = draw(seed)[0]

    say(f"deploy {len(apps)} apps, {sum(scale.values())} pods; marker stream seen {marked}")
    deployment = api("deploy", lambda: cluster().deploy(*apps))
    emit("deploy", id=deployment.id, apps=scale)
    deployment.wait_ready(timeout="10m")
    say("deployment ready")

    # Every pod ready, one container each, and every container older than GRACE_AGE.
    deadline = time.time() + 600
    while True:
        rows = snapshot("wait", record=False)
        listed = {app: pods(app) for app in scale}
        ready = all(len(listed[a]) == scale[a] and all(p[2] for p in listed[a]) for a in scale)
        by_alloc = {r[2]: r for r in rows if r[3] == "running"}
        # A container's `nca.alloc` label names its app and slot.
        mapped = all(f"{a}/main/{p[1]}" in by_alloc for a in scale for p in listed[a])
        if ready and mapped and len(rows) == sum(scale.values()):
            break
        if time.time() > deadline:
            raise SystemExit(f"pods not ready and mapped: ready {ready}, mapped {mapped}, containers {len(rows)}")
        time.sleep(3)
    youngest = max(epoch(r[4]) for r in rows)
    # app -> slot -> (machine, container)
    where = {a: {p[1]: tuple(by_alloc[f"{a}/main/{p[1]}"][:2]) for p in listed[a]} for a in scale}
    emit("pods", where=where, ids={a: {p[1]: p[0] for p in listed[a]} for a in scale})
    status = mx("m1", "nca", "--json", "cluster", "status")
    emit("cluster", status=json.loads(status.stdout))
    say(f"all pods ready and mapped; waiting until the youngest container is {GRACE_AGE} s old")
    at(youngest + GRACE_AGE)

    lock = None
    if MODE == "product":
        lock = open(os.path.expanduser("~/nca123/locks/timed.lock"), "a")
        asked = time.time()
        say("waiting for the timed lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        emit("lock", waited=round(time.time() - asked, 1), load=load())
        say(f"lock held after {time.time() - asked:.0f} s")
    if MODE != "shake":
        limit = 8 if MODE == "product" else 12
        asked = time.time()
        while float(load().split()[0]) >= limit and time.time() - asked < 1800:
            time.sleep(30)
        emit("quiet", limit=limit, waited=round(time.time() - asked, 1), load=load())
        say(f"load wait {time.time() - asked:.0f} s")

    threading.Thread(target=watch, daemon=True).start()
    forever = threading.Event()
    threading.Thread(target=sample_load, args=(forever,), daemon=True).start()

    main_apps = [a for a in ("a", "atcp", "b", "d") if a in scale]
    stop_main = threading.Event()
    pollers = [threading.Thread(target=poll, args=(a, 0.5, stop_main, "main")) for a in main_apps]
    for poller in pollers:
        poller.start()
    snapshot("baseline")
    time.sleep(10)

    stop_snaps = threading.Event()

    def snaps():
        while not stop_snaps.wait(10):
            snapshot("during")

    snapper = threading.Thread(target=snaps)
    snapper.start()

    t0 = time.time() + 1
    emit("t0", at=round(t0, 3), load=load())
    say("t0: faults on for a, atcp, b, d")

    def inject_main():
        at(t0)
        jobs = []
        for app, name in (("a", "fail-live"), ("atcp", "closed")):
            if app in scale:
                jobs += [lambda a=app, s=s, c=c, n=name: flag(a, s, c, "on", n) for s, c in where[app].items()]
        if "b" in scale:
            jobs.append(lambda: flag("b", B_SLOT, where["b"][B_SLOT], "on"))
        if "d" in scale:
            jobs.append(lambda: flag("d", 0, where["d"][0], "on"))
        parallel(jobs)
        cleared_from = time.time() + FAIL_A
        at(cleared_from)
        emit("clear_a", at=round(time.time(), 3), load=load())
        say("faults off for a, atcp")
        jobs = []
        for app, name in (("a", "fail-live"), ("atcp", "closed")):
            if app in scale:
                jobs += [lambda a=app, s=s, c=c, n=name: flag(a, s, c, "off", n) for s, c in where[app].items()]
        parallel(jobs)

    def run_batch(number, seeds):
        begin = t0 + 2 + number * BATCH
        at(begin - 4)
        stop = threading.Event()
        polls = [threading.Thread(target=poll, args=(f"c{s:02d}", 0.5, stop, f"batch{number}")) for s in seeds]
        for poller in polls:
            poller.start()
        at(begin)
        say(f"batch {number + 1}: seeds {seeds}")
        jobs = []
        for seed in seeds:
            app = f"c{seed:02d}"
            _, members, offsets = draw(seed)
            emit("seed", seed=seed, a=app, begin=round(begin, 3), members=members, offsets=offsets, load=load())

            def one(app=app, slot=None, offset=0.0):
                at(begin + offset)
                flag(app, slot, where[app][slot], "on")

            jobs += [lambda app=app, s=s, o=o: one(app, s, o) for s, o in zip(members, offsets)]
        parallel(jobs)
        at(begin + BATCH - 5)
        emit("clear_batch", number=number, seeds=seeds, at=round(time.time(), 3), load=load())
        parallel([lambda a=f"c{seed:02d}", s=s: flag(a, s, where[a][s], "off")
                  for seed in seeds for s in draw(seed)[1]])
        at(begin + BATCH + 30)
        stop.set()
        for poller in polls:
            poller.join(30)

    workers = [threading.Thread(target=inject_main)]
    workers += [threading.Thread(target=run_batch, args=(i, seeds)) for i, seeds in enumerate(BATCHES)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    at(max(t0 + FAIL_A + 75, t0 + 2 + len(BATCHES) * BATCH + 45))

    stop_main.set()
    for poller in pollers:
        poller.join(30)
    stop_snaps.set()
    snapper.join(120)
    snapshot("end")
    emit("end_pods", pods={a: pods(a) for a in scale})
    whole = marker("end")
    forever.set()
    say(f"timed part over; end marker seen {whole}")
    if lock:
        emit("unlock", load=load())
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()

    # The containers' own account of their processes.
    for machine, cid in (c for slots in where.values() for c in slots.values()):
        logs = mx(machine, "docker", "logs", "-t", cid)
        emit("log", m=machine, cid=cid, lines=[line.split(" ", 1) for line in (logs.stdout + logs.stderr).splitlines()
                                               if re.search(r"proc |ready200|live503|live200|port ", line)])
    for machine in MACHINES:
        journal = mx(machine, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise",
                     "--since", f"@{int(t0) - 30}")
        with open(os.path.join(OUT_DIR, f"journal-{machine}.log"), "w") as file:
            file.writelines(line + "\n" for line in journal.stdout.splitlines()
                            if re.search(r"health|liveness|readiness|startup|WARN|ERROR|leader", line))
    emit("end", load=load())
    for process in STREAMS.values():
        process.kill()


if __name__ == "__main__":
    main()
