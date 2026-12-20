#!/usr/bin/env python3
"""EDGE-009: page_token wins over cursor. Live part, run inside the client container of the fixture:

    live client m2 env EDGE009_SUBNET=172.31.235 python3 - PHASE OUTDIR < edge009.py

PHASE: setup1 (events up to head 100), setup2 (events up to head 500), wait (until the log is trimmed to start at 100),
test (the checks of expectations.md). Standard library plus the SDK under test. State: /tmp/edge009-state.json.
The API key is read from the environment and is never printed or stored; page tokens are logged only as length and
the first 8 hex digits of their SHA-256, bodies as SHA-256 and length plus event ids. Exit code 0 only when every
row of the phase is OK (setup phases: exit 0 when the target was reached).
"""

import base64
import hashlib
import http.client
import json
import os
import random
import re
import ssl
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster
from nabedra_container_apps.errors import CursorExpiredError

PHASE = sys.argv[1]
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)
SUBNET = os.environ["EDGE009_SUBNET"]
IP = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13", "m4": f"{SUBNET}.14"}
CONTROLLERS = ["m1", "m2", "m4"]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
STATE = Path("/tmp/edge009-state.json")
SEED = 20261220
T0 = time.monotonic()
ROWS: list[tuple[str, bool, str]] = []
LOGF = open(OUT / f"{PHASE}.log", "a", encoding="utf-8")


def loadavg() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def say(text: str) -> None:
    line = f"[{time.strftime('%H:%M:%S', time.gmtime())} +{time.monotonic() - T0:7.2f}s load {loadavg()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def row(label: str, ok: bool, text: str) -> bool:
    ROWS.append((label, ok, text))
    say(f"{'OK  ' if ok else 'FAIL'} {label}: {text}")
    return ok


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"counter": 0, "apps": []}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state))


# -- the independent client: raw HTTPS, trusting only the CA inside the key's metadata ---------------------
class Raw:
    def __init__(self) -> None:
        part = KEY.split(".")[1]
        meta = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        ca = meta["ca_certificate"].strip()
        if not ca.startswith("-----BEGIN"):
            body = base64.encodebytes(base64.b64decode(ca)).decode()
            ca = f"-----BEGIN CERTIFICATE-----\n{body}-----END CERTIFICATE-----\n"
        self.ctx = ssl.create_default_context(cadata=ca)
        self.requests = 0

    def get(self, machine: str, path: str, query: list[tuple[str, object]] | None = None, *, head_only: bool = False):
        """(status, headers {lowercase: value}, body bytes, request seconds). A query is a list so that its order is exact."""
        target = path + ("?" + urlencode(query) if query else "")
        conn = http.client.HTTPSConnection(IP[machine], 7400, context=self.ctx, timeout=60)
        started = time.monotonic()
        try:
            conn.request("GET", target, headers={"Authorization": "Bearer " + KEY, "Accept": "application/json"})
            self.requests += 1
            resp = conn.getresponse()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            body = b"" if head_only else resp.read()
            return resp.status, headers, body, time.monotonic() - started
        finally:
            conn.close()

    def head(self, machine: str) -> int:
        """The newest committed event id: the cursor a follow request starts after (X-NCA-Event-Cursor)."""
        status, headers, _, _ = self.get(machine, "/v3/events", [("follow", "true")], head_only=True)
        if status != 200:
            raise RuntimeError(f"head on {machine}: status {status}")
        return int(headers["x-nca-event-cursor"])

    def floor(self, machine: str) -> int | None:
        """The id of the oldest retained event: first item of a page without cursor."""
        status, _, body, _ = self.get(machine, "/v3/events", [("limit", 1)])
        if status != 200:
            raise RuntimeError(f"floor on {machine}: status {status}")
        items = json.loads(body)["items"]
        return items[0]["id"] if items else None

    def status(self, machine: str) -> dict:
        status, _, body, _ = self.get(machine, "/v3/cluster/status")
        if status != 200:
            raise RuntimeError(f"cluster status on {machine}: {status}")
        return json.loads(body)


RAW = Raw()
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi", "port": None}


def cluster_of(machine: str) -> Cluster:
    return Cluster(f"https://{IP[machine]}:7400", api_key=KEY)


