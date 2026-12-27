"""VCTL-004. All clocks are real. Only zone metadata and link cuts are simulated."""
import concurrent.futures
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid

from nabedra_container_apps import App, Cluster, Route
from nabedra_container_apps._key import ApiKey

SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
PREFIX = os.environ["LIVE_PREFIX"]
IMAGE = sys.argv[1]
ROUTE = "recovery.test"
CLOCK = time.monotonic
START = CLOCK()
IDS = {}
CLIENTS = {}
FAILURES = []
NODES = (1, 2, 3, 4)
PRINT_LOCK = threading.Lock()


def note(step, ok=True, **details):
    with PRINT_LOCK:
        if not ok:
            FAILURES.append(step)
        print(json.dumps(dict(t=round(CLOCK() - START, 3), step=step, ok=bool(ok), **details)))


def wait_for(name, test, seconds=100, interval=0.5):
    deadline = CLOCK() + seconds
    while CLOCK() < deadline:
        result = test()
        if result:
            return result
        time.sleep(interval)
    raise RuntimeError(name)


class Metadata(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        host = self.client_address[0].split(".")[-1]
        answer = {
            "/latest/meta-data/placement/availability-zone": "local-" + host,
            "/latest/meta-data/instance-id": "i-local" + host,
            "/latest/meta-data/instance-type": "fixture",
        }.get(self.path, "")
        self.reply(answer)

    def do_PUT(self):
        self.reply("local" if self.path == "/latest/api/token" else "")

    def reply(self, body):
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())


def ip(n):
    return f"{SUBNET}.{10+n}"


def mx(n, *args, data=None):
    p = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m{n}", *args], input=data,
                       text=True, capture_output=True, timeout=100)
    if p.returncode and not (args[0] == "journalctl" and p.returncode == 1 and not p.stdout):
        # Never log CLI input, responses, raw errors or arbitrary journal text.
        raise RuntimeError(f"m{n} {args[0]} returned {p.returncode}")
    return p.stdout.strip()


def cli(n, *args, data=None):
    return json.loads(mx(n, "nca", "--context", "local", "--json", *args, data=data))


def sql(n, db, query):
    return mx(n, "sqlite3", "-readonly", "-cmd", ".timeout 3000", f"/var/lib/nca/{db}.db", query)


def position(n):
    return int(sql(n, "raft", "SELECT coalesce(max(idx),0) FROM log"))


def reachability(n, target):
    return sql(n, "state", f"SELECT reachable,changed_at FROM machine WHERE id='{IDS[target]}'")


def membership(n, after):
    # Extract only voter sets and indexes. No command bodies leave the machine.
    query = f"""SELECT idx,json_extract(CAST(entry AS TEXT),'$.payload.Membership.configs')
        FROM log WHERE idx>{after} AND instr(CAST(entry AS TEXT),'"Membership"')>0 ORDER BY idx"""
    result = []
    for line in sql(n, "raft", query).splitlines():
        index, groups = line.split("|")
        if groups:
            result.append([int(index), [sorted(f"{i:016x}" for i in g) for g in json.loads(groups)]])
    return result


def firewall(n, peers, enable=True, probes=False, tcp_in=False):
    for peer in peers:
        for chain, flag in (("INPUT", "-s"), ("OUTPUT", "-d")):
            if tcp_in and chain != "INPUT":
                continue
            rule = ["iptables", "-w", "-I" if enable else "-D", chain, flag, ip(peer)]
            if probes:
                rule.extend(["-p", "udp", "--dport", "7400"])
            if tcp_in:
                rule.extend(["-p", "tcp", "--dport", "7400"])
            mx(n, *rule, "-j", "DROP")


def get(anchor):
    conn = http.client.HTTPConnection(ip(anchor), 80, timeout=4)
    try:
        conn.request("GET", "/", headers={"Host": ROUTE})
        reply = conn.getresponse()
        return [reply.status, reply.read().strip() == b"local-replica"]
    except (OSError, http.client.HTTPException):
        return [0, False]
    finally:
        conn.close()


