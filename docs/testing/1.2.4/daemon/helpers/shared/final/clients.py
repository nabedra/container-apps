#!/usr/bin/env python3
"""Load clients and SDK helpers of the update checks. They record; they do not decide pass or fail.

Every client writes one JSON object per line to --out, each with `wall` (Unix seconds) and `mono`
(seconds, one clock for every process on this host), stops cleanly on SIGTERM or SIGINT and then
writes <out>.summary.json (also printed). Run through `cluster.sh load start` / `cluster.sh py`.

  requests  --url URL [--host NAME] [--rate 20] [--timeout 2]     a GET at a fixed rate
  deploy    --endpoint URL [--app rolling] [--apps 5] [--interval 5]  deploy a changed app, wait ready
  timeline  --endpoint URL [--endpoint URL...] [--events ...]     update status each second, events
  setup-app --endpoint URL [--app web] [--replicas 4] [--domain web.test]
  declare   --endpoint URL --source URL [--manual]                deploy Updates(...)
  status | start --endpoint URL                                   cluster.updates.status()/start()
  wait      --endpoint URL... --version V [--timeout 600]         exit 0 updated, 3 stopped, 4 late
  pods      --endpoint URL [--app web]                            one JSON line per pod
"""
import argparse
import concurrent.futures
import dataclasses
import datetime
import http.client
import json
import os
import signal
import sys
import threading
import time
import urllib.parse

STOP = threading.Event()


def jsonable(value):
    if isinstance(value, datetime.datetime):
        return round(value.timestamp(), 3)
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    return str(value)


class Log:
    def __init__(self, path):
        self.path = path
        self.file = open(path, "a") if path else sys.stdout
        self.lock = threading.Lock()

    def write(self, **entry):
        entry.setdefault("wall", round(time.time(), 3))
        entry.setdefault("mono", round(time.monotonic(), 3))
        line = json.dumps(entry, default=jsonable)
        with self.lock:
            self.file.write(line + "\n")
            self.file.flush()

    def summary(self, data):
        data = {"finished_wall": round(time.time(), 3), **data}
        text = json.dumps(data, default=jsonable, indent=1)
        if self.path:
            with open(self.path + ".summary.json", "w") as out:
                out.write(text + "\n")
        print(text, flush=True)


def error_text(error):
    text = f"{type(error).__name__}: {error}"
    code = getattr(error, "code", None)
    return text if not code else f"{text} [code {code}]"


def api_key(args):
    if args.key_file and os.path.exists(args.key_file):
        with open(args.key_file) as file:
            return file.read().strip()
    return os.environ["NCA_API_KEY"]


def client(args, endpoint, timeout="30s"):
    from nabedra_container_apps import Cluster
    return Cluster(endpoint, api_key=api_key(args), timeout=timeout)


def web_app(args, name, replicas, domain=None, stamp="1"):
    from nabedra_container_apps import App, Route
    return App(
        name, image=args.image or os.environ["NCA_FIXTURE_IMAGE"], port=8080, scale=replicas,
        command=["sh", "-c", 'echo "ok $STAMP" > /tmp/index.html; exec httpd -f -p 8080 -h /tmp'],
        env={"STAMP": stamp}, routes=[Route(domain, https=False)] if domain else None,
        reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s",
    )


# ── requests ────────────────────────────────────────────────────────────────────────────────────