def dump(machine: str, cursor: int, limit: int, label: str) -> None:
    """Log id, type and commit time (ms since epoch, and seconds before now) of the events after `cursor`."""
    status, _, body, _ = RAW.get(machine, "/v3/events", [("cursor", cursor), ("limit", limit)])
    if status != 200:
        say(f"dump {label} on {machine}: status {status}")
        return
    now = time.time() * 1000
    parts = [f"{e['id']} {e['type']} ts {e['timestamp']} ({(now - e['timestamp']) / 1000:.1f} s ago)" for e in json.loads(body)["items"]]
    say(f"dump {label} on {machine} (events after {cursor}): " + "; ".join(parts))


# -- making events ----------------------------------------------------------------------------------------
def app_spec(app_id: str, n: int) -> App:
    return App(app_id, image=IMAGE, command=["sleep", "3600"], scale=0, env={"N": str(n)}, **SMALL)


def step(cl: Cluster, state: dict, kind: str) -> tuple[int, float]:
    """One deploy; returns (events it caused, seconds). kind 'new' creates the next app, 'upd' changes one env value."""
    before = RAW.head("m1")
    state["counter"] += 1
    if kind == "new":
        app_id = f"e9-a{len(state['apps'])}"
        state["apps"].append(app_id)
    else:
        app_id = state["apps"][state["counter"] % len(state["apps"])]
    started = time.monotonic()
    cl.deploy(app_spec(app_id, state["counter"]))
    took = time.monotonic() - started
    after = RAW.head("m1")
    return after - before, took


def produce(target: int) -> None:
    cl = cluster_of("m1")
    state = load_state()
    head = RAW.head("m1")
    say(f"produce to head {target}: head now {head}, apps {state['apps']}, counter {state['counter']}")
    if head > target:
        raise SystemExit(f"head {head} is already above {target}")
    steps = 0
    last_report = time.monotonic()
    while head < target:
        kind = "new" if len(state["apps"]) < 5 else "upd"
        delta, took = step(cl, state, kind)
        steps += 1
        head += delta
        if steps <= 12 or delta != 1 or time.monotonic() - last_report > 20:
            say(f"step {steps} {kind}: {delta} events in {took * 1000:.0f} ms, head {head}")
            last_report = time.monotonic()
        if kind == "upd" and delta != 1:
            say("an update did not cause exactly 1 event")
            save_state(state)
            raise SystemExit(3)
        if head > target:
            say(f"overshoot: head {head} above target {target}")
            save_state(state)
            raise SystemExit(3)
        if steps % 25 == 0:
            save_state(state)
            head = RAW.head("m1")
    time.sleep(2.0)
    head2 = RAW.head("m1")
    state["last_event_at"] = time.time()
    save_state(state)
    say(f"reached head {head2} (target {target}) after {steps} steps")
    dump("m1", max(0, head2 - 4), 8, f"tail at {head2}")
    if head2 != target:
        raise SystemExit(f"head {head2} after 2 s, expected {target}")


# -- checks -----------------------------------------------------------------------------------------------
REQ_ID = re.compile(rb'"request_id"\s*:\s*"[^"]*"')
SKIP_HEADERS = {"date", "x-request-id"}


def norm_body(body: bytes) -> bytes:
    return REQ_ID.sub(b'"request_id":"-"', body)


def short(text: str | None) -> str:
    return "null" if text is None else f"len{len(text)}:{hashlib.sha256(text.encode()).hexdigest()[:8]}"


def digest(answer) -> dict:
    status, headers, body, secs = answer
    nb = norm_body(body)
    parsed = None
    try:
        parsed = json.loads(body)
    except ValueError:
        pass
    ids = [e["id"] for e in parsed["items"]] if isinstance(parsed, dict) and "items" in parsed else None
    token = parsed.get("next_page_token") if isinstance(parsed, dict) else None
    code = parsed["error"].get("code") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else None
    return {"status": status, "len": len(nb), "sha": hashlib.sha256(nb).hexdigest(), "ids": ids, "code": code,
            "token": short(token), "has_token": token is not None,
            "headers": sorted((k, v) for k, v in headers.items() if k not in SKIP_HEADERS), "secs": round(secs, 4),
            "request_id": headers.get("x-request-id")}


