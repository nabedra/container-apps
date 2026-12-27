"""VCTL-003. Real Docker machines, a local registry and read-only log observations."""
import concurrent.futures
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid

from nabedra_container_apps import App, Route, Volume
from nabedra_container_apps._key import ApiKey


clock = time.monotonic
start = clock()
failed = []
lock = threading.Lock()
subnet = os.environ["LIVE_SUBNET_PREFIX"]
prefix = os.environ["LIVE_PREFIX"]
image = sys.argv[1]
admin = ingress = "A"
domain = "probe.vctl003.test"
addresses = {alias: f"{subnet}.{11+i}" for i, alias in enumerate("ABCDE")}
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


def vote_ids(letters):
    return sorted(members[ch] for ch in letters)


def stage(name, active, voters, t, stalled=False):
    want = 3 if len(active) >= 3 else 1

    def settled():
        view = api("cluster/status")
        rows = machines()
        if (set(a for a, m in rows.items() if m["state"] == "active") != set(active)
                or any(m["state"] not in ("joining", "active") for m in rows.values())):
            return
        for a, row in rows.items():
            members.setdefault(a, row["id"])
        if stalled and any(rows[a]["raft_role"] != "learner" for a in "BC"):
            return
        if not voters and len(view["voter_ids"]) == 1:
            winner = next((a for a in active if rows[a]["id"] in view["voter_ids"]), "")
        else:
            winner = voters
        if (winner and sorted(view["voter_ids"]) == vote_ids(winner)
                and view["voters_ready"] == len(winner) and view["voters_target"] == want
                and view["leader_id"] in view["voter_ids"] and view["quorum_available"]):
            return winner

    try:
        winner = wait(name, settled, t + 180)
    except RuntimeError:
        view = api("cluster/status")
        record(name, False, seconds=elapsed(t), votes=view["voter_ids"], target=view["voters_target"],
               action=view["voter_action"], blocker=view["voter_blocker"],
               machines={a: [m["state"], m["role"], m["raft_role"]] for a, m in machines().items()})
        raise
    seconds = elapsed(t)
    keys = ("voters_current", "voters_ready", "voters_target", "voter_action", "voter_blocker",
            "voter_zones", "leader_id", "voter_ids", "quorum_available")
    fields = ("id", "address", "constraint", "role", "voter", "raft_role", "zone", "state")
    view = api("cluster/status")
    local = cli(admin, "status")["cluster"]
    rows = machines()
    local_rows = machines(cli(admin, "machines"))
    same = (all(local[k] == view[k] for k in keys) and set(rows) == set(local_rows)
            and all(m[k] == local_rows[a][k] for a, m in rows.items() for k in fields))
    counts = [view[k] for k in keys[:3]]
    action, blocker = ("grow", "standbys catching up") if stalled else (
        "steady", "reduced zone protection" if want == 3 else None)
    valid = (seconds <= 180 and counts == [len(winner), len(winner), want]
             and view["voter_action"] == action and view["voter_blocker"] == blocker
             and view["voter_zones"] == 0 and view["quorum_available"]
             and sorted(view["voter_ids"]) == vote_ids(winner))
    for a, row in rows.items():
        controller = a == "A" or (a in "BC" and (want == 3 or active == "BC"))
        valid &= (row["id"] == members[a] and row["zone"] is None
                  and row["constraint"] == ("controller" if a == "A" else "auto")
                  and row["role"] == ("controller" if controller else "worker")
                  and row["voter"] == (a in winner)
                  and row["raft_role"] == (("leader" if row["id"] == view["leader_id"] else "follower")
                                           if a in winner else "learner" if controller else None))
    record(name, same and valid, seconds=seconds, cli_api_match=same,
           status={k: view[k] for k in keys}, machines={a: {k: row[k] for k in fields} for a, row in rows.items()})
    return winner


def invitation():
    return cli(admin, "machine", "invite")["value"] + "\n"


def join(a, *extra):
    cli(a, "join", "--advertise", addresses[a] + ":7400", *extra,
        data=invitation(), timeout=180)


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