def requests(args):
    log = Log(args.out)
    url = urllib.parse.urlsplit(args.url)
    host = args.host or url.netloc
    path = url.path or "/"
    lock = threading.Lock()
    total = {"sent": 0, "ok": 0, "failed": 0, "failures": {}, "max_ms": 0.0,
             "first_failure_wall": None, "last_failure_wall": None}
    ok_times, latencies = [], []

    def one(number, due):
        wall, begin = time.time(), time.monotonic()
        status, error = None, None
        connection = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=args.timeout)
        try:
            connection.request("GET", path, headers={"Host": host, "Connection": "close"})
            response = connection.getresponse()
            response.read()
            status = response.status
        except Exception as failure:  # every failure is a result of this request
            error = type(failure).__name__ + ": " + str(failure)[:200]
        finally:
            connection.close()
        elapsed = time.monotonic() - begin
        kind = None
        if error:
            kind = error.split(":")[0]
        elif status != 200:
            kind = f"status {status}"
        elif elapsed > args.timeout:
            kind = "over the timeout"
        log.write(n=number, wall=round(wall, 3), mono=round(begin, 3), ms=round(elapsed * 1000, 1),
                  status=status, error=error, ok=kind is None, late_ms=round((begin - due) * 1000, 1))
        with lock:
            total["sent"] += 1
            latencies.append(elapsed * 1000)
            total["max_ms"] = max(total["max_ms"], round(elapsed * 1000, 1))
            if kind is None:
                total["ok"] += 1
                ok_times.append(begin)
            else:
                total["failed"] += 1
                total["failures"][kind] = total["failures"].get(kind, 0) + 1
                total["first_failure_wall"] = total["first_failure_wall"] or round(wall, 3)
                total["last_failure_wall"] = round(wall, 3)

    started = time.time()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=int(args.rate * args.timeout * 4) + 10)
    zero, number = time.monotonic(), 0
    while not STOP.is_set():
        due = zero + number / args.rate
        if STOP.wait(max(0.0, due - time.monotonic())):
            break
        pool.submit(one, number, due)
        number += 1
        if args.duration and time.monotonic() - zero >= args.duration:
            break
    pool.shutdown(wait=True)
    ok_times.sort()
    latencies.sort()
    gap = max((b - a for a, b in zip(ok_times, ok_times[1:])), default=0.0)
    log.summary({"client": "requests", "url": args.url, "host": host, "rate": args.rate,
                 "started_wall": round(started, 3), **total,
                 "p99_ms": round(latencies[int(len(latencies) * 0.99)], 1) if latencies else None,
                 "longest_gap_between_successes_s": round(gap, 3)})


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────

def deploy(args):
    # One changed app per tick, rotating over --apps apps (app-0, app-1, ...). A rolling update holds
    # a new pod healthy for 10 s before the old one goes, so one app redeployed every 5 s would be
    # superseded before its rollout ends; with 5 apps each has 25 s. --apps 1 deploys the same app.
    from nabedra_container_apps import DeploymentError
    log = Log(args.out)
    endpoint = args.endpoint[0]
    local = threading.local()
    lines, lock = [], threading.Lock()
    run = int(time.time())

    def one(number):
        app = args.app if args.apps == 1 else f"{args.app}-{number % args.apps}"
        entry = {"n": number, "app": app, "endpoint": endpoint, "wall": round(time.time(), 3),
                 "mono": round(time.monotonic(), 3), "deploy_ok": False, "ready": False}
        begin = time.monotonic()
        deployment = None
        try:
            if not hasattr(local, "cluster"):
                local.cluster = client(args, endpoint)
            deployment = local.cluster.deploy(web_app(args, app, args.replicas, stamp=f"{run}-{number}"))
            entry.update(deploy_ok=True, action=deployment.action, deployment=deployment.id)
        except Exception as failure:
            entry["error"] = error_text(failure)
        entry["deploy_ms"] = round((time.monotonic() - begin) * 1000, 1)
        if deployment is not None:
            try:
                status = deployment.wait_ready(timeout=f"{args.ready_timeout}s")
                entry.update(ready=True, ready_state=status.state)
            except DeploymentError as failure:
                entry.update(ready_state=failure.state, ready_error=error_text(failure))
            except Exception as failure:
                entry.update(ready_state="unknown", ready_error=error_text(failure))
            entry["ready_ms"] = round((time.monotonic() - begin) * 1000, 1)
        log.write(**entry)
        with lock:
            lines.append(entry)

    started = time.time()
    threads, zero, number = [], time.monotonic(), 0
    while not STOP.is_set():
        if STOP.wait(max(0.0, zero + number * args.interval - time.monotonic())):
            break
        thread = threading.Thread(target=one, args=(number,), daemon=True)
        thread.start()
        threads.append(thread)
        number += 1
        if args.count and number >= args.count:
            break
    deadline = time.monotonic() + args.ready_timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    with lock:
        done = list(lines)
    states = {}
    for line in done:
        key = line.get("ready_state", "not committed")
        states[key] = states.get(key, 0) + 1
    log.summary({
        "client": "deploy", "endpoint": endpoint, "app": args.app, "apps": args.apps, "started_wall": round(started, 3),
        "sent": number, "unfinished": number - len(done),
        "deploy_ok": sum(x["deploy_ok"] for x in done),
        "deploy_failed": sum(not x["deploy_ok"] for x in done),
        "deploy_over_10s": sum(x["deploy_ms"] > 10000 for x in done),
        "ready": sum(x["ready"] for x in done), "not_ready": sum(not x["ready"] for x in done),
        "ready_states": states,
        "max_deploy_ms": max((x["deploy_ms"] for x in done), default=None),
        "max_ready_ms": max((x.get("ready_ms", 0) for x in done if x["ready"]), default=None),
        "errors": sorted({x.get("error") or x.get("ready_error") for x in done
                          if x.get("error") or x.get("ready_error")})[:20],
    })


