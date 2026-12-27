"""VCTL-006. Distinguish the worker minimum from actual three-zone protection."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
import traceback

from nabedra_container_apps import App, Cluster, Job, MachineScale, Route, Updates, aws
from nabedra_container_apps.errors import ContainerAppsError


clock = time.monotonic
start = clock()
ips = dict(zip(range(1, 7), os.environ["NCA_MACHINES"].split(), strict=True))
addresses = {f"{ip}:7400": n for n, ip in ips.items()}
ids = {}
binary = "/usr/local/bin/nca"
image = os.environ["APP_IMAGE"]
domain = "probe.vctl006.test"
out = Path(os.environ["RECORD_OUT"])
lock = threading.Lock()
stop = threading.Event()
third = threading.Event()
failures = []


def note(step, ok=True, **details):
    with lock, (out / "aws.jsonl").open("a") as log:
        log.write(json.dumps(dict(t=round(clock()-start, 3), step=step, ok=bool(ok), **details)) + "\n")
        if not ok:
            failures.append(step)
        if not ok or step not in ("GET", "commit", "sample"):
            print("STEP" if ok else "FAIL", step)


def require(step, ok, **details):
    note(step, ok, **details)
    if not ok:
        raise RuntimeError(step)


def wait(step, predicate, timeout=90):
    deadline = clock() + timeout
    while clock() < deadline:
        if result := predicate():
            return result
        time.sleep(0.25)
    raise RuntimeError(step)


def run(*args, data="", timeout=200):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        # Never print command lines, stderr or output. The CLI handles join tokens.
        raise RuntimeError(f"{args[0]} exit {p.returncode}")
    return p.stdout.strip()


def remote(n, *args, **kw):
    if n == 1:
        return run(*args, **kw)
    return run("ssh", "-o", "BatchMode=yes", f"m{n}", shlex.join(args), **kw)


def cli(n, *args, data=""):
    text = remote(n, "sudo", binary, "--context", "local", "--json", *args, data=data)
    return json.loads(text[text.index("{"):]) if text else None


def prepare(n):
    # IMDSv2 on each assigned host. Nothing from a local AWS profile is used.
    zone, zone_id, subnet, instance, ip, kind, region = remote(n, "bash", "-s", data=r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 5 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 5 -H "X-aws-ec2-metadata-token: $token" "$base/meta-data/$1"; echo; }
get placement/availability-zone
get placement/availability-zone-id
get "network/interfaces/macs/$(get mac)/subnet-id"
get instance-id
get local-ipv4
get instance-type
get placement/region
""").split()
    source = os.environ["NCA_BIN_zoned"]
    if n != 1:
        run("scp", "-q", source, f"m{n}:/tmp/vctl006")
        source = "/tmp/vctl006"
    remote(n, "sudo", "install", "-m", "755", source, binary)
    remote(n, "sudo", "sh", "-ec",
           "command -v nft >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nftables")
    if n in (1, 3, 5, 6):
        remote(n, "sudo", "docker", "pull", image)
    digest = remote(n, "sha256sum", binary).split()[0]
    require(f"m{n} prepared", ip == ips[n] and region == "us-east-1" and
            digest == (out / "aws-environment.txt").read_text().splitlines()[2],
            zone=zone, zone_id=zone_id, instance_type=kind)
    return dict(zone=zone, zone_id=zone_id, subnet=subnet, instance=instance, kind=kind)


def read(path):
    return client._transport.request("GET", "/v3/" + path, budget=10)


def machines():
    return {addresses[m["address"]]: m for m in read("machines")["items"]}


def active(n):
    m = machines().get(n)
    return m if m and m["state"] == "active" else None


def enroll(n, role, ingress=False):
    if n != 1:
        grant = client.machines.invite(role=role).value
        if n in (4, 5, 6):
            check_scale(f"m{n} invited", {5: (2, 1), 4: (3, 1), 6: (3, 0)}[n])
        flags = ["--ingress", "--ingress-ready", f"{ips[n]}:9080"] if ingress else []
        cli(n, "join", "--peer", f"{ips[1]}:7400", "--advertise", f"{ips[n]}:7400",
            "--token-stdin", *flags, data=grant + "\n")
    row = wait(f"m{n} active", lambda: active(n))
    ids[n] = row["id"]
    f = facts[n]
    matches = row["cloud"] == "aws" and row["zone"] == f["zone"] and row["instance_id"] == f["instance"]
    require(f"m{n} enrolled", matches and row["constraint"] == role and
            (n == 1 or row["ingress"] == ingress) and
            row["role"] == ("controller" if role == "controller" else "worker"),
            zone=row["zone"], constraint=row["constraint"], role=row["role"],
            ingress=row["ingress"], matches_imds=matches)


