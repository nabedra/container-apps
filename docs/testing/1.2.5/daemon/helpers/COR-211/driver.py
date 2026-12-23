#!/usr/bin/env python3
"""COR-211 driver. Runs on the Docker host, so that it can read each machine's Docker, and talks
to the three controllers with the SDK of the tree.

Usage: driver.py --prefix P --subnet 172.31.N --key-file F --registry R --mode full|shake|control
       --out polls.jsonl
Writes one JSON object per line; analyze.py judges it together with sampler.py's file.
"""

import argparse
import dataclasses
import json
import random
import subprocess
import threading
import time
import traceback

from nabedra_container_apps import App, Cluster, DeploymentError, UnavailableError

parser = argparse.ArgumentParser()
for name in ("prefix", "subnet", "key-file", "registry", "mode", "out"):
    parser.add_argument(f"--{name}", required=True)
ARGS = parser.parse_args()

NEVER = 100_000_000
MACHINES = ["m1", "m2", "m3"]
ENDPOINTS = {m: f"https://{ARGS.subnet}.1{m[1]}:7400" for m in MACHINES}
KEY = open(ARGS.key_file).read().strip()
OUT = open(ARGS.out, "w")
LOCK = threading.Lock()
LOCAL = threading.local()


def emit(kind, **fields):
    line = json.dumps({"k": kind, **fields}, separators=(",", ":"), default=str)
    with LOCK:
        OUT.write(line + "\n")
        OUT.flush()


def now():
    return round(time.time(), 4)


def load1():
    with open("/proc/loadavg") as file:
        return file.read().split()[0]


def client(machine):
    """One client per thread and controller."""
    clients = LOCAL.__dict__.setdefault("clients", {})
    if machine not in clients:
        clients[machine] = Cluster(ENDPOINTS[machine], api_key=KEY)
    return clients[machine]


