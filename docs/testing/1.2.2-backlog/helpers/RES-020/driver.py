#!/usr/bin/env python3
"""RES-020 driver. Runs in the client container (the SDK under test on PYTHONPATH).

    driver.py SUBNET SEED DEPLOYS BURST_S DOWN_S SNAP_AT_S OBSERVE_S

Prints one `MARK {json}` line per step; the host script acts on some of them. Writes into /tmp/r020/out:
events.jsonl (the log as followed by cursor), recv-up.jsonl, recv-down.jsonl, before-mN.jsonl and end-mN.jsonl
(the whole log as each controller answers it), driver.json. The API key is never printed or stored.
"""
import json
import os
import random
import secrets
import subprocess
import sys
import threading
import time

from nabedra_container_apps import App, Cluster, Secret, Webhook

sys.path.insert(0, "/tmp/r020")
from receiver_digest import digest  # noqa: E402

SUBNET, SEED, DEPLOYS = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
BURST_S, DOWN_S, SNAP_AT_S, OBSERVE_S = (float(x) for x in sys.argv[4:8])
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
OUT = "/tmp/r020/out"
CONTROLLERS = {"m1": 11, "m2": 12, "m3": 13}
APPS_PER_DEPLOY, SENDERS = 20, 3
PORTS = {"up": 9441, "down": 9442}
# every event type this workload, or the cluster by itself, can commit
TYPES = ["app.created", "app.updated", "app.ready", "app.degraded", "app.stopped", "app.deleted",
         "machine.joined", "machine.ready", "machine.suspected", "machine.lost", "machine.idle"]
RETRIES = []
LOCK = threading.Lock()


def now_ms():
    return time.time_ns() // 1_000_000


def mark(name, **kw):
    with LOCK:
        print("MARK " + json.dumps({"name": name, "t_ms": now_ms(), **kw}), flush=True)


def client(machine="m1"):
    return Cluster(f"https://{SUBNET}.{CONTROLLERS[machine]}:7400", api_key=KEY)


def retrying(what, call):
    """A `503` that names no leader means an election: send again for up to 30 s, and count it."""
    deadline = time.time() + 30
    while True:
        try:
            return call()
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status", None) != 503 or "leader" not in str(e).lower() or time.time() > deadline:
                raise
            with LOCK:
                RETRIES.append({"t_ms": now_ms(), "what": what, "error": str(e)[:200]})
            time.sleep(0.5)


def app(name, value):
    return App(name, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], env={"V": value}, scale=0)


def receiver(which):
    return subprocess.Popen([sys.executable, "/tmp/r020/receiver.py", str(PORTS[which]), f"{OUT}/recv-{which}.jsonl"])