def minority_write(key, n, target):
    # A single direct API request. No fallback or automatic retry to another machine.
    auth = ApiKey.parse(key)
    conn = http.client.HTTPSConnection(ip(n), 7400, context=auth.tls_context(), timeout=20)
    try:
        conn.request("POST", f"/v3/machines/{IDS[target]}:label",
                     json.dumps({"labels": {"minority": "forbidden"}}),
                     {"Authorization": "Bearer " + auth.bearer(), "X-NCA-API-Version": "3",
                      "Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())})
        reply = conn.getresponse()
        reply.read()
        return reply.status
    finally:
        conn.close()


class Traffic:
    def __init__(self, anchor, key):
        self.anchor = anchor
        self.key = key
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.requests = []
        self.writes = []
        self.start = CLOCK()
        self.thread.start()

    def deploy(self, sequence):
        begin = CLOCK()
        try:
            with Cluster(f"https://{ip(self.anchor)}:7400", api_key=self.key, timeout=10) as c:
                d = c.deploy(App(f"pulse-{sequence % 5}", image=IMAGE, command=["sleep", "1800"],
                                 env={"PULSE": str(sequence)}, port=None, requires={"serve": "here"},
                                 reserved_cpu=.05, reserved_memory="32Mi", stop_timeout="1s"))
                d.wait_ready(timeout="90s")
            outcome = "Ready"
        except Exception as exc:
            outcome = type(exc).__name__
        elapsed = CLOCK() - begin
        self.writes.append([sequence, round(begin - self.start, 3), outcome, round(elapsed, 3)])
        if outcome != "Ready" or elapsed > 90:
            note("deploy", False, sequence=sequence, outcome=outcome, seconds=elapsed)

    def request(self, sequence):
        timestamp = round(CLOCK() - self.start, 3)
        response = get(self.anchor)
        self.requests.append([sequence, timestamp, *response])

    def loop(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            i = 0
            while not self.stop.wait(max(0, self.start + i - CLOCK())):
                pool.submit(self.request, i)
                if i % 10 == 0:
                    pool.submit(self.deploy, i // 10)
                i += 1

    def finish(self):
        self.stop.set()
        self.thread.join()
        reads, writes = sorted(self.requests), sorted(self.writes)
        bad = [row for row in reads if row[2:] != [200, True]]
        ok = reads and writes and not bad and len(writes) == (len(reads) + 9) // 10
        note("majority traffic", ok and all(r[2] == "Ready" and r[3] <= 90 for r in writes),
             route=self.anchor, gets=len(reads), bad=bad, deployments=writes,
             max_get_schedule_error_s=max((abs(r[0]-r[1]) for r in reads), default=None))


def setup():
    key = cli(1, "setup", "--name", "vctl004", "--advertise", ip(1)+":7400")["api_key"]
    for n in NODES:
        if n > 1:
            role = "controller" if n < 4 else "auto"
            token = cli(1, "machine", "invite", "--role", role, "--max-uses", "1",
                        "--expires-in", "5m")["value"]
            cli(n, "join", "--peer", ip(1)+":7400", "--advertise", ip(n)+":7400",
                "--ingress", "--token-stdin", data=token + "\n")
        IDS[n] = cli(n, "status")["local"]["machine"]
        CLIENTS[n] = Cluster(f"https://{ip(n)}:7400", api_key=key, timeout=8)
        if n == 3:
            wait_for("three initial voters", lambda: CLIENTS[1].status().voters_ready == 3, 180)
    c = CLIENTS[1]
    wait_for("four active machines", lambda: sum(m.state == "active" for m in c.machines.list()) == 4)
    members = {m.id: [m.zone, m.constraint, m.role, m.voter] for m in c.machines.list()}
    st = c.status()
    note("starting membership", st.voter_zones == st.voters_target == 3 and
         st.voter_ids == sorted(IDS[n] for n in (1, 2, 3)) and
         members[IDS[4]][1:] == ["auto", "worker", False], ids=IDS, members=members,
         cluster=st.id, leader=st.leader_id)
    lost = next(n for n in NODES if IDS[n] == st.leader_id)
    live = [n for n in (1, 2, 3) if n != lost]
    anchor = live[0]
    c.machines.label(IDS[anchor], {"serve": "here"})
    app = App("steady", image=IMAGE, port=8080, health="/", scale=1, routes=[Route(ROUTE, https=False)],
              requires={"serve": "here"}, reserved_cpu=.05, reserved_memory="32Mi", stop_timeout="1s",
              command=["sh", "-ec", "mkdir -p /www; echo local-replica >/www/index.html; exec httpd -f -p 8080 -h /www"])
    c.deploy(app).wait_ready(timeout="90s")
    wait_for("healthy route", lambda: get(anchor) == [200, True])
    return key, lost, live, st


def sample(c, initial, allowed, duration):
    start = CLOCK()
    counts = {}
    while CLOCK() - start < duration:
        s = c.status()
        key = (s.id == initial.id, tuple(s.voter_ids), s.voters_target, s.quorum_available)
        counts[key] = counts.get(key, 0) + 1
        time.sleep(min(1, max(0, duration - (CLOCK() - start))))
    return all(k[0] and list(k[1]) == allowed and k[2] == 3 for k in counts), list(counts.items())


def observe_loss(anchor, initial, lost, since, replacement, deadline):
    c = CLIENTS[anchor]
    expected = initial.voter_ids
    progress = 0
    count = 0
    changed = []
    pos = position(lost)
    while CLOCK() < deadline:
        st = c.status()
        record = reachability(anchor, lost)
        count += 1
        if not changed or record != changed[-1][1]:
            changed.append([round(CLOCK()-since, 3), record])
        if st.voters_target != 3 or st.id != initial.id:
            note("preserve target and cluster", False, target=st.voters_target)
            break
        if st.voter_ids != expected:
            break
        if not replacement:
            # The spare has been added as a non-voting learner. TCP is blocked
            # from both incumbents, so it cannot have copied the log yet.
            groups = membership(anchor, baseline)
            if groups and groups[-1][1] == [expected]:
                break
        if CLOCK() - since >= progress:
            note("observing dual loss", since=round(CLOCK()-since, 2), ready=st.voters_ready,
                 target=st.voters_target, leader=st.leader_id, reachability=record,
                 lost_log_index=position(lost), voter_log_index=position(anchor))
            progress += 60
        time.sleep(1)
    elapsed = CLOCK()-since
    valid = (st.voter_ids == (replacement or expected) and st.quorum_available
             and st.voters_target == 3 and st.id == initial.id and len(changed) == 1
             and changed[0][1].startswith("0|") and elapsed >= 300 and CLOCK() <= deadline
             and pos == position(lost))
    note("replacement" if replacement else "standby copying", valid, elapsed=round(elapsed, 3),
         samples=count, committed_reachability=changed, isolated_index=position(lost),
         start_isolated_index=pos, voters=st.voter_ids, leader=st.leader_id)
    if not valid:
        raise RuntimeError("sustained loss")
    return st


def interrupt(live, previous):
    leader = next(n for n in live if IDS[n] == previous.leader_id)
    successor = next(n for n in live if n != leader)
    # Block old leader -> follower heartbeats, but allow votes and replies
    # initiated by the follower. Keep the two voters in the same cluster.
    # Freeze only the incumbent daemon at a matching log tail. This closes
    # the race with a concurrent write leaving it one unreplicated entry ahead.
    # The independent ingress and the replica keep running.
    pid = mx(leader, "systemctl", "show", "nca.service", "-p", "MainPID", "--value")
    if not pid.isdigit() or int(pid) < 2:
        raise RuntimeError("no main process")

    def synchronized_stop():
        mx(leader, "kill", "-STOP", pid)
        if position(leader) == position(successor):
            return True
        mx(leader, "kill", "-CONT", pid)
        return False

    wait_for("matching tails", synchronized_stop, seconds=20)
    try:
        firewall(successor, [leader], tcp_in=True)
        time.sleep(2.2)
    finally:
        mx(leader, "kill", "-CONT", pid)
    try:
        def elected():
            st = CLIENTS[successor].status()
            return st if st.quorum_available and st.leader_id == IDS[successor] else None
        new = wait_for("leadership change", elected, 30, interval=.2)
    finally:
        firewall(successor, [leader], False, tcp_in=True)
    note("interrupt catch-up", new.voter_ids == previous.voter_ids and new.voters_target == 3,
         old=previous.leader_id, leader=new.leader_id, voters=new.voter_ids)
    return successor


def decisions(live, initial, final, lost, checkpoint):
    logs = []
    for n in live:
        raw = mx(n, "journalctl", "--no-pager", "-o", "cat", "-u", "nca.service",
                 "--grep", "voting group|missing controller|state to standby")
        text = re.sub(r"\x1b\[[0-9;]*m", "", raw)
        for line in text.splitlines():
            if "sustained loss" in line or "lost=Some" in line:
                logs.append(line)
    # Keep only allowlisted decisions, never general journal or audit output.
    note("decision log", any("sustained loss" in r and "through=" in r and "lost=Some" in r
                             and "revision=" in r for r in logs), decisions=logs)
    copies = {n: membership(n, baseline) for n in [*live, 4]}
    history = copies[live[0]]
    expected = [[initial.voter_ids], [initial.voter_ids, final], [final]]
    ok = [r[1] for r in history] == expected and all(copy == history for copy in copies.values())
    note("applied majority transition", ok and checkpoint < history[-2][0],
         standby_copied_through=checkpoint, old_quorum=live, new_quorum=live+[4], copies=copies)
    fence = {}
    for n in [*live, 4]:
        value = sql(n, "state", f"SELECT hex(value) FROM raft_meta WHERE key='replaced/{IDS[lost]}'")
        fence[n] = int(value or "0", 16)
    note("predecessor excluded by final membership index",
         bool(history) and all(f == history[-1][0] for f in fence.values()), indexes=fence)


def majority(key, lost, live, initial):
    global baseline
    anchor = live[0]
    c = CLIENTS[anchor]
    peers = live + [4]
    baseline = position(anchor)
    final = sorted(IDS[n] for n in peers)
    firewall(lost, peers, probes=True)
    start = CLOCK()
    ok, samples = sample(c, initial, initial.voter_ids, 15)
    counters = mx(lost, "iptables", "-nvxL", "INPUT")
    packets = sum(int(l.split()[0]) for l in counters.splitlines()
                  if "DROP" in l and "udp" in l and "dpt:7400" in l)
    firewall(lost, peers, False, probes=True)
    note("only UDP probes lost", ok and packets > 0 and position(lost) > baseline,
         seconds=round(CLOCK()-start, 3), dropped=packets, before=baseline,
         after=position(lost), samples=samples)
    wait_for("probe recovery", lambda: c.status().voters_ready == 3 and
             c.machines.get(IDS[lost]).state == "active")
    firewall(lost, peers)
    start = CLOCK()
    ok, samples = sample(c, initial, initial.voter_ids, 30)
    isolated_for = CLOCK() - start
    firewall(lost, peers, False)
    wait_for("temporary isolation recovers", lambda: c.status().voters_ready == 3 and
             c.machines.get(IDS[lost]).state == "active" and CLIENTS[lost].status().quorum_available)
    note("temporary leader isolation and heal", ok and membership(anchor, baseline) == [],
         isolated_s=round(isolated_for, 3), elapsed_with_heal=round(CLOCK()-start, 3), samples=samples,
         healed_reachability=reachability(anchor, lost), leader=c.status().leader_id)
    firewall(lost, peers)
    start = CLOCK()
    wait_for("lost reachability", lambda: reachability(anchor, lost).startswith("0|")
             and not CLIENTS[lost].status().quorum_available and c.status().quorum_available)
    # Deny only connections initiated by incumbents to the spare. The spare
    # still polls, claims its authorization, activates and receives UDP probes.
    firewall(4, live, tcp_in=True)
    c.machines.label(IDS[anchor], {"majority": "committed"})
    outcome = minority_write(key, lost, anchor)
    synced = all(CLIENTS[n].machines.get(IDS[anchor]).labels.get("majority") == "committed" for n in live)
    targets = [CLIENTS[n].status().voters_target for n in live+[lost]]
    note("isolated voter refused, majority committed", synced and outcome in (503, 504) and targets == [3]*3,
         minority_http=outcome, majority_copies=live, targets=targets)
    previous = observe_loss(anchor, initial, lost, start, None, start+600)
    lag = position(4)
    point = position(anchor)
    role = c.machines.get(IDS[4])
    note("automatic spare held behind", lag < point and role.role == "controller" and not role.voter,
         spare_index=lag, leader_side_index=point, role=role.role, voter=role.voter)
    successor = interrupt(live, previous)
    firewall(4, live, False, tcp_in=True)
    restored = CLOCK()
    c.machines.label(IDS[anchor], {"after-change": "committed"})
    wait_for("learner catch-up", lambda: position(4) >= point and
             CLIENTS[4].machines.get(IDS[anchor]).labels.get("after-change") == "committed")
    checkpoint = position(4)
    note("caught up before voting", c.status().voter_ids == initial.voter_ids,
         copied=checkpoint, earlier_index=point)
    observe_loss(successor, initial, lost, restored, final, restored+600)
    wait_for("replicated final", lambda: all(CLIENTS[n].status().voter_ids == final for n in peers))
    decisions(live, initial, final, lost, checkpoint)
    firewall(lost, peers, False)
    start = CLOCK()
    ok, samples = sample(c, initial, final, 30)
    machines = c.machines.list()
    old = next(m for m in machines if m.id == IDS[lost])
    retained = all(CLIENTS[n].status().voter_ids == final for n in NODES)
    stable = all(membership(n, baseline) == membership(anchor, baseline) for n in NODES)
    labels = [CLIENTS[n].machines.get(IDS[anchor]).labels for n in NODES]
    kept = all("minority" not in row and row.get("majority") == "committed" for row in labels)
    note("heal without re-entry", ok and retained and stable and kept and len(machines) == 4 and
         old.role == "controller" and old.state == "active" and not old.voter,
         seconds=round(CLOCK()-start, 3), machine_count=len(machines), role=old.role,
         state=old.state, vote=old.voter, samples=samples, rejected_write_absent=kept,
         same_final_on_all=retained, history_equal=stable)
    return final


def no_majority(live, initial, final):
    nodes = live + [4]
    anchor = live[0]
    before = position(anchor)
    for n in nodes:
        firewall(n, [other for other in NODES if n != other])
    start = CLOCK()
    checks = []
    while CLOCK()-start < 15:
        round_start = CLOCK()
        rows = [CLIENTS[n].status() for n in nodes]
        served = get(anchor)
        stable = all(r.id == initial.id and r.voter_ids == final and r.voters_target == 3 for r in rows)
        paused = all(not r.quorum_available and r.voter_action == "wait"
                     and r.voter_blocker == "lost majority" for r in rows)
        checks.append([round(CLOCK()-start, 3), stable, paused, served])
        time.sleep(max(0, min(1-(CLOCK()-round_start), 15-(CLOCK()-start))))
    elapsed = CLOCK()-start
    for n in nodes:
        firewall(n, [other for other in NODES if n != other], False)
    unchanged = not membership(anchor, before)
    note("all voters isolated", unchanged and all(r[1] and r[3] == [200, True] for r in checks)
         and all(r[2] for r in checks if r[0] > 4) and checks[-1][2],
         seconds=round(elapsed, 3), samples=checks, no_edits=unchanged)


def main():
    key, lost, live, initial = setup()
    traffic = Traffic(live[0], key)
    try:
        final = majority(key, lost, live, initial)
    finally:
        traffic.finish()
    no_majority(live, initial, final)


with ThreadingHTTPServer((SUBNET+".1", 8081), Metadata) as fixture:
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    try:
        main()
    except Exception as exc:
        frames = [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__]
        note("interrupted", False, kind=type(exc).__name__, lines=frames,
             operation=str(exc) if type(exc) is RuntimeError else None)
    finally:
        fixture.shutdown()
        for client in CLIENTS.values():
            client.close()
sys.exit(bool(FAILURES))
