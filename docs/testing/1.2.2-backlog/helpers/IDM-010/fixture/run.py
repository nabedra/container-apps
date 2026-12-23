#!/usr/bin/env python3
"""IDM-010 collection with the repeating fixture build on the two machines that run the pods (``up.sh``).
Collects raw data; ``analyse.py`` judges it.

    run.py A OUT_DIR SEED...     part A: the seeds, four at a time (two on m4, two on m5), each on its own app
    run.py B OUT_DIR SECONDS     part B: m4 and m5 back to the product binary, resync_interval 5 s on all five,
                                 one steady app of 5 pods, SECONDS in which nothing is asked
    run.py PROBE OUT_DIR         shake-out only: the samplers' time limit against a daemon that does not answer
    run.py LOGS OUT_DIR          the voters' lines for forwarded writes and the fixture's own lines

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, PYTHONPATH=<checkout>/sdk/python/src, PRODUCT_BIN.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import lib  # noqa: E402
from lib import live, mx, mid, wall  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

VOTERS = lib.VOTERS
WORKERS = ["m4", "m5"]
LABEL = "idm10"
PHASES = ["ready", "failed", "stopped"]
ANSI = re.compile(r"\x1b\[[0-9;]*m")
FIXTURE = re.compile(r"IDM010FIXTURE (plan|send \d+|done|no voter) app=(\S+) status=(\w+) removed=(\w+) allocated_at=(\d+) nth=(\d+) sends=(\d+)(.*)")
T_START = time.time()
OUT = None
LOGF = None
LOCK = threading.Lock()
CHANGE = threading.Lock()
RETRIES = []
CHANGES = []
CLIENTS = {}
LIMIT = 1.0  # s: the time limit of one request of the samplers
DOWN = []  # every stop of a voter's daemon: {voter, seed, t_stop, t_start (when the start was asked for)}


def say(*a):
    line = f"{time.time() - T_START:8.1f}s " + " ".join(str(x) for x in a)
    with LOCK:
        print(line, flush=True)
        if LOGF:
            LOGF.write(line + "\n")
            LOGF.flush()


def client(m):
    if m not in CLIENTS:
        CLIENTS[m] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())
    return CLIENTS[m]


def missing(e):
    return "not_found" in repr(e) or "NotFound" in type(e).__name__


def api(what, fn):
    """``fn(client)`` through a voter; an error that is not not_found is sent again, to the next voter, for up to
    30 s (a cluster that is electing answers 503). Every retry is counted."""
    end = time.time() + 30
    i = 0
    while True:
        m = ["m2", "m1", "m3"][i % 3]
        try:
            return fn(client(m))
        except Exception as e:  # noqa: BLE001
            if missing(e) or time.time() > end:
                raise
            RETRIES.append({"t": round(wall(), 3), "what": what, "voter": m, "error": f"{type(e).__name__}: {str(e)[:120]}"})
            i += 1
            time.sleep(1)


def rows(sql, db="state.db", voter=None, tries=30):
    """Rows of a query on ``voter``'s database, or on the first voter that answers."""
    last = None
    for n in range(tries):
        for m in ([voter] if voter else VOTERS):
            try:
                return lib.sql_rows(m, db, sql)
            except Exception as e:  # noqa: BLE001
                last = e
        time.sleep(1)
    raise last


def status_of(m):
    return live.cli(m, "cluster", "status")


def leader_now(exclude=None):
    for m in VOTERS:
        if m == exclude:
            continue
        try:
            st = status_of(m)
            if st.get("leader_id"):
                return "m" + str(int(st["leader_id"], 16))
        except Exception:  # noqa: BLE001
            pass
    return None


def cluster_ok():
    for m in VOTERS:
        try:
            items = live.cli(m, "machines")["items"]
            st = status_of(m)
            return len(items) == 5 and all(i["state"] == "active" for i in items) and len(st["voter_ids"]) == 3 and bool(st.get("quorum_available"))
        except Exception:  # noqa: BLE001
            continue
    return False


