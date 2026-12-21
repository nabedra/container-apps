#!/usr/bin/env python3
"""EDGE-010 helpers (copied from EDGE-306, which copied EDGE-204): the transports, the state dumps (the API, and the
stored state of every controller), and the invariant "no committed declaration references a missing secret or a missing app".

Runs on the WSL host against the cluster of ``live prepare`` + ``live enroll`` (prefix and subnet from ``LIVE_PREFIX`` and
``LIVE_SUBNET_PREFIX``). Standard library and the SDK of this clone only. The admin key is read in memory and never printed.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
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
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s")
# The stored state that is compared before and after a refusal (fixed before the counted run, from what dry runs of the harness saw
# change by themselves on a cluster that is not being written to):
#  - every table of ``state.db`` is compared, by the hash of its rows and its row count, except the tables listed here;
#  - ``applied``: the index of the last applied entry (changes with every entry, also on an idle cluster);
#  - ``idempotency``: the stored answer of every write that carries an Idempotency-Key, so a refusal adds its own answer (seen on
#    all three controllers for the SDK, the route and the CLI); its row count change is written next to each comparison;
#  - ``usage_*``: metering that machines report on their own schedule; ``shortage`` and ``machine_idle_episode``: kept by the
#    leader's capacity task over time (``capacity.needed`` and ``machine.idle`` come only from it);
#  - ``event`` is compared without the rows of type ``capacity.needed`` and ``machine.idle``;
#  - ``state_meta`` is compared by key (``stored_meta``, every key, no key left out): see ``meta_diff``. The second attempt of the
#    record changed this from a hash of the table without the two counters.
EXCLUDED_TABLES = ("applied", "idempotency", "usage_days", "usage_meter", "usage_report", "usage_run", "usage_volume", "usage_volume_bytes",
                   "shortage", "machine_idle_episode", "state_meta")
BACKGROUND_EVENTS = ("capacity.needed", "machine.idle")
# The two counters of ``state_meta`` that the daemon moves without a request: ``event_seq`` with every appended event (``db::append_event``),
# ``shortage_seq`` with a shortage that the leader's capacity task opens (``state/shortage.rs``). A change of one of them is accepted only
# when an event came above the previous dump; every other key is a counter of a declaration or a lifecycle and must not change.
COUNTER_KEYS = ("event_seq", "shortage_seq")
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
        self.conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx(), timeout=120)

    def connect(self):
        self.conn.connect()
        return self

    def call(self, method, path, body=None, headers=None):
        """Returns ``(status, parsed body or text, t_send, t_answer)``; the times are ``time.time()`` values."""
        h = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3",
             "Idempotency-Key": uuid.uuid4().hex}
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


def route_delete(machine, path):
    """``DELETE`` on a fresh connection. Returns ``(status, error code, message, parsed body)``."""
    r = Raw(machine)
    try:
        status, body, _, _ = r.call("DELETE", path)
    finally:
        r.close()
    err = body.get("error", {}) if isinstance(body, dict) else {}
    return status, err.get("code"), err.get("message"), body


def cli(machine, *args, timeout=120):
    """The CLI on a controller (``nca <args>``, no ``--json``). Returns ``(exit code, stdout, stderr)``."""
    r = subprocess.run(["docker", "exec", live.container(machine), "nca", *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ---------------------------------------------------------------------------------------------------------------- stored state
_STORED = (
    f"S='sqlite3 -readonly {STATE_DB}'; for t in $($S '.tables'); do "
    "case \"$t\" in "
    "event) w=\"where type not in ('capacity.needed','machine.idle')\" ;; "
    "state_meta) continue ;; "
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


def stored_rows(machine, sql):
    return live.mx(machine, "sqlite3", "-readonly", STATE_DB, "-separator", "\x1f", sql).splitlines()


_DECLS = (
    f"S='sqlite3 -readonly {STATE_DB}'; "
    "$S -json \"select 'app' as k, app as id, declared from app_decl union all select kind, id, declared from decl\"; echo '@@'; "
    "$S \"select name from secret\"; echo '@@'; "
    "$S -json \"select name, spec from resource where kind = 'connection'\""
)


def stored_declarations(machine):
    """What a controller's stored state declares: apps (``app_decl``), every other kind (``decl``), the secret names and the grant
    rows (``resource``, kind ``connection``). One ``docker exec``."""
    S = {"apps": {}, "decl": {}, "secrets": set(), "connections": {}}
    decls, secrets_, conns = live.mx(machine, "sh", "-c", _DECLS).split("@@\n")
    for row in json.loads(decls) if decls.strip() else []:
        spec = json.loads(row["declared"])
        if row["k"] == "app":
            S["apps"][row["id"]] = spec
        else:
            S["decl"][(row["k"], row["id"])] = spec
    S["secrets"] = {line.strip() for line in secrets_.splitlines() if line.strip()}
    for row in json.loads(conns) if conns.strip() else []:
        S["connections"][row["name"]] = json.loads(row["spec"])
    return S


def declarations_all(wait=15):
    """The stored declarations of the 3 controllers, once they are equal (up to ``wait`` seconds). ``(by machine, equal)``."""
    t0 = time.monotonic()
    while True:
        with ThreadPoolExecutor(3) as ex:
            got = dict(zip(CONTROLLERS, ex.map(stored_declarations, CONTROLLERS)))
        ref = got[CONTROLLERS[0]]
        equal = all(got[m] == ref for m in CONTROLLERS)
        if equal or time.monotonic() - t0 > wait:
            return got, equal
        time.sleep(1)


def secret_names_in(x, out=None):
    """Every ``{"secret": name}`` reference inside a declaration (any depth)."""
    out = set() if out is None else out
    if isinstance(x, dict):
        if set(x) == {"secret"} and isinstance(x["secret"], str):
            out.add(x["secret"])
        for v in x.values():
            secret_names_in(v, out)
    elif isinstance(x, list):
        for v in x:
            secret_names_in(v, out)
    return out


def dangling_stored(S):
    """References of the stored declarations to a missing secret or a missing app. ``[(owner, "secret"|"app", name)]``."""
    bad = []
    apps = set(S["apps"])
    jobs = {i for (k, i) in S["decl"] if k == "cron"}
    for app, spec in S["apps"].items():
        for s in secret_names_in(spec):
            if s not in S["secrets"]:
                bad.append((f"app {app}", "secret", s))
        for t in spec.get("connects_to", []) or []:
            if t not in apps:
                bad.append((f"app {app}", "app", t))
    for (kind, i), spec in S["decl"].items():
        for s in secret_names_in(spec):
            if s not in S["secrets"]:
                bad.append((f"{kind} {i}", "secret", s))
        if kind in ("cron", "job"):
            for t in spec.get("connects_to", []) or []:
                if t not in apps:
                    bad.append((f"{kind} {i}", "app", t))
    for name, spec in S["connections"].items():
        for end in ("source", "target"):
            base = str(spec.get(end, "")).split("/")[0]
            if base.startswith("_job-"):
                if base[len("_job-"):] not in jobs:
                    bad.append((f"connection {name}", "job", base))
            elif base and base not in apps:
                bad.append((f"connection {name}", "app", base))
    return bad


def dangling_api(c):
    """The same, read from the API: ``apps.list``, ``jobs.list``, ``webhooks.list`` against ``secrets.list`` and the app ids."""
    secrets = {s.id for s in c.secrets.list()}
    apps = c.apps.list()
    app_ids = {a.id for a in apps}
    bad = []
    for kind, items in (("app", apps), ("job", c.jobs.list()), ("webhook", c.webhooks.list())):
        for it in items:
            spec = it.to_dict()
            for s in secret_names_in(spec):
                if s not in secrets:
                    bad.append((f"{kind} {it.id}", "secret", s))
            for t in spec.get("connects_to", []) or []:
                if t not in app_ids:
                    bad.append((f"{kind} {it.id}", "app", t))
    return bad


# ---------------------------------------------------------------------------------------------------------------- API state
def api_state(c):
    """Every collection the record touches, read through one client: apps (declaration and version), their status, pods and
    sources, jobs (declaration, version, paused, incarnation) and every run, webhooks, secrets (name and version, never a value),
    volumes and the cluster revision. A flat ``{key: string}``."""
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
    for r in c.jobs.runs.list():
        S[f"runs/{r.id}"] = jdump({"job": r.job_id, "state": r.state, "attempts": [a.get("state") for a in r.attempts]
                                   if r.attempts and isinstance(r.attempts[0], dict) else str(r.attempts)})
    for w in c.webhooks.list():
        S[f"webhooks/{w.id}"] = jdump({"spec": w.to_dict(), "version": w.version})
    for s in c.secrets.list():
        S[f"secrets/{s.id}"] = str(s.version)
    for v in c.volumes.list():
        S[f"volumes/{v.id}"] = jdump(dict(app=v.app_id, name=v.name, state=v.state, machine=v.machine_id))
    return S


def changed(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def table_changes(before, after):
    """Tables of the stored state that differ, per controller: ``{machine: [table, ...]}``."""
    out = {}
    for m in CONTROLLERS:
        ts = sorted(t for t in set(before[m]) | set(after[m])
                    if t not in EXCLUDED_TABLES and before[m].get(t) != after[m].get(t))
        if ts:
            out[m] = ts
    return out


def idem_delta(before, after):
    """Change of the row count of the ``idempotency`` table, per controller."""
    return {m: after[m].get("idempotency", (None, 0))[1] - before[m].get("idempotency", (None, 0))[1] for m in CONTROLLERS}


def stored_meta(machine):
    """``{key: value}`` of every row of ``state_meta`` of one controller (all values are integers, shown as text)."""
    d = {}
    for row in stored_rows(machine, "select key, value from state_meta order by key"):
        k, _, v = row.partition("\x1f")
        d[k] = v
    return d


def meta_all():
    with ThreadPoolExecutor(3) as ex:
        return dict(zip(CONTROLLERS, ex.map(stored_meta, CONTROLLERS)))


def meta_changes(before, after):
    """``{machine: {key: [before, after]}}`` of the keys of ``state_meta`` that differ (a key that is absent shows as ``None``)."""
    return {m: {k: [before[m].get(k), after[m].get(k)] for k in sorted(set(before[m]) | set(after[m])) if before[m].get(k) != after[m].get(k)}
            for m in CONTROLLERS if before[m] != after[m]}


class Snap:
    """One state dump: the API through ``client``, the stored state of the three controllers by table, and ``state_meta`` by key."""

    def __init__(self, client):
        self.api = api_state(client)
        self.stored = stored_all()
        self.meta = meta_all()

    def diff(self, other):
        return changed(self.api, other.api), table_changes(self.stored, other.stored)

    def meta_diff(self, other):
        """``state_meta`` keys that differ from ``other`` (an earlier dump), per controller, with the key name and both values."""
        return meta_changes(other.meta, self.meta)


def settled(client, limit=60, every=3):
    """The first of two dumps ``every`` seconds apart that are equal (state_meta too), or the last one after ``limit`` seconds (flag ``ok``)."""
    t0 = time.monotonic()
    prev = Snap(client)
    while True:
        time.sleep(every)
        cur = Snap(client)
        if cur.diff(prev) == ([], {}) and not cur.meta_diff(prev):
            cur.ok = True
            return cur
        if time.monotonic() - t0 > limit:
            cur.ok = False
            return cur
        prev = cur


def wait_until(description, predicate, timeout=120, every=1.0):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            if predicate():
                return True
        except Exception as e:  # noqa: BLE001  the cluster may still be coming up
            last = e
        if time.monotonic() >= deadline:
            return False
        time.sleep(every)


def sha12(text):
    return hashlib.sha256(text.encode()).hexdigest()[:12]