def last_received(which):
    try:
        with open(f"{OUT}/recv-{which}.jsonl", "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 1000))
            lines = f.read().split(b"\n")
        return json.loads(lines[-2])
    except (OSError, IndexError, ValueError):
        return None


class Reader(threading.Thread):
    """Follows the event log by cursor, from its start, rotating over the controllers."""

    def __init__(self):
        super().__init__(daemon=True)
        self.head, self.first, self.stop, self.errors = 0, None, threading.Event(), []
        self.out = open(f"{OUT}/events.jsonl", "w", encoding="utf-8")

    def run(self):
        clients = [client(m) for m in CONTROLLERS]
        k = 0
        while True:
            stopping = self.stop.is_set()
            query = {"limit": "1000"}
            if self.head:
                query["cursor"] = str(self.head)
            try:
                page = clients[k % 3]._transport.request("GET", "/v3/events", query=query)
                items = page["items"]
            except Exception as e:  # noqa: BLE001
                self.errors.append({"t_ms": now_ms(), "cursor": self.head, "error": str(e)[:200]})
                items = []
            k += 1
            for event in items:
                self.out.write(json.dumps([event["id"], event["type"], event["timestamp"], digest(event)]) + "\n")
                self.head = event["id"]
                self.first = self.first or event["id"]
            self.out.flush()
            if stopping and len(items) < 1000:
                return
            if len(items) < 1000:
                time.sleep(0.5)


def read_whole(prefix):
    result = {}
    for machine in CONTROLLERS:
        started = now_ms()
        with client(machine) as c:
            items = retrying("events", lambda: c._transport.paginate("/v3/events", query={"limit": "1000"}))
        with open(f"{OUT}/{prefix}-{machine}.jsonl", "w", encoding="utf-8") as f:
            for event in items:
                f.write(json.dumps([event["id"], event["type"], event["timestamp"], digest(event)]) + "\n")
        result[machine] = {"started_ms": started, "ended_ms": now_ms(), "count": len(items),
                           "first": items[0]["id"] if items else None, "last": items[-1]["id"] if items else None}
    return result


def main():
    os.makedirs(OUT, exist_ok=True)
    rng = random.Random(SEED)
    names = [f"res020-a{i:02d}" for i in range(APPS_PER_DEPLOY * SENDERS)]
    groups = [names[i * APPS_PER_DEPLOY:(i + 1) * APPS_PER_DEPLOY] for i in range(SENDERS)]
    plan = [(rng.choice(list(CONTROLLERS)), f"{SEED}-{k}-{rng.randrange(10**9)}") for k in range(DEPLOYS)]

    receivers = {w: receiver(w) for w in PORTS}
    time.sleep(1.0)
    with client() as c:
        status = c.status()
        mark("status", leader_id=status.leader_id, voters=len(status.voter_ids))
        c.secrets.set("res020-key", secrets.token_hex(16))
        retrying("deploy", lambda: c.deploy(*[app(n, "0") for n in names], app("res020-tick", "0")))
        retrying("deploy", lambda: c.deploy(*[
            Webhook(f"res020-{w}", url=f"https://{SUBNET}.30:{p}/hook", events=TYPES, secret=Secret("res020-key"))
            for w, p in PORTS.items()]))
    reader = Reader()
    reader.start()

    ticks = [0]
    tick_client = client("m2")

    def tick():
        ticks[0] += 1
        retrying("tick", lambda: tick_client.deploy(app("res020-tick", str(ticks[0]))))

    for _ in range(3):
        tick()
        time.sleep(0.5)
    deadline = time.time() + 30
    while True:
        got = [last_received(w) for w in PORTS]
        if all(g and g[1] == reader.head and g[2] == "app.updated" for g in got):
            break
        if time.time() > deadline:
            raise SystemExit(f"warm-up: the receivers do not have event {reader.head}: {got}")
        time.sleep(0.2)
    mark("warm", head=reader.head)

    receivers["down"].kill()
    receivers["down"].wait()
    t_down = time.time()
    mark("down", head=reader.head)
    time.sleep(0.5)

    answers = []
    start = time.time()
    mark("burst_start", deploys=DEPLOYS, apps_per_deploy=APPS_PER_DEPLOY)

    def sender(j):
        clients = {m: client(m) for m in CONTROLLERS}
        for k in range(j, DEPLOYS, SENDERS):
            wait = start + BURST_S * k / DEPLOYS - time.time()
            if wait > 0:
                time.sleep(wait)
            machine, value = plan[k]
            t0 = now_ms()
            retrying("burst", lambda: clients[machine].deploy(*[app(n, value) for n in groups[j]]))
            with LOCK:
                answers.append((k, machine, t0, now_ms()))

    threads = [threading.Thread(target=sender, args=(j,)) for j in range(SENDERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    burst_end_ms = now_ms()
    mark("burst_end", deploys_answered=len(answers), seconds=round(time.time() - start, 2))

    stop_tick = threading.Event()

    def trickle():
        due = time.time()
        while not stop_tick.is_set():
            tick()
            due += 1.0
            stop_tick.wait(max(0.0, due - time.time()))

    trickler = threading.Thread(target=trickle)
    trickler.start()

    def until(at):
        time.sleep(max(0.0, t_down + at - time.time()))

    # the first comparison of the three voters' logs: when `up` has its events (few commits), SNAP_AT_S at the latest
    time.sleep(5)
    while time.time() < t_down + SNAP_AT_S:
        got = last_received("up")
        if got and got[1] >= reader.head - 2:
            break
        time.sleep(0.5)
    mark("snap1", up_last=(last_received("up") or [None, None])[1], head=reader.head)
    until(DOWN_S - 7)
    before = read_whole("before")
    mark("before_read", answers=before)
    until(DOWN_S)
    head_at_return = reader.head
    receivers["down"] = receiver("down")
    mark("up", head=head_at_return, down_s=round(time.time() - t_down, 2))

    deadline = time.time() + 900
    while True:
        got = last_received("down")
        if got and got[1] > head_at_return and got[0] - got[3] < 1500:
            break
        if time.time() > deadline:
            mark("catch_up_timeout", last=got, head=reader.head)
            break
        time.sleep(0.2)
    mark("caught_up_seen", last=last_received("down"), head=reader.head)
    t_up_seen = time.time()
    time.sleep(20)
    mark("snap2")
    time.sleep(max(0.0, t_up_seen + OBSERVE_S - time.time()))
    stop_tick.set()
    trickler.join()
    mark("trickle_stop", ticks=ticks[0])
    time.sleep(3)
    reader.stop.set()
    reader.join()
    deadline = time.time() + 30
    while time.time() < deadline:
        got = [last_received(w) for w in PORTS]
        if all(g and g[1] >= reader.head for g in got):
            break
        time.sleep(0.2)
    end = read_whole("end")
    for p in receivers.values():
        p.kill()
    with open(f"{OUT}/driver.json", "w", encoding="utf-8") as f:
        json.dump({"seed": SEED, "deploys": DEPLOYS, "burst_s": BURST_S, "apps_per_deploy": APPS_PER_DEPLOY,
                   "answers": sorted(answers), "burst_end_ms": burst_end_ms, "ticks": ticks[0], "retries_503": RETRIES,
                   "reader_first": reader.first, "reader_head": reader.head, "reader_errors": reader.errors,
                   "types": TYPES, "end": end}, f)
    mark("end", head=reader.head, retries_503=len(RETRIES), reader_errors=len(reader.errors))


if __name__ == "__main__":
    main()
