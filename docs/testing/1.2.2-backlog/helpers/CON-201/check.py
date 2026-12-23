#!/usr/bin/env python3
"""CON-201: a stale precondition commits nothing and one writer wins. See expectations.md beside this file.

    python3 check.py up              3 controllers on idle machines (fleet.sh up with 5 machines): m1 init, m2, m3 join
    python3 check.py a   OUT         on the 3 voters: races per seed, sequential cases, other write kinds, live part
    python3 check.py grow            m4 and m5 join as controllers: the two standbys
    python3 check.py b   OUT --seeds 1-20      through the standbys: the rounds per seed
    python3 check.py control OUT     the negative control: the clients check the revision themselves
    python3 check.py summary OUT     the totals; exit 1 when a sentence of the record did not hold
    python3 check.py live OUT        the live part alone, on the 3 voters; exit 1 when a round did not hold

The admin key is kept in $LIVE_WORK (mode 0600) and is never printed. Writes only below OUT.
"""
import argparse
import collections
import concurrent.futures
import glob
import gzip
import hashlib
import http.client
import json
import os
import random
import shutil
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
import restore_lib as R  # noqa: E402

from nabedra_container_apps import (  # noqa: E402
    App, Autoscale, Cluster, ConflictError, Job, Metric, Secret, TransportError, UnavailableError, Webhook,
    UsageWebhook, _transport,
)

DELAY_S = 0.010            # injected delay: each writer waits a seeded 0..10 ms after the barrier
# Live part, so that the four writes are in flight together: the `nca` processes are started before the barrier and
# wait for their file on stdin; they get it at once (seeded 0..2 ms). A `nca` process still has to read the file and
# connect after that, while the SDK sends on a warm connection, so the SDK writers of a round wait a seeded time in
# this window, the same for both (0..0.5 ms apart): then neither SDK writer is answered before the other has sent.
CLI_LIVE_DELAY_S = 0.002
SDK_LIVE_DELAY_MS = os.environ.get("LIVE_SDK_DELAY_MS", "0-20")
CLIENTS = 8
MIX = ["batch"] * 3 + ["single"] * 3 + ["remove"] * 2
ROUNDS = int(os.environ.get("ROUNDS", "1000"))
UNRELATED = int(os.environ.get("UNRELATED", "200"))
LIVE_ROUNDS = int(os.environ.get("LIVE_ROUNDS", "200"))
SEEDS = os.environ.get("SEEDS", "1-20")
IMAGE = f"{R.REGISTRY}/live/busybox:stable"
SLEEPER = ["sh", "-c", "trap 'exit 0' TERM; sleep 86400 & wait"]
DECL_EVENTS = {"app.created", "app.updated", "app.deleted"}

# ---- counting every request attempt of the SDK, per thread ---------------------------------------------------
TL = threading.local()
_attempt = _transport.Transport._attempt


def _counted(self, *args, **kwargs):
    TL.attempts = getattr(TL, "attempts", 0) + 1
    return _attempt(self, *args, **kwargs)


_transport.Transport._attempt = _counted

RETRIES = collections.Counter()      # harness reads sent again because no leader answered


def patient(fn, what="read"):
    """A request outside a race: sent again for up to 30 s while the cluster elects."""
    end = time.monotonic() + 30
    while True:
        try:
            return fn()
        except (UnavailableError, TransportError) as error:
            if time.monotonic() >= end:
                raise
            RETRIES[f"{what}: {type(error).__name__}"] += 1
            time.sleep(0.5)


STALE = []    # reads of R that answered an older value than a write already acknowledged: (what, entry, read, R)


def reading_r(read, revision, what, entry):
    """A client's read of R before it writes. The status and the app of a voter that could not ask the leader in time
    may be older than an acknowledged write; the client then reads again for up to 30 s, and each such read is kept."""
    end = time.monotonic() + 30
    while True:
        value = patient(read)
        if value >= revision or time.monotonic() >= end:
            return value
        STALE.append((what, entry, value, revision))
        print(f"stale read: {what} through {entry} answered {value}, R is {revision}", flush=True)
        time.sleep(0.2)


