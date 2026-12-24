#!/usr/bin/env python3
"""IDM-301 on a live cluster: redeploys keep the autoscaled count and clamp it only into new bounds.

    LIVE_PREFIX=nca-bl-idm301 LIVE_SUBNET_PREFIX=172.31.237 python3 check.py OUT_DIR
        [--seeds 1-20] [--wave 5] [--live-seed 301] [--parts 1,2,3,4]

A *seed* run drives load with pushed samples (``apps.metrics_push``); the *live* run (``--live-seed``, 0 skips it)
drives it with memory a pod really holds. Expectations are in ``expectations.md``, committed before the runs.
Exit 1 when a required check fails. The admin key is read from the cluster work folder and never printed.
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Autoscale, Metric, Cluster = nca.App, nca.Autoscale, nca.Metric, nca.Cluster

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", default="1-20")
ap.add_argument("--wave", type=int, default=5)
ap.add_argument("--live-seed", type=int, default=301)
ap.add_argument("--parts", default="1,2,3,4")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
PARTS = set(ARGS.parts.split(","))

KEY = live.api_key()
CONTROLLERS = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
REG = f"{live.SUBNET}.29:5000"
V1 = f"{REG}/live/busybox:stable"
V2 = f"{REG}/live/idm301:v2"
DB = "/var/lib/nca/state.db"
COOLDOWN_MS = 120_000          # scale_down_cooldown of the app of (1)
LATE_MS = 30_000               # the next scale-down comes at most this long after the cooldown ends
LAST_ROUND_AFTER_MS = 60_000   # the last concurrent round starts no earlier than this after the last scale
LOAD_PUSH, QUIET_PUSH = 550.0, 150.0
BURN_BYTES = 174 * 1024 * 1024
EXTRA_BYTES = 96 * 1024 * 1024   # case x: real load added to slot 0 while the image change rolls out
SAMPLE_S = 1.0                   # (3): apps.status and apps.get are read this often
AFTER_ROLLOUT_S = 65             # (3): and for this long after the rollout completed (at least 60 s)

IDLE = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
# Slot 0 holds BURN_BYTES of memory while /tmp/quiet does not exist and either /tmp/go exists (the harness
# starts the first load right after a usage sample, so that no sample sees it half built) or the image is v2
# (/idm301: the pod that replaces it in the rollout takes the load up by itself). The real load of the live run.
BURN = ["sh", "-c",
        'trap "exit 0" TERM; while :; do '
        'if [ "$NCA_SLOT" = 0 ] && [ ! -e /tmp/quiet ] && { [ -e /tmp/go ] || [ -e /idm301 ]; } && ! pidof awk >/dev/null; then '
        "awk 'BEGIN{a=sprintf(\"%" + str(BURN_BYTES) + "s\",\"x\"); while(1) system(\"sleep 1\")}' & fi; "
        "sleep 1 & wait $!; done"]

T_START = time.monotonic()
LOCK = threading.Lock()
LOG = open(OUT / "check.log", "w")
RAW = open(OUT / "raw.jsonl", "w")
TABLE: list[dict] = []
FAILS: list[str] = []
COUNT = {"ok": 0, "fail": 0}


def uptime() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def say(text: str) -> None:
    line = f"[{time.monotonic() - T_START:7.1f}s load {uptime()}] " + text.replace(KEY, "<key>")
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def raw(seed, what, **data) -> None:
    line = json.dumps({"t_ms": now_ms(), "seed": seed, "what": what, **data}, default=str).replace(KEY, "<key>")
    with LOCK:
        RAW.write(line + "\n")
        RAW.flush()


def check(seed, step: str, cond: bool, what: str, detail="") -> bool:
    with LOCK:
        COUNT["ok" if cond else "fail"] += 1
        if not cond:
            FAILS.append(f"seed {seed} [{step}] {what}: {str(detail)[:400]}")
    say(f"CHECK {'ok  ' if cond else 'FAIL'} seed {seed} [{step}] {what}" + (f"  ({str(detail)[:400]})" if detail != "" else ""))
    return bool(cond)


def client(machine: str):
    return Cluster(f"https://{live.ip_of(machine)}:7400", api_key=KEY, timeout="30s")


CL = {m: client(m) for m in CONTROLLERS}


# ── what goes over the wire ─────────────────────────────────────────────────────────────────────────────
# The SDK's connection is wrapped (in this process only) to note, per thread, when the last byte of a
# request was handed to the TLS socket and when the first byte of its answer had been read.

WIRE = threading.local()
_T = sys.modules[nca.__name__ + "._transport"]
_send_all, _fill = _T._Conn.send_all, _T._Conn._fill


def _timed_send(self, head, body, deadline):
    _send_all(self, head, body, deadline)
    WIRE.sent, WIRE.first, WIRE.requests = time.monotonic_ns(), None, getattr(WIRE, "requests", 0) + 1


def _timed_fill(self, deadline):
    got = _fill(self, deadline)
    if got and getattr(WIRE, "first", 0) is None:
        WIRE.first = time.monotonic_ns()
    return got


_T._Conn.send_all, _T._Conn._fill = _timed_send, _timed_fill


# ── what the machines say ───────────────────────────────────────────────────────────────────────────────

def dump(machine: str, app: str) -> dict:
    """One snapshot (one statement) of what a controller's stored state holds about ``app``."""
    sql = (
        ".timeout 5000\n"
        "SELECT json_object("
        f"'revision', (SELECT revision FROM app_decl WHERE app='{app}'),"
        f"'declared', (SELECT json(declared) FROM app_decl WHERE app='{app}'),"
        f"'pod', (SELECT json_object('generation', generation, 'spec', json(spec)) FROM resource WHERE app='{app}' "
        "AND name='main' AND json_extract(spec,'$.replicas') IS NOT NULL),"
        f"'clock', (SELECT changed_at FROM pod_scale_clock WHERE app='{app}' AND pod='main'),"
        f"'history', (SELECT json_group_array(revision) FROM revision_v2 WHERE kind='app' AND resource_id='{app}'),"
        f"'events', (SELECT json_group_array(type) FROM (SELECT type FROM event WHERE json_extract(data,'$.app_id')='{app}' ORDER BY seq)));\n"
    )
    row = json.loads(live.mx(machine, "sqlite3", "-readonly", DB, input=sql))
    # a JSON value taken from a sub-select may arrive as its text: decode it
    for key in ("declared", "pod", "history", "events"):
        if isinstance(row[key], str):
            row[key] = json.loads(row[key])
    if row["pod"] and isinstance(row["pod"]["spec"], str):
        row["pod"]["spec"] = json.loads(row["pod"]["spec"])
    return row


