#!/usr/bin/env python3
"""RES-202: a rollout with no room waits and takes no capacity away. See expectations.md.

Run on the WSL host after `fleet.sh up` with FLEET_SIZE=6 (run.sh does both). Cluster `a` is m1 to m3 (three
controllers) with a 3-pod app, m4 joins it later. Cluster `b` is m5 alone with a 1-pod app, m6 joins it later.
Writes meta.json, api.jsonl.gz and docker.jsonl.gz into --out; analyze.py judges them. No key is printed or
written outside the fixture's work folder.

    python3 check.py --out DIR --period 720 [--quiet] [--no-join] [--only a] [--quiet-deploy] [--quiet-cap S]
"""

import argparse
import dataclasses
import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402  (shared/live.py)
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)

E.use_sdk()
from nabedra_container_apps import App, Cluster  # noqa: E402

FLEET = HERE.parent / "shared" / "fleet.sh"
BUSY = f"{live.SUBNET}.29:5000/live/busybox:stable"
APP = "res202"
STAY = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]
SERVE = ["sh", "-c", "trap 'exit 0' TERM; mkdir -p /tmp/www; cp /fleet-layer /tmp/www/index.html; "
                     "httpd -f -p 8080 -h /tmp/www & wait"]
CLUSTERS = {
    "a": {"first": "m1", "members": ["m2", "m3"], "joiner": "m4", "pods": 3},
    "b": {"first": "m5", "members": [], "joiner": "m6", "pods": 1},
}
for c in CLUSTERS.values():
    c["machines"] = [c["first"], *c["members"]]
ALL_MACHINES = ["m1", "m2", "m3", "m4", "m5", "m6"]
PERIOD = 0.1
T0 = time.time()
META: dict = {"clusters": {name: {} for name in CLUSTERS}, "uptime": [], "retries": [], "waits": {}}
OUT: Path
API_LOCK = threading.Lock()
API_FILE = None
STOP = threading.Event()


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime(where):
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    META["uptime"].append([round(time.time(), 3), where, line])
    say("uptime", where, "|", line)


def wait_load(limit, where, cap=1800):
    """Wait for a 1-minute load below `limit`, up to `cap` seconds (30 minutes)."""
    start = time.time()
    while os.getloadavg()[0] >= limit and time.time() - start < cap:
        time.sleep(30)
    META["waits"][where] = {"limit": limit, "waited_s": round(time.time() - start, 1), "load": os.getloadavg()[0]}
    say(f"load wait before {where}: {META['waits'][where]}")


def retry(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except Exception as error:
            if "leader" in str(error).lower() and type(error).__name__ == "UnavailableError" and time.time() - start < 30:
                META["retries"].append({"what": what, "t": round(time.time(), 3), "error": str(error)[:200]})
                time.sleep(1)
                continue
            raise


def nca_json(machine, *args, stdin=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args], input=stdin,
                       capture_output=True, text=True, timeout=300)
    return r.returncode, r.stdout, r.stderr


def join(machine, peer):
    """Invite on `peer` and join `machine` as a worker or, for the first members, a controller."""
    role = "worker" if machine in (CLUSTERS["a"]["joiner"], CLUSTERS["b"]["joiner"]) else "controller"
    start_invite = time.time()
    while True:
        code, out, err = nca_json(peer, "machine", "invite", "--role", role)
        if code and "leader" in err and time.time() - start_invite < 30:
            META["retries"].append({"what": f"invite on {peer}", "t": round(time.time(), 3), "error": err.strip()[-200:]})
            time.sleep(1)
            continue
        break
    if code:
        raise RuntimeError(f"invite on {peer} exited {code}: {err.strip()[-300:]}")
    token = json.loads(out)["value"]
    started = time.time()
    code, _, err = nca_json(machine, "join", "--peer", f"{live.ip_of(peer)}:{live.ADMIN_PORT}", "--token-stdin",
                            "--advertise", f"{live.ip_of(machine)}:{live.ADMIN_PORT}", stdin=token + "\n")
    del token
    returned = time.time()
    if code:
        raise RuntimeError(f"join of {machine} exited {code}: {err.strip()[-300:]}")
    return {"machine": machine, "role": role, "started": started, "returned": returned}


def key_file(name):
    return Path(live.WORK) / f"api_key_{name}"


def client(name):
    first = CLUSTERS[name]["first"]
    return Cluster(f"https://{live.ip_of(first)}:{live.ADMIN_PORT}", api_key=key_file(name).read_text().strip())