# ── timeline ────────────────────────────────────────────────────────────────────────────────────

def timeline(args):
    log = Log(args.out)
    endpoints = args.endpoint
    local = threading.local()
    preferred = [0]
    count = {"polls": 0, "poll_errors": 0}
    events, last_status, lock = [], [None], threading.Lock()

    def cluster_at(endpoint):
        cache = local.__dict__.setdefault("clients", {})
        if endpoint not in cache:
            cache[endpoint] = client(args, endpoint, timeout="2s")
        return cache[endpoint]

    def poll(number):
        index = preferred[0]
        endpoint = endpoints[index]
        begin = time.monotonic()
        entry = {"kind": "status", "n": number, "endpoint": endpoint, "wall": round(time.time(), 3),
                 "mono": round(begin, 3), "ok": False}
        try:
            cluster = cluster_at(endpoint)
            entry["update"] = dataclasses.asdict(cluster.updates.status())
            entry["ok"] = True
            entry["leader_id"] = cluster.status().leader_id
            entry["machines"] = [
                {"id": m.id, "role": m.role, "raft_role": m.raft_role, "state": m.state,
                 "daemon_version": m.daemon_version} for m in cluster.machines.list()]
        except Exception as failure:
            entry["error"] = error_text(failure)
            if not entry["ok"]:
                preferred[0] = (index + 1) % len(endpoints)
        entry["ms"] = round((time.monotonic() - begin) * 1000, 1)
        log.write(**entry)
        with lock:
            count["polls"] += 1
            count["poll_errors"] += "error" in entry
            if entry["ok"]:
                last_status[0] = entry["update"]

    watches = []

    def watch():
        cursor, index = 0, 0
        while not STOP.is_set():
            endpoint = endpoints[index]
            try:
                with client(args, endpoint, timeout="5s") as cluster:
                    with cluster.watch(events=args.events.split(","), cursor=cursor) as stream:
                        watches[:] = [stream]
                        for event in stream:
                            cursor = event.cursor
                            entry = {"kind": "event", "endpoint": endpoint, "id": event.id,
                                     "type": event.type, "event_time": round(event.timestamp.timestamp(), 3),
                                     "machine_id": event.machine_id, "data": event.data}
                            log.write(**entry)
                            with lock:
                                events.append([event.type, event.machine_id, entry["event_time"]])
            except Exception as failure:
                if STOP.is_set():
                    break
                log.write(kind="watch_error", endpoint=endpoint, cursor=cursor, error=error_text(failure))
                index = (index + 1) % len(endpoints)
                STOP.wait(1)

    started = time.time()
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    zero, number = time.monotonic(), 0
    while not STOP.is_set():
        if STOP.wait(max(0.0, zero + number * args.interval - time.monotonic())):
            break
        pool.submit(poll, number)
        number += 1
    pool.shutdown(wait=True, cancel_futures=True)
    for stream in watches:
        stream.close()
    watcher.join(10)
    log.summary({"client": "timeline", "endpoints": endpoints, "started_wall": round(started, 3), **count,
                 "events": events, "last_status": last_status[0]})