def payload(first=False):
    # Compare both assigned addresses and pod addresses. Identify the actual bind
    # mount and its inode, then write once through the pod's mounted path.
    b = members["B"]
    identity = sql("A", "state", "SELECT id,install_id,block,json_extract(info,'$.advertise'),"
                   "json_extract(info,'$.addresses') FROM machine WHERE id='" + b + "'")
    pods = api("apps/resident/pods")["items"]
    pod, = [p for p in pods if p["machine_id"] == b and p["ready"]]
    lines = mx("B", "docker", "ps", "--no-trunc", "--format", '{{.ID}} {{.Label "nca.alloc"}}').stdout
    container, = [line.split()[0] for line in lines.splitlines() if " resident/" in line]
    mounts = json.loads(mx("B", "docker", "inspect", "-f", "{{json .Mounts}}", container).stdout)
    mount, = [m["Source"] for m in mounts if m["Destination"] == "/disk"]
    if first:
        mx("B", "docker", "exec", container, "sh", "-ec", "echo retained >/disk/probe")
    file_id = mx("B", "stat", "-c", "%d:%i", mount + "/probe").stdout.strip()
    data = mx("B", "docker", "exec", container, "cat", "/disk/probe").stdout.strip()
    return dict(identity=identity, pod=pod["id"], generation=pod["generation"],
                addresses=pod["addresses"], container=container, volume=mount, inode=file_id, retained=data == "retained")


def index(alias):
    return int(sql(alias, "raft", "SELECT coalesce(max(idx),-1) FROM log"))


def growth():
    # Only packets from A to C's server port are lost. Outbound worker renewal,
    # UDP heartbeats, and API responses to C's own connections remain possible.
    mx("C", "nft", "-f", "-", data=(
        "add table inet vctl\n"
        "add chain inet vctl stall { type filter hook input priority -100; policy accept; }\n"
        f"add rule inet vctl stall ip saddr {addresses['A']} tcp dport 7400 counter drop\n"))
    t = clock()
    join("C", "--reserve-cpu", "0.75")
    stage("C and B learners", "ABC", "A", t, stalled=True)
    stall = clock()
    point = int(sql("A", "state", "SELECT log_idx FROM applied"))
    samples = []
    while True:
        status = api("cluster/status")
        samples.append([elapsed(stall), status["voter_ids"], index("B"), index("C")])
        if samples[-1][0] >= 15:
            break
        time.sleep(min(0.7, max(0, 15 - elapsed(stall))))
    rules = mx("C", "nft", "list", "chain", "inet", "vctl", "stall").stdout
    dropped = int(re.search(r"counter packets (\d+)", rules)[1])
    record("replication blocked", dropped > 0 and samples[-1][2] >= point
           and all(row[1] == vote_ids("A") and row[3] < point for row in samples),
           applied_point=point, dropped=dropped, samples=samples)

    # Read C's local log every 10 ms until it has the point. Keep the
    # observation clock in the same Linux VM as the leader's journal.
    watcher = "while :; do n=$(sqlite3 -readonly /var/lib/nca/raft.db 'select coalesce(max(idx),-1) from log'); " \
              f'if [ "$n" -ge {point} ]; then echo "$n" "$(($(date +%s%N)/1000))"; exit; fi; sleep .01; done'
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        future = pool.submit(mx, "C", "timeout", "75", "sh", "-c", watcher, timeout=80, check=False)
        release = clock()
        mx("C", "nft", "delete", "table", "inet", "vctl")
        stage("growth", "ABC", "ABC", release)
        seen = future.result().stdout.split()
    journal = mx("A", "journalctl", "--no-pager", "-u", "nca", "-o", "json",
                 "--grep", "propose voting group", check=False).stdout
    proposals = []
    for line in journal.splitlines():
        obj = json.loads(line)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", obj["MESSAGE"])
        if "growth" in msg and (match := re.search(r"through=(\d+)", msg)):
            proposals.append((int(match[1]), int(obj["__REALTIME_TIMESTAMP"])))
    through, when = proposals[0] if proposals else (-1, 0)
    copied, at = map(int, seen) if len(seen) == 2 else (-1, 0)
    record("both copied before proposal", 0 < through <= min(samples[-1][2], copied)
           and 0 < at < when and copied >= point, through=through, b_before_release=samples[-1][2],
           c_copied=copied, c_time_us=at, proposal_time_us=when)


