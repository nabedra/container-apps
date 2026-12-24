#!/usr/bin/env python3
"""VFAST-005: the measurement. check.py check|control OUT, against the cluster run.sh made with the shared
fixture. EXPECTED.md says what is measured and expected; this records it and prints RESULT lines."""
import gzip
import http.client
import json
import math
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from clients import Direct, app, deploy  # noqa: E402

PREFIX = os.environ["FIX_PREFIX"]
SUBNET = os.environ["FIX_SUBNET"]
INGRESS = f"{SUBNET}.11"
PY_IMAGE = f"{SUBNET}.29:5000/live/py:alpine"
MACHINES = ("m1", "m2", "m3")
BOUND_MS = 300.0
STEP = 0.010

MODE = sys.argv[1]
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)
LOG = (OUT / "run.log").open("w", buffering=1)


def say(text):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())} {text}"
    print(line, flush=True)
    LOG.write(line + "\n")


def result(text):
    print(f"RESULT {text}", flush=True)
    LOG.write(f"RESULT {text}\n")


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True, check=True).stdout.strip()


def on(machine, *args, check=True):
    return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *args], capture_output=True, text=True,
                          timeout=120, check=check)


def containers(machine, app_id):
    """[(container id, instance, nca.ip)] of every container, running or not, of the app on the machine."""
    out = on(machine, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
             '{{.ID}}|{{.Label "nca.alloc"}}|{{.Label "nca.ip"}}').stdout.split()
    rows = [tuple(line.split("|")) for line in out]
    return [row for row in rows if row[1].split("/")[0] == app_id]


def rank(values, p):
    ordered = sorted(values)
    return ordered[math.ceil(p * len(ordered)) - 1]


def stats(values):
    return {"n": len(values), "min": round(min(values), 1), "p50": round(rank(values, 0.50), 1),
            "p95": round(rank(values, 0.95), 1), "max": round(max(values), 1)}


def wait_load(part):
    start = time.monotonic()
    while os.getloadavg()[0] >= 8 and time.monotonic() - start < 600:
        say(f"waiting for load below 8: {uptime()}")
        time.sleep(15)
    result(f"{part} start: {uptime()} (waited {time.monotonic() - start:.0f} s for load below 8)")


class Watch:
    """The event stream of m1 (`?follow=true`), every event with the time its line arrived."""

    def __init__(self, direct):
        self.direct, self.events, self.cursor = direct, [], None
        self.changed = threading.Condition()
        self.opened = threading.Event()
        self.breaks = 0
        self.file = (OUT / "events.jsonl").open("w", buffering=1)
        threading.Thread(target=self.run, daemon=True).start()
        if not self.opened.wait(30):
            raise RuntimeError("the event watch did not open")

    def run(self):
        while True:
            connection = http.client.HTTPSConnection(INGRESS, 7400, context=self.direct.key.tls_context())
            try:
                path = "/v3/events?follow=true" + ("" if self.cursor is None else f"&cursor={self.cursor}")
                connection.request("GET", path, headers={"Authorization": "Bearer " + self.direct.key.bearer(),
                                                         "X-NCA-API-Version": "3"})
                response = connection.getresponse()
                if response.status != 200:
                    raise RuntimeError(f"watch: {response.status} {response.read()[:200]!r}")
                header = response.getheader("x-nca-event-cursor")
                if self.cursor is None and header:
                    self.cursor = int(header)
                self.opened.set()
                while True:
                    line = response.readline()
                    mono, wall = time.monotonic_ns(), time.time_ns()
                    if not line:
                        break
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if "type" not in event:
                        say(f"watch line that is no event: {line[:300]!r}")
                        continue
                    self.cursor = event.get("cursor", event.get("id"))
                    event["arrived_mono_ns"], event["arrived_wall_ns"] = mono, wall
                    self.file.write(json.dumps(event) + "\n")
                    with self.changed:
                        self.events.append(event)
                        self.changed.notify_all()
            except Exception as error:  # reconnect from the last cursor; counted and reported
                say(f"watch broke: {type(error).__name__}: {error}")
            finally:
                connection.close()
            self.breaks += 1
            time.sleep(0.2)

    def mark(self):
        with self.changed:
            return len(self.events)

    def wait(self, mark, kind, app_id, timeout):
        end = time.monotonic() + timeout
        with self.changed:
            while True:
                for event in self.events[mark:]:
                    if event["type"] == kind and event.get("app_id") == app_id:
                        return event
                mark = len(self.events)
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.changed.wait(left)

    def since(self, mark, app_id):
        with self.changed:
            return [e for e in self.events[mark:] if e.get("app_id") == app_id]


