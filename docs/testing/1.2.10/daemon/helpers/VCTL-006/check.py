"""VCTL-006. Real Docker machines, a local registry and read-only log observations."""
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import uuid

from nabedra_container_apps import App, Route, Volume, Cluster, MachineScale, Job, aws
from nabedra_container_apps.errors import ContainerAppsError
from nabedra_container_apps._key import ApiKey


clock = time.monotonic
start = clock()
failed = []
lock = threading.Lock()
subnet = os.environ["LIVE_SUBNET_PREFIX"]
prefix = os.environ["LIVE_PREFIX"]
image = sys.argv[1]
admin = ingress = "A"
domain = "probe.vctl006.test"
addresses = {alias: f"{subnet}.{11+i}" for i, alias in enumerate("ABCDEF")}
members = {}
stop = threading.Event()


def elapsed(t):
    return round(clock() - t, 3)


def record(step, ok=True, **details):
    with lock:
        if not ok:
            failed.append(step)
        print(json.dumps(dict(t=elapsed(start), step=step, ok=bool(ok), **details)), flush=True)


def mx(alias, *args, data="", timeout=30, check=True):
    name = f"{prefix}-m{ord(alias)-64}"
    result = subprocess.run(["docker", "exec", "-i", name, *args], input=data, text=True,
                            timeout=timeout, capture_output=True)
    if check and result.returncode:
        # Never pass subprocess output or invocation to the record.
        raise RuntimeError(f"{alias} {args[0]} exit {result.returncode}")
    return result


def cli(alias, *args, **kw):
    result = mx(alias, "nca", "--context", "local", "--json", *args, **kw)
    return json.loads(result.stdout or "null")