def main():
    global admin, ingress, domain, key
    t = clock()
    setup = cli("A", "setup", "--name", "vctl003", "--advertise", addresses["A"] + ":7400", timeout=180)
    key = ApiKey.parse(setup["api_key"])
    stage("setup", "A", "A", t)
    # Once there is a trusted standby, a sole voter can hand over safely.
    # The actual no-successor removal control therefore belongs here.
    reject = mx("A", "nca", "--context", "local", "--json", "machine", "remove", members["A"], check=False)
    refused = "only voter" in reject.stderr + reject.stdout
    record("last voter removal", reject.returncode != 0 and refused, rc=reject.returncode, only_voter=refused)
    stage("after refusal", "A", "A", clock())
    if not deploy("probe", routes=[Route(domain, https=False)]):
        raise RuntimeError("initial route deployment")
    wait("healthy route", lambda: get_route("A", domain) == 200, clock() + 60)
    load = threading.Thread(target=traffic)
    load.start()
    try:
        t = clock()
        join("B", "--ingress")
        stage("join B", "AB", "A", t)
        t = clock()
        invitation()
        stage("unused invitation", "AB", "A", t)
        # Fail after registration, before B's would-be peer can store its
        # certificate and complete the authenticated first boot.
        mx("E", "mkdir", "-p", "/var/lib/nca/tls/ca.pem")
        t = clock()
        boot = mx("E", "nca", "--context", "local", "--json", "join", "--advertise",
                  addresses["E"] + ":7400", data=invitation(), timeout=180, check=False)
        joining = machines().get("E", {}).get("state")
        record("failed boot", boot.returncode != 0 and joining == "joining", rc=boot.returncode, state=joining)
        stage("after failed boot", "AB", "A", t)
        cli("A", "machine", "label", members["B"], "home=resident")
        if not deploy("resident", routes=[Route("resident.vctl003.test", https=False)], requires={"home": "resident"},
                      volumes={"/disk": Volume("data", type="local", size="64Mi")}):
            raise RuntimeError("resident deployment")
        before = payload(first=True)
        record("before promotion", before["retained"] and bool(before["addresses"]), **before)
        growth()
        after = payload()
        record("after promotion", before == after, **after)
        t = clock()
        join("D")
        stage("join D", "ABCD", "ABC", t)
        t = clock()
        samples = []
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            burst = [pool.submit(deploy, f"burst-{k}") for k in range(3)]
            while True:
                samples.append(api("cluster/status")["voter_ids"])
                if all(f.done() for f in burst):
                    break
                time.sleep(0.2)
            record("burst", all(f.result() for f in burst) and all(sorted(v) == vote_ids("ABC") for v in samples),
                   observations=len(samples), groups=sorted(set(tuple(v) for v in samples)))
        stage("after burst", "ABCD", "ABC", t)
        t = clock()
        cli("D", "machine", "leave", timeout=180)
        stage("leave D", "ABC", "ABC", t)
        leader = api("cluster/status")["leader_id"]
        if leader != members["A"]:
            raise RuntimeError("unexpected leader before leave")
        wait("survivor ingress", lambda: get_route("B", "resident.vctl003.test") == 200, clock() + 60)
        domain, ingress = "resident.vctl003.test", "B"
        admin = "B"
        t = clock()
        cli("A", "machine", "leave", timeout=180)
        winner = stage("leader left", "BC", "", t)
        admin = winner
        cli(winner, "machine", "label", members["B"], "handover=committed")
        committed = machines()["B"]["labels"].get("handover") == "committed"
        record("write after handover", committed and members[winner] != leader, old="A", new=winner, committed=committed)
        stage("post-write", "BC", winner, clock())
    finally:
        stop.set()
        load.join()


try:
    main()
except Exception as exc:
    frames = [(f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)]
    record("interrupted", False, error=type(exc).__name__, frames=frames,
           operation=str(exc) if type(exc) is RuntimeError else None)
sys.exit(int(bool(failed)))