def dumps(app: str) -> dict:
    return {m: dump(m, app) for m in CONTROLLERS}


def agreed(app: str, deadline=10.0) -> tuple[dict, bool]:
    """The dumps of the three controllers, read until they agree (replication) or ``deadline``."""
    end = time.monotonic() + deadline
    while True:
        d = dumps(app)
        same = d["m1"] == d["m2"] == d["m4"]
        if same or time.monotonic() > end:
            return d, same
        time.sleep(0.3)


class Watch:
    """Samples (min, max, count, revision) of ``app`` from a controller's stored state, one statement per sample."""

    def __init__(self, machine: str, app: str):
        self.machine, self.app = machine, app
        self.stop_file = f"/tmp/idm301-{app}.stop"
        sql = (".timeout 5000\n"
               "SELECT json_extract(declared,'$.scale.min'), json_extract(declared,'$.scale.max'), "
               f"(SELECT json_extract(spec,'$.replicas') FROM resource WHERE app='{app}' AND name='main' "
               f"AND json_extract(spec,'$.replicas') IS NOT NULL), revision FROM app_decl WHERE app='{app}';\n")
        live.mx(machine, "sh", "-c", f"rm -f {self.stop_file}; cat > /tmp/idm301-{app}.sql", input=sql)
        self.proc = subprocess.Popen(
            ["docker", "exec", live.container(machine), "timeout", "120", "sh", "-c",
             f"while [ ! -e {self.stop_file} ]; do sqlite3 -readonly {DB} < /tmp/idm301-{app}.sql; done"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.lines: list[str] = []
        self.first = threading.Event()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.first.wait(20)

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append(line.strip())
            self.first.set()

    def stop(self) -> list[str]:
        live.mx(self.machine, "touch", self.stop_file)
        self.proc.wait(timeout=130)
        self.reader.join(timeout=10)
        live.mx(self.machine, "rm", "-f", self.stop_file, f"/tmp/idm301-{self.app}.sql", check=False)
        return self.lines


class Events:
    """The container events of the four machines' Docker daemons, streamed for the whole run."""

    def __init__(self):
        self.files, self.procs = {}, []
        fmt = "{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}}"
        for m in MACHINES:
            path = OUT / f"events-{m}.log"
            cmd = ["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container"]
            for e in ("create", "start", "restart", "die", "destroy", "oom"):
                cmd += ["--filter", f"event={e}"]
            self.procs.append(subprocess.Popen(cmd + ["--format", fmt], stdout=open(path, "w"), stderr=subprocess.DEVNULL))
            self.files[m] = path

    def of(self, app: str, since_ns: int, until_ns: int) -> list[str]:
        out = []
        for m, path in self.files.items():
            for line in path.read_text().splitlines():
                part = line.split()
                if len(part) == 3 and part[2].startswith(f"nca-{app}-main-") and since_ns <= int(part[0]) <= until_ns:
                    out.append(f"{m} {line}")
        return sorted(out, key=lambda x: x.split()[1])

    def stop(self):
        for p in self.procs:
            p.terminate()
        for path in self.files.values():
            with open(path, "rb") as src, gzip.open(f"{path}.gz", "wb") as dst:
                dst.write(src.read())
            path.unlink()


def containers(app: str) -> list[tuple[str, str, str]]:
    """(machine, container id, name) of every container of ``app`` on the four machines, in any state."""
    out = []
    for m in MACHINES:
        text = live.mx(m, "docker", "ps", "-a", "--no-trunc", "--filter", f"name=nca-{app}-main-", "--format", "{{.ID}} {{.Names}}")
        out += [(m, *line.split()) for line in text.splitlines() if line.strip()]
    return sorted(out)


class Sampler:
    """The count from ``apps.status`` and the declaration from ``apps.get``, every second, in its own thread
    (with ``pods``: also the slot, generation and readiness of every pod)."""

    def __init__(self, app: str, pods: bool = False):
        self.app, self.pods = app, pods
        self.rows: list[dict] = []
        self.errors: list[tuple] = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        start, i = time.monotonic(), 0
        while not self.done.is_set():
            m = CONTROLLERS[i % 3]
            try:
                t = now_ms()
                st = CL[m].apps.status(self.app)
                got = CL[m].apps.get(self.app)
                scale = got.scale if isinstance(got.scale, int) else f"[{got.scale.to_dict()['min']},{got.scale.to_dict()['max']}]"
                row = {"t": t, "via": m, "desired": st.desired_pods, "ready": st.ready_pods, "state": st.state,
                       "generation": st.generation, "scale": scale, "image": got.image.rsplit("/", 1)[-1]}
                if self.pods:
                    row["pods"] = sorted([p.slot, p.generation, bool(p.ready)] for p in CL[m].apps.pods(self.app))
                self.rows.append(row)
            except Exception as e:
                self.errors.append((now_ms(), m, f"{type(e).__name__}: {e}"))
            i += 1
            self.done.wait(max(0.0, start + i * SAMPLE_S - time.monotonic()))

    def stop(self) -> list[dict]:
        self.done.set()
        self.thread.join(timeout=60)
        return self.rows


def max_gap(rows) -> int:
    return max((b["t"] - a["t"] for a, b in zip(rows, rows[1:])), default=0)


# ── load drivers ────────────────────────────────────────────────────────────────────────────────────────

PUSH_404: list[str] = []


def push(app, value, via):
    """``apps.metrics_push``; a controller that has not yet applied the app's deploy answers ``not_found``
    (the push takes no read barrier), so that answer is noted and the push sent again."""
    end = time.monotonic() + 15
    while True:
        try:
            return CL[via].apps.metrics_push(app, "load", value)
        except nca.NotFoundError:
            with LOCK:
                PUSH_404.append(f"{app} via {via}")
            if time.monotonic() > end:
                raise
            time.sleep(0.2)


class Pushed:
    """Load as a queue depth pushed to the API: target 100 per pod, 550 is 6 pods and 150 is 2."""

    name, quiet_count = "pushed queue depth", 2
    rules = [Metric.custom("load", target=100, source="external", max_age="1h")]
    other_rules = [Metric.custom("load", target=200, source="external", max_age="1h")]
    command = IDLE
    size = dict(reserved_cpu=0.01, reserved_memory="8Mi")
    requires = None

    def on(self, app, via):
        push(app, LOAD_PUSH, via)

    def off(self, app, via):
        push(app, QUIET_PUSH, via)


class Memory:
    """Load a pod really holds: slot 0 keeps 174 MiB, target 100 % of 32 MiB per pod, which is 6 pods."""

    name, quiet_count = "memory held by a pod", 1
    rules = [Metric.memory(target=100)]
    other_rules = [Metric.cpu(target=90)]
    command = BURN
    size = dict(reserved_cpu=0.05, max_cpu=1.0, reserved_memory="32Mi", max_memory="512Mi")
    requires = {"idm301": "pods"}

    def _slot0(self, app, script):
        for m in MACHINES:
            names = live.mx(m, "docker", "ps", "--filter", f"name=nca-{app}-main-0-", "--format", "{{.Names}}").split()
            for n in names:
                live.mx(m, "docker", "exec", n, "sh", "-c", script, check=False)

    def on(self, app, via):
        end = time.monotonic() + 120
        while time.monotonic() < end:
            pods = CL[via].apps.pods(app)
            if any(p.slot == 0 and p.ready and p.memory_usage is not None for p in pods):
                break
            time.sleep(0.5)
        else:
            raise TimeoutError(f"{app}: no usage sample of slot 0 after 120 s")
        self._slot0(app, "rm -f /tmp/quiet; touch /tmp/go")

    def off(self, app, via):
        self._slot0(app, "touch /tmp/quiet; killall awk")


# ── one seed ────────────────────────────────────────────────────────────────────────────────────────────

class Seed:
    def __init__(self, seed, driver, events: Events, leader: str, alone: bool):
        self.seed, self.driver, self.events, self.leader, self.alone = seed, driver, events, leader, alone
        self.rng = random.Random(f"IDM-301/{seed}")

    # choices are drawn from the seed; each thread of a seed gets its own generator
    def via(self, rng=None) -> str:
        return (rng or self.rng).choice(CONTROLLERS)

    def spec(self, app, *, image=V1, scale, command=None):
        d = self.driver
        extra = {} if d.requires is None else {"requires": d.requires}
        return App(app, image=image, command=command or d.command, port=None, stop_timeout="2s",
                   scale=scale, **d.size, **extra)

    def policy(self, *, lo=1, hi=10, rules=None, up="10m", down="10m"):
        return Autoscale(min=lo, max=hi, rules=rules or self.driver.rules, scale_up_cooldown=up, scale_down_cooldown=down)

    def deploy(self, spec, via):
        sent = now_ms()
        receipt = CL[via].deploy(spec)
        answered = now_ms()
        raw(self.seed, "deploy", app=spec.id, via=via, sent=sent, answered=answered, action=receipt.action,
            revision=receipt.revision)
        return receipt, sent, answered

    def read(self, step, app, expected, via=None, note=""):
        """The count from ``apps.status`` and the declaration from ``apps.get``, recorded as one table row."""
        via = via or self.via()
        status = CL[via].apps.status(app)
        got = CL[via].apps.get(app)
        scale = got.scale.to_dict() if isinstance(got.scale, Autoscale) else got.scale
        row = {"seed": self.seed, "step": step, "app": app, "via": via, "expected": expected,
               "status_desired": status.desired_pods, "ready": status.ready_pods, "state": status.state,
               "app_revision": status.revision, "generation": status.generation,
               "get_scale": scale if isinstance(scale, int) else f"[{scale['min']},{scale['max']}]",
               "image": got.image.rsplit("/", 1)[-1], "note": note}
        with LOCK:
            TABLE.append(row)
        check(self.seed, step, status.desired_pods == expected, f"{app}: apps.status desired_pods is {expected}",
              f"read {status.desired_pods} through {via}")
        return status, got

    def settled(self, app, n, timeout=180):
        """Wait until the app has ``n`` ready pods and no other; returns the pods (by slot)."""
        via = self.via()
        end = time.monotonic() + timeout
        status = pods = None
        while time.monotonic() < end:
            status = CL[via].apps.status(app)
            pods = CL[via].apps.pods(app)
            if (status.desired_pods == n and status.ready_pods == n and status.state == "ready"
                    and len(pods) == n and all(p.ready for p in pods)):
                return sorted(pods, key=lambda p: p.slot)
            time.sleep(0.7)
        raise TimeoutError(f"{app}: not {n} ready pods after {timeout} s: status {status}; {len(pods or [])} pods")

    def remove(self, app):
        CL[self.leader].apps.remove(app)

    def to_six(self, app, scale, *, image=V1):
        self.deploy(self.spec(app, scale=scale, image=image), self.via())
        self.driver.on(app, self.via())
        return self.settled(app, 6)

    # ── (1) ─────────────────────────────────────────────────────────────────────────────────────────

    def part1(self, a):
        s, d = self.seed, self.driver
        policy = self.policy(up="1s", down="120s")
        spec = self.spec(a, scale=policy)
        pods = self.to_six(a, policy)
        d.off(a, self.via())
        state0, same = agreed(a)
        t0 = state0["m1"]["clock"]
        check(s, "1", same and t0 is not None, "the three controllers agree on the stored state before the redeploys", t0)
        self.read("1 at 6 pods, load lowered", a, 6)
        before_ns = time.time_ns()
        ids0 = [(p.id, p.machine_id, p.created_at) for p in pods]
        boxes0 = containers(a)
        history0 = [r.id for r in CL[self.leader].apps.history(a)]
        status0 = CL[self.leader].apps.status(a)
        cluster_rev0 = CL[self.leader].status().revision
        declared0 = CL[self.leader].apps.get(a).to_dict()
        raw(s, "before", app=a, pods=[p.id for p in pods], containers=boxes0, clock=t0, revision=status0.revision,
            history=history0, cluster_revision=cluster_rev0)

        samples, stop = [], threading.Event()

        def sample():
            i = 0
            while not stop.is_set():
                m = CONTROLLERS[i % 3]
                st = CL[m].apps.status(a)
                samples.append((now_ms(), m, st.desired_pods, st.running_pods, st.ready_pods))
                i += 1
                stop.wait(0.5)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()

        # 20 sequential identical deploys
        bad, order = [], []
        for i in range(20):
            time.sleep(self.rng.uniform(0.6, 1.4))
            via = self.via()
            order.append(via)
            receipt, _, _ = self.deploy(spec, via)
            reader = self.via()
            st, got = self.read(f"1 sequential deploy {i + 1:02d}", a, 6, reader)
            if receipt.action != "unchanged" or st.revision != status0.revision or got.to_dict() != declared0:
                bad.append((i + 1, via, receipt.action, st.revision))
        check(s, "1", not bad, "20 sequential identical deploys: each answered unchanged, app revision and declaration as before", bad)
        check(s, "1", True, "controllers of the 20 sequential deploys", " ".join(order))

        # 5 rounds from the three controllers at once
        rounds = []
        for r in range(5):
            time.sleep(self.rng.uniform(1.5, 3.0))
            if r == 4:
                wait = (t0 + LAST_ROUND_AFTER_MS + self.rng.uniform(0, 5000) - now_ms()) / 1000
                if wait > 0:
                    time.sleep(wait)
            order3 = self.rng.sample(CONTROLLERS, 3)
            offsets = {m: self.rng.uniform(0.0, 0.010) / 10 for m in order3}   # 0 to 1 ms: under a deploy's own duration
            gate, result = threading.Barrier(3), {}

            wire = {}

            def one(m):
                gate.wait()
                time.sleep(offsets[m])
                try:
                    WIRE.requests = 0
                    receipt, sent, answered = self.deploy(spec, m)
                    wire[m] = (WIRE.sent, WIRE.first, WIRE.requests)
                    result[m] = (receipt.action, sent, answered)
                except Exception as e:  # a refused concurrent deploy is a finding, not a crash
                    result[m] = (f"error {type(e).__name__}: {e}", 0, 0)

            threads = [threading.Thread(target=one, args=(m,)) for m in order3]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            overlap = min(v[2] for v in result.values()) - max(v[1] for v in result.values())
            last_sent = max((w[0] for w in wire.values()), default=0)
            margin = round((min(w[1] for w in wire.values()) - last_sent) / 1e6, 3) if len(wire) == 3 else None
            rounds.append({"round": r + 1, "order": order3, "overlap_ms": overlap, "result": result,
                           "wire_margin_ms": margin, "requests": [w[2] for w in wire.values()],
                           "sent_after_first_ms": {m: round((w[0] - min(x[0] for x in wire.values())) / 1e6, 3) for m, w in wire.items()},
                           "answer_after_first_sent_ms": {m: round((w[1] - min(x[0] for x in wire.values())) / 1e6, 3) for m, w in wire.items()}})
            self.read(f"1 concurrent round {r + 1}", a, 6)
        raw(s, "rounds", app=a, rounds=rounds)
        check(s, "1", all(v[0] == "unchanged" for x in rounds for v in x["result"].values()),
              "5 concurrent rounds: all 15 deploys answered unchanged",
              sorted({v[0] for x in rounds for v in x["result"].values()}))
        check(s, "1", all(x["wire_margin_ms"] is not None and x["wire_margin_ms"] > 0 and x["requests"] == [1, 1, 1] for x in rounds),
              "in every round all three requests (one each) were wholly sent before the first byte of any answer, margin ms",
              [x["wire_margin_ms"] for x in rounds])
        done_ms = now_ms()
        check(s, "1", done_ms < t0 + COOLDOWN_MS, "all 25 redeploys ended inside the cooldown, ms after the last scale",
              done_ms - t0)
        time.sleep(3)
        stop.set()
        sampler.join(timeout=10)

        status1, got1 = self.read("1 after all redeploys", a, 6, self.leader)
        pods1 = sorted(CL[self.leader].apps.pods(a), key=lambda p: p.slot)
        boxes1 = containers(a)
        after_ns = time.time_ns()
        state1, same1 = agreed(a)
        events = self.events.of(a, before_ns, after_ns)
        history1 = [r.id for r in CL[self.leader].apps.history(a)]
        raw(s, "after", app=a, pods=[p.id for p in pods1], containers=boxes1, clock=state1["m1"]["clock"],
            revision=status1.revision, history=history1, events=events,
            cluster_revision=CL[self.leader].status().revision, samples=samples)
        check(s, "1", status1.revision == status0.revision and history1 == history0 and got1.to_dict() == declared0,
              "app revision, history and declaration unchanged", f"revision {status0.revision} -> {status1.revision}, history {history0} -> {history1}")
        if self.alone:
            rev1 = CL[self.leader].status().revision
            check(s, "1", rev1 == cluster_rev0, "cluster revision unchanged (nothing else runs)", f"{cluster_rev0} -> {rev1}")
        ids1 = [(p.id, p.machine_id, p.created_at) for p in pods1]
        check(s, "1", ids1 == ids0, "pod ids, their machines and creation times unchanged",
              f"before {[i[0] for i in ids0]} after {[i[0] for i in ids1]}")
        check(s, "1", boxes1 == boxes0 and len(boxes0) == 6, "the same 6 containers on the machines", f"{len(boxes0)} -> {len(boxes1)}")
        check(s, "1", not events, "zero pod restarts: no create, start, restart, die, destroy or oom event of its containers", events[:8])
        check(s, "1", same1 and state1 == state0,
              "stored state of the three controllers unchanged (count, cooldown timestamp, revision, pod row, history, events)",
              {m: [k for k in state0[m] if state0[m][k] != state1[m][k]] for m in CONTROLLERS})
        wrong = [x for x in samples if x[2] != 6]
        check(s, "1", not wrong and len(samples) > 20, f"every one of {len(samples)} status samples during the redeploys read 6", wrong[:5])

        # the next scale-down
        end = time.monotonic() + (COOLDOWN_MS + 90_000) / 1000
        t1 = None
        while time.monotonic() < end:
            snap = dump(self.leader, a)
            if snap["clock"] != t0 or snap["pod"]["spec"]["replicas"] != 6:
                t1 = snap
                break
            time.sleep(1)
        if t1 is None:
            check(s, "1", False, "a scale-down followed", "none")
        else:
            waited, count = t1["clock"] - t0, t1["pod"]["spec"]["replicas"]
            check(s, "1", COOLDOWN_MS <= waited <= COOLDOWN_MS + LATE_MS and count == d.quiet_count,
                  f"the next scale-down committed {COOLDOWN_MS}..{COOLDOWN_MS + LATE_MS} ms after the scale before the redeploys, to {d.quiet_count}",
                  f"{waited} ms, to {count}; last redeploy answered {done_ms - t0} ms after")
            self.settled(a, d.quiet_count)
            self.read("1 next scale-down", a, d.quiet_count, note=f"{waited} ms after the last scale")
        return a

    # ── (3), on the app of (1) ──────────────────────────────────────────────────────────────────────

    def rolled_out(self, a, gen0, count):
        """One look: the status and the pods, and whether every one of ``count`` pods is new and ready."""
        st = CL[self.via()].apps.status(a)
        new = CL[self.leader].apps.pods(a)
        done = (st.state == "ready" and st.generation > gen0 and st.desired_pods == st.ready_pods == len(new)
                and (count is None or len(new) == count)
                and all(p.ready and p.generation == st.generation and "/live/idm301@sha256:" in p.image for p in new))
        return st, new, done

    def part3(self, a):
        s = self.seed
        self.driver.on(a, self.via())
        pods = self.settled(a, 6)
        gen0 = CL[self.leader].apps.status(a).generation
        self.read("3 before the image change", a, 6)
        clock0 = dump(self.leader, a)["clock"]
        policy = self.policy(up="1s", down="120s")
        sampler = Sampler(a)
        time.sleep(3)
        receipt, sent, answered = self.deploy(self.spec(a, scale=policy, image=V2), self.via())
        self.read("3 image change committed", a, 6)
        end, new, done_ms = time.monotonic() + 300, [], None
        while time.monotonic() < end:
            st, new, done = self.rolled_out(a, gen0, 6)
            if done:
                done_ms = now_ms()
                break
            time.sleep(0.7)
        dep = receipt.wait_ready(timeout="60s") if done_ms else None
        time.sleep(AFTER_ROLLOUT_S)
        samples = sampler.stop()
        clock1 = dump(self.leader, a)["clock"]
        st = CL[self.leader].apps.status(a)
        new = CL[self.leader].apps.pods(a)
        raw(s, "rollout", app=a, sent=sent, answered=answered, done_ms=done_ms, samples=samples, errors=sampler.errors,
            clock=[clock0, clock1], before=[p.id for p in pods], after=[p.id for p in new])
        check(s, "3", bool(done_ms) and receipt.action == "updated" and dep.state == "ready" and st.generation > gen0
              and st.ready_pods == 6 and len(new) == 6
              and all("/live/idm301@sha256:" in p.image and p.generation == st.generation for p in new),
              "the rollout completed at 6 pods, all of the new generation on the new image",
              f"deployment {dep and dep.state}, generation {gen0} -> {st.generation}, {st.ready_pods} ready, {len(new)} pods, "
              f"rollout ms {done_ms and done_ms - sent}")
        tail = [x for x in samples if done_ms and x["t"] >= done_ms]
        span = tail[-1]["t"] - done_ms if tail else 0
        check(s, "3", bool(samples) and all(x["desired"] == 6 for x in samples),
              f"apps.status desired_pods was 6 in every one of {len(samples)} reads, one a second (largest gap "
              f"{max_gap(samples)} ms, {len(sampler.errors)} failed reads)", sorted({x["desired"] for x in samples}))
        check(s, "3", span >= 60_000 and len(tail) >= 55, "the reads went on for at least 60 s after the rollout completed",
              f"{len(tail)} reads over {span} ms")
        old_img = [x for x in samples if x["t"] < sent]
        new_img = [x for x in samples if x["t"] > answered]
        check(s, "3", all(x["scale"] == "[1,10]" for x in samples) and bool(old_img) and bool(new_img)
              and all(x["image"].startswith("busybox") for x in old_img) and all(x["image"].startswith("idm301") for x in new_img),
              "apps.get in every one of those reads: the declared bounds 1..10, the old image before the deploy, the new one after",
              sorted({(x["scale"], x["image"][:14]) for x in samples}))
        check(s, "3", clock1 == clock0,
              "no count change was committed from before the deploy to the end of the reads: the cooldown timestamp is the same",
              f"{clock0} -> {clock1}")
        self.read("3 rollout complete, 60 s later", a, 6)

    # ── case x (for the note, not a pass criterion): extra load during a rollout ────────────────────

    def partx(self):
        s = self.seed
        a = f"s{s}-x"
        policy = self.policy(up="1s", down="120s")
        self.to_six(a, policy)
        gen0 = CL[self.leader].apps.status(a).generation
        self.read("x at 6 pods before the image change", a, 6)
        sampler = Sampler(a, pods=True)
        time.sleep(3)
        receipt, sent, answered = self.deploy(self.spec(a, scale=policy, image=V2), self.via())
        extra = "BEGIN{a=sprintf(\"%" + str(EXTRA_BYTES) + "s\",\"x\"); while(1) system(\"sleep 1\")}"
        loaded, done_ms, new = {}, None, []
        end = time.monotonic() + 300
        while time.monotonic() < end:
            for m in MACHINES:       # every copy of slot 0 that already holds its own memory gets the extra load once
                for n in live.mx(m, "docker", "ps", "--filter", f"name=nca-{a}-main-0-", "--format", "{{.Names}}").split():
                    if n not in loaded and "yes" in live.mx(m, "docker", "exec", n, "sh", "-c", "pidof awk >/dev/null && echo yes", check=False):
                        live.mx(m, "docker", "exec", "-d", n, "awk", extra, check=False)
                        loaded[n] = now_ms()
            st, new, done = self.rolled_out(a, gen0, None)
            if done:
                done_ms = now_ms()
                break
            time.sleep(0.5)
        time.sleep(5)
        samples = sampler.stop()
        st, new, done = self.rolled_out(a, gen0, None)
        raw(s, "extra", app=a, sent=sent, answered=answered, done_ms=done_ms, loaded=loaded, samples=samples,
            errors=sampler.errors, after=[p.id for p in new])
        rise = next((x for x in samples if x["desired"] > 6), None)
        old = [p for p in rise["pods"] if p[1] < st.generation] if rise else []
        check(s, "x", bool(loaded) and rise is not None and bool(old),
              "extra memory held by slot 0 raised the count above 6 while pods of the old generation were still there",
              rise and f"count {rise['desired']} at {rise['t'] - sent} ms after the deploy, {len(old)} old pods then; "
                       f"load added at {[t - sent for t in loaded.values()]} ms")
        check(s, "x", bool(done_ms) and done and len(new) > 6,
              "the rollout then completed at the raised count, every pod new and ready",
              f"{len(new)} pods, desired {st.desired_pods}, counts read {sorted({x['desired'] for x in samples})}, "
              f"rollout ms {done_ms and done_ms - sent}")
        self.remove(a)

    # ── (2) ─────────────────────────────────────────────────────────────────────────────────────────

    def bounds(self, step, app, spec, expected, *, atomic=None):
        """One policy change: the count of the first read after the commit, the cooldown clock, and, with
        ``atomic=(old, new)`` as (min, max, count), the samples of the three controllers around the commit."""
        s = self.seed
        before, _ = agreed(app)
        watches = [Watch(m, app) for m in CONTROLLERS] if atomic else []
        receipt, _, _ = self.deploy(spec, self.via())
        self.read(step, app, expected, note="first read after the commit")
        after, same = agreed(app)
        if atomic:
            time.sleep(1.0)
            seen = {}
            for w in watches:
                lines = [ln for ln in w.stop() if ln]
                seen[w.machine] = {"samples": len(lines), "distinct": sorted(set(lines))}
            raw(s, "watch", app=app, step=step, seen=seen)
            old = "|".join(map(str, atomic[0])) + f"|{before['m1']['revision']}"
            new = "|".join(map(str, atomic[1])) + f"|{receipt.revision}"
            check(s, step, all(set(v["distinct"]) == {old, new} for v in seen.values()),
                  "every sample of min|max|count|revision on the three controllers is the old or the new commit, none mixed",
                  {m: (v["samples"], v["distinct"]) for m, v in seen.items()})
        d = after["m1"]
        check(s, step, same and d["pod"]["spec"]["replicas"] == expected and d["revision"] == receipt.revision,
              f"the stored count is {expected} at the revision of the policy change, on the three controllers",
              f"count {d['pod']['spec']['replicas']}, app revision {d['revision']}, receipt {receipt.revision}")
        check(s, step, d["clock"] == before["m1"]["clock"],
              "no autoscaler change took part: the cooldown timestamp is the one from before",
              f"{before['m1']['clock']} -> {d['clock']}")

    def part2(self):
        s = self.seed
        b, c, d = f"s{s}-b", f"s{s}-c", f"s{s}-d"
        # max 10 -> 8, then min 1 -> 7
        pods = self.to_six(b, self.policy())
        ids = [p.id for p in pods]
        self.read("2 b at 6", b, 6)
        self.bounds("2 max 10 to 8", b, self.spec(b, scale=self.policy(hi=8)), 6)
        now = sorted(CL[self.leader].apps.pods(b), key=lambda p: p.slot)
        check(s, "2 max 10 to 8", [p.id for p in now] == ids, "the 6 pods are the same", [p.id for p in now])
        self.bounds("2 min 1 to 7", b, self.spec(b, scale=self.policy(lo=7, hi=8)), 7, atomic=((1, 8, 6), (7, 8, 7)))
        self.settled(b, 7)
        self.read("2 min 1 to 7, settled", b, 7)
        self.remove(b)
        # max to 4
        self.to_six(c, self.policy())
        self.read("2 c at 6", c, 6)
        self.bounds("2 max to 4", c, self.spec(c, scale=self.policy(hi=4)), 4, atomic=((1, 10, 6), (1, 4, 4)))
        self.settled(c, 4)
        self.read("2 max to 4, settled", c, 4)
        self.remove(c)
        # rules only
        pods = self.to_six(d, self.policy(down="90s"))
        ids = [p.id for p in pods]
        self.read("2 d at 6", d, 6)
        t0 = dump(self.leader, d)["clock"]
        other = self.policy(rules=self.driver.other_rules, down="90s")
        self.bounds("2 rules only", d, self.spec(d, scale=other), 6)
        time.sleep(3)
        self.read("2 rules only, 3 s later", d, 6)
        now = sorted(CL[self.leader].apps.pods(d), key=lambda p: p.slot)
        check(s, "2 rules only", [p.id for p in now] == ids, "the 6 pods are the same", [p.id for p in now])
        # The next decision (specification; not one of the pass criteria): after the down cooldown the new rule counts.
        end = time.monotonic() + 150
        while time.monotonic() < end and dump(self.leader, d)["pod"]["spec"]["replicas"] == 6:
            time.sleep(1)
        x = dump(self.leader, d)
        count, waited = x["pod"]["spec"]["replicas"], x["clock"] - t0
        check(s, "2 next decision", count < 6 and waited >= 90_000,
              "the new rules decided the count at the next decision, not before the cooldown of the old scale ended",
              f"count {count}, {waited} ms after the scale to 6")
        self.remove(d)

    # ── (4) ─────────────────────────────────────────────────────────────────────────────────────────

    def part4(self):
        s = self.seed
        e = f"s{s}-e"
        self.deploy(self.spec(e, scale=3, command=IDLE), self.via())
        self.settled(e, 3)
        self.read("4 scale=3", e, 3)
        self.deploy(self.spec(e, scale=self.policy(lo=5, hi=8), command=IDLE), self.via())
        self.read("4 to Autoscale(5,8)", e, 5, note="first read after the commit")
        self.settled(e, 5)
        self.read("4 to Autoscale(5,8), settled", e, 5)
        self.deploy(self.spec(e, scale=2, command=IDLE), self.via())
        self.read("4 to scale=2", e, 2, note="first read after the commit")
        self.settled(e, 2)
        self.read("4 to scale=2, settled", e, 2)
        x = dump(self.leader, e)
        check(s, "4", x["pod"]["spec"]["replicas"] == 2 and x["pod"]["spec"].get("autoscaling") is None,
              "after Autoscale to scale=2 the stored count is 2 and there is no policy", x["pod"]["spec"].get("autoscaling"))
        self.remove(e)

    def guarded(self, name, fn, *args):
        try:
            return fn(*args)
        except Exception as ex:
            check(self.seed, name, False, "the part ran to its end", f"{type(ex).__name__}: {ex}")
            raw(self.seed, "traceback", part=name, text=traceback.format_exc())

    def run(self):
        start, at = time.monotonic(), uptime()
        a = f"s{self.seed}-a"

        def long():
            if "1" in PARTS:
                got = self.guarded("1", self.part1, a)
                if "3" in PARTS and got:
                    self.guarded("3", self.part3, a)
                self.guarded("cleanup", self.remove, a)

        def short():
            # its own generator, so that the draws of (1) do not depend on thread timing
            other = Seed(self.seed, self.driver, self.events, self.leader, self.alone)
            other.rng = random.Random(f"IDM-301/{self.seed}/2-4")
            if "2" in PARTS:
                other.guarded("2", other.part2)
            if "4" in PARTS:
                other.guarded("4", other.part4)

        if self.alone:            # the live run: (1) with nothing else changing the cluster revision
            long()
            short()
        else:
            threads = [threading.Thread(target=long), threading.Thread(target=short)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        say(f"seed {self.seed} ({self.driver.name}) done in {time.monotonic() - start:.0f} s; load {at} -> {uptime()}")


# ── run ─────────────────────────────────────────────────────────────────────────────────────────────────

def push_v2():
    port = subprocess.run(["docker", "port", f"{live.PREFIX}-registry", "5000/tcp"], capture_output=True, text=True,
                          check=True).stdout.split()[0]
    local = f"{port}/live/idm301:v2"
    subprocess.run(["docker", "build", "-q", "-t", local, "-"], input="FROM busybox:stable\nRUN echo v2 > /idm301\n",
                   text=True, check=True, capture_output=True)
    subprocess.run(["docker", "push", local], check=True, capture_output=True)
    subprocess.run(["docker", "image", "rm", local], check=True, capture_output=True)


def numbers(text):
    out = []
    for part in text.split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def main():
    push_v2()
    status = live.cli("m1", "cluster", "status")
    leader = {f"{i:016d}": f"m{i}" for i in (1, 2, 4)}[status["leader_id"]]
    say(f"controllers {CONTROLLERS}, leader {leader}; seeds {ARGS.seeds}, wave {ARGS.wave}, live seed {ARGS.live_seed}, parts {ARGS.parts}")
    events = Events()
    time.sleep(1)
    seeds = numbers(ARGS.seeds)
    try:
        for i in range(0, len(seeds), ARGS.wave):
            wave = seeds[i:i + ARGS.wave]
            say(f"wave of seeds {wave}")
            threads = [threading.Thread(target=Seed(n, Pushed(), events, leader, False).run) for n in wave]
            for t in threads:
                t.start()
                time.sleep(2)
            for t in threads:
                t.join()
        if ARGS.live_seed:
            say("live run: pods on m1, m2, m3 (label), load is memory a pod holds")
            for n in (1, 2, 3):
                CL[leader].machines.label(f"{n:016d}", {"idm301": "pods"})
            raw(ARGS.live_seed, "machines", ids=sorted(m.id for m in CL[leader].machines.list()))
            Seed(ARGS.live_seed, Memory(), events, leader, True).run()
            if "x" in PARTS:
                extra = Seed(ARGS.live_seed, Memory(), events, leader, True)
                extra.guarded("x", extra.partx)
            used = set()
            for m in MACHINES:
                log = (OUT / f"events-{m}.log").read_text()
                if f"nca-s{ARGS.live_seed}-" in log:
                    used.add(m)
            check(ARGS.live_seed, "live", used == {"m1", "m2", "m3"}, "the pods of the live run ran on 3 machines", sorted(used))
    finally:
        events.stop()
        with open(OUT / "table.tsv", "w") as f:
            keys = ["seed", "step", "app", "via", "expected", "status_desired", "ready", "state", "app_revision",
                    "generation", "get_scale", "image", "note"]
            f.write("\t".join(keys) + "\n")
            for row in TABLE:
                f.write("\t".join(str(row[k]) for k in keys) + "\n")
        summary = {"checks_ok": COUNT["ok"], "checks_failed": COUNT["fail"], "failures": FAILS,
                   "table_rows": len(TABLE), "seeds": seeds, "live_seed": ARGS.live_seed, "parts": ARGS.parts,
                   "leader": leader, "seconds": round(time.monotonic() - T_START), "push_answered_not_found": PUSH_404}
        (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
        say(f"checks: {COUNT['ok']} ok, {COUNT['fail']} failed; {len(TABLE)} table rows")
        RAW.close()
        with open(OUT / "raw.jsonl", "rb") as src, gzip.open(OUT / "raw.jsonl.gz", "wb") as dst:
            dst.write(src.read())
        (OUT / "raw.jsonl").unlink()
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