def check_scale(step, expected):
    s = read("machine-scale")
    counts = s["workers"], s["joining"]
    bounds = s["min"], s["max"]
    require(step, counts == expected and bounds == (min_workers, min_workers+1)
            and sorted(s["zones"]) == zones and not s["impaired_zones"],
            bounds=bounds, workers=counts[0], joining=counts[1], zones=s["zones"],
            impaired=s["impaired_zones"])


def get(n):
    conn = http.client.HTTPConnection(ips[n], 80, timeout=4)
    try:
        conn.request("GET", "/", headers={"Host": domain, "Connection": "close"})
        reply = conn.getresponse()
        return reply.status if reply.read().strip() == b"ok" else -1
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        conn.close()


def deploy(name, due=None):
    began = clock()
    app = App(name, image=image, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s", requires={"traffic": "yes"},
              command=["sh", "-ec", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              routes=[Route(domain, https=False)] if name == "probe" else [])
    state = client.deploy(app).wait_ready(timeout="90s").state
    seconds = clock() - began
    delay = began - due if due is not None else 0
    note("deploy", state == "ready" and seconds <= 90 and delay < 1, app=name, state=state,
         seconds=round(seconds, 3), delay=round(delay, 3))


def traffic():
    def request(n, i, due):
        delay = clock()-due
        status = get(n)
        note("GET", status == 200 and delay < 1, via=n, i=i, delay=round(delay, 3), status=status)

    base = clock()
    jobs = []
    i = 0
    with ThreadPoolExecutor(24) as pool:
        while not stop.wait(max(0, base+i-clock())):
            for n in ((2, 3, 4) if third.is_set() else (2, 3)):
                jobs.append(pool.submit(request, n, i, base+i))
            if i % 10 == 0:
                jobs.append(pool.submit(deploy, f"change-{i//10}", base+i))
            i += 1
        errors = [type(j.exception()).__name__ for j in jobs if j.exception()]
    note("traffic", i > 0 and not errors, ticks=i, deploys=(i+9)//10,
         gets=len(jobs)-(i+9)//10, errors=errors)


def sample():
    last = None
    t = -10
    count = 0
    while not stop.is_set():
        complete = third.is_set()
        scale = read("machine-scale")
        status = read("cluster/status")
        rows = machines()
        active_workers = sorted(n for n, m in rows.items() if m["state"] == "active" and m["role"] == "worker")
        ingress = [n for n in active_workers if rows[n]["ingress"] and not rows[n].get("ingress_note")]
        voters = sorted(n for n, m in rows.items() if m["id"] in status["voter_ids"])
        state = dict(bounds=[scale["min"], scale["max"]], workers=scale["workers"],
                     joining=scale["joining"], active=active_workers, ingress=ingress,
                     impaired=scale["impaired_zones"], voters=voters, quorum=status["quorum_available"],
                     blocker=status.get("voter_blocker"))
        # The new zone may await its first positive probe. Never excuse a lost baseline zone.
        allowed = set() if complete else {facts[4]["zone"]}
        ok = (sorted(scale["zones"]) == zones and state["bounds"] in ([2, 3], [3, 4])
              and scale["min"] <= scale["workers"] <= scale["max"]-scale["joining"]
              and set(ingress) >= ({2, 3, 4} if complete else {2, 3})
              and set(state["impaired"]) <= allowed and state["quorum"])
        if not ok or state != last or clock()-t >= 1:
            note("sample", ok, **state)
            t = clock()
            last = state
        count += 1
        stop.wait(0.15)
    note("API samples", count > 0, count=count)


def check_commits(lines):
    lookup = {machine: n for n, machine in ids.items()}
    third_ready = False
    promoted = False
    for line in lines[:-1]:
        t, rows, pending, bounds = json.loads(line)
        workers, active_workers, ready, allocated, automatic, promotions = [], [], [], [], [], {}
        for machine, trusted, active, auto, generation, claim, healthy, busy in rows:
            n = lookup.get(machine, 0)
            if not trusted:
                workers.append(n)
                if active:
                    active_workers.append(n)
                if healthy and active:
                    ready.append(n)
            if busy:
                allocated.append(n)
            if auto:
                automatic.append(n)
            if generation is not None:
                promotions[n] = [generation, claim]
        candidate = 5 in automatic and 5 not in workers
        third_ready |= 4 in ready
        required = {2, 3, 4} if third_ready else {2, 3}
        ok = (bounds in ([2, 3], [3, 4]) and bounds[0] <= len(active_workers)
              and len(workers)+pending <= bounds[1] and set(ready) == required
              and set(allocated) == {3} and set(promotions) <= {5}
              and (not (candidate or promotions) or (third_ready and bounds == [3, 4]))
              and (not promoted or candidate))
        promoted |= candidate
        note("commit", ok, at=round(t-start, 3), bounds=bounds, pending=pending,
             workers=sorted(workers), active=sorted(active_workers), healthy=sorted(ready),
             ready_zones=sorted(facts[n]["zone"] for n in ready), allocated=allocated,
             auto=automatic, promotion=promotions, promoted=candidate)
    report = json.loads(lines[-1])
    end = report.pop("end")
    note("committed observations", promoted and third_ready, **report, until=round(end-start, 3))


def rejection(n, code, reason):
    try:
        infra.machines.drain(ids[n], timeout="15s")
    except ContainerAppsError as exc:
        require(f"m{n} infrastructure drain refused", exc.status == code and reason in str(exc),
                status=exc.status, expected=reason, matched=reason in str(exc))
    else:
        raise RuntimeError(f"m{n} drain accepted")


def agreed():
    expected = {ids[n] for n in (1, 5, 6)}
    for n in (1, 5, 6):
        try:
            s = cli(n, "cluster", "status")
        except RuntimeError:
            return False  # A promoted controller can be copying its state.
        if not (s["quorum_available"] and set(s["voter_ids"]) == expected
                and s["voters_ready"] == s["voters_target"] == 3):
            return False
    return True


def exercise():
    global min_workers
    enroll(5, "auto")
    check_scale("one spare worker", (3, 0))
    resources = machines()[5]["resources"]
    require("m5 empty with spare capacity", not any(resources["allocated"].values())
            and all(value > 0 for value in resources["available"].values()),
            available=resources["available"], allocated=resources["allocated"])
    began = clock()
    while True:
        status = read("cluster/status")
        m = active(5)
        if not (m and m["id"] == ids[5] and m["role"] == "worker"
                and status["voter_ids"] == [ids[1]] and status["voters_target"] == 3
                and status.get("voter_blocker") ==
                "waiting for a compatible host with safe placement and spare resources"):
            raise RuntimeError("expected m5 to wait for safe placement")
        if clock()-began >= 10:
            break
        time.sleep(0.25)
    note("m5 blocked above minimum", seconds=round(clock()-began, 3), blocker=status["voter_blocker"])
    rejection(2, 403, "baseline ingress")
    rejection(5, 409, "replacement ingress must be ready in every required zone")
    check_scale("blocked at old ceiling", (3, 0))

    # Changing only bounds preserves the verified subnets. No invitation, token
    # or machine change to m5 is made during this transition.
    min_workers = 3
    client.deploy(MachineScale(min=3, max=4))
    check_scale("new floor", (3, 0))
    status = read("cluster/status")
    require("m5 at new floor", status.get("voter_blocker") == "waiting for worker capacity",
            blocker=status.get("voter_blocker"))
    enroll(4, "worker", ingress=True)
    wait("third ingress route and probe", lambda: get(4) == 200 and not read("machine-scale")["impaired_zones"])
    third.set()
    wait("m5 controller", lambda: machines()[5]["role"] == "controller")
    promoted = machines()[5]
    require("same m5 promoted", promoted["id"] == ids[5] and promoted["constraint"] == "auto"
            and not promoted["ingress"] and all(get(n) == 200 for n in (2, 3, 4)))
    check_scale("after promotion", (3, 0))
    enroll(6, "controller")
    wait("three ready voter views", agreed, timeout=120)
    check_scale("dedicated third vote", (3, 0))
    converged = clock()
    time.sleep(30.2)
    check_scale("settled", (3, 0))
    rows = machines()
    events = client._transport.paginate("/v3/events", query={"types": "machine.joined,machine.left"})
    lookup = {v: n for n, v in ids.items()}
    joins = sorted(lookup[e["data"]["machine_id"]] for e in events if e["type"] == "machine.joined")
    runs = client.jobs.runs.list("aws-machines")
    voters = sorted(n for n, row in rows.items() if row["voter"])
    require("stable membership", clock()-converged >= 30 and agreed() and voters == [1, 5, 6]
            and sorted(rows) == joins == list(ips) and len(events) == 6 and not runs
            and all(rows[n]["id"] == ids[n] for n in ids)
            and sorted(rows[n]["zone"] for n in voters) == zones,
            seconds=round(clock()-converged, 3), joins=joins, departures=len(events)-len(joins),
            voters=voters, voter_zones=[rows[n]["zone"] for n in voters], helper_runs=len(runs))


def main():
    global client, infra, facts, zones, min_workers
    with ThreadPoolExecutor(6) as pool:
        facts = dict(zip(ips, pool.map(prepare, ips)))
    zones = sorted({f["zone"] for f in facts.values()})
    subnets = sorted({f["subnet"] for f in facts.values()})
    require("verified IMDS layout", len(zones) == len(subnets) == len({f["zone_id"] for f in facts.values()}) == 3
            and len({f["instance"] for f in facts.values()}) == 6
            and all(facts[n][k] == facts[n+3][k] for n in (1, 2, 3) for k in ("zone", "zone_id", "subnet")),
            zones=zones)
    setup = cli(1, "setup", "--name", "vctl006", "--advertise", f"{ips[1]}:7400")
    url = f"https://{ips[1]}:7400"
    client = Cluster(url, api_key=setup["api_key"], timeout="15s")
    infra = Cluster(url, api_key=client.tokens.create(scope="infrastructure").value, timeout="15s")
    enroll(1, "controller")
    client.deploy(Updates(automatic=False))
    enroll(2, "worker", ingress=True)
    enroll(3, "worker", ingress=True)
    client.machines.label(ids[3], {"traffic": "yes"})
    # The release workflow normally pins a built-in image. As in the original
    # check, pin BusyBox for the dormant declaration. No role for launching
    # instances is requested. The daemon itself must verify the live subnets.
    helper = aws.Machines(facts[3]["kind"], subnets=subnets, private=True).to_dict()
    helper["on"] = ["capacity.needed"]
    min_workers = 2
    note("verifying subnets from m1 with runner instance role")
    client.deploy(MachineScale(min=2, max=3, zones=zones), Job.from_dict(helper))
    wait("two positive probes", lambda: not read("machine-scale")["impaired_zones"])
    check_scale("zoned floor", (2, 0))
    deploy("probe")
    wait("two ingress routes", lambda: get(2) == get(3) == 200)

    observer = Path(__file__).with_name("committed.py")
    with subprocess.Popen(["sudo", "-n", "python3", "-I", str(observer)], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as db:
        initial = db.stdout.readline()
        require("read-only observer started", bool(initial))
        with ThreadPoolExecutor(2) as pool:
            load = pool.submit(traffic)
            monitor = pool.submit(sample)
            try:
                exercise()
            finally:
                stop.set()
                remaining, _ = db.communicate("end\n", timeout=10)
                if db.returncode == 0:
                    check_commits((initial+remaining).splitlines())
                else:
                    note("read-only observer ended early", False)
                load.result()
                monitor.result()


try:
    main()
except Exception as exc:
    frames = [(frame.name, frame.lineno) for frame in traceback.extract_tb(exc.__traceback__)]
    note("interrupted", False, frames=frames, error=type(exc).__name__,
         stage=str(exc) if type(exc) is RuntimeError else None, status=getattr(exc, "status", None),
         subnet_denial="DescribeSubnets" in str(exc) and "403" in str(exc))
print("RESULT", "failed" if failures else "passed", "supported three-zone promotion only")
sys.exit(int(bool(failures)))