def wait(description, fn, deadline):
    while clock() < deadline:
        try:
            if result := fn():
                return result
        except (OSError, RuntimeError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise RuntimeError("deadline " + description)


def api(path, body=None, host=None, idem=None):
    conn = http.client.HTTPSConnection(addresses[host or admin], 7400,
                                      context=key.tls_context(), timeout=6)
    headers = {"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3",
               "Accept": "application/json", "Connection": "close"}
    if body is not None:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": idem or str(uuid.uuid4())})
    try:
        conn.request("GET" if body is None else "POST", "/v3/" + path,
                     None if body is None else json.dumps(body), headers)
        reply = conn.getresponse()
        obj = json.loads(reply.read())
        if not 200 <= reply.status < 300:
            raise RuntimeError(f"{path.split('/')[0]} HTTP {reply.status}")
        return obj
    finally:
        conn.close()


def machines(rows=None):
    if rows is None:
        rows = api("machines")
    lookup = {ip + ":7400": alias for alias, ip in addresses.items()}
    return {lookup[m["address"]]: m for m in rows["items"]}


def get_route(a, host):
    conn = http.client.HTTPConnection(addresses[a], 80, timeout=4)
    try:
        conn.request("GET", "/", headers={"Host": host, "Connection": "close"})
        reply = conn.getresponse()
        return reply.status if reply.read().strip() == b"ok" else -1
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        conn.close()


def deploy(name, **options):
    t = clock()
    options.setdefault("requires", {"traffic": "yes"})
    app = App(name, image=image, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s",
              command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              **options)
    body = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
    idem = str(uuid.uuid4())
    state = "unavailable"
    while clock() - t < 90:
        try:
            if state == "unavailable":
                deployment = api("deploy", body, idem=idem)
                state = "submitted"
            state = api("deployments/" + deployment["id"])["state"]
            if state in ("ready", "failed", "superseded", "stopped"):
                break
        except (OSError, http.client.HTTPException, RuntimeError) as e:
            if type(e) is RuntimeError and " HTTP 4" in str(e):
                state = str(e)
                break
        time.sleep(0.3)
    seconds = elapsed(t)
    record("deploy", state == "ready" and seconds <= 90, app=name, at=round(t-start, 3),
           state=state, seconds=seconds)
    return state == "ready"


def traffic():
    base = clock()
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        def request(n, a, dest):
            delta = elapsed(base + n)
            status = get_route(a, dest)
            record("GET", status == 200 and delta < 1, n=n, delay=delta, via=a, route=dest, http=status)

        n = 0
        while not stop.wait(max(0, base + n - clock())):
            jobs.append(pool.submit(request, n, ingress, domain))
            if n % 10 == 0:
                jobs.append(pool.submit(deploy, f"change-{n//10}"))
            n += 1
        record("traffic", n > 0 and all(job.exception() is None for job in jobs), gets=n,
               deploys=(n + 9) // 10)


def sql(alias, db, query):
    return mx(alias, "sqlite3", "-readonly", f"/var/lib/nca/{db}.db",
              ".timeout 1500", query).stdout.strip()



zones = dict(zip("ABCDEF", "CABABB"))
journal = Path(os.environ["DISKS"]) / "journal"
samples = []
barrier = threading.Barrier(2)
policy = threading.Event()


def join(alias, value, serve=True):
    cli(alias, "join", "--advertise", addresses[alias] + ":7400",
        *(["--ingress"] if serve else []), data=value + "\n", timeout=180)
    m = wait("active " + alias, lambda: next((row for a, row in machines().items()
             if a == alias and row["state"] == "active" and row["zone"] == zones[a]), None), clock()+60)
    members[alias] = m["id"]
    record("registered", m["ingress"] == serve, host=alias, zone=m["zone"],
           constraint=m["constraint"], role=m["role"], ingress=m["ingress"])


def counts(stage, workers, pending):
    scale = client.machine_scale.get()
    record(stage, (scale.min, scale.max, scale.workers, scale.joining) == (2, 3, workers, pending),
           workers=scale.workers, pending=scale.joining, zones=scale.zones,
           impaired=scale.impaired_zones, ready=ready_hosts())


def ready_hosts():
    return "".join(a for a, m in machines().items() if m["ingress"] and a != "A"
                   and m["state"] == "active" and not m.get("ingress_note")
                   and get_route(a, domain) == 200)


def follow():
    # Keep a sample at every observed change and at least once per second.
    # An empty configured zone is not a successful probe.
    last = -10
    try:
        while not stop.is_set():
            t = elapsed(start)
            checking_policy = policy.is_set()
            s = api("machine-scale")
            rows = machines()
            active = sorted(a for a, m in rows.items() if m["state"] == "active"
                            and m["role"] == "worker")
            dest = domain
            ready = "".join(sorted(a for a, m in rows.items()
                            if a != "A" and m["state"] == "active" and m["ingress"]
                            and not m.get("ingress_note") and get_route(a, dest) == 200))
            covered = sorted({zones[a] for a in ready})
            state = (s["workers"], s["joining"], "".join(active), ready, s.get("impaired_zones", []))
            ok = ((s["min"], s["max"]) == (2, 3) and 2 <= s["workers"] <= 3 - s["joining"]
                  and len(active) >= 2 and covered == ["A", "B"]
                  and (not checking_policy or not state[4]))
            if not ok or not samples or state != samples[-1] or t-last >= 1:
                record("sample", ok, at=t, workers=state[0], pending=state[1], active=state[2],
                       ingress=ready, zones=covered, impaired=state[4])
                last = t
            samples.append(state)
            stop.wait(0.13)
    except Exception as exc:
        record("monitor interrupted", False, error=type(exc).__name__)


def launch(race=False):
    if race:
        barrier.wait(10)
    t = elapsed(start)
    try:
        value = infra.machines.invite(role="worker").value
        return value, [t, elapsed(start), "issued", False]
    except ContainerAppsError as exc:
        return None, [t, elapsed(start), exc.status, "maximum" in str(exc)]


def ceiling(stage):
    _, result = launch()
    record(stage, result[2:] == [409, True], request=result)


def stale():
    # The target and low-privilege client were selected at the floor.
    # React to the actual committed reservation, before the next renewal if possible.
    query = ("SELECT generation,control_plane,(SELECT count(*) FROM machine_identity WHERE NOT control_plane),"
             "(SELECT COALESCE(sum(uses_left),0) FROM token WHERE state='active' AND scope IN "
             "('join-as-worker','join-auto')) FROM machine_promotion JOIN machine_identity USING(machine) "
             "WHERE machine='" + members["B"] + "'")
    monitor = ('while :; do row=$(sqlite3 -readonly /var/lib/nca/state.db ".timeout 1000" "$1"); '
               'if [ -n "$row" ]; then echo "$row"; exit; fi; sleep .01; done')
    result = mx("A", "timeout", "45", "sh", "-c", monitor, "sh", query, timeout=50, check=False)
    observed = result.stdout.strip()
    if not observed:
        record("missed reservation", False)
        return
    code = None
    try:
        infra.machines.remove(members["B"])
    except ContainerAppsError as exc:
        code = exc.status
    generation, trusted, workers, pending = map(int, observed.split("|"))
    record("stale removal", code == 403 and generation > 0 and workers == 3-trusted and pending == 0,
           generation=generation, already_trusted=bool(trusted), workers=workers, pending=pending,
           http=code, target="B")


def growth():
    s = api("cluster/status")
    record("at floor", s["voter_blocker"] == "waiting for worker capacity"
           and s["voter_ids"] == [members["A"]] and s["voters_target"] == 3
           and machines()["B"]["constraint"] == "auto" and machines()["B"]["role"] == "worker",
           current=s["voters_current"], target=s["voters_target"], blocker=s["voter_blocker"])
    counts("floor", 2, 0)
    placement, = cli("A", "machine", "plan", "--layout", "external", "--zones", "B", "--budget", "1")["placements"]
    record("dedicated placement", placement["profile"] == "controller" and placement["zone"] == "B",
           zone=placement["zone"], profile=placement["profile"])
    counts("trusted reservation", 2, 0)
    grant = cli("A", "machine", "claim", "--reservation", placement["reservation"],
                "--instance-id", "i-fixture16")["value"]
    counts("trusted claim", 2, 0)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(launch, [True, True]))
        winner, = [v for v, _ in replies if v]
        items = [r for _, r in replies]
        record("race", max(r[0] for r in items) <= min(r[1] for r in items)
               and ["issued", False] in [r[2:] for r in items]
               and [409, True] in [r[2:] for r in items], requests=items)
        counts("worker reservation", 2, 1)
        ceiling("ceiling with reservation")
        check = pool.submit(stale)
        join("D", winner)
        check.result()
    wait("promotion", lambda: machines()["B"]["role"] == "controller", clock()+60)
    counts("after promotion", 2, 0)
    wait("D ingress", lambda: get_route("D", domain) == 200, clock()+60)
    join("F", grant, serve=False)
    wait("three votes", lambda: api("cluster/status")["voters_ready"] == 3, clock()+100)
    rows = machines()
    voters = sorted(k for k, v in rows.items() if v["voter"])
    record("voters", voters == ["A", "B", "F"] and rows["B"]["id"] == members["B"],
           controllers=voters, zones=[rows[a]["zone"] for a in voters])
    counts("dedicated registration", 2, 0)


def events(types):
    return client._transport.paginate("/v3/events", query={"types": types})


def answer(op, host):
    row = wait("volume." + op, lambda: next((e["data"] for e in events("volume." + op)
               if e["data"].get("app_id") == "writer"), None), clock()+75)
    record("volume." + op, row["machine_id"] == members[host] and not row.get("force")
           and row.get("zone", "B") == "B", host=host, forced=row.get("force"), volume=row["volume_id"])
    if op == "detach":
        record("writer released", not containers("C") and not containers("E")
               and journal.read_text().splitlines()[-1].startswith("unmount "))
        client.volumes.done(row["request_id"])
    else:
        client.volumes.done(row["request_id"], external_id="vol-fixture")
    return row["volume_id"]


def containers(host):
    lines = mx(host, "docker", "ps", "--format", '{{.ID}} {{.Label "nca.alloc"}}').stdout
    return [line.split()[0] for line in lines.splitlines() if " writer/" in line]


def writer(host):
    ready = [pod for pod in api("apps/writer/pods")["items"] if pod["ready"]]
    return len(ready) == 1 and ready[0]["machine_id"] == members[host]


def volume_data(host):
    container, = containers(host)
    return mx(host, "docker", "exec", container, "cat", "/disk/probe").stdout == "retained\n"


def drain():
    global domain
    # With a supported inventory normal admission and egress checks are live.
    # C and E share a zone. Only C is present when the disk is created.
    client.deploy(MachineScale(min=2, max=3, zones=["A", "B", "C"]), helper)
    wait("two positive probes", lambda: verified("CD"), clock()+70)
    policy.set()
    counts("zoned policy", 2, 0)
    client.machines.label(members["D"], {"stable": "yes"})
    route = "stable.vctl006.test"
    if not deploy("stable", requires={"stable": "yes"}, routes=[Route(route, https=False)]):
        raise RuntimeError("stable route deployment")
    wait("new route", lambda: all(get_route(h, route) == 200 for h in "ABCD"), clock()+60)
    domain = route
    job = Job("disk-provider", image=image, on=["volume.*"], infrastructure=True,
              command=["sh", "-c", "exit 0"], reserved_cpu=0.05, reserved_memory="32Mi")
    app = App("writer", image=image, port=None, scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s", requires={"traffic": "yes"},
              command=["sh", "-c", "while :; do echo x >>/disk/writes; sleep 1; done"],
              volumes={"/disk": Volume("data", type="persistent", size="64Mi")})
    client.deploy(job)
    client.deploy(app)
    source = answer("create", "C")
    wait("first writer", lambda: writer("C"), clock()+75)
    container, = containers("C")
    mx("C", "docker", "exec", container, "sh", "-ec", "echo retained >/disk/probe; sync")
    record("before drain", volume_data("C"), volume=source)
    join("E", infra.machines.invite(role="worker").value)
    client.machines.label(members["E"], {"traffic": "yes"})
    wait("E replacement online", lambda: verified("CDE") and "E" in ready_hosts(), clock()+70)
    counts("active ceiling", 3, 0)
    ceiling("extra worker at active ceiling")
    record("ready before drain", verified("CDE") and all(a in ready_hosts() for a in "CDE"),
           ingress=ready_hosts())
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        result = pool.submit(client.machines.drain, members["C"], timeout="100s")
        off = answer("detach", "C")
        on = answer("attach", "E")
        result.result()
    wait("replacement writer", lambda: writer("E"), clock()+75)
    history = journal.read_text().splitlines()
    record("after drain", source == off == on and volume_data("E") and not containers("C")
           and [s.split()[0] for s in history] == ["format", "mount", "unmount", "mount"],
           journal=history, same_data=volume_data("E"))
    counts("drained", 3, 0)
    record("retire ingress", verified("DE") and get_route("E", domain) == 200
           and machines()["C"]["state"] == "draining" and writer("E"))
    client.machines.remove(members["C"])
    wait("removed", lambda: "C" not in machines(), clock()+60)
    counts("removed", 2, 0)


def verified(hosts):
    ids = set(sql("A", "state", "SELECT machine FROM zone_probe WHERE healthy=1 AND machine NOT IN "
                  "(SELECT machine FROM ingress_problem)").splitlines())
    return all(members[a] in ids for a in hosts)


def main():
    global key, client, infra, helper
    setup = cli("A", "setup", "--name", "vctl006", "--advertise", addresses["A"] + ":7400", timeout=180)
    key = ApiKey.parse(setup["api_key"])
    url = "https://" + addresses["A"] + ":7400"
    client = Cluster(url, api_key=setup["api_key"], timeout="15s")
    infra = Cluster(url, api_key=client.tokens.create(scope="infrastructure").value, timeout="15s")
    members["A"] = machines()["A"]["id"]
    helper = aws.Machines("t3.small", subnets=["subnet-a", "subnet-b", "subnet-c"])
    two = {"resources": [{"kind": "machine_scale", "spec": {"min": 2, "max": 3, "zones": ["A", "B"]}},
                         {"kind": "job", "spec": aws.Machines("t3.small", subnets=["subnet-a", "subnet-b"]).to_dict()}]}
    try:
        client._transport.request("POST", "/v3/deploy", two, write="repeatable")
    except ContainerAppsError as exc:
        record("two-zone declaration", exc.status == 400 and "three or more distinct" in str(exc),
               accepted=False, http=exc.status, path=exc.path, requires_three="three or more distinct" in str(exc))
    else:
        raise RuntimeError("two-zone policy accepted; review the 1.2.9 compatibility reading")
    client.deploy(MachineScale(min=2, max=3))
    join("B", client.machines.invite(role="auto").value)
    join("C", infra.machines.invite(role="worker").value)
    client.machines.label(members["C"], {"traffic": "yes"})
    if not deploy("probe", routes=[Route(domain, https=False)]):
        raise RuntimeError("initial route deployment")
    wait("initial ingress", lambda: all(get_route(h, domain) == 200 for h in "ABC"), clock()+60)
    load = threading.Thread(target=traffic)
    sampler = threading.Thread(target=follow)
    load.start()
    sampler.start()
    try:
        growth()
        drain()
        converged = clock()
        time.sleep(30.1)
        counts("settled", 2, 0)
        timeline = [(e["id"], e["type"], e["data"]["machine_id"])
                    for e in events("machine.joined,machine.left")]
        joins = [m for _, kind, m in timeline if kind == "machine.joined"]
        left = [m for _, kind, m in timeline if kind == "machine.left"]
        record("stability", elapsed(converged) >= 30 and samples and sorted(joins) == sorted(members.values())
               and left == [members["C"]] and verified("DE") and writer("E") and volume_data("E"),
               seconds=elapsed(converged), samples=len(samples), transitions=timeline, aliases=members)
    finally:
        stop.set()
        sampler.join()
        load.join()


try:
    main()
except Exception as exc:
    frames = [(f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)]
    record("interrupted", False, error=type(exc).__name__, frames=frames,
           operation=str(exc) if type(exc) is RuntimeError else None,
           code=getattr(exc, "code", None), status=getattr(exc, "status", None),
           path=getattr(exc, "path", None))
sys.exit(int(bool(failed)))