def same_bytes(a: dict, b: dict) -> bool:
    return (a["status"], a["len"], a["sha"], a["headers"]) == (b["status"], b["len"], b["sha"], b["headers"])


def idrange(ids: list[int] | None) -> str:
    if not ids:
        return "none"
    return f"{ids[0]}..{ids[-1]} ({len(ids)})" + ("" if ids == list(range(ids[0], ids[-1] + 1)) else " NOT CONSECUTIVE")


def events_page(machine: str, query: list[tuple[str, object]]):
    answer = RAW.get(machine, "/v3/events", query)
    return answer, digest(answer), (json.loads(answer[2]) if answer[0] == 200 else None)


class Reader:
    def __init__(self, watch) -> None:
        self.watch = watch
        self.events: list = []
        self.error: BaseException | None = None
        self.ended = threading.Event()
        self.cond = threading.Condition()
        self.times: list[float] = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            for event in self.watch:
                with self.cond:
                    self.events.append(event)
                    self.times.append(time.monotonic())
                    self.cond.notify_all()
        except BaseException as error:  # noqa: BLE001
            self.error = error
        finally:
            self.ended.set()
            with self.cond:
                self.cond.notify_all()

    def wait_for(self, n: int, timeout: float) -> bool:
        with self.cond:
            self.cond.wait_for(lambda: len(self.events) >= n or self.ended.is_set(), timeout)
            return len(self.events) >= n