def enroll(name):
    c = CLUSTERS[name]
    first = c["first"]
    code, out, err = nca_json(first, "init", "--name", f"{live.PREFIX}-{name}", "--advertise",
                              f"{live.ip_of(first)}:{live.ADMIN_PORT}")
    if code:
        raise RuntimeError(f"init on {first} exited {code}: {err.strip()[-300:]}")
    fd = os.open(key_file(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.loads(out)["api_key"])
    del out
    peer = first
    for machine in c["members"]:
        join(machine, peer)


def machine_name(address):
    ips = {live.ip_of(m): m for m in ALL_MACHINES}
    return ips.get(address.rsplit(":", 1)[0], address)


def resources(cl):
    out = {}
    for m in retry("machines", cl.machines.list):
        r = m.resources
        out[machine_name(m.address)] = {
            "id": m.id, "role": m.role, "raft_role": m.raft_role, "state": m.state,
            "allocatable_cpu": r.allocatable.cpu, "allocated_cpu": r.allocated.cpu, "available_cpu": r.available.cpu,
        }
    return out


def wait_for(what, call, timeout=180, every=0.5):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            value = call()
            if value:
                return value
            last = value
        except Exception as error:  # the deadline decides
            last = f"{type(error).__name__}: {error}"
        time.sleep(every)
    raise RuntimeError(f"{what}: not true after {timeout} s; last {last}")


def app(image, pods):
    return App(APP, image=image, command=SERVE, port=8080, health="/", scale=pods, reserved_cpu=1, max_cpu=1,
               reserved_memory="16Mi", max_memory="64Mi")


def prepare_cluster(name, images):
    """Fillers, then v1; read the resources between and after."""
    c = CLUSTERS[name]
    meta = META["clusters"][name]
    cl = client(name)
    wait_for(f"{name}: machines active",
             lambda: sorted(n for n, m in resources(cl).items() if m["state"] == "active") == c["machines"])
    status = retry("cluster status", cl.status)
    meta["voters"] = len(status.voter_ids)
    empty = resources(cl)
    meta["resources_empty"] = empty
    fillers = []
    for machine in c["machines"]:
        cl.machines.label(empty[machine]["id"], {"res202": machine})
        take = round(empty[machine]["allocatable_cpu"] - 1.0, 3)
        fillers.append(App(f"fill-{machine}", image=BUSY, command=STAY, port=None, scale=1, reserved_cpu=take,
                           max_cpu=take, reserved_memory="16Mi", max_memory="32Mi", requires={"res202": machine},
                           stop_timeout="2s"))
        meta.setdefault("filler_cpu", {})[machine] = take
    retry("deploy fillers", lambda: cl.deploy(*fillers)).wait_ready(timeout="3m")
    meta["resources_filled"] = resources(cl)
    say(name, "filled; available cpu", {m: r["available_cpu"] for m, r in meta["resources_filled"].items()},
        "filler cpu", meta["filler_cpu"])
    retry("deploy v1", lambda: cl.deploy(app(images["v1"], c["pods"]))).wait_ready(timeout="3m")
    wait_for(f"{name}: {c['pods']} ready v1 pods",
             lambda: sum(p.ready for p in cl.apps.pods(APP)) == c["pods"])
    meta["resources_v1"] = resources(cl)
    say(name, "v1 ready; available cpu", {m: r["available_cpu"] for m, r in meta["resources_v1"].items()})


def baseline(name):
    c = CLUSTERS[name]
    meta = META["clusters"][name]
    cl = client(name)
    by_id = {r["id"]: m for m, r in meta["resources_v1"].items()}
    meta["pods_v1"] = [{"id": p.id, "slot": p.slot, "generation": p.generation, "ready": p.ready,
                        "machine": by_id.get(p.machine_id)} for p in cl.apps.pods(APP)]
    containers = {}
    for machine in c["machines"]:
        out = live.mx(machine, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                      '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}')
        rows = [line.split() for line in out.splitlines()]
        containers[machine] = [{"id": r[0][:16], "alloc": r[1], "generation": r[2] if len(r) > 2 else None}
                               for r in rows if r[1].split("/")[0] == APP]
    meta["containers_v1"] = containers
    meta["names"] = {r: m for r, m in by_id.items()}
    say(name, "baseline pods", meta["pods_v1"])
    say(name, "baseline containers", containers)


# ------------------------------------------------------------------------------------------------------ API samples
def emit(row):
    with API_LOCK:
        API_FILE.write(json.dumps(row, separators=(",", ":")) + "\n")


def sample_loop(name, kind, call):
    last = None
    start = time.time()
    tick = 0
    while not STOP.is_set():
        sent = time.time()
        try:
            key, value = call()
            row = {"k": key, "c": name, "s": round(sent, 3), "r": round(time.time(), 3)}
            if (key, value) == last:
                row["same"] = 1
            else:
                row["v"] = value
                last = (key, value)
            emit(row)
        except Exception as error:  # never sent again: written and counted
            emit({"k": "err", "of": kind, "c": name, "s": round(sent, 3), "r": round(time.time(), 3),
                  "error": f"{type(error).__name__}: {error}"[:200]})
        tick += 1
        delay = start + tick * PERIOD - time.time()
        if delay > 0:
            STOP.wait(delay)
        else:
            tick = int((time.time() - start) / PERIOD)


def app_row(a):
    return [a.state, a.desired_pods, a.ready_pods, a.running_pods, a.pending_pods, a.generation, a.message]


def samplers(name, deployment):
    """The two 100 ms loops of one cluster. `deployment` holds the v2 receipt once it returned."""
    status_client, pods_client = client(name), client(name)
    names = META["clusters"][name]["names"]  # the joined machine is added when it is seen

    def status():
        dep = deployment.get(name)
        if dep is None:
            return "a", [None, None, app_row(status_client.apps.status(APP))]
        d = dataclasses.replace(dep, _transport=status_client._transport).status()
        return "d", [d.state, d.message, app_row(d.apps[0]) if d.apps else None]

    def pods():
        rows = []
        for p in pods_client.apps.pods(APP):
            machine = None if p.machine_id is None else names.get(p.machine_id, p.machine_id)
            rows.append([p.id, p.slot, p.generation, p.ready, p.state, machine, p.message])
        return "p", sorted(rows, key=lambda r: r[0])

    threads = [threading.Thread(target=sample_loop, args=(name, kind, call), daemon=True)
               for kind, call in (("status", status), ("pods", pods))]
    for thread in threads:
        thread.start()
    return threads


def heartbeat():
    """Sleeps 100 ms at a time and writes each wake-up that came more than 200 ms late."""
    last = time.time()
    while not STOP.is_set():
        time.sleep(PERIOD)
        now = time.time()
        if now - last > 3 * PERIOD:
            emit({"k": "beat", "s": round(last, 3), "r": round(now, 3)})
        last = now


def watch_resources(name):
    cl = client(name)
    while not STOP.is_set():
        try:
            r = resources(cl)
            emit({"k": "res", "c": name, "s": round(time.time(), 3),
                  "v": {m: [x["available_cpu"], x["allocated_cpu"], x["state"], x["raft_role"]] for m, x in r.items()}})
        except Exception as error:
            emit({"k": "err", "of": "resources", "c": name, "s": round(time.time(), 3),
                  "error": f"{type(error).__name__}: {error}"[:200]})
        STOP.wait(10)


def fetch_events(cl):
    out, token = [], None
    while True:
        query = [("limit", 1000), ("page_token", token) if token else ("cursor", 0)]
        page = retry("events", lambda q=query: cl._transport.request("GET", "/v3/events", query=q))
        out += page["items"]
        token = page.get("next_page_token")
        if not token:
            return sorted(out, key=lambda e: e["id"])


def parallel(*calls):
    errors = []

    def run(call):
        try:
            call()
        except BaseException as error:  # re-raised below
            errors.append(error)

    threads = [threading.Thread(target=run, args=(c,)) for c in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]


def main():
    global OUT, API_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--period", type=float, default=720)
    ap.add_argument("--quiet", action="store_true", help="wait for the load before the run and before the join")
    ap.add_argument("--no-join", action="store_true")
    ap.add_argument("--only", choices=list(CLUSTERS), help="run this cluster alone")
    ap.add_argument("--quiet-deploy", action="store_true", help="also wait for the load before the v2 deploy")
    ap.add_argument("--quiet-cap", type=float, default=1800, help="longest wait before the v2 deploy and the join")
    args = ap.parse_args()
    OUT = Path(args.out)
    run = [args.only] if args.only else list(CLUSTERS)
    META["clusters"] = {n: {} for n in run}
    META["period_asked_s"] = args.period
    META["join_asked"] = not args.no_join
    META["pods"] = {n: CLUSTERS[n]["pods"] for n in run}
    API_FILE = open(OUT / "api.jsonl", "w")

    if args.quiet:
        wait_load(12, "start")
    uptime("start")
    parallel(*[lambda n=n: enroll(n) for n in run])
    say("enrolled")
    images = {}
    for tag in ("v1", "v2"):
        r = subprocess.run(["bash", str(FLEET), "push-image", f"res202:{tag}"], capture_output=True, text=True, timeout=600)
        if r.returncode:
            raise RuntimeError(f"push of res202:{tag} failed: {r.stderr[-300:]}")
        images[tag] = r.stdout.strip().splitlines()[-1]
    META["images"] = images
    parallel(*[lambda n=n: prepare_cluster(n, images) for n in run])
    if args.quiet_deploy:
        uptime("cluster up")
        wait_load(8, "v2 deploy", args.quiet_cap)
    for name in run:
        baseline(name)

    stop_file = OUT / "stop"
    stop_file.unlink(missing_ok=True)
    sampler_err = open(OUT / "sampler.err", "w")
    sampler = subprocess.Popen(["sudo", "-n", "python3", str(HERE / "sampler.py"), live.PREFIX, str(OUT / "docker.jsonl"),
                                str(stop_file), *ALL_MACHINES], stdout=sampler_err, stderr=sampler_err)
    deployment: dict = {}
    threads = [threading.Thread(target=heartbeat, daemon=True)]
    threads[0].start()
    try:
        for name in run:
            threads += samplers(name, deployment)
            thread = threading.Thread(target=watch_resources, args=(name,), daemon=True)
            thread.start()
            threads.append(thread)
        time.sleep(15)
        if sampler.poll() is not None:
            raise RuntimeError("the container sampler ended early; see sampler.err")

        def deploy_v2(name):
            cl = client(name)
            meta = META["clusters"][name]
            meta["v2_sent"] = time.time()
            dep = retry("deploy v2", lambda: cl.deploy(app(images["v2"], CLUSTERS[name]["pods"])))
            meta["v2_returned"] = time.time()
            meta["v2"] = {"id": dep.id, "revision": dep.revision, "action": dep.action}
            deployment[name] = dep
            say(name, "v2 deployed", meta["v2"], "call took", round(meta["v2_returned"] - meta["v2_sent"], 3), "s")

        uptime("v2 deploy")
        parallel(*[lambda n=n: deploy_v2(n) for n in run])
        end = max(m["v2_returned"] for m in META["clusters"].values()) + args.period
        while time.time() < end:
            time.sleep(min(60, max(0.0, end - time.time())))
            say("period:", round(max(0.0, end - time.time())), "s left; load", os.getloadavg()[0])
        uptime("period end")

        if not args.no_join:
            if args.quiet:
                wait_load(8, "join", args.quiet_cap)
            uptime("join start")

            def add(name):
                c = CLUSTERS[name]
                meta = META["clusters"][name]
                cl = client(name)
                meta["join"] = join(c["joiner"], c["first"])
                say(name, c["joiner"], "joined; nca join took", round(meta["join"]["returned"] - meta["join"]["started"], 2), "s")

                def active():
                    m = resources(cl).get(c["joiner"])
                    return m and m["state"] == "active" and m

                meta["join"]["machine_row"] = wait_for(f"{name}: {c['joiner']} active", active, 120, 0.2)
                meta["join"]["active_seen"] = time.time()
                meta["names"][meta["join"]["machine_row"]["id"]] = c["joiner"]

                def done():
                    d = deployment[name]
                    status = dataclasses.replace(d, _transport=cl._transport).status()
                    pods = cl.apps.pods(APP)
                    new = [p for p in pods if p.generation == status.apps[0].generation]
                    return status.state == "ready" and len(pods) == c["pods"] and len(new) == c["pods"] and all(p.ready for p in new)

                try:
                    wait_for(f"{name}: rollout done", done, 180, 0.2)
                    say(name, "rollout done", round(time.time() - meta["join"]["started"], 2), "s after the join started")
                except RuntimeError as error:
                    meta["join"]["not_done"] = str(error)[:400]
                    say(name, str(error)[:400])

            parallel(*[lambda n=n: add(n) for n in run])
            uptime("join end")
            time.sleep(25)

        for name in run:
            cl = client(name)
            meta = META["clusters"][name]
            meta["events"] = [e for e in fetch_events(cl) if e["type"].startswith(("pod.", "app.", "deploy", "machine."))]
            meta["resources_end"] = resources(cl)
    finally:
        STOP.set()
        for thread in threads:
            thread.join(15)
        stop_file.touch()
        try:
            sampler.wait(60)
        except subprocess.TimeoutExpired:
            say("the container sampler did not end")
        sampler_err.close()
        stop_file.unlink(missing_ok=True)
        API_FILE.close()
        uptime("end")
        (OUT / "meta.json").write_text(json.dumps(META, indent=1, default=str) + "\n")
        for name in ("api.jsonl", "docker.jsonl"):
            path = OUT / name
            if path.exists():
                with open(path, "rb") as src, gzip.open(f"{path}.gz", "wb", compresslevel=9) as dst:
                    shutil.copyfileobj(src, dst)
                os.remove(path)


if __name__ == "__main__":
    main()