# ── helpers ─────────────────────────────────────────────────────────────────────────────────────

def setup_app(args):
    with client(args, args.endpoint[0]) as cluster:
        app = web_app(args, args.app, args.replicas, domain=args.domain)
        print(json.dumps({"deployed": args.app, "state": cluster.deploy(app).wait_ready(timeout="180s").state}))
    pods(args)


def pods(args):
    with client(args, args.endpoint[0]) as cluster:
        for pod in cluster.apps.pods(args.app):
            print(json.dumps({"app": args.app, "pod": pod.id, "slot": pod.slot, "machine_id": pod.machine_id,
                              "ready": pod.ready, "state": pod.state, "addresses": pod.addresses},
                             default=jsonable), flush=True)


def declare(args):
    from nabedra_container_apps import Updates
    with client(args, args.endpoint[0]) as cluster:
        done = cluster.deploy(Updates(source=args.source, automatic=not args.manual))
        print(json.dumps({"updates": done.action, "source": args.source, "automatic": not args.manual}))


def status(args, start=False):
    with client(args, args.endpoint[0]) as cluster:
        began = time.time()
        value = cluster.updates.start() if start else cluster.updates.status()
        print(json.dumps({"wall": round(began, 3), "call": "start" if start else "status",
                          "update": dataclasses.asdict(value)}, default=jsonable), flush=True)


def wait(args):
    began, index = time.monotonic(), 0
    while not STOP.is_set() and time.monotonic() - began < args.timeout:
        try:
            with client(args, args.endpoint[index % len(args.endpoint)], timeout="3s") as cluster:
                value = cluster.updates.status()
            if value.state == "stopped":
                print(json.dumps({"result": "stopped", "reason": value.reason, "wall": round(time.time(), 3)}))
                return 3
            if value.target is None and value.state == "idle" and all(
                    m.version == args.version for m in value.machines):
                print(json.dumps({"result": "updated", "version": args.version, "wall": round(time.time(), 3),
                                  "waited_s": round(time.monotonic() - began, 1)}))
                return 0
        except Exception:
            index += 1
        STOP.wait(1)
    print(json.dumps({"result": "late", "waited_s": round(time.monotonic() - began, 1)}))
    return 4


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["requests", "deploy", "timeline", "setup-app", "declare",
                                            "status", "start", "wait", "pods"])
    parser.add_argument("--endpoint", action="append")
    parser.add_argument("--key-file", default="/key")
    parser.add_argument("--out")
    parser.add_argument("--url")
    parser.add_argument("--host")
    parser.add_argument("--rate", type=float, default=20)
    parser.add_argument("--timeout", type=float, help="requests: seconds per request (2); wait: in all (600)")
    parser.add_argument("--duration", type=float, default=0)
    parser.add_argument("--app")
    parser.add_argument("--replicas", type=int)
    parser.add_argument("--apps", type=int, default=5)
    parser.add_argument("--image")
    parser.add_argument("--interval", type=float)
    parser.add_argument("--count", type=int, default=0)
    parser.add_argument("--ready-timeout", type=int, default=60)
    parser.add_argument("--events", default="update.*")
    parser.add_argument("--domain", default="web.test")
    parser.add_argument("--source")
    parser.add_argument("--manual", action="store_true")
    parser.add_argument("--version")
    args = parser.parse_args()
    if args.command != "requests" and not args.endpoint:
        args.endpoint = [os.environ["NCA_ENDPOINT"]]
    args.app = args.app or ("rolling" if args.command == "deploy" else "web")
    args.replicas = args.replicas or (1 if args.command == "deploy" else 4)
    args.interval = args.interval or (5 if args.command == "deploy" else 1)
    args.timeout = args.timeout or (600 if args.command == "wait" else 2)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: STOP.set())
    run = {"requests": requests, "deploy": deploy, "timeline": timeline, "setup-app": setup_app,
           "declare": declare, "status": status, "start": lambda a: status(a, start=True),
           "wait": wait, "pods": pods}[args.command]
    return run(args) or 0


if __name__ == "__main__":
    sys.exit(main())