def check_controller(machine: str, rng: random.Random, leader: str, results: dict) -> None:
    tag = f"{machine}{'(leader)' if machine == leader else ''}"
    res = results[machine] = {}
    say(f"--- controller {tag}: head {RAW.head(machine)}, first retained {RAW.floor(machine)}")

    # 1 page 1 from cursor 200
    a1, d1, p1 = events_page(machine, [("cursor", 200), ("limit", 50)])
    row(f"{tag} 1 page 1 from cursor 200", d1["status"] == 200 and d1["ids"] == list(range(201, 251)) and d1["has_token"],
        f"status {d1['status']}, ids {idrange(d1['ids'])}, token {d1['token']}")
    token1 = p1["next_page_token"] if p1 else None

    # 2 T alone
    a2, dR, pR = events_page(machine, [("limit", 50), ("page_token", token1 or "")])
    row(f"{tag} 2 T alone (page 2)", dR["status"] == 200 and dR["ids"] == list(range(251, 301)) and dR["has_token"],
        f"status {dR['status']}, ids {idrange(dR['ids'])}, token {dR['token']}, body {dR['len']} bytes sha {dR['sha'][:12]}")
    token2 = pR["next_page_token"] if pR else None

    # 3 T plus a cursor, in the seeded order
    variants = [("cursor 0", 0), ("cursor 400", 400), ("cursor 50", 50)]
    rng.shuffle(variants)
    say(f"{tag} variant order (seed {SEED}): {[v[0] for v in variants]}")
    res["variant_order"] = [v[0] for v in variants]
    for name, cursor in variants:
        # query order: limit, page_token, cursor
        _, dV, _ = events_page(machine, [("limit", 50), ("page_token", token1), ("cursor", cursor)])
        eq = same_bytes(dV, dR)
        row(f"{tag} 3 T plus {name} equals T alone",
            eq and dV["code"] != "cursor_expired" and dV["status"] != 410,
            f"status {dV['status']} (T alone {dR['status']}), body {dV['len']} bytes sha {dV['sha'][:12]} (T alone {dR['len']}, {dR['sha'][:12]}), "
            f"headers equal {dV['headers'] == dR['headers']}, ids {idrange(dV['ids'])}, code {dV['code']}")
    _, dR2, _ = events_page(machine, [("limit", 50), ("page_token", token1 or "")])
    row(f"{tag} 3 T alone again equals the first answer", same_bytes(dR2, dR), f"sha {dR2['sha'][:12]} and {dR['sha'][:12]}")

    # 4 cursor alone
    _, dC, _ = events_page(machine, [("cursor", 50), ("limit", 50)])
    row(f"{tag} 4 cursor 50 alone is an expired-cursor answer",
        dC["status"] == 410 and dC["code"] == "cursor_expired" and dC["ids"] is None,
        f"status {dC['status']}, code {dC['code']}")
    _, dB, _ = events_page(machine, [("cursor", 99), ("limit", 50)])
    row(f"{tag} 4 extra: cursor 99 alone (first retained is 100)", dB["status"] == 200 and dB["ids"] == list(range(100, 150)),
        f"status {dB['status']}, ids {idrange(dB['ids'])}")

    # 5 traversal
    pages = []
    token = None
    query = [("cursor", 200), ("limit", 50)]
    while True:
        _, d, parsed = events_page(machine, query)
        pages.append(d)
        token = parsed["next_page_token"] if parsed else None
        if not token or len(pages) > 20:
            break
        query = [("limit", 50), ("page_token", token)]
    ids = [i for d in pages for i in (d["ids"] or [])]
    row(f"{tag} 5 following next_page_token from cursor 200", ids == list(range(201, 501)) and len(pages) == 6,
        f"{len(pages)} pages, {len(ids)} ids {idrange(ids)}, statuses {[d['status'] for d in pages]}")
    wrong = [rng.choice([0, 50, 400, 100000000000]) for _ in range(len(pages))]
    say(f"{tag} wrong cursors of the second traversal (seed {SEED}): {wrong}")
    res["wrong_cursors"] = wrong
    pages2 = []
    query = [("cursor", 200), ("limit", 50)]
    i = 0
    while True:
        _, d, parsed = events_page(machine, query)
        pages2.append(d)
        token = parsed["next_page_token"] if parsed else None
        if not token or len(pages2) > 20:
            break
        query = [("limit", 50), ("page_token", token), ("cursor", wrong[i])]
        i += 1
    ids2 = [x for d in pages2 for x in (d["ids"] or [])]
    row(f"{tag} 5 same traversal with a wrong cursor on every page after the first",
        ids2 == ids and [(d["status"], d["sha"]) for d in pages2] == [(d["status"], d["sha"]) for d in pages],
        f"{len(pages2)} pages, ids {idrange(ids2)}, bodies equal page by page "
        f"{[a['sha'] == b['sha'] for a, b in zip(pages, pages2)]}")

    # 6 reading B: the token that starts page 3
    _, dT, _ = events_page(machine, [("limit", 50), ("page_token", token2 or "")])
    ok = dT["status"] == 200 and dT["ids"] == list(range(301, 351))
    row(f"{tag} 6 reading B: T' alone (page 3)", ok, f"status {dT['status']}, ids {idrange(dT['ids'])}")
    for name, cursor in variants:
        _, dV, _ = events_page(machine, [("limit", 50), ("page_token", token2), ("cursor", cursor)])
        row(f"{tag} 6 reading B: T' plus {name} equals T' alone", same_bytes(dV, dT) and dV["code"] != "cursor_expired",
            f"status {dV['status']}, sha {dV['sha'][:12]} (T' alone {dT['sha'][:12]}), ids {idrange(dV['ids'])}")

    # extras, observation only
    _, dX, _ = events_page(machine, [("limit", 50), ("page_token", token1), ("cursor", "abc")])
    say(f"{tag} extra (not graded): T plus cursor=abc -> status {dX['status']}, code {dX['code']}, ids {idrange(dX['ids'])}")
    res["extra_cursor_abc"] = [dX["status"], dX["code"]]
    _, dY, _ = events_page(machine, [("limit", 50), ("page_token", "pc1.not-a-token"), ("cursor", 200)])
    say(f"{tag} extra (not graded): bad token plus cursor 200 -> status {dY['status']}, code {dY['code']}")
    res["extra_bad_token"] = [dY["status"], dY["code"]]

    # 7 SDK
    cl = cluster_of(machine)
    started = time.monotonic()
    w = cl.watch(cursor=200)
    reader = Reader(w)
    got = reader.wait_for(300, 60)
    took = time.monotonic() - started
    ids_w = [e.id for e in reader.events]
    time.sleep(3.0)
    extra = len(reader.events) - 300
    w.close()
    reader.ended.wait(5.0)
    row(f"{tag} 7 cluster.watch(cursor=200) yields 201..500 once each, in order",
        got and [e.id for e in reader.events] == list(range(201, 501)) and extra == 0 and reader.ended.is_set() and reader.error is None,
        f"{len(ids_w)} events after {took:.2f} s, ids {idrange(ids_w[:300])}, {extra} more in the next 3 s, ended after close {reader.ended.is_set()}, "
        f"error {None if reader.error is None else type(reader.error).__name__}")
    w2 = cl.watch(cursor=50)
    r2 = Reader(w2)
    r2.ended.wait(10.0)
    err = r2.error
    ok = isinstance(err, CursorExpiredError) and getattr(err, "status", None) == 410 and getattr(err, "code", None) == "cursor_expired" and not r2.events
    row(f"{tag} 7 cluster.watch(cursor=50) raises CursorExpiredError", ok,
        f"error {type(err).__name__ if err else None} status {getattr(err, 'status', None)} code {getattr(err, 'code', None)}, "
        f"{len(r2.events)} events yielded")
    w2.close()
    res["done"] = True