def say(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def seeds_of(text):
    if "-" in text:
        a, b = text.split("-")
        return list(range(int(a), int(b) + 1))
    return [int(x) for x in text.split(",")]


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---- the cluster -----------------------------------------------------------------------------------------------

def key_path():
    return os.path.join(R.WORK, "api_key")


def key():
    with open(key_path()) as f:
        return f.read().strip()


def role(m):
    rc, body = R.nca(m, "status")
    return body["local"].get("role") if rc == 0 and isinstance(body, dict) else None


def machine_id(m):
    rc, body = R.nca(m, "status")
    return body["local"].get("machine")


def settle(machines, voters):
    def ready():
        rc, st = R.nca("m1", "cluster", "status")
        ms = R.nca("m1", "machines")[1]["items"]
        roles = [role(m) for m in machines]
        return (rc == 0 and len(st["voter_ids"]) == voters and st["quorum_available"] and len(ms) == len(machines)
                and all(x["state"] == "active" for x in ms) and roles.count("voter") == 3
                and roles.count("standby") == len(machines) - 3)
    if not R.wait_until(f"{len(machines)} controllers settled", ready, 300, every=3, log=say):
        sys.exit("the cluster did not settle")
    say("roles", {m: role(m) for m in machines}, "leader", R.nca("m1", "cluster", "status")[1]["leader_id"])


def join(machines):
    for m in machines:
        rc, body, took = R.join(m, "m1", role="controller")
        say(f"join {m} rc={rc} {took:.1f} s")
        if rc:
            sys.exit(f"join of {m} failed: {str(body)[:200]}")


def up():
    value = R.init_cluster("m1", R.P)
    with open(key_path(), "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(value)
    join(["m2", "m3"])
    settle(["m1", "m2", "m3"], 3)


def grow():
    join(["m4", "m5"])
    settle(["m1", "m2", "m3", "m4", "m5"], 3)


class Bed:
    """SDK clients of the cluster: eight per entry machine, and one for the harness's own reads (the leader)."""

    def __init__(self, machines):
        self.machines = machines
        self.key = key()
        self.ids = {m: machine_id(m) for m in machines}
        self.clients = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(CLIENTS)
        self.find_leader()

    def client(self, m, i):
        if (m, i) not in self.clients:
            self.clients[m, i] = Cluster(f"https://{R.ip(m)}:7400", api_key=self.key, timeout="30s")
        return self.clients[m, i]

    def find_leader(self):
        leader = patient(lambda: self.client(self.machines[0], 0).status()).leader_id
        self.leader = next((m for m, i in self.ids.items() if i == leader), self.machines[0])
        self.ver = self.client(self.leader, "ver")
        return self.leader

    # harness reads and writes (not the racing ones)
    def status(self):
        return patient(self.ver.status)

    def docs(self, client=None):
        c = client or self.ver
        items = patient(lambda: c._transport.paginate("/v3/apps"))
        return {d["id"]: d for d in items}

    def events(self, cursor):
        out, query = [], {"cursor": str(cursor), "limit": "1000"}
        while True:
            body = patient(lambda: self.ver._transport.request("GET", "/v3/events", query=query))
            out += body["items"]
            if not body.get("next_page_token"):
                return out
            query = dict(query, page_token=body["next_page_token"])

    def cursor(self, start):
        events = self.events(start)
        return events[-1]["id"] if events else start

    def deploy(self, *resources):
        return patient(lambda: self.ver.deploy(*resources), "write")

    def remove(self, app_id):
        return patient(lambda: self.ver.apps.remove(app_id), "write")


def app(app_id, tag):
    return App(app_id, image=IMAGE, command=SLEEPER, port=None, scale=0, labels={"tag": tag})


def pulse(tag):
    return App("pulse", image=IMAGE, command=SLEEPER, port=None, reserved_cpu=0.05, reserved_memory="32Mi",
               stop_timeout="2s", labels={"tag": tag},
               scale=Autoscale(min=1, max=2, scale_up_cooldown="1s", scale_down_cooldown="1s",
                               rules=[Metric.custom("load", target=1, source="external", max_age="1h")]))


# ---- one race --------------------------------------------------------------------------------------------------

def race(bed, writers, delays):
    """Releases the writers together; each waits its injected delay, then sends. Times are of one monotonic clock."""
    barrier = threading.Barrier(len(writers))

    def one(i):
        TL.attempts = 0
        barrier.wait()
        time.sleep(delays[i])
        t0 = time.monotonic()
        try:
            writers[i]()
            outcome, message = "ok", ""
        except ConflictError as error:
            outcome, message = "conflict", error.message if hasattr(error, "message") else str(error)
        except Exception as error:  # noqa: BLE001 - any other class is an observation
            outcome, message = type(error).__name__, str(error)[:300]
        return {"t0": t0, "t1": time.monotonic(), "outcome": outcome, "message": message, "attempts": TL.attempts}

    return list(bed.pool.map(one, range(len(writers))))


class Round:
    """One round: a known state at revision R, eight reads of it, then eight writes at once.

    shape  shared    every write changes `target` (a batch also creates two apps of its own)
           disjoint  no two writes touch one app (a batch changes three apps of its own)
    """

    def __init__(self, bed, seed, label, rng, entries, shape="shared", target="hub", control=False):
        self.bed, self.seed, self.label, self.shape, self.target, self.control = bed, seed, label, shape, target, control
        self.ops = list(MIX)
        rng.shuffle(self.ops)
        self.entries = list(entries)
        rng.shuffle(self.entries)
        self.delays = [rng.uniform(0, DELAY_S) for _ in range(CLIENTS)]
        self.tags = [f"s{seed}-{label}-c{i}" for i in range(CLIENTS)]

    def own(self, i, letter):
        return f"s{self.seed}{'d' if self.shape == 'disjoint' else 'c'}{i}{letter}"

    def changes(self, i):
        """What the write of client i does if it commits: (app, "update"|"create"|"delete")."""
        op = self.ops[i]
        if self.shape == "shared":
            if op == "remove":
                return [(self.target, "delete")]
            extra = [(self.own(i, "a"), "create"), (self.own(i, "b"), "create")] if op == "batch" else []
            return [(self.target, "update"), *extra]
        if op == "remove":
            return [(self.own(i, "a"), "delete")]
        return [(self.own(i, x), "update") for x in ("abc" if op == "batch" else "a")]

    def declarations(self, i):
        decls = []
        for name, what in self.changes(i):
            decls.append(pulse(self.tags[i]) if name == "pulse" else app(name, self.tags[i]))
        return decls

    def run(self, between=None, keep=("hub", "other", "pulse")):
        bed, base = self.bed, f"s{self.seed}-{self.label}-base"
        began = time.monotonic()
        # a known state: nothing left over, and every app a write names last written by one batch, at revision R
        list(bed.pool.map(bed.remove, [name for name in bed.docs() if name not in keep]))
        if self.shape == "disjoint":
            bed.deploy(*[app(self.own(i, x), base) for i in range(CLIENTS) for x in "abc"])
            written = [self.own(i, "a") for i in range(CLIENTS)]
        else:
            bed.deploy(pulse(base) if self.target == "pulse" else app(self.target, base))
            written = [self.target]
        bed.find_leader()
        end = time.monotonic() + 30
        while True:
            revision = bed.status().revision
            pre = bed.docs()
            if all(pre[n]["version"] == revision for n in written) or time.monotonic() >= end:
                break
            STALE.append(("harness read", bed.leader, pre[written[0]]["version"], revision))
            time.sleep(0.2)
        self.cursor = bed.cursor(getattr(bed, "seen", 0))
        bed.seen = self.cursor
        assert all(pre[n]["version"] == revision for n in written), "a written app is not at revision R"

        # every client reads R through its own entry node and prepares its write
        def read(i):
            client = bed.client(self.entries[i], i)
            seen = reading_r(lambda: client.status().revision, revision, "cluster status", self.entries[i])
            if self.control:
                return client, seen, None
            if self.ops[i] == "remove":
                name = self.changes(i)[0][0]
                version = reading_r(lambda: client.apps.get(name).version, revision, "app version", self.entries[i])
                assert version == revision, f"the client read version {version} of {name}, R is {revision}"
                return client, seen, version
            return client, seen, patient(lambda: client.deploy(*self.declarations(i), dry_run=True), "preview")

        prepared_at = time.monotonic()
        reads = list(bed.pool.map(read, range(CLIENTS)))
        read_at = time.monotonic()
        assert all(r[1] == revision for r in reads), f"the clients did not all read R: {[r[1] for r in reads]} {revision}"

        extra, mid = [], None
        if between:
            extra, mid = between(revision)

        def writer(i):
            client, seen, prepared = reads[i]
            if self.control:
                def checked_in_client():
                    # the variant under control: compare in the client, then send a write with no precondition
                    if client.status().revision != seen:
                        raise ConflictError("the client saw another revision before sending")
                    TL.attempts = 0          # count the attempts of the write, not the check before it
                    if self.ops[i] == "remove":
                        client.apps.remove(self.changes(i)[0][0])
                    else:
                        client.deploy(*self.declarations(i))
                return checked_in_client
            if self.ops[i] == "remove":
                name = self.changes(i)[0][0]
                return lambda: client.apps.remove(name, if_version=prepared)
            return lambda: client.deploy(prepared)

        racing_at = time.monotonic()
        results = race(bed, [writer(i) for i in range(CLIENTS)], self.delays)
        judging_at = time.monotonic()
        row = self.judge(pre, revision, extra, mid, results, keep)
        row["ms"] = {"setup": round((prepared_at - began) * 1000), "read": round((read_at - prepared_at) * 1000),
                     "between": round((racing_at - read_at) * 1000), "race": round((judging_at - racing_at) * 1000),
                     "judge": round((time.monotonic() - judging_at) * 1000)}
        return row

    def judge(self, pre, revision, extra, mid, results, keep):
        bed = self.bed
        winners = [i for i, r in enumerate(results) if r["outcome"] == "ok"]
        conflicts = sum(r["outcome"] == "conflict" for r in results)
        post = bed.docs()
        after = bed.status().revision
        events = bed.events(self.cursor)
        if events:
            bed.seen = events[-1]["id"]

        unrelated = [name for name, _ in extra]
        expected = dict(pre)
        touched, problems = {}, []
        for name, tag in extra:
            expected[name] = None
            touched[name] = tag
        for i in winners:
            for name, what in self.changes(i):
                if what == "delete":
                    expected.pop(name, None)
                    touched.pop(name, None)
                else:
                    expected[name] = None
                    touched[name] = self.tags[i]
        if set(post) != set(expected):
            problems.append(f"apps: unexpected {sorted(set(post) - set(expected))} missing {sorted(set(expected) - set(post))}")
        final = revision + len(extra) + len(winners)
        for name, doc in post.items():
            if name not in expected:
                continue
            if name not in touched:
                if doc != pre.get(name):
                    problems.append(f"{name} changed without a winning write")
                continue
            if doc.get("labels") != {"tag": touched[name]}:
                problems.append(f"{name} labels {doc.get('labels')} expected {touched[name]}")
            if len(winners) <= 1 and not extra and doc.get("version") != final:
                problems.append(f"{name} version {doc.get('version')} expected {final}")
            if name in pre:
                strip = lambda d: {k: v for k, v in d.items() if k not in ("labels", "version")}
                if strip(doc) != strip(pre[name]):
                    problems.append(f"{name}: another field than labels changed")

        want = collections.Counter(("app.updated", n) for n in unrelated)
        verbs = {"update": "app.updated", "create": "app.created", "delete": "app.deleted"}
        for i in winners:
            want.update((verbs[what], name) for name, what in self.changes(i))
        got = collections.Counter((e["type"], e.get("app_id")) for e in events if e["type"] in DECL_EVENTS)
        losers_only = set()
        for i in range(CLIENTS):
            if i not in winners:
                losers_only |= {n for n, _ in self.changes(i)}
        for i in winners:
            losers_only -= {n for n, _ in self.changes(i)}
        losers_only -= set(keep) | set(unrelated) | set(pre)
        other_events = collections.Counter(e["type"] for e in events if e["type"] not in DECL_EVENTS)
        event_problems = []
        if want != got:
            event_problems.append(f"declaration events: extra {dict(got - want)} missing {dict(want - got)}")
        named = sorted({e.get("app_id") for e in events} & losers_only)
        if named:
            event_problems.append(f"an event names a loser's app: {named}")

        t0 = [r["t0"] for r in results]
        t1 = [r["t1"] for r in results]
        start = min(t0)
        row = {
            "seed": self.seed, "round": self.label, "shape": self.shape, "leader": bed.leader,
            "R": revision, "dR": after - revision, "R_after_between": mid, "unrelated": len(extra),
            "ok": len(winners), "conflict": conflicts, "other": CLIENTS - len(winners) - conflicts,
            "winners": [f"{self.ops[i]}@{self.entries[i]}" for i in winners],
            "revision_ok": after == final, "state_ok": not problems, "events_ok": not event_problems,
            "problems": problems + event_problems, "other_events": dict(other_events),
            "overlap": max(t0) < min(t1),
            "clients": [{"op": self.ops[i], "entry": self.entries[i], "delay_ms": round(self.delays[i] * 1000, 2),
                         "sent_ms": round((r["t0"] - start) * 1000, 2), "answered_ms": round((r["t1"] - start) * 1000, 2),
                         "outcome": r["outcome"], "message": r["message"], "attempts": r["attempts"]}
                        for i, r in enumerate(results)],
        }
        consistent = row["revision_ok"] and row["state_ok"] and row["events_ok"] and row["other"] == 0
        if extra:          # the record: that write gets ConflictError. The 1.2 contract: it stays valid.
            row["record_ok"] = consistent and not winners and conflicts == CLIENTS
            row["v12_ok"] = consistent and len(winners) == 1 and conflicts == CLIENTS - 1
        elif self.shape == "disjoint":
            row["record_ok"] = consistent and len(winners) == 1 and conflicts == CLIENTS - 1
            row["v12_ok"] = consistent and len(winners) == CLIENTS
        else:
            row["record_ok"] = consistent and len(winners) == 1 and conflicts == CLIENTS - 1
            row["v12_ok"] = row["record_ok"]
        return row


class Log:
    def __init__(self, out, name):
        os.makedirs(os.path.join(out, "raw"), exist_ok=True)
        self.path = os.path.join(out, "raw", name + ".jsonl.gz")
        self.file = gzip.open(self.path, "at")

    def row(self, row):
        self.file.write(json.dumps(row, separators=(",", ":")) + "\n")
        self.file.flush()


def tally(rows):
    return {"rounds": len(rows), "ok": sorted(collections.Counter(r["ok"] for r in rows).items()),
            "record_ok": sum(r["record_ok"] for r in rows), "v12_ok": sum(r["v12_ok"] for r in rows),
            "state_ok": sum(r["state_ok"] for r in rows), "events_ok": sum(r["events_ok"] for r in rows),
            "revision_ok": sum(r["revision_ok"] for r in rows), "overlapped": sum(r["overlap"] for r in rows),
            "other": sum(r["other"] for r in rows),
            "resent": sum(c["attempts"] - 1 for r in rows for c in r["clients"] if c["attempts"] > 1)}


def brief(rows, what):
    say(what, json.dumps(tally(rows)))
    for r in [r for r in rows if not r["v12_ok"]][:3]:
        say("  unexpected:", r["seed"], r["round"], "ok", r["ok"], "dR", r["dR"], r["problems"][:3],
            [c["message"][:80] for c in r["clients"] if c["outcome"] not in ("ok", "conflict")][:2])


def spread(rng, machines):
    """An entry node for each of the eight clients, each machine used."""
    return [machines[i % len(machines)] for i in rng.sample(range(CLIENTS), CLIENTS)]


# ---- part A: the three voters ----------------------------------------------------------------------------------

def part_races(bed, out, seeds, control=False):
    log = Log(out, "control" if control else "a-races")
    rows = []
    for seed in seeds:
        leader = bed.find_leader()
        rng = random.Random(f"CON-201:a:{seed}")
        shapes = ["shared"] if control else ["shared", "disjoint"]
        for shape in shapes:
            entries = spread(rng, ["m1", "m2", "m3"])
            row = Round(bed, seed, f"a-{shape}", rng, entries, shape=shape, control=control).run()
            log.row(row)
            rows.append(row)
            say(f"seed {seed:2} {shape:8} leader {leader} ok {row['ok']} conflict {row['conflict']} other {row['other']} "
                f"dR {row['dR']} state {row['state_ok']} events {row['events_ok']} overlap {row['overlap']} "
                f"winners {row['winners'][:3]} -> {'holds' if row['record_ok'] else 'FAILS'}")
    for shape in ("shared", "disjoint"):
        chosen = [r for r in rows if r["shape"] == shape]
        if chosen:
            brief(chosen, f"{'control ' if control else ''}{shape}:")
    return rows


DECL_TABLES = ["app_decl", "decl", "revision_v2", "deployment", "resource", "event", "secret", "secret_version",
               "allocation", "handler", "job_run", "run", "volume_v2", "machine_scale", "quota"]


def stored(out, m):
    """The stored state of controller m: a hash of every table of a copy of its state.db."""
    folder = os.path.join(out, "tmp-db")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    for name in ("state.db", "state.db-wal"):
        subprocess.run(["docker", "cp", f"{R.ctr(m)}:/var/lib/nca/{name}", folder], capture_output=True)
    con = sqlite3.connect(os.path.join(folder, "state.db"))
    tables, revision = {}, None
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        rows = sorted(repr(row) for row in con.execute(f'SELECT * FROM "{table}"'))
        tables[table] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
        if table == "state_meta":
            revision = next((v for k, v in con.execute("SELECT * FROM state_meta") if k == "cluster_revision"), None)
    con.close()
    shutil.rmtree(folder)
    return revision, tables


def dump(bed, out, cursor):
    """Everything the record's writes touch, from the API of each controller and from its state.db."""
    revision = bed.status().revision
    api, disk = {}, {}
    for m in ("m1", "m2", "m3"):
        client = bed.client(m, "dump")
        assert patient(client.status).revision == revision
        api[m] = {"revision": revision}
        for path in ("/v3/apps", "/v3/jobs", "/v3/webhooks", "/v3/secrets"):
            api[m][path] = sorted(patient(lambda: client._transport.paginate(path)), key=lambda d: json.dumps(d, sort_keys=True))
    time.sleep(1.0)
    for m in ("m1", "m2", "m3"):
        disk[m] = stored(out, m)
    return {"api": api, "disk": disk, "events": [(e["id"], e["type"], e.get("app_id")) for e in bed.events(cursor)]}


def answer(fn):
    try:
        value = fn()
        return "ok", value
    except ConflictError as error:
        return "conflict", getattr(error, "message", str(error))
    except Exception as error:  # noqa: BLE001
        return type(error).__name__, str(error)[:200]


def part_sequential(bed, out, seeds):
    """A write made 1 and 5 revisions ago is refused and leaves the state as it is; made now, it commits."""
    results = []
    for seed in seeds:
        bed.find_leader()
        rng = random.Random(f"CON-201:seq:{seed}")
        for name in bed.docs():
            if name not in ("hub", "other"):
                bed.remove(name)
        via = lambda: bed.client(rng.choice(["m1", "m2", "m3"]), "seq")
        t = lambda name: f"s{seed}-seq-{name}"
        bed.deploy(app("hub", t("start")))
        old_revision = bed.status().revision                       # a revision of hub to roll back to
        bed.deploy(app("hub", t("second")))

        def previews(mark):
            single = patient(lambda: via().deploy(app("hub", t(mark)), dry_run=True))
            batch_decls = [app("hub", t(mark + "b")), app(f"s{seed}q{mark}x", t(mark)), app(f"s{seed}q{mark}y", t(mark))]
            batch = patient(lambda: via().deploy(*batch_decls, dry_run=True))
            return single, batch, batch_decls

        single5, batch5, decls5 = previews("r5")
        for n in range(4):
            bed.deploy(app("hub", t(f"step{n}")))
        single1, batch1, decls1 = previews("r1")
        bed.deploy(app("hub", t("step4")))
        current = bed.status().revision
        version = bed.docs()["hub"]["version"]
        cursor = bed.cursor(getattr(bed, "seen", 0))
        before = dump(bed, out, cursor)

        stale = {}
        for name, call in [
            ("deploy preview R-1", lambda: via().deploy(single1)),
            ("deploy preview R-5", lambda: via().deploy(single5)),
            ("3-app batch preview R-1", lambda: via().deploy(batch1)),
            ("3-app batch preview R-5", lambda: via().deploy(batch5)),
            ("apps.remove if_version=R-1", lambda: via().apps.remove("hub", if_version=current - 1)),
            ("apps.remove if_version=R-5", lambda: via().apps.remove("hub", if_version=current - 5)),
            ("apps.rollback if_version=R-1", lambda: via().apps.rollback("hub", old_revision, if_version=current - 1)),
            ("apps.rollback if_version=R-5", lambda: via().apps.rollback("hub", old_revision, if_version=current - 5)),
        ]:
            outcome, detail = answer(call)
            stale[name] = (outcome, detail if outcome != "ok" else "")
        after = dump(bed, out, cursor)

        compared, unequal, other_changed = [], [], set()
        for m in ("m1", "m2", "m3"):
            if before["api"][m] != after["api"][m]:
                unequal.append(f"{m} API")
            if before["disk"][m][0] != after["disk"][m][0]:
                unequal.append(f"{m} stored cluster_revision")
            for table, value in after["disk"][m][1].items():
                same = before["disk"][m][1].get(table) == value
                if table in DECL_TABLES:
                    compared.append(table)
                    if not same:
                        unequal.append(f"{m} table {table}")
                elif not same:
                    other_changed.add(table)
        if after["events"]:
            unequal.append(f"events {after['events'][:5]}")

        # the same calls, at the current revision
        fresh = {}

        def commit(name, call):
            r0 = bed.status().revision
            outcome, detail = answer(call)
            fresh[name] = (outcome, bed.status().revision - r0, detail if outcome != "ok" else "")

        commit("deploy (fresh preview)", lambda: via().deploy(via().deploy(app("hub", t("r1")), dry_run=True)))
        commit("3-app batch (fresh preview)", lambda: via().deploy(via().deploy(*decls5, dry_run=True)))
        commit("apps.rollback if_version=R",
               lambda: via().apps.rollback("hub", old_revision, if_version=bed.docs()["hub"]["version"]))
        commit("apps.remove if_version=R", lambda: via().apps.remove("hub", if_version=bed.docs()["hub"]["version"]))
        bed.seen = bed.cursor(cursor)

        row = {
            "seed": seed, "R": current, "hub_version": version, "stale": stale, "dump_unequal": unequal,
            "tables_compared": sorted(set(compared)), "other_tables_changed": sorted(other_changed), "fresh": fresh,
            "losing_apps_present_before_fresh": sorted(n for n in [d["id"] for d in after["api"]["m1"]["/v3/apps"]] if n.startswith(f"s{seed}q")),
        }
        row["holds"] = (all(o == "conflict" for o, _ in stale.values()) and not unequal
                        and all(o == "ok" and d == 1 for o, d, _ in fresh.values())
                        and version == current and not row["losing_apps_present_before_fresh"])
        results.append(row)
        say(f"sequential seed {seed:2} R={current} stale conflicts {sum(o == 'conflict' for o, _ in stale.values())}/8 "
            f"dump unequal {unequal} other tables changed {sorted(other_changed)} current commits "
            f"{sum(o == 'ok' and d == 1 for o, d, _ in fresh.values())}/4 -> {'holds' if row['holds'] else 'FAILS'}")
    json.dump(results, open(os.path.join(out, "a-sequential.json"), "w"), indent=1)
    say("sequential: holds in", sum(r["holds"] for r in results), "of", len(results), "seeds")


def part_kinds(bed, out):
    """The other writes of the record's first sentence (job, webhook, connects_to), no precondition, and a raw
    If-Match on a deploy. Once each."""
    seen = {}

    def note(name, call):
        r0 = bed.status().revision
        outcome, detail = answer(call)
        seen[name] = {"outcome": outcome, "dR": bed.status().revision - r0, "message": detail if outcome != "ok" else ""}
        say("kinds:", name, seen[name])

    via = lambda m: bed.client(m, "kinds")
    patient(lambda: bed.ver.secrets.set("hooksecret", "x" * 40), "write")
    job = lambda tag: Job("tidy", image=IMAGE, command=["true"], labels={"tag": tag})
    hook = lambda event: Webhook("notify", url=f"https://{R.SUBNET}.250/hook", events=[event], secret=Secret("hooksecret"))
    for kind, make, get, remove, versions in [
        ("job", job, "/v3/jobs/tidy", lambda c, v: c.jobs.remove("tidy", if_version=v), ("k1", "k2", "k3")),
        ("webhook", hook, "/v3/webhooks/notify", lambda c, v: c.webhooks.remove("notify", if_version=v),
         ("app.created", "app.deleted", "app.updated")),
    ]:
        first, second, third = versions
        bed.deploy(make(first))
        preview = via("m2").deploy(make(third), dry_run=True)
        old = via("m2")._transport.request("GET", get)["version"]
        bed.deploy(make(second))
        note(f"{kind} deploy, preview made before another write of it", lambda: via("m3").deploy(preview))
        note(f"{kind} remove, stale if_version", lambda: remove(via("m2"), old))
        note(f"{kind} deploy, fresh preview", lambda: via("m3").deploy(via("m3").deploy(make(third), dry_run=True)))
        note(f"{kind} remove, current if_version", lambda: remove(via("m2"), via("m2")._transport.request("GET", get)["version"]))
    target = lambda tag: App("dst", image=IMAGE, command=SLEEPER, port=8080, scale=0, labels={"tag": tag})
    bed.deploy(target("one"))
    source = lambda tag: App("src", image=IMAGE, command=SLEEPER, port=None, scale=0, labels={"tag": tag}, connects_to=["dst"])
    preview = via("m1").deploy(source("new"), dry_run=True)
    bed.deploy(target("two"))
    note("connects_to deploy, preview made before a write of its target", lambda: via("m2").deploy(preview))
    note("connects_to deploy, fresh preview", lambda: via("m2").deploy(via("m2").deploy(source("new"), dry_run=True)))
    note("connects_to removal by deploy (direct, no precondition)", lambda: via("m3").deploy(app("src", "plain")))
    # not one of the record's writes: If-Match on the usage webhook's removal, which API v3 reads as the cluster revision
    bed.deploy(UsageWebhook(url=f"https://{R.SUBNET}.250/usage", secret=Secret("hooksecret")))
    version = via("m1")._transport.request("GET", "/v3/usage-webhook")["version"]
    bed.deploy(app("probe", "zero"))
    note("usage webhook remove, if_version of its GET after another app was deployed",
         lambda: via("m2").usage.remove(if_version=version))
    bed.deploy(app("probe", "one"))
    old = bed.status().revision
    bed.deploy(app("probe", "two"))
    bed.deploy(target("three"))
    note("no precondition: direct deploy after other writes", lambda: via("m2").deploy(app("probe", "three")))
    bed.deploy(target("four"))
    note("no precondition: apps.remove without if_version after other writes", lambda: via("m3").apps.remove("src"))

    # a raw If-Match on POST /v3/deploy, which the SDK has no way to send
    body = json.dumps({"resources": [{"kind": "app", "spec": app("probe", "raw").to_dict()}], "dry_run": False,
                       "refresh_images": False, "adopt": []}).encode()
    context = ssl.create_default_context(cadata=R.ca_pem(bed.key))
    conn = http.client.HTTPSConnection(R.ip("m1"), 7400, context=context, timeout=30)
    r0 = bed.status().revision
    conn.request("POST", "/v3/deploy", body=body, headers={
        "Authorization": f"Bearer {bed.key}", "X-NCA-API-Version": "3", "Content-Type": "application/json",
        "If-Match": str(old)})
    response = conn.getresponse()
    text = response.read().decode()
    conn.close()
    r1 = bed.status().revision
    seen["raw POST /v3/deploy with a stale If-Match"] = {
        "if_match": old, "current": r0, "status": response.status, "dR": r1 - r0,
        "error": json.loads(text).get("error") if response.status >= 400 else None}
    say("kinds: raw If-Match", seen["raw POST /v3/deploy with a stale If-Match"])
    for name in list(bed.docs()):
        if name not in ("hub", "other"):
            bed.remove(name)
    json.dump(seen, open(os.path.join(out, "a-kinds.json"), "w"), indent=1)


# The `nca` writer: says when its shell is up, and stamps the clock when `nca` has its answer and has ended.
# "$1" is the review token, so `nca` gets `--review-token` and the token as two arguments, as a person types them.
CLI_WRITE = ('echo ready >&2; nca --json deploy -f - --review-token "$1"; rc=$?; '
             'echo "end $(date +%s%N)" >&2; exit $rc')


def part_live(bed, out, rounds):
    """Three machines, four clients a round: two `nca deploy -f -` on a machine and two through the SDK."""
    log = Log(out, "a-live")
    rows = []
    rng = random.Random("CON-201:live:1001")
    low, high = (float(x) / 1000 for x in SDK_LIVE_DELAY_MS.split("-"))
    cli = lambda m, *args, data=None: R.mx(m, "nca", "--json", *args, input=data)
    bed.find_leader()
    bed.seen = bed.cursor(getattr(bed, "seen", 0))
    say(f"live: {rounds} rounds, leader {bed.leader}, SDK delay {SDK_LIVE_DELAY_MS} ms |", uptime())
    for n in range(rounds):
        if n % 20 == 0:
            bed.find_leader()
        kinds = rng.sample(["cli", "cli", "sdk", "sdk"], 4)
        entries = rng.sample(["m1", "m2", "m3"], 3)
        entries.append(rng.choice(entries))
        sdk_at = rng.uniform(low, high)
        delays = [rng.uniform(0, CLI_LIVE_DELAY_S) if kind == "cli" else sdk_at + rng.uniform(0, 0.0005)
                  for kind in kinds]
        tags = [f"live-{n}-c{i}" for i in range(4)]
        bed.deploy(app("live", f"live-{n}-base"))
        pre = bed.docs()
        revision = bed.status().revision
        assert pre["live"]["version"] == revision
        cursor = bed.cursor(bed.seen)
        docs = [json.dumps({"resources": [{"kind": "app", "spec": app("live", tags[i]).to_dict()}]}).encode()
                for i in range(4)]

        def read(i):
            m = entries[i]
            if kinds[i] == "sdk":
                client = bed.client(m, i)
                seen = reading_r(lambda: client.status().revision, revision, "cluster status", m)
                preview = patient(lambda: client.deploy(app("live", tags[i]), dry_run=True), "preview")
                return client, seen, preview, preview.review_token.startswith("-")
            seen = reading_r(lambda: json.loads(cli(m, "cluster", "status")[1])["revision"], revision,
                             "nca cluster status", m)
            rc, stdout, stderr = cli(m, "deploy", "-f", "-", "--dry-run", data=docs[i])
            if rc:
                raise RuntimeError(f"nca deploy --dry-run on {m}: {stderr.decode(errors='replace')[:200]}")
            token = json.loads(stdout)["review_token"]
            return None, seen, token, token.startswith("-")

        reads = list(bed.pool.map(read, range(4)))
        assert all(r[1] == revision for r in reads), "the clients did not all read R"
        processes = {}
        for i in range(4):
            if kinds[i] == "cli":
                processes[i] = subprocess.Popen(
                    ["docker", "exec", "-i", R.ctr(entries[i]), "sh", "-c", CLI_WRITE, "sh", reads[i][2]],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        for process in processes.values():
            line = process.stderr.readline()
            assert line == b"ready\n", f"the nca writer did not start: {line!r}"
        time.sleep(0.3)        # every `nca` process is up and waits for the file on stdin
        ended = {}

        def writer(i):
            if kinds[i] == "sdk":
                return lambda: reads[i][0].deploy(reads[i][2])

            def by_cli():
                process = processes[i]
                stdout, stderr = process.communicate(docs[i], timeout=60)
                lines = stderr.decode(errors="replace").strip().splitlines()
                ended[i] = int(lines.pop().removeprefix("end "))
                if process.returncode:
                    text = ("\n".join(lines) + stdout.decode(errors="replace")).strip().replace(reads[i][2], "TOKEN")
                    try:
                        code = json.loads(text)["error"]["code"]
                    except (ValueError, KeyError, TypeError):
                        code = None
                    if code == "conflict":
                        raise ConflictError(f"exit {process.returncode}: {text[:200]}")
                    raise RuntimeError(f"exit {process.returncode}: {text[:200]}")
            return by_cli

        wall, mono = time.time_ns(), time.monotonic()     # the containers share this host's clock
        results = race(bed, [writer(i) for i in range(4)], delays)
        returned = [r["t1"] for r in results]             # for `nca`, when `docker exec` returned
        for i, stamp in ended.items():
            results[i]["t1"] = mono + (stamp - wall) / 1e9   # when `nca` had ended inside the machine
        winners = [i for i, r in enumerate(results) if r["outcome"] == "ok"]
        conflicts = sum(r["outcome"] == "conflict" for r in results)
        post = bed.docs()
        after = bed.status().revision
        events = bed.events(cursor)
        bed.seen = events[-1]["id"] if events else cursor
        problems = []
        if set(post) != set(pre) or any(post[k] != pre[k] for k in pre if k != "live"):
            problems.append("another app changed")
        if len(winners) == 1:
            expected = dict(pre["live"], labels={"tag": tags[winners[0]]}, version=revision + 1)
            if post.get("live") != expected:
                problems.append("live is not the winner's declaration")
        declared = [(e["type"], e.get("app_id")) for e in events if e["type"] in DECL_EVENTS]
        t0, t1 = [r["t0"] for r in results], [r["t1"] for r in results]
        row = {
            "seed": 1001, "round": n, "shape": "live", "leader": bed.leader, "R": revision, "dR": after - revision,
            "ok": len(winners), "conflict": conflicts, "other": 4 - len(winners) - conflicts,
            "winners": [f"{kinds[i]}@{entries[i]}" for i in winners], "revision_ok": after == revision + len(winners),
            "state_ok": not problems, "events_ok": declared == [("app.updated", "live")] * len(winners),
            "problems": problems, "overlap": max(t0) < min(t1), "overlap_at_return": max(t0) < min(returned),
            "margin_ms": round((min(t1) - max(t0)) * 1000, 2),
            "clients": [{"op": kinds[i], "entry": entries[i], "delay_ms": round(delays[i] * 1000, 2),
                         "sent_ms": round((r["t0"] - min(t0)) * 1000, 2), "answered_ms": round((r["t1"] - min(t0)) * 1000, 2),
                         "outcome": r["outcome"], "message": r["message"], "attempts": r["attempts"],
                         "token_hyphen": reads[i][3]}
                        for i, r in enumerate(results)],
        }
        row["record_ok"] = (len(winners) == 1 and conflicts == 3 and row["revision_ok"] and row["state_ok"]
                            and row["events_ok"])
        row["v12_ok"] = row["record_ok"]
        log.row(row)
        rows.append(row)
        if n % 25 == 0 or not row["record_ok"]:
            say(f"live round {n} ok {len(winners)} conflict {conflicts} dR {row['dR']} winners {row['winners']} "
                f"state {row['state_ok']} events {row['events_ok']} overlap {row['overlap']}")
    bed.remove("live")
    live_totals(out, rows)
    return rows


def live_totals(out, rows):
    clients = [c for r in rows for c in r["clients"]]
    hyphen = [c for c in clients if c["token_hyphen"]]
    margins = sorted(r["margin_ms"] for r in rows)
    totals = dict(
        tally(rows),
        exactly_1_success_and_3_conflict=sum(r["ok"] == 1 and r["conflict"] == 3 for r in rows),
        winners_by_path=dict(collections.Counter(w.split("@")[0] for r in rows for w in r["winners"])),
        outcomes_by_path={f"{p} {o}": v for (p, o), v in collections.Counter((c["op"], c["outcome"]) for c in clients).items()},
        hyphen_tokens={p: sum(c["op"] == p for c in hyphen) for p in ("cli", "sdk")},
        hyphen_token_outcomes={f"{p} {o}": v for (p, o), v in collections.Counter((c["op"], c["outcome"]) for c in hyphen).items()},
        rounds_with_a_hyphen_nca_token=sum(any(c["token_hyphen"] and c["op"] == "cli" for c in r["clients"]) for r in rows),
        all_4_sent_before_first_answer=sum(r["overlap"] for r in rows),
        all_4_sent_before_first_docker_exec_return=sum(r["overlap_at_return"] for r in rows),
        margin_ms={"min": margins[0], "median": margins[len(margins) // 2], "max": margins[-1],
                   "at_least_5": sum(m >= 5 for m in margins), "at_least_10": sum(m >= 10 for m in margins),
                   "at_least_20": sum(m >= 20 for m in margins)},
        sdk_delay_ms=SDK_LIVE_DELAY_MS,
        stale_reads=len(STALE),
        harness_reads_sent_again=dict(RETRIES),
    )
    json.dump(totals, open(os.path.join(out, "live-summary.json"), "w"), indent=1)
    for name, value in totals.items():
        print(f"RESULT live {name}: {json.dumps(value)}", flush=True)


def part_a(out, seeds, steps):
    bed = Bed(["m1", "m2", "m3"])
    say("part A, 3 voters:", {m: role(m) for m in bed.machines}, "leader", bed.leader, "|", uptime())
    bed.deploy(app("hub", "init"), app("other", "init"))
    if "races" in steps:
        part_races(bed, out, seeds)
        say("after races |", uptime())
    if "sequential" in steps:
        part_sequential(bed, out, seeds)
        say("after sequential |", uptime())
    if "kinds" in steps:
        part_kinds(bed, out)
    live = []
    if "live" in steps:
        live = part_live(bed, out, LIVE_ROUNDS)
        say("after live |", uptime())
    say("harness reads sent again:", dict(RETRIES))
    return live


# ---- part B: the two standbys are the entry nodes --------------------------------------------------------------

def wait_pulse(bed, what, predicate, timeout=120):
    end = time.monotonic() + timeout
    while True:
        status = patient(lambda: bed.ver.apps.status("pulse"))
        if predicate(status):
            return status
        if time.monotonic() > end:
            raise TimeoutError(f"pulse {what}: {status}")
        time.sleep(0.3)


def lifecycle_round(bed, seed, what, rng, standbys):
    """A stop, a start or an autoscaler decision between the read and the write."""
    bed.deploy(pulse(f"s{seed}-{what}-prepare"))
    patient(lambda: bed.ver.apps.start("pulse"), "write")
    ready = lambda s: not s.stopped and s.ready_pods == s.desired_pods >= 1
    wait_pulse(bed, "ready", ready)
    stopped = lambda s: s.stopped and s.running_pods == 0
    if what == "start":
        patient(lambda: bed.ver.apps.stop("pulse"), "write")
        wait_pulse(bed, "stopped", stopped)
    observed = {}

    def between(revision):
        status = patient(lambda: bed.ver.apps.status("pulse"))
        observed["before"] = {"stopped": status.stopped, "desired": status.desired_pods, "running": status.running_pods}
        if what == "stop":
            patient(lambda: bed.ver.apps.stop("pulse"), "write")
            status = wait_pulse(bed, "stopped", stopped)
        elif what == "start":
            patient(lambda: bed.ver.apps.start("pulse"), "write")
            status = wait_pulse(bed, "started", ready)
        else:
            desired = status.desired_pods
            value = 2.0 if desired == 1 else 0.5
            patient(lambda: bed.ver.apps.metrics_push("pulse", "load", value), "write")
            status = wait_pulse(bed, "scaled", lambda s: s.desired_pods != desired)
            observed["pushed"] = value
        observed["after"] = {"stopped": status.stopped, "desired": status.desired_pods, "running": status.running_pods}
        observed["revision_after"] = bed.status().revision
        observed["pulse_version_after"] = bed.docs()["pulse"]["version"]
        observed["R"] = revision
        return [], observed["revision_after"] - revision

    row = Round(bed, seed, f"b-{what}", rng, spread(rng, standbys), target="pulse").run(between=between)
    row["lifecycle"] = observed
    holds = observed["revision_after"] == observed["R"] == observed["pulse_version_after"]
    row["record_ok"] = row["record_ok"] and holds
    row["v12_ok"] = row["record_ok"]
    return row


def part_b(out, seeds):
    standbys = ["m4", "m5"]
    bed = Bed(["m1", "m2", "m3", "m4", "m5"])
    roles = {m: role(m) for m in bed.machines}
    say("part B roles", roles, "leader", bed.leader, "rounds", ROUNDS, "unrelated", UNRELATED, "|", uptime())
    assert [roles[m] for m in standbys] == ["standby", "standby"], "m4 and m5 are not the standbys"
    for seed in seeds:
        log = Log(out, f"b-seed{seed:02}")
        bed.find_leader()
        rng = random.Random(f"CON-201:b:{seed}")
        bed.deploy(app("hub", f"s{seed}-init"), app("other", f"s{seed}-init"))
        chosen = set(rng.sample(range(1, ROUNDS + 1), UNRELATED))
        rows, started = [], time.monotonic()
        for n in range(1, ROUNDS + 1):
            if n % 50 == 0:
                bed.find_leader()
            between = None
            if n in chosen:
                def between(revision, n=n):
                    tag = f"s{seed}-{n}-unrelated"
                    bed.deploy(app("other", tag))
                    mid = bed.status().revision
                    assert mid == revision + 1, "the unrelated deploy did not commit one revision"
                    return [("other", tag)], mid - revision
            row = Round(bed, seed, n, rng, spread(rng, standbys)).run(between=between)
            log.row(row)
            rows.append(row)
            if n % 250 == 0:
                say(f"seed {seed} round {n} {time.monotonic() - started:.0f} s |", uptime())
        brief([r for r in rows if not r["unrelated"]], f"seed {seed} plain:")
        brief([r for r in rows if r["unrelated"]], f"seed {seed} unrelated deploy between:")
        for what in ("stop", "start", "autoscale"):
            row = lifecycle_round(bed, seed, what, rng, standbys)
            log.row(row)
            o = row["lifecycle"]
            say(f"seed {seed} {what}: R {o['R']} after {o['revision_after']} pulse version {o['pulse_version_after']} "
                f"{o['before']} -> {o['after']} ok {row['ok']} conflict {row['conflict']} dR {row['dR']} "
                f"winners {row['winners']} -> {'holds' if row['record_ok'] else 'FAILS ' + str(row['problems'][:3])}")
        bed.deploy(pulse(f"s{seed}-rest"))
        patient(lambda: bed.ver.apps.stop("pulse"), "write")
        row = Round(bed, seed, "b-disjoint", rng, spread(rng, standbys), shape="disjoint").run()
        log.row(row)
        say(f"seed {seed} disjoint through standbys: ok {row['ok']} conflict {row['conflict']} dR {row['dR']} "
            f"state {row['state_ok']} events {row['events_ok']} overlap {row['overlap']}")
        say(f"seed {seed} done in {time.monotonic() - started:.0f} s, harness reads sent again {dict(RETRIES)}, "
            f"stale reads so far in this piece {len(STALE)} |", uptime())


def control(out, seeds):
    bed = Bed(["m1", "m2", "m3"])
    say("control, client-side check, 3 voters, leader", bed.leader, "|", uptime())
    bed.deploy(app("hub", "init"), app("other", "init"))
    rows = part_races(bed, out, seeds, control=True)
    two = [r["seed"] for r in rows if r["ok"] >= 2]
    fails = [r["seed"] for r in rows if not r["record_ok"]]
    committed = [r["seed"] for r in rows if r["dR"] >= 2]
    say(f"control: {len(committed)} of {len(rows)} seeds with 2 or more committed writes (revision R+2 or more)")
    say(f"control: {len(two)} of {len(rows)} seeds with 2 or more successes (seeds {two}); "
        f"the check 'exactly 1 success and 7 ConflictError, R+1, winner alone' fails in {len(fails)} seeds")
    say("control ends |", uptime())
    print("control " + ("FAILS the check, as it must" if two else "PASSES the check: the control shows nothing"))
    sys.exit(1 if fails else 0)


def read_rows(out, pattern):
    rows = []
    for path in sorted(glob.glob(os.path.join(out, "raw", pattern))):
        with gzip.open(path, "rt") as f:
            rows += [json.loads(line) for line in f]
    return rows


def summary(out):
    races, live, b = read_rows(out, "a-races*"), read_rows(out, "a-live*"), read_rows(out, "b-seed*")
    sequential = json.load(open(os.path.join(out, "a-sequential.json")))
    groups = {
        "A shared (3 voters)": [r for r in races if r["shape"] == "shared"],
        "A disjoint apps (3 voters)": [r for r in races if r["shape"] == "disjoint"],
        "live nca+SDK (4 clients)": live,
        "B plain (standbys)": [r for r in b if isinstance(r["round"], int) and not r["unrelated"]],
        "B unrelated deploy between (standbys)": [r for r in b if isinstance(r["round"], int) and r["unrelated"]],
        "B stop between": [r for r in b if r["round"] == "b-stop"],
        "B start between": [r for r in b if r["round"] == "b-start"],
        "B autoscaler between": [r for r in b if r["round"] == "b-autoscale"],
        "B disjoint apps (standbys)": [r for r in b if r["round"] == "b-disjoint"],
    }
    totals = {name: tally(rows) for name, rows in groups.items()}
    for name, t in totals.items():
        print(name, json.dumps(t))
        rows = groups[name]
        print("   winners", dict(collections.Counter(w for r in rows for w in r["winners"]).most_common(12)))
        messages = collections.Counter()
        for r in rows:
            for c in r["clients"]:
                if c["outcome"] != "ok":
                    text = c["message"]
                    for word in text.split():
                        if word.startswith(("app/s", "cron/s")) or (word[:1] == "s" and word[1:2].isdigit()):
                            text = text.replace(word, "app/sN")
                    messages[f"{c['outcome']}: {text[:110]}"] += 1
        print("   refusals", dict(messages.most_common(8)))
        seeds = collections.Counter(r["seed"] for r in rows)
        print("   seeds", len(seeds), "rounds per seed", sorted(set(seeds.values())))
        if rows:
            answered = sorted(max(c["answered_ms"] for c in r["clients"]) for r in rows)
            print(f"   ms from first send to last answer: median {answered[len(answered) // 2]} max {answered[-1]}")
    print("sequential: holds in", sum(r["holds"] for r in sequential), "of", len(sequential), "seeds")
    json.dump(totals, open(os.path.join(out, "summary.json"), "w"), indent=1)
    failed = [name for name, rows in groups.items() if not rows or any(not r["record_ok"] for r in rows)]
    if not all(r["holds"] for r in sequential):
        failed.append("sequential")
    print("sentences of the record that did not hold, by group:", failed or "none")
    compact = os.path.join(out, "rounds.tsv")
    with open(compact, "w") as f:
        f.write("part\tseed\tround\tok\tconflict\tother\tR\tdR\trevision_ok\tstate_ok\tevents_ok\toverlap\twinners\n")
        for part, rows in (("a", races), ("live", live), ("b", b)):
            for r in rows:
                f.write("\t".join(str(x) for x in (
                    part, r["seed"], r["round"], r["ok"], r["conflict"], r["other"], r["R"], r["dR"], int(r["revision_ok"]),
                    int(r["state_ok"]), int(r["events_ok"]), int(r["overlap"]), ",".join(r["winners"][:8]))) + "\n")
    sys.exit(1 if failed else 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["up", "a", "grow", "b", "control", "summary", "live"])
    ap.add_argument("out", nargs="?")
    ap.add_argument("--seeds", default=SEEDS)
    ap.add_argument("--steps", default="races,sequential,kinds,live")
    args = ap.parse_args()
    if args.out:
        os.makedirs(args.out, exist_ok=True)
    if args.step == "up":
        up()
    elif args.step == "grow":
        grow()
    elif args.step == "a":
        part_a(args.out, seeds_of(args.seeds), args.steps.split(","))
    elif args.step == "live":
        rows = part_a(args.out, [], ["live"])
        sys.exit(0 if rows and all(r["record_ok"] for r in rows) else 1)
    elif args.step == "b":
        part_b(args.out, seeds_of(args.seeds))
    elif args.step == "control":
        control(args.out, seeds_of(args.seeds))
    else:
        summary(args.out)


if __name__ == "__main__":
    main()