def api(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except UnavailableError as error:
            if "leader" in str(error) and time.time() - start < 30:
                emit("retry", t=now(), what=what, error=str(error))
                time.sleep(1)
                continue
            raise


def app(name, ready_after=0, pods=1, tag="v1", version="1", image=None):
    return App(
        name, image=image or f"{ARGS.registry}/live/cor211:{tag}", scale=pods,
        env={"READY_AFTER": str(ready_after), "VERSION": version},
        reserved_cpu=0.02, max_cpu=0.5, reserved_memory="16Mi", max_memory="64Mi",
        port=8080, health="/cgi-bin/health",
    )


class Receipt:
    def __init__(self, tag, deployment, sent, answered, via, apps):
        self.tag, self.dep, self.sent, self.answered = tag, deployment, sent, answered
        self.apps = apps  # app id -> wanted pods
        self.state = None
        self.message = None
        self.ready_at = None
        self.failed_at = None

    def on(self, machine):
        return dataclasses.replace(self.dep, _transport=client(machine)._transport)


def deploy(tag, *specs, via="m1"):
    sent = now()
    deployment = api("deploy", lambda: client(via).deploy(*specs))
    answered = now()
    receipt = Receipt(tag, deployment, sent, answered, via, {s.id: s.scale for s in specs})
    emit("dep", tag=tag, id=deployment.id, sent=sent, answered=answered, via=via,
         action=deployment.action, apps=receipt.apps, load=load1())
    return receipt


def poll(receipt, machine):
    sent = now()
    try:
        status = api("status", lambda: receipt.on(machine).status())
    except Exception as error:
        emit("error", t=now(), where="poll", tag=receipt.tag, error=f"{type(error).__name__}: {error}")
        return None
    got = now()
    fields = {
        "id": receipt.dep.id, "s": sent, "r": got, "st": status.state, "ep": machine,
        "g": {a.id: a.generation for a in status.apps},
    }
    if status.message != receipt.message:
        fields["msg"] = status.message
        receipt.message = status.message
    emit("p", **fields)
    receipt.state = status.state
    if status.state == "ready" and receipt.ready_at is None:
        receipt.ready_at = got
    if status.state == "failed" and receipt.failed_at is None:
        receipt.failed_at = got
    return status


class Poller(threading.Thread):
    """Polls every receipt in its list once each 100 ms, until `stop()`."""

    def __init__(self, receipts=(), machine=None, interval=0.1):
        super().__init__()
        self.receipts = list(receipts)
        self.machine = machine  # None: the three controllers in turn
        self.interval = interval
        self.done = threading.Event()
        self.start()

    def add(self, receipt):
        self.receipts.append(receipt)

    def stop(self):
        self.done.set()
        self.join()

    def run(self):
        due = time.time()
        turn = 0
        while not self.done.is_set():
            for receipt in list(self.receipts):
                machine = self.machine or getattr(receipt, "machine", None) or MACHINES[turn % 3]
                poll(receipt, machine)
                turn += 1
            due = max(due + self.interval, time.time())
            self.done.wait(max(0.0, due - time.time()))


class Waiter(threading.Thread):
    def __init__(self, name, receipt, machine="m2", timeout="5m", on_return=None):
        super().__init__()
        self.name_, self.receipt, self.machine, self.timeout = name, receipt, machine, timeout
        self.on_return = on_return
        self.result = None
        self.start()

    def run(self):
        start = now()
        try:
            status = self.receipt.on(self.machine).wait_ready(timeout=self.timeout)
            result, message = f"returned {status.state}", status.message
        except DeploymentError as error:
            result, message = f"DeploymentError {error.state}", str(error)
        except Exception as error:
            result, message = f"{type(error).__name__}", str(error)
        end = now()
        self.result = result
        if self.on_return:
            self.on_return()
        emit("wait", tag=self.receipt.tag, name=self.name_, id=self.receipt.dep.id, start=start, end=end,
             result=result, message=message, ep=self.machine, load=load1())


def waited(name, receipt, **options):
    waiter = Waiter(name, receipt, **options)
    waiter.join()
    return waiter.result


def inner(machine, *command):
    return subprocess.run(
        ["docker", "exec", f"{ARGS.prefix}-{machine}", "docker", *command],
        capture_output=True, text=True, timeout=60,
    )


def containers(app_id, all_states):
    """(machine, id, alloc, generation, state) of the app's containers on the three machines."""
    rows, lock = [], threading.Lock()
    shape = '{{.ID}}\t{{.Label "nca.alloc"}}\t{{.Label "nca.generation"}}\t{{.State}}'

    def one(machine):
        asked = ["ps", "--no-trunc", "--filter", "label=nca.alloc", "--format", shape]
        run = inner(machine, *asked, *(["-a"] if all_states else []))
        if run.returncode:
            emit("error", t=now(), where="docker ps", tag=app_id, error=run.stderr.strip()[:200])
        for line in run.stdout.splitlines():
            identity, alloc, generation, state = line.split("\t")
            if alloc.startswith(app_id + "/"):
                with lock:
                    rows.append([machine, identity[:16], alloc, int(generation), state])

    threads = [threading.Thread(target=one, args=(m,)) for m in MACHINES]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return sorted(rows)


def pods_of(app_id, machine="m1"):
    pods = api("pods", lambda: client(machine).apps.pods(app_id))
    return [[p.id, p.generation, p.image.rsplit("/", 1)[-1], p.state, p.ready] for p in pods]


def app_state(tag, app_id, machine="m1"):
    status = api("apps.status", lambda: client(machine).apps.status(app_id))
    emit("app", tag=tag, app=app_id, t=now(), state=status.state, generation=status.generation,
         ready_pods=status.ready_pods, running_pods=status.running_pods, stopped=status.stopped)
    return status


def cluster(label):
    status = api("cluster", lambda: client("m1").status())
    emit("cluster", label=label, t=now(), leader=str(status.leader_id)[-2:], load=load1())


# ---- the parts -------------------------------------------------------------------------------


def base(tag, spec):
    """v1 of an app, waited ready."""
    receipt = deploy(tag, spec)
    result = waited("v1", receipt, timeout="3m")
    if result != "returned ready":
        raise RuntimeError(f"{tag}: v1 did not become ready: {result}")
    return receipt


def part_b():
    for name, v3_after, held, serving in (
        ("b-held", NEVER, True, True), ("b-5s", 2, False, True), ("b-first", 2, False, False),
    ):
        if serving:  # b-first: v2 is the app's first deploy, so nothing older serves
            base(f"{name}:v1", app(name))
        v2 = deploy(f"{name}:v2", app(name, NEVER, version="2"))
        v2.machine = "m2"
        waiter = Waiter("v2 waiter", v2, machine="m2")
        poller = Poller([v2])
        time.sleep(8)
        emit("listing", tag=name, when="before v3", t=now(), rows=containers(name, False),
             waiting=waiter.is_alive())
        v3 = deploy(f"{name}:v3", app(name, v3_after, version="3"))
        poller.add(v3)
        waiter.join(30)
        if held:
            time.sleep(8)
        else:
            end = time.time() + 60
            while v3.ready_at is None and time.time() < end:
                time.sleep(0.2)
            time.sleep(3)
            waited("v3", v3, timeout="1m")
            waited("v2 again, after v3 is ready", v2, timeout="1m")
            time.sleep(2)
        poller.stop()
        waiter.join()
        api("remove", lambda: client("m1").apps.remove(name))


def part_a(seconds):
    base("a:v1", app("a", pods=3))
    v2 = deploy("a:v2", app("a", NEVER, pods=3, version="2"))
    # Only the full run waits for the 10-minute deadline.
    waiter = Waiter("v2 waiter", v2, machine="m2", timeout="15m" if ARGS.mode == "full" else "3m")
    short = Waiter("beside: 30 s waiter", v2, machine="m3", timeout="30s")
    poller = Poller([v2])
    time.sleep(min(60, seconds / 3))
    again = deploy("a:v2 again, unchanged", app("a", NEVER, pods=3, version="2"))
    second = Poller([again], machine="m3", interval=1.0)
    while time.time() < v2.sent + seconds:
        time.sleep(1)
    emit("listing", tag="a", when="end", t=now(), rows=containers("a", False))
    app_state("a:end", "a")
    poller.stop()
    second.stop()
    waiter.join()
    short.join()


def part_c():
    ready = base("c-ready:v1", app("c-ready", pods=2))
    ready.machine = "m2"
    rolling = deploy("c-rolling:v1", app("c-rolling", NEVER, pods=2))
    rolling.machine = "m3"
    waiter = Waiter("waiting while it is stopped", rolling, machine="m2")
    poller = Poller([ready, rolling])
    time.sleep(8)
    emit("listing", tag="c-rolling", when="before stop", t=now(), rows=containers("c-rolling", False),
         waiting=waiter.is_alive())
    for name in ("c-ready", "c-rolling"):
        sent = now()
        api("stop", lambda: client("m1").apps.stop(name))
        emit("stop", app=name, sent=sent, answered=now())
        app_state(f"{name}:just stopped", name)
    end = time.time() + 30
    while time.time() < end and (containers("c-ready", False) or containers("c-rolling", False)
                                 or pods_of("c-ready") or pods_of("c-rolling")):
        time.sleep(1)
    time.sleep(5)
    for name, receipt in (("c-ready", ready), ("c-rolling", rolling)):
        emit("listing", tag=name, when="after stop", t=now(), rows=containers(name, False),
             pods=pods_of(name))
        app_state(f"{name}:no pods", name)
        poll(receipt, "m1")
        waited("after the pods are gone", receipt, timeout="1m")
    poller.stop()
    waiter.join()


def part_d():
    batch = deploy(
        "d:batch", app("d-a", pods=2), app("d-b", pods=2, image=f"{ARGS.registry}/live/cor211:exit1"),
    )
    other = deploy("d:c", app("d-c", pods=2))
    batch.machine, other.machine = "m1", "m2"
    waiter = Waiter("batch waiter", batch, machine="m2", timeout="8m")
    other_waiter = Waiter("c waiter", other, machine="m3")
    poller = Poller([batch])
    second = Poller([other])
    end = time.time() + 420
    while time.time() < end and (batch.failed_at is None or time.time() < batch.failed_at + 30):
        time.sleep(1)
    for name in ("d-a", "d-b", "d-c"):
        app_state("d:end", name)
    emit("listing", tag="d-c", when="end", t=now(), rows=containers("d-c", False))
    poller.stop()
    second.stop()
    waiter.join()
    other_waiter.join()
    api("stop", lambda: client("m1").apps.stop("d-b"))


def part_f():
    base("f:v1", app("f", pods=3))
    v2 = deploy("f:v2", app("f", 20, pods=3, tag="v2", version="2"))
    at_return = {}

    def on_return():
        at_return["listed"] = now()
        rows = containers("f", True)
        at_return.update(done=now(), rows=rows, pods=pods_of("f", "m2"))
        at_return["pods_done"] = now()

    poller = Poller([v2])
    waiter = Waiter("v2 waiter", v2, machine="m2", timeout="10m", on_return=on_return)
    waiter.join()
    emit("return_listing", tag="f", **at_return)
    time.sleep(10)
    poller.stop()


def seed_run(seed):
    rng = random.Random(seed)
    name = f"e{seed:02d}"
    ops = ["deploy", "deploy", "deploy", "stop", "kill", "kill"]
    rng.shuffle(ops)
    # A stopped app stays stopped through later deploys: each seed starts it again somewhere later.
    ops.insert(rng.randint(ops.index("stop") + 1, len(ops)), "start")
    receipts = []
    poller = Poller()
    version = 0

    def new_version():
        nonlocal version
        version += 1
        after, via = rng.choice([0, 1, 3]), rng.choice(MACHINES)
        emit("op", seed=seed, op="deploy", t=now(), via=via, version=version, ready_after=after)
        receipt = deploy(f"{name}:v{version}", app(name, after, pods=2, version=str(version)), via=via)
        receipt.machine = rng.choice(MACHINES)
        receipts.append(receipt)
        poller.add(receipt)

    new_version()
    for op in ops:
        pause = rng.uniform(0.3, 18.0)
        time.sleep(pause)
        if op == "deploy":
            new_version()
        elif op in ("stop", "start"):
            via = rng.choice(MACHINES)
            sent = now()
            api(op, lambda: getattr(client(via).apps, op)(name))
            emit("op", seed=seed, op=op, t=sent, answered=now(), via=via, pause=round(pause, 2))
        else:
            end = time.time() + 5
            running = containers(name, False)
            while not running and time.time() < end:
                time.sleep(0.3)
                running = containers(name, False)
            if not running:
                emit("op", seed=seed, op="kill", t=now(), skipped="no running container", pause=round(pause, 2))
                continue
            machine, identity, alloc, generation, _ = rng.choice(running)
            sent = now()
            run = inner(machine, "kill", identity)
            emit("op", seed=seed, op="kill", t=sent, answered=now(), machine=machine, id=identity,
                 alloc=alloc, generation=generation, ok=run.returncode == 0, pause=round(pause, 2))
    last = receipts[-1]
    end = time.time() + 60
    time.sleep(1.5)
    while time.time() < end and last.state not in ("ready", "failed", "stopped"):
        time.sleep(0.2)
    time.sleep(3)
    poller.stop()
    emit("seed_end", seed=seed, t=now(), ops=ops, receipts=len(receipts), last=last.state, load=load1())
    api("remove", lambda: client("m1").apps.remove(name))


def part_e(seeds, width):
    queue = list(seeds)
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                seed = queue.pop(0)
            run_part(f"e seed {seed}", seed_run, seed)

    threads = [threading.Thread(target=worker) for _ in range(width)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def run_part(label, call, *arguments):
    emit("part", label=label, at="start", t=now(), load=load1())
    try:
        call(*arguments)
    except Exception as error:
        emit("error", t=now(), where=label, error=f"{type(error).__name__}: {error}",
             trace=traceback.format_exc()[-1500:])
    emit("part", label=label, at="end", t=now(), load=load1())


def main():
    emit("meta", mode=ARGS.mode, t=now(), load=load1())
    cluster("start")
    run_part("b", part_b)
    cluster("after b")
    seconds = {"full": 665, "shake": 45, "control": 120}[ARGS.mode]
    a = threading.Thread(target=run_part, args=("a", part_a, seconds))
    a.start()
    if ARGS.mode != "control":
        others = [threading.Thread(target=run_part, args=(label, call))
                  for label, call in (("c", part_c), ("d", part_d), ("f", part_f))]
        for thread in others:
            thread.start()
        for thread in others:
            thread.join()
        cluster("after c, d, f")
        run_part("e", part_e, [1] if ARGS.mode == "shake" else range(1, 21), 4)
        cluster("after e")
    a.join()
    cluster("end")
    emit("meta", done=True, t=now(), load=load1())


main()
