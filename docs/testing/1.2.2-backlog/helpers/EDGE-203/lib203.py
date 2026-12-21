#!/usr/bin/env python3
"""EDGE-203 helpers: the transports of a deploy (the SDK, the raw admin API, ``nca deploy -f`` on a controller), the state dumps
(the API, the stored state of every controller, the pod rows of every machine, the containers of every machine) and the tap on
Docker's event stream of every machine.

The state dumps, the raw connection and the stored-state hashes are those of EDGE-012 (``helpers/EDGE-012/lib.py``), copied. Two
changes, both fixed before the run: a request that is not a write carries no ``Idempotency-Key``, and the ``idempotency`` table is
compared like every other table (it is only left out in EDGE-012, where a refusal inside the state machine writes its answer; every
refusal of this record is decided before a command is proposed).

Runs on the WSL host against the cluster of ``live prepare`` + ``live enroll`` (prefix and subnet from ``LIVE_PREFIX`` and
``LIVE_SUBNET_PREFIX``). Standard library and the SDK of this clone only. The admin key is read in memory and never printed.
"""

from __future__ import annotations

import http.client
import json
import ssl
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402  (shared/live.py)
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)

nca = E.use_sdk()
errors = nca.errors

CONTROLLERS = ("m1", "m2", "m4")
MACHINES = ("m1", "m2", "m3", "m4")
REGISTRY = f"{live.SUBNET}.29:5000"
# The stored state compared before and after a refusal: every table of ``state.db`` by the hash of its rows and its row count, except
#  - ``applied``: the index of the last applied entry (it moves with every entry, also on an idle cluster);
#  - ``usage_*``: metering that machines report on their own schedule; ``shortage`` and ``machine_idle_episode``: kept by the
#    leader's capacity task over time (``capacity.needed`` and ``machine.idle`` come only from it);
#  - ``machine_suspicion`` and ``machine.suspected``: the failure detector's own record and event, which the laptop's load makes
#    appear during a long call (seen in the rehearsal, during the 70 s of an SDK call retrying a 503); how many such events fall in a
#    window is written next to it (``bg/suspected``);
#  - ``event`` is compared without the rows of type ``capacity.needed``, ``machine.idle`` and ``machine.suspected``, ``state_meta``
#    without the counters ``event_seq`` and ``shortage_seq``, which every event moves, and the flag ``machine_suspicion``.
EXCLUDED_TABLES = ("applied", "usage_days", "usage_meter", "usage_report", "usage_run", "usage_volume", "usage_volume_bytes",
                   "shortage", "machine_idle_episode", "machine_suspicion")
BACKGROUND_EVENTS = ("capacity.needed", "machine.idle", "machine.suspected")
STATE_DB = "/var/lib/nca/state.db"

_CTX = None


def ctx():
    global _CTX
    if _CTX is None:
        _CTX = ssl.create_default_context(cadata=live.ca_pem())
    return _CTX


def sdk(machine):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def jdump(x):
    return json.dumps(x, sort_keys=True, default=str, separators=(",", ":"))