def phase_test() -> int:
    state = load_state()
    rng = random.Random(SEED)
    st = RAW.status("m1")
    voters = st.get("voter_ids") or []
    leader_id = st.get("leader_id")
    leader = f"m{int(leader_id)}" if leader_id is not None and str(leader_id).isdigit() else "m?"
    say(f"seed {SEED}; voters {voters}; leader id {leader_id} = {leader}")
    heads = {m: (RAW.head(m), RAW.floor(m)) for m in CONTROLLERS}
    dump("m1", 98, 6, "first retained")
    dump("m1", max(0, heads["m1"][0] - 4), 8, "newest")
    row("setup: 3 voters", len(voters) == 3, f"voter_ids {voters}")
    row("setup: head 500 and first retained event 100 on all three controllers", all(v == (500, 100) for v in heads.values()),
        f"(head, first) {heads}")
    order = CONTROLLERS[:]
    rng.shuffle(order)
    say(f"controller order (seed {SEED}): {order}")
    results: dict = {}
    for m in order:
        check_controller(m, rng, leader, results)
    heads2 = {m: (RAW.head(m), RAW.floor(m)) for m in CONTROLLERS}
    row("setup: head and first retained event unchanged after the checks", heads2 == heads, f"before {heads}, after {heads2}")
    (OUT / "results.json").write_text(json.dumps({"seed": SEED, "order": order, "leader": leader, "heads_before": heads, "heads_after": heads2,
                                                  "results": results, "raw_requests": RAW.requests}, indent=1))
    bad = [r for r in ROWS if not r[1]]
    say(f"{len(ROWS) - len(bad)} of {len(ROWS)} rows OK, {len(bad)} FAIL")
    return 1 if bad else 0


def phase_wait() -> int:
    deadline = time.time() + 900
    seen = {}
    last = None
    while time.time() < deadline:
        seen = {m: (RAW.head(m), RAW.floor(m)) for m in CONTROLLERS}
        if seen != last:
            say(f"wait: (head, first retained) {seen}")
            last = seen
        if all(v[1] is not None and v[1] >= 100 for v in seen.values()):
            break
        time.sleep(1)
    dump("m1", 99, 6, "first retained after the trim")
    say(f"wait done: (head, first retained) {seen}")
    return 0


def phase_topup() -> int:
    """Shortly before the trim: add events up to exactly 500 when something else (a daemon event) used some of the count."""
    head = RAW.head("m1")
    say(f"topup: head {head}")
    if head < 500:
        produce(500)
    dump("m1", 440, 80, "events after 440")
    return 0


if PHASE == "topup":
    sys.exit(phase_topup())
if PHASE == "setup1":
    st = RAW.status("m1")
    say(f"voters {st.get('voter_ids')}, leader {st.get('leader_id')}, head {RAW.head('m1')}")
    produce(99)
    sys.exit(0)
if PHASE == "setup2":
    produce(450)
    sys.exit(0)
if PHASE == "wait":
    sys.exit(phase_wait())
if PHASE == "test":
    sys.exit(phase_test())
raise SystemExit(f"unknown phase {PHASE}")