def ask(host, path, timeout=5):
    connection = http.client.HTTPConnection(INGRESS, 80, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Host": host, "Connection": "close"})
        response = connection.getresponse()
        return response.status, response.read()[:40].decode("utf-8", "replace")
    except Exception as error:
        return None, type(error).__name__
    finally:
        connection.close()


class Loop:
    """A request every 10 ms until `stop` is set, none waiting for another."""

    def __init__(self, pool, host, path, stop_at_200=False, limit=60.0):
        self.rows, self.stop = [], threading.Event()
        self.pool, self.host, self.path, self.stop_at_200, self.limit = pool, host, path, stop_at_200, limit
        self.futures = []
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def one(self, n):
        path = self.path.format(n=n)
        sent_mono, sent_wall = time.monotonic_ns(), time.time_ns()
        status, body = ask(self.host, path)
        self.rows.append({"n": n, "sent_mono_ns": sent_mono, "sent_wall_ns": sent_wall,
                          "done_mono_ns": time.monotonic_ns(), "done_wall_ns": time.time_ns(),
                          "status": status, "body": body})
        if self.stop_at_200 and status == 200:
            self.stop.set()

    def run(self):
        start = next_at = time.monotonic()
        n = 0
        while not self.stop.is_set() and next_at - start < self.limit:
            self.futures.append(self.pool.submit(self.one, n))
            n += 1
            next_at += STEP
            self.stop.wait(max(0.0, next_at - time.monotonic()))

    def end(self):
        self.stop.set()
        self.thread.join()
        for future in self.futures:
            future.result()
        return sorted(self.rows, key=lambda row: row["n"])


def cluster_facts(direct):
    status = direct.json("GET", "/v3/cluster/status")
    listed = direct.json("GET", "/v3/machines")["items"]
    names = {m["id"]: "m%d" % (int(m["address"].rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10) for m in listed}
    rows = sorted(({"name": names[m["id"]], "role": m.get("role"), "raft_role": m.get("raft_role"),
                    "ingress": m.get("ingress"), "state": m.get("state"), "labels": m.get("labels"),
                    "version": m.get("daemon_version")} for m in listed), key=lambda r: r["name"])
    facts = {"leader": names.get(status.get("leader_id")), "machines": rows,
             "proxy_containers": {m: on(m, "docker", "ps", "--filter", "name=nca-caddy", "--format",
                                        "{{.Names}}").stdout.split() for m in MACHINES},
             "forward_policy": {m: on(m, "iptables", "-S", "FORWARD").stdout.split("\n")[0] for m in MACHINES}}
    return names, facts


def settle(watch, direct):
    """Every machine active, three voters."""
    end = time.monotonic() + 180
    while time.monotonic() < end:
        listed = direct.json("GET", "/v3/machines")["items"]
        status = direct.json("GET", "/v3/cluster/status")
        if len(listed) == 3 and all(m["state"] == "active" for m in listed) and len(status["voter_ids"]) == 3:
            return
        time.sleep(1)
    raise RuntimeError("the cluster did not form")


def part1(watch, direct, names, pool):
    wait_load("part 1")
    samples = []
    for index in range(1, 41):
        name = f"vf1-{index:02d}"
        host = f"{name}.vf.test"
        sample = {"index": index, "app": name, "load": os.getloadavg()[0]}
        mark = watch.mark()
        called = time.monotonic_ns()
        answer = direct.request("POST", "/v3/deploy", deploy(app(name, scale=1, domain=host, stamp=name,
                                                                max_cpu=1, requires={"pods": "yes"})))
        sample["deploy_status"] = answer["status"]
        if answer["status"] >= 300:
            raise RuntimeError(f"deploy {name}: {answer['status']} {answer['body'][:300]}")
        ready = watch.wait(mark, "pod.ready", name, 30)
        if ready is None:
            sample["failed"] = "no pod.ready within 30 s"
        else:
            t0 = ready["arrived_mono_ns"]
            sample["call_to_ready_ms"] = (t0 - called) / 1e6
            sample["machine"] = names.get(ready.get("machine_id") or ready["data"].get("machine_id"))
            loop = Loop(pool, host, "/", stop_at_200=True, limit=10.0)
            loop.thread.join()
            rows = loop.end()
            good = [r for r in rows if r["status"] == 200]
            sample["requests"] = [[r["n"], round((r["sent_mono_ns"] - t0) / 1e6, 2),
                                   round((r["done_mono_ns"] - t0) / 1e6, 2), r["status"], r["body"].strip()]
                                  for r in rows]
            if not good:
                sample["failed"] = "no 200 within 10 s"
            else:
                first = min(good, key=lambda r: r["done_mono_ns"])
                sample["ready_to_200_ms"] = (first["done_mono_ns"] - t0) / 1e6
                sample["body_ok"] = first["body"].strip() == f"ok {name}"
                before = {}
                for r in rows:
                    if r["done_mono_ns"] < first["done_mono_ns"] and r["status"] != 200:
                        before[str(r["status"] or r["body"])] = before.get(str(r["status"] or r["body"]), 0) + 1
                sample["other_answers_before"] = before
        direct.json("DELETE", f"/v3/apps/{name}")
        end = time.monotonic() + 60
        while any(containers(m, name) for m in MACHINES):
            if time.monotonic() > end:
                raise RuntimeError(f"containers of {name} still there after 60 s")
            time.sleep(0.2)
        samples.append(sample)
        say(f"part 1 #{index:02d} on {sample.get('machine')}: call->ready {sample.get('call_to_ready_ms', -1):.0f} ms, "
            f"ready->200 {sample.get('ready_to_200_ms', -1):.1f} ms, before: {sample.get('other_answers_before')} "
            f"{sample.get('failed', '')}")
    with gzip.open(OUT / "part1.json.gz", "wt") as file:
        json.dump(samples, file)
    values = [s.get("ready_to_200_ms", float("inf")) for s in samples]
    finite = [v for v in values if v != float("inf")]
    summary = stats(values) if len(finite) == len(values) else {
        "n": len(values), "failed": len(values) - len(finite), "of_the_others": stats(finite) if finite else None,
        "p95_with_failed_as_infinite": rank(values, 0.95)}
    machines = {}
    for s in samples:
        machines[s.get("machine")] = machines.get(s.get("machine"), 0) + 1
    others = {}
    for s in samples:
        for key, count in s.get("other_answers_before", {}).items():
            others[key] = others.get(key, 0) + count
    result(f"part 1 ready->first 200, ms: {json.dumps(summary)}")
    result(f"part 1 p95 {rank(values, 0.95):.1f} ms, bound {BOUND_MS:.0f} ms; over the bound: "
           f"{sum(v > BOUND_MS for v in values)} of {len(values)}; with no 200: {len(values) - len(finite)}")
    result(f"part 1 pods per machine: {json.dumps(machines)}; right body: "
           f"{sum(bool(s.get('body_ok')) for s in samples)} of {len(samples)}; answers other than 200 before the "
           f"first 200: {json.dumps(others)}")
    calls = [s["call_to_ready_ms"] for s in samples if "call_to_ready_ms" in s]
    result(f"part 1 deploy call->pod.ready, ms (not judged): {json.dumps(stats(calls))}")
    result(f"part 1 end: {uptime()}")


def part2(watch, direct, names, pool):
    wait_load("part 2")
    code = (HERE / "pod.py").read_text()
    host = "vf2.vf.test"
    mark = watch.mark()
    direct.json("POST", "/v3/deploy", deploy(app("vf2", scale=2, domain=host, image=PY_IMAGE,
                                                 command=["python", "-c", code], health="/health", max_cpu=1,
                                                 reserved_memory="64Mi", max_memory="128Mi",
                                                 requires={"pods": "yes"})))
    if watch.wait(mark, "app.ready", "vf2", 90) is None:
        raise RuntimeError("vf2 did not become ready")
    pods = sorted(((m, row[0], row[1], row[2]) for m in MACHINES for row in containers(m, "vf2")),
                  key=lambda p: p[2])
    if len(pods) != 2:
        raise RuntimeError(f"vf2 has {len(pods)} containers: {pods}")
    started = {cid: on(m, "docker", "inspect", "-f", "{{.State.StartedAt}} {{.RestartCount}}", cid).stdout.strip()
               for m, cid, _, _ in pods}
    say(f"vf2 pods (machine, container, instance, address): {pods}")
    time.sleep(5)
    reps = []
    for k in range(1, 21):
        machine, cid, instance, _ = pods[(k - 1) % 2]
        rep = {"rep": k, "machine": machine, "instance": instance, "load": os.getloadavg()[0]}
        mark = watch.mark()
        loop = Loop(pool, host, f"/r?rep={k}&n={{n}}", limit=90.0)
        time.sleep(2.0)
        rep["touch_start_wall_ns"] = time.time_ns()
        on(machine, "docker", "exec", cid, "touch", "/tmp/unready")
        rep["touch_end_wall_ns"] = time.time_ns()
        degraded = watch.wait(mark, "app.degraded", "vf2", 40)
        if degraded is not None:
            rep["te_wall_ns"] = degraded["arrived_wall_ns"]
            rep["event"] = degraded["data"]
            time.sleep(5.0)
        rows = loop.end()
        rep["answers"] = {}
        for r in rows:
            key = str(r["status"] or r["body"])
            rep["answers"][key] = rep["answers"].get(key, 0) + 1
        rep["client"] = {r["n"]: (r["sent_wall_ns"], r["done_wall_ns"], r["status"]) for r in rows}
        rep["events"] = [(e["type"], e["arrived_wall_ns"]) for e in watch.since(mark, "vf2")]
        mark = watch.mark()
        on(machine, "docker", "exec", cid, "rm", "/tmp/unready")
        # app.ready comes only after an app.degraded.
        back = watch.wait(mark, "app.ready", "vf2", 40 if degraded else 15)
        time.sleep(3.0)
        reps.append(rep)
        if degraded is not None and back is None:
            say(f"part 2: no app.ready 40 s after repetition {k}; the part stops here")
            break
        say(f"part 2 #{k:02d} failing {instance} on {machine}: app.degraded "
            f"{'%.1f s after touch' % ((rep['te_wall_ns'] - rep['touch_end_wall_ns']) / 1e9) if degraded else 'MISSING'},"
            f" answers {rep['answers']}")

    # what the pods received
    received, probes, unchanged = {}, {}, {}
    for machine, cid, instance, _ in pods:
        log = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "docker", "logs", cid],
                             capture_output=True, text=True, timeout=300, check=True)
        lines = log.stdout.split("\n")
        with gzip.open(OUT / f"pod-{instance.replace('/', '-')}.log.gz", "wt") as file:
            file.write(log.stdout + log.stderr)
        received[instance], probes[instance] = [], []
        for line in lines:
            parts = line.split()
            if len(parts) == 3 and parts[0] == "R":
                query = dict(item.split("=") for item in parts[2].split("?", 1)[1].split("&"))
                received[instance].append((int(parts[1]), int(query["rep"]), int(query["n"])))
            elif len(parts) == 3 and parts[0] == "H":
                probes[instance].append((int(parts[1]), int(parts[2])))
        now = on(machine, "docker", "inspect", "-f", "{{.State.StartedAt}} {{.RestartCount}}", cid).stdout.strip()
        unchanged[instance] = now == started[cid]
    values, clock_bad, clock_seen, late_requests, other = [], 0, 0, 0, {}
    for rep in reps:
        client = rep["client"]
        for instance, rows in received.items():
            for at, k, n in rows:
                if k == rep["rep"] and n in client:
                    clock_seen += 1
                    clock_bad += not (client[n][0] <= at <= client[n][1])
        mine = sorted(at for at, k, _ in received[rep["instance"]] if k == rep["rep"])
        rep["received_in_2s_before_touch"] = sum(
            rep["touch_start_wall_ns"] - 2_000_000_000 <= at < rep["touch_start_wall_ns"] for at in mine)
        rep["other_pod_received"] = sum(1 for i, rows in received.items() if i != rep["instance"]
                                        for _, k, _ in rows if k == rep["rep"])
        for key, count in rep["answers"].items():
            if key != "200":
                other[key] = other.get(key, 0) + count
        failing = [at for at, status in probes[rep["instance"]]
                   if rep["touch_start_wall_ns"] <= at and status == 503]
        if "te_wall_ns" not in rep or not rep["received_in_2s_before_touch"]:
            values.append(float("inf"))
            continue
        te = rep["te_wall_ns"]
        rep["last_received_after_event_ms"] = (mine[-1] - te) / 1e6
        rep["received_later_than_300ms"] = sum(at > te + 300_000_000 for at in mine)
        late_requests += rep["received_later_than_300ms"]
        if len(failing) >= 3:
            rep["third_failing_probe_to_event_ms"] = (te - failing[2]) / 1e6
        values.append(rep["last_received_after_event_ms"])
    values += [float("inf")] * (20 - len(values))
    with gzip.open(OUT / "part2.json.gz", "wt") as file:
        json.dump(reps, file)
    for rep in reps:
        say(f"part 2 #{rep['rep']:02d} {rep['instance']}: last request at the failing pod "
            f"{rep.get('last_received_after_event_ms', float('nan')):+.1f} ms from app.degraded; third failing probe "
            f"{rep.get('third_failing_probe_to_event_ms', float('nan')):.1f} ms before it; received 2 s before touch "
            f"{rep['received_in_2s_before_touch']}")
    finite = [v for v in values if v != float("inf")]
    if len(finite) == len(values):
        result(f"part 2 last request at the failing pod after app.degraded, ms: {json.dumps(stats(values))}")
    else:
        result(f"part 2: {len(values) - len(finite)} repetitions without a value; the others, ms: "
               f"{json.dumps(stats(finite)) if finite else None}")
    result(f"part 2 at most {BOUND_MS:.0f} ms in {sum(v <= BOUND_MS for v in values)} of {len(values)} "
           f"(19 needed); requests the failing pods received later than that: {late_requests}")
    lags = [r["third_failing_probe_to_event_ms"] for r in reps if "third_failing_probe_to_event_ms" in r]
    if lags:
        result(f"part 2 third failing readiness probe -> app.degraded, ms (not judged): {json.dumps(stats(lags))}")
    result(f"part 2 answers other than 200: {json.dumps(other)}; pods never restarted: {json.dumps(unchanged)}")
    result(f"part 2 clock check: {clock_seen - clock_bad} of {clock_seen} receipts lie between send and read")
    result(f"part 2 end: {uptime()}")


def main():
    direct = Direct.from_env()
    watch = Watch(direct)
    settle(watch, direct)
    names, facts = cluster_facts(direct)
    (OUT / "cluster.json").write_text(json.dumps(facts, indent=1))
    result(f"cluster: {json.dumps(facts)}")
    with ThreadPoolExecutor(max_workers=256) as pool:
        part1(watch, direct, names, pool)
        if MODE == "check":
            part2(watch, direct, names, pool)
    _, facts = cluster_facts(direct)
    (OUT / "cluster-end.json").write_text(json.dumps(facts, indent=1))
    result(f"cluster at the end: leader {facts['leader']}, forward policy {json.dumps(facts['forward_policy'])}, "
           f"watch breaks {watch.breaks}")


main()