# ---------------------------------------------------------------------------------------------------------------- transports
class Raw:
    """One HTTPS connection to a controller's admin API (kept open, so that a call is only the request)."""

    def __init__(self, machine):
        self.machine = machine
        self.conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx(), timeout=300)

    def connect(self):
        self.conn.connect()
        return self

    def call(self, method, path, body=None, headers=None):
        """Returns ``(status, parsed body or text, t_send, t_answer)``; the times are ``time.time()`` values."""
        h = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3"}
        if method != "GET":
            h["Idempotency-Key"] = uuid.uuid4().hex
        data = None
        if body is not None:
            h["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        h.update(headers or {})
        t0 = time.time()
        self.conn.request(method, path, body=data, headers=h)
        resp = self.conn.getresponse()
        raw = resp.read()
        t1 = time.time()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode(errors="replace")
        return resp.status, parsed, t0, t1

    def close(self):
        self.conn.close()


def raw_once(machine, method, path, body=None):
    r = Raw(machine).connect()
    try:
        return r.call(method, path, body)
    finally:
        r.close()


def cli(machine, *args, stdin=None, timeout=600):
    """The CLI on a controller (``nca <args>``, no ``--json``), ``stdin`` text on its standard input. ``(exit code, stdout, stderr)``."""
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", *args], input=stdin, capture_output=True, text=True,
                       timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ---------------------------------------------------------------------------------------------------------------- stored state
_STORED = (
    f"S='sqlite3 -readonly {STATE_DB}'; for t in $($S '.tables'); do "
    "case \"$t\" in "
    "event) w=\"where type not in ('capacity.needed','machine.idle','machine.suspected')\" ;; "
    "state_meta) w=\"where key not in ('event_seq','shortage_seq','machine_suspicion')\" ;; "
    "*) w='' ;; esac; "
    "h=$($S -cmd '.mode quote' \"select * from $t $w\" | sha256sum | cut -c1-16); n=$($S \"select count(*) from $t $w\"); "
    "echo \"$t $h $n\"; done"
)


def stored_state(machine):
    """``{table: (hash of its dump, row count)}`` of the replicated state of one controller (sealed values are only hashed here)."""
    out = live.mx(machine, "sh", "-c", _STORED)
    d = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            d[parts[0]] = (parts[1], int(parts[2]))
    return d


def stored_all():
    with ThreadPoolExecutor(3) as ex:
        return dict(zip(CONTROLLERS, ex.map(stored_state, CONTROLLERS)))


def table_changes(before, after):
    """Tables of the stored state that differ, per controller: ``{machine: [table, ...]}``."""
    out = {}
    for m in CONTROLLERS:
        ts = sorted(t for t in set(before[m]) | set(after[m])
                    if t not in EXCLUDED_TABLES and before[m].get(t) != after[m].get(t))
        if ts:
            out[m] = ts
    return out


# ---------------------------------------------------------------------------------------------------------------- API state
def pod_rows():
    """Every pod row of every machine (``GET /v3/machines/{id}/pods``): ``{machine: sorted [(id, app_id, slot, generation, state)]}``."""
    out = {}
    r = Raw("m1").connect()
    try:
        for m in MACHINES:
            items, token = [], None
            while True:
                path = f"/v3/machines/{int(m[1:])}/pods" + (f"?page_token={token}" if token else "")
                st, body, _, _ = r.call("GET", path)
                if st != 200:
                    out[m] = [("HTTP", st)]
                    break
                items += body.get("items", [])
                token = body.get("next_page_token")
                if not token:
                    out[m] = sorted((p["id"], p.get("app_id"), p.get("slot"), p.get("generation"), p.get("state")) for p in items)
                    break
    finally:
        r.close()
    return out


def api_state(c):
    """Every collection the record touches, read through one client: apps (declaration and version), their status, pods and
    sources, jobs, every run, webhooks, secrets (name and version, never a value), volumes, the cluster revision, the pod rows of
    every machine, certificates, tokens, the price sheet, the machine scale, and the events (count and last cursor, without the two
    background types). A flat ``{key: string}``."""
    S = {}
    S["status/revision"] = str(c.status().revision)
    for a in c.apps.list():
        try:
            S[f"apps/{a.id}"] = jdump({"spec": a.to_dict(), "version": a.version})
            st = c.apps.status(a.id)
            S[f"app_status/{a.id}"] = jdump(dict(generation=st.generation, state=st.state, desired=st.desired_pods, ready=st.ready_pods,
                                                 running=st.running_pods, pending=st.pending_pods, stopped=st.stopped))
            S[f"pods/{a.id}"] = jdump(sorted((p.id, p.slot, p.generation, p.machine_id, p.state) for p in c.apps.pods(a.id)))
            S[f"sources/{a.id}"] = jdump(sorted((s.kind, s.id, s.protocol) for s in c.apps.sources(a.id)))
        except errors.NotFoundError:
            S[f"gone/{a.id}"] = "listed, then not found"
    for j in c.jobs.list():
        S[f"jobs/{j.id}"] = jdump({"spec": j.to_dict(), "version": j.version, "paused": j.paused, "incarnation": j.incarnation})
    for r_ in c.jobs.runs.list():
        S[f"runs/{r_.id}"] = jdump({"job": r_.job_id, "state": r_.state})
    for w in c.webhooks.list():
        S[f"webhooks/{w.id}"] = jdump({"spec": w.to_dict(), "version": w.version})
    for s in c.secrets.list():
        S[f"secrets/{s.id}"] = str(s.version)
    for v in c.volumes.list():
        S[f"volumes/{v.id}"] = jdump(dict(app=v.app_id, name=v.name, state=v.state, machine=v.machine_id))
    for m, rows in pod_rows().items():
        S[f"machine_pods/{m}"] = jdump(rows)
    r = Raw("m1").connect()
    try:
        for name in ("certificates", "tokens"):
            st, body, _, _ = r.call("GET", f"/v3/{name}")
            items = body.get("items", []) if isinstance(body, dict) else []
            S[f"list/{name}"] = jdump(sorted(i.get("id", "") for i in items))
        for name in ("prices", "machine-scale"):
            st, body, _, _ = r.call("GET", f"/v3/{name}")
            S[f"read/{name}"] = jdump([st, body if st == 200 else None])
        n, last, cursor, suspected = 0, 0, 0, 0
        while True:
            st, body, _, _ = r.call("GET", f"/v3/events?limit=1000&cursor={cursor}")
            items = body.get("items", []) if isinstance(body, dict) else []
            if not items:
                break
            for e in items:
                cursor = max(cursor, e["cursor"])
                if e["type"] == "machine.suspected":
                    suspected += 1
                if e["type"] not in BACKGROUND_EVENTS:
                    n += 1
                    last = e["cursor"]
        S["events/count"] = str(n)
        S["events/last"] = str(last)
        S["bg/suspected"] = str(suspected)
    finally:
        r.close()
    return S


def changed(before, after):
    return sorted(k for k in set(before) | set(after) if not k.startswith("bg/") and before.get(k) != after.get(k))


# ---------------------------------------------------------------------------------------------------------------- containers
def is_infrastructure(name):
    """The containers of the proxy and its resolver on an ingress machine: not pods."""
    return name.startswith("nca-caddy")


def containers(machine):
    """Names of all containers of one machine's Docker (``docker ps -a``), running or not, minus the proxy and its resolver."""
    out = live.mx(machine, "docker", "ps", "-a", "--format", "{{.Names}}")
    return sorted(n for n in out.split() if not is_infrastructure(n))


def containers_all():
    with ThreadPoolExecutor(4) as ex:
        return dict(zip(MACHINES, ex.map(containers, MACHINES)))


class EventTap:
    """``docker events --filter type=container`` on every machine, kept in a file each. ``counts()`` gives, per machine, how many
    ``create`` and ``start`` events of pod containers (not the proxy's) have been seen so far; the difference of two readings is the
    runtime's start counter over the window between them. Every other action is counted in ``other``."""

    FORMAT = "{{.Time}} {{.Action}} {{.Actor.Attributes.name}}"

    def __init__(self, outdir):
        self.outdir = Path(outdir)
        self.procs = {}
        self.files = {}

    def start(self):
        for m in MACHINES:
            path = self.outdir / f"docker-events-{m}.log"
            f = open(path, "w", buffering=1)
            self.files[m] = path
            self.procs[m] = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--filter", "type=container",
                                              "--format", self.FORMAT], stdout=f, stderr=subprocess.DEVNULL, text=True)
        time.sleep(2)
        return self

    def alive(self):
        return {m: p.poll() is None for m, p in self.procs.items()}

    def counts(self):
        out = {}
        for m, path in self.files.items():
            c = {"create": 0, "start": 0, "other": 0, "infrastructure": 0}
            for line in path.read_text(errors="replace").splitlines():
                parts = line.split(" ", 2)
                if len(parts) < 3:
                    continue
                action, name = parts[1], parts[2]
                if is_infrastructure(name):
                    c["infrastructure"] += 1
                elif action in ("create", "start"):
                    c[action] += 1
                else:
                    c["other"] += 1
            out[m] = c
        return out

    def stop(self):
        for p in self.procs.values():
            p.terminate()
        for p in self.procs.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