class Fixture(threading.Thread):
    """Follows the daemon's journal of a machine that runs the fixture build and keeps the fixture's lines."""

    def __init__(self, m):
        super().__init__(daemon=True)
        self.m, self.lines = m, []
        self.p = subprocess.Popen(["docker", "exec", f"{lib.PREFIX}-{m}", "journalctl", "-u", "nca", "-f", "-n", "0", "-o", "cat", "--no-pager"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
        self.start()

    def run(self):
        for line in self.p.stdout:
            line = ANSI.sub("", line)
            found = FIXTURE.search(line)
            if found:
                what, app, status, removed, alloc, nth, sends, rest = found.groups()
                self.lines.append({"t": wall(), "m": self.m, "what": what, "app": app, "status": status, "removed": removed == "true",
                                   "allocated_at": int(alloc), "nth": int(nth), "sends": int(sends), "rest": rest.strip()})


FIX = {}


def fixture_lines(app, what=None, status=None, removed=None):
    out = []
    for f in FIX.values():
        for x in list(f.lines):
            if x["app"] == app and (what is None or x["what"] == what) and (status is None or x["status"] == status) and (removed is None or x["removed"] == removed):
                out.append(x)
    return out


def settled(app):
    return len(fixture_lines(app, "plan")) == len(fixture_lines(app, "done"))


def pod_view(cluster, app):
    """[(pod id, machine, state, ready, generation)] of the app now; [] when the app is gone."""
    try:
        return [(p.id, (p.machine_id or "--")[-2:], str(p.state), p.ready, p.generation) for p in cluster.apps.pods(app)]
    except Exception as e:  # noqa: BLE001
        if missing(e):
            return []
        raise


class Reader:
    """`apps.pods` through one voter. A request is sent once and waits at most LIMIT seconds; the SDK's own further
    attempts are switched off, so that each one is seen here. Whoever gets no answer counts it and asks again."""

    def __init__(self, voter):
        self.cluster = Cluster(f"https://{live.ip_of(voter)}:7400", api_key=live.api_key(), timeout=LIMIT)
        call = self.cluster._transport._call
        self.cluster._transport._call = lambda *a, **k: call(*a, **{**k, "attempts": 1})

    def ask(self, app):
        """(sent, answered, view, None), or (sent, given up, None, error)."""
        sent = wall()
        try:
            view, error = pod_view(self.cluster, app), None
        except Exception as e:  # noqa: BLE001
            view, error = None, f"{type(e).__name__}: {str(e)[:100]}"
        return round(sent, 3), round(wall(), 3), view, error


class Sampler(threading.Thread):
    """`apps.pods(app)` through one voter, asked every 0.3 s. ``samples``: (sent, answered, view)."""

    def __init__(self, voter, app):
        super().__init__(daemon=True)
        self.voter, self.app = voter, app
        self.reader = Reader(voter)
        self.samples, self.errors = [], []
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            sent, answered, view, error = self.reader.ask(self.app)
            if error is None:
                self.samples.append((sent, answered, view))
            else:
                self.errors.append((sent, answered, error))
            self.stop_flag.wait(0.3)

    def back(self):
        """It has an answer to a request sent after the last start of its voter's daemon."""
        stops = [x for x in list(DOWN) if x["voter"] == self.voter]
        return not stops or bool(stops[-1]["t_start"] and self.samples and self.samples[-1][0] > stops[-1]["t_start"])


def all_ready(app, n):
    v = api("pods", lambda c: pod_view(c, app))
    return len(v) == n and all(p[3] and p[2] == "ready" for p in v)


def event_rows(app, c0, voter):
    return rows(f"select seq, type, data from event where seq > {c0} and data like '%\"app_id\":\"{app}\"%' order by seq;", voter=voter)


def pod_events(app, c0):
    return [r.split("|")[1] for r in rows(f"select seq, type from event where seq > {c0} and data like '%\"app_id\":\"{app}\"%' and type in ('pod.ready','pod.failed','pod.stopped') order by seq;")]


def alloc_rows(app, voter):
    return rows(f"select instance, machine, generation, allocated_at, state, status, changed_at from allocation where instance like '{app}/%' order by instance, generation, allocated_at;", voter=voter)


def until(what, predicate, timeout, every=0.3):
    end = time.time() + timeout
    while True:
        try:
            if predicate():
                return
        except Exception as e:  # noqa: BLE001
            RETRIES.append({"t": round(wall(), 3), "what": what, "error": f"{type(e).__name__}: {str(e)[:120]}"})
        if time.time() > end:
            raise TimeoutError(f"{what}: not true after {timeout} s")
        time.sleep(every)


def read_phase(raw, name, app, c0):
    """Allocation rows and events of each voter, once the three agree (a voter that was restarted catches up)."""
    end = time.time() + 30
    while True:
        alloc = {m: alloc_rows(app, m) for m in VOTERS}
        events = {m: event_rows(app, c0, m) for m in VOTERS}
        if (alloc["m1"] == alloc["m2"] == alloc["m3"] and events["m1"] == events["m2"] == events["m3"]) or time.time() > end:
            break
        time.sleep(1)
    raw["phases"][name]["alloc"] = alloc
    raw["phases"][name]["events"] = events


def change_leader(seed, app, phase, record):
    """Once the fixture has begun to repeat the phase's report: stop the leader's daemon, wait until another voter
    names another leader, start the daemon again."""
    want = {"ready": {"status": "Ready", "removed": False}, "failed": {"status": "Failed", "removed": False}, "stopped": {"removed": True}}[phase]
    end = time.time() + 150
    while time.time() < end and not fixture_lines(app, "plan", **want):
        time.sleep(0.05)
    if time.time() >= end:
        record["error"] = "the phase's report never came"
        return
    with CHANGE:
        old = leader_now()
        record.update({"seed": seed, "phase": phase, "old": old, "t_stop": wall()})
        down = {"voter": old, "seed": seed, "t_stop": wall(), "t_start": None}
        DOWN.append(down)
        mx(old, "systemctl", "stop", "nca")
        try:
            until("another leader", lambda: leader_now(exclude=old) not in (None, old), 30, every=0.2)
            record["new"] = leader_now(exclude=old)
            record["t_new"] = wall()
        finally:
            down["t_start"] = wall()
            mx(old, "systemctl", "start", "nca")
        until("cluster ok", cluster_ok, 120, every=1)
        record["t_ok"] = wall()
        CHANGES.append(dict(record))
        say("leader change", json.dumps(record))


def run_seed(seed):
    m = "m4" if seed % 2 == 1 else "m5"
    app = f"idm10-s{seed:02d}"
    change = PHASES[(seed // 5 - 1) % 3] if seed % 5 == 0 else None
    raw = {"seed": seed, "machine": m, "app": app, "leader_change_planned": change, "load_start": lib.loadavg(), "leader_start": leader_now(), "phases": {}}
    c0 = int(rows("select coalesce(max(seq),0) from event;")[0])
    raw["event_cursor_before"] = c0
    record, changer = {}, None
    if change:
        changer = threading.Thread(target=change_leader, args=(seed, app, change, record))
        changer.start()
    samplers = [Sampler(v, app) for v in VOTERS]
    for s in samplers:
        s.start()
    try:
        # phase ready
        raw["phases"]["ready"] = {"t0": wall()}
        decl = App(app, image=lib.IMAGE, command=lib.COMMAND, port=8080, health="/h", scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
                   stop_timeout="2s", requires={LABEL + m: "1"})
        api("deploy", lambda c: c.deploy(decl))
        until(f"{app} ready reported and repeated", lambda: fixture_lines(app, "done", "Ready", False) and settled(app) and all_ready(app, 1), 150)
        raw["phases"]["ready"]["t_done"] = wall()
        time.sleep(3)
        raw["phases"]["ready"]["pods"] = api("pods", lambda c: pod_view(c, app))
        read_phase(raw, "ready", app, c0)
        time.sleep(1)
        raw["phases"]["ready"]["t1"] = wall()
        # phase failed
        pod = raw["phases"]["ready"]["pods"][0]
        cname = f"nca-{app}-main-{pod[0].split(':')[1]}-g{pod[4]}"
        raw["phases"]["failed"] = {"t0": wall(), "pod": pod[0], "container": cname}
        r = lib.sh("docker", "exec", f"{lib.PREFIX}-{m}", "docker", "kill", cname)
        raw["phases"]["failed"]["kill"] = {"t": wall(), "rc": r.returncode}

        def back():
            events = pod_events(app, c0)
            if "pod.failed" not in events:
                return False
            last_failed = len(events) - 1 - events[::-1].index("pod.failed")
            return ("pod.ready" in events[last_failed:] and fixture_lines(app, "done", "Failed", False)
                    and len(fixture_lines(app, "done", "Ready", False)) >= 2 and settled(app) and all_ready(app, 1))

        until(f"{app} failed, ready again and repeated", back, 180)
        raw["phases"]["failed"]["t_done"] = wall()
        time.sleep(3)
        raw["phases"]["failed"]["pods"] = api("pods", lambda c: pod_view(c, app))
        read_phase(raw, "failed", app, c0)
        time.sleep(1)
        # phase stopped
        raw["phases"]["stopped"] = {"t0": wall()}
        try:
            api("remove", lambda c: c.apps.remove(app))
        except Exception as e:  # noqa: BLE001
            if not missing(e):
                raise
        until(f"{app} removal repeated and pods gone",
              lambda: fixture_lines(app, "done", removed=True) and settled(app) and api("pods", lambda c: pod_view(c, app)) == [], 150)
        time.sleep(3)
        read_phase(raw, "stopped", app, c0)
        raw["phases"]["stopped"]["t1"] = wall()
    finally:
        # a voter that was stopped is read until it answers again
        end = time.time() + 90
        while time.time() < end and not all(s.back() for s in samplers):
            time.sleep(0.3)
        for s in samplers:
            s.stop_flag.set()
        for s in samplers:
            s.join(timeout=15)
        if changer:
            changer.join(timeout=200)
        raw["samples"] = {s.voter: s.samples for s in samplers}
        raw["sampler_errors"] = {s.voter: s.errors for s in samplers}
        raw["down"] = [dict(x) for x in DOWN]
        raw["leader_change"] = record
        raw["fixture"] = fixture_lines(app)
        end = time.time() + 30
        while True:
            logs = {v: [list(x.split("|", 1)) for x in rows(f"select idx, cast(entry as text) from log where cast(entry as text) like '%\"{app}/%' order by idx;", db="raft.db", voter=v)] for v in VOTERS}
            if logs["m1"] == logs["m2"] == logs["m3"] or time.time() > end:
                break
            time.sleep(1)
        raw["log_entries"] = {v: [c for idx, text in logs[v] for c in lib.parse_entry(int(idx), text)] for v in VOTERS}
        raw["load_end"] = lib.loadavg()
        raw["leader_end"] = leader_now()
        with open(os.path.join(OUT, f"seed-{seed:02d}.json"), "w") as f:
            json.dump(raw, f)
    say(f"seed {seed} done: load {raw['load_end'][0]} leader {raw['leader_end']}")


def set_key(m, key, seconds):
    """One duration key of /etc/nca/config.json of machine ``m`` (the daemon is restarted), read back."""
    path = "/etc/nca/config.json"
    before = json.loads(mx(m, "cat", path))
    after = dict(before)
    after[key] = {"secs": int(seconds), "nanos": 0}
    mx(m, "tee", path, input=json.dumps(after, indent=2) + "\n")
    mx(m, "systemctl", "restart", "nca")
    until(f"nca answers on {m}", lambda: json.loads(mx(m, "nca", "--json", "status", check=False)).get("daemon") == "running", 90, every=2)
    read_back = json.loads(mx(m, "cat", path))
    return {"key": key, "before": before.get(key), "read_back": read_back.get(key),
            "other_keys_unchanged": {k: v for k, v in read_back.items() if k != key} == {k: v for k, v in before.items() if k != key},
            "resync_interval": read_back.get("resync_interval")}


def part_a(seeds):
    until("cluster ok", cluster_ok, 180, every=3)
    for m in WORKERS:
        r = lib.sh("docker", "exec", f"{lib.PREFIX}-m1", "nca", "--json", "machine", "label", mid(m), f"{LABEL}{m}=1")
        assert r.returncode == 0, r.stderr[:200]
    cfg = {}
    for m in WORKERS:
        cfg[m] = set_key(m, "start_backoff_min", 15)
        say("start_backoff_min", m, json.dumps(cfg[m]))
        until("cluster ok", cluster_ok, 180, every=3)
    json.dump(cfg, open(os.path.join(OUT, "config-part-a.json"), "w"), indent=1)
    time.sleep(10)
    for m in WORKERS:
        FIX[m] = Fixture(m)

    def lane(mine):
        for s in mine:
            try:
                run_seed(s)
            except Exception as e:  # noqa: BLE001
                say(f"seed {s} did not finish: {type(e).__name__}: {e}")
                with open(os.path.join(OUT, f"seed-{s:02d}.error"), "w") as f:
                    f.write(f"{type(e).__name__}: {e}\n")
                try:
                    api("remove", lambda c: c.apps.remove(f"idm10-s{s:02d}"))
                except Exception:  # noqa: BLE001
                    pass

    odd = [s for s in seeds if s % 2 == 1]
    even = [s for s in seeds if s % 2 == 0]
    lanes = [odd[0::2], even[0::2], odd[1::2], even[1::2]]
    threads = [threading.Thread(target=lane, args=(x,)) for x in lanes]
    for t in threads:
        t.start()
        time.sleep(1)
    for t in threads:
        t.join()
    for f in FIX.values():
        f.p.terminate()
    json.dump({"retries": RETRIES[:500], "retry_count": len(RETRIES), "leader_changes": CHANGES, "down": DOWN, "request_limit_s": LIMIT}, open(os.path.join(OUT, "part-a.json"), "w"), indent=1)
    say("part A done; load", lib.loadavg(), "retries", len(RETRIES), "leader changes", len(CHANGES))


def part_b(window):
    raw = {"window_s": window, "load_start": lib.loadavg()}
    until("cluster ok", cluster_ok, 180, every=3)
    for a in api("list", lambda c: c.apps.list()):
        if a.id.startswith("idm10-"):
            api("remove", lambda c, i=a.id: c.apps.remove(i))
    product = os.environ["PRODUCT_BIN"]
    for m in WORKERS:
        subprocess.run(["docker", "cp", product, f"{lib.PREFIX}-{m}:/usr/local/bin/nca.next"], check=True)
        mx(m, "mv", "-f", "/usr/local/bin/nca.next", "/usr/local/bin/nca")
    raw["resync"] = {}
    for m in ("m5", "m4", "m3", "m2", "m1"):
        raw["resync"][m] = set_key(m, "resync_interval", 5)
        say("resync", m, json.dumps(raw["resync"][m]))
        until("cluster ok", cluster_ok, 180, every=3)
    raw["binary_sha256"] = {m: mx(m, "sha256sum", "/usr/local/bin/nca").split()[0] for m in lib.ALL}
    raw["leader_before"] = leader_now()
    c_pre = int(rows("select coalesce(max(seq),0) from event;")[0])
    app = "idm10-steady"
    decl = App(app, image=lib.IMAGE, command=lib.COMMAND, port=8080, health="/h", scale=5, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="2s")
    api("deploy", lambda c: c.deploy(decl))
    until("5 ready pods", lambda: all_ready(app, 5) and pod_events(app, c_pre).count("pod.ready") >= 5, 180, every=1)
    pods0 = api("pods", lambda c: pod_view(c, app))
    raw["events_before_window"] = rows(f"select seq, type, data from event where seq > {c_pre} order by seq;", voter="m1")
    c0 = int(rows("select coalesce(max(seq),0) from event;", voter="m1")[0])
    t0 = wall()
    raw.update({"app": app, "event_cursor_window_start": c0, "pods_at_start": pods0, "t0": t0,
                "alloc_start": {m: alloc_rows(app, m) for m in VOTERS}, "leader_at_start": leader_now()})
    say("window starts", c0, pods0)
    entries, samples, unanswered = {}, [], []
    readers = {v: Reader(v) for v in VOTERS}

    def read_log():
        for x in rows(f"select idx, cast(entry as text) from log where cast(entry as text) like '%\"{app}/%' order by idx;", db="raft.db", voter="m1"):
            idx, _, text = x.partition("|")
            entries[int(idx)] = lib.parse_entry(int(idx), text)

    n = 0
    while wall() - t0 < window:
        t = wall()
        sample = {"t": round(t, 3), "pods": {}, "at": {}}
        for v in VOTERS:
            for _ in range(5):
                sent, answered, view, error = readers[v].ask(app)
                if error is None:
                    break
                unanswered.append((v, sent, answered, error))
                time.sleep(0.3)
            sample["pods"][v] = view if error is None else error
            sample["at"][v] = [sent, answered]
        samples.append(sample)
        if n % 4 == 0:
            read_log()
        n += 1
        time.sleep(max(0.0, 5.0 - (wall() - t)))
    read_log()
    raw["t1"] = wall()
    raw["samples"] = samples
    raw["unanswered"] = unanswered
    raw["alloc_end"] = {m: alloc_rows(app, m) for m in VOTERS}
    raw["events_after"] = {m: rows(f"select seq, type, data from event where seq > {c0} order by seq;", voter=m) for m in VOTERS}
    raw["leader_at_end"] = leader_now()
    raw["entries"] = [c for i in sorted(entries) for c in entries[i]]
    raw["load_end"] = lib.loadavg()
    with open(os.path.join(OUT, "part-b.json"), "w") as f:
        json.dump(raw, f)
    api("remove", lambda c: c.apps.remove(app))
    say("part B done; events after the window start:", {m: len(v) for m, v in raw["events_after"].items()})


def probe():
    """Shake-out only: a voter's daemon that takes a request and does not answer (SIGSTOP). The sampler has to give
    the request up after LIMIT and get the answer once the daemon runs again."""
    leader = leader_now()
    m = next(v for v in VOTERS if v != leader)
    reader = Reader(m)
    first = reader.ask("idm10-none")
    mx(m, "systemctl", "kill", "--kill-whom=main", "-s", "STOP", "nca")
    try:
        held = reader.ask("idm10-none")
    finally:
        mx(m, "systemctl", "kill", "--kill-whom=main", "-s", "CONT", "nca")
    again = [None, None, None, "not asked"]
    for _ in range(100):
        again = reader.ask("idm10-none")
        if again[3] is None:
            break
        time.sleep(0.3)
    waited = round(held[1] - held[0], 3)
    ok = first[3] is None and held[3] is not None and LIMIT - 0.1 <= waited <= LIMIT + 0.5 and again[3] is None
    say("probe", m, "stopped: gave up after", waited, "s with", held[3], "; then answered:", again[3] is None, "; probe", "holds" if ok else "does not hold")
    if not ok:
        raise SystemExit(1)


def logs():
    forwarded = {}
    for v in VOTERS:
        text = ANSI.sub("", mx(v, "cat", "/var/log/nca-voter.log", timeout=300))
        forwarded[v] = sorted(int(i) for i in re.findall(r"committed a write another controller forwarded index=(\d+)", text))
        other = [x for x in text.splitlines() if "another controller forwarded" not in x]
        with open(os.path.join(OUT, f"voter-{v}-warnings.log"), "w") as f:
            f.write("\n".join(other[-2000:]) + "\n")
        say("voter", v, "forwarded writes logged", len(forwarded[v]), "warnings and errors", len(other))
    json.dump(forwarded, open(os.path.join(OUT, "forwarded.json"), "w"))


def main():
    global OUT, LOGF
    mode = sys.argv[1]
    OUT = os.path.abspath(sys.argv[2])
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, f"run-{mode}.log"), "a")
    if mode == "A":
        part_a([int(x) for x in sys.argv[3:]])
    elif mode == "B":
        part_b(int(sys.argv[3]))
    elif mode == "PROBE":
        probe()
    elif mode == "LOGS":
        logs()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