def runtime_delta(before, after):
    """Pod-container ``create`` and ``start`` events seen between two ``EventTap.counts()`` readings, per machine."""
    return {m: {k: after[m][k] - before[m][k] for k in ("create", "start")} for m in MACHINES}


class Snap:
    """One state dump: the API through ``client``, the stored state of the three controllers, the containers of the four machines and
    the reading of the event tap."""

    def __init__(self, client, tap):
        self.api = api_state(client)
        self.stored = stored_all()
        self.containers = containers_all()
        self.events = tap.counts()

    def diff(self, other):
        return changed(self.api, other.api), table_changes(self.stored, other.stored), self.containers != other.containers


def settled(client, tap, limit=90, every=3):
    """The first of two dumps ``every`` seconds apart that are equal in the API, the stored state and the containers, or the last one
    after ``limit`` seconds (flag ``ok``)."""
    t0 = time.monotonic()
    prev = Snap(client, tap)
    while True:
        time.sleep(every)
        cur = Snap(client, tap)
        a, t, c = cur.diff(prev)
        if not a and not t and not c:
            cur.ok = True
            return cur
        if time.monotonic() - t0 > limit:
            cur.ok = False
            return cur
        prev = cur


def wait_until(predicate, timeout=120, every=1.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001  the cluster may still be coming up
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(every)


LOCK = threading.Lock()
