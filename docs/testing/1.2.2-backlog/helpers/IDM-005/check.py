#!/usr/bin/env python3
"""IDM-005: an Idempotency-Key reused for another request is refused (admin API v3), live cluster of 3 controllers
(m1, m2, m4) and a worker (m3), the Docker fixture of ``~/nca123/bin/live``. Standard library only, raw HTTPS.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag p] [--parts 1,2,3] [--seeds 30]

Expectations: expectations.md (written before the first run). The admin key is read in memory from the live work
directory and never printed or stored.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import random
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-005"))
ap.add_argument("--tag", default="p")
ap.add_argument("--parts", default="1,2,3")
ap.add_argument("--seeds", type=int, default=30)
ARGS = ap.parse_args()
PARTS = set(ARGS.parts.split(","))
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

import live  # noqa: E402

CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
FAILS: list[str] = []
TALLY: dict[str, list[int]] = {}
LOCK = threading.Lock()
RAW = open(OUT / "raw.jsonl", "a", buffering=1)
PAIRS = [(a, b) for a in CTRL for b in CTRL if a != b]


T0 = time.monotonic()


def say(text: str) -> None:
    print(f"[{time.monotonic() - T0:7.1f}s] " + text.replace(KEY, "<key>"), flush=True)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def expect(tag: str, cond: bool, what: str) -> bool:
    with LOCK:
        t = TALLY.setdefault(tag, [0, 0])
        t[0] += 1
        if cond:
            t[1] += 1
        else:
            FAILS.append(f"{tag} {what}")
    say(f"{'ok  ' if cond else 'FAIL'} {tag} {what}")
    return bool(cond)


def raw(rec: dict) -> None:
    RAW.write(json.dumps(rec, sort_keys=True) + "\n")


# ── HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────

class Ans:
    def __init__(self, status, body, t0, t1, rid):
        self.status, self.body, self.t0, self.t1, self.rid = status, body, t0, t1, rid

    def json(self):
        try:
            return json.loads(self.body)
        except ValueError:
            return None


def open_conn(m: str) -> http.client.HTTPSConnection:
    c = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=90)
    c.connect()
    return c


def do(conn, method: str, path: str, body: bytes | None = None, key: str | None = None) -> Ans:
    h = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Accept": "application/json"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if key:
        h["Idempotency-Key"] = key
    t0 = time.perf_counter()
    conn.request(method, path, body=body, headers=h)
    r = conn.getresponse()
    b = r.read()
    t1 = time.perf_counter()
    rid = r.getheader("x-request-id")
    conn.close()
    return Ans(r.status, b, t0, t1, rid)


def call(m, method, path, body=None, key=None) -> Ans:
    return do(open_conn(m), method, path, body, key)


def jget(m: str, path: str):
    a = call(m, "GET", path)
    return a.status, a.json()


def paged(m: str, path: str) -> list:
    items: list = []
    token = None
    sep = "&" if "?" in path else "?"
    while True:
        p = path + sep + "limit=1000" + (f"&page_token={urllib.parse.quote(token)}" if token else "")
        st, d = jget(m, p)
        if st != 200:
            raise RuntimeError(f"GET {path} via {m}: {st}")
        items.extend(d["items"])
        token = d.get("next_page_token")
        if not token:
            return items


def fingerprint(method: str, path: str, body: bytes) -> str:
    return hashlib.sha256(f"{method}\n{path}\n".encode() + body).hexdigest().upper()


# ── requests of the record ───────────────────────────────────────────────────────────────────────────────

def deploy_body(app_id: str, scale: int) -> bytes:
    cmd = ["httpd", "-f", "-p", "8080", "-h", "/tmp"] if scale == 1 else ["httpd", "-f", "-p", "8081", "-h", "/var"]
    d = {"resources": [{"kind": "app", "spec": {"id": app_id, "image": FIX, "command": cmd, "reserved_cpu": 0.05,
                                                "reserved_memory": "16Mi", "stop_timeout": 1000, "scale": scale}}],
         "refresh_images": False, "dry_run": False, "adopt": []}
    return json.dumps(d, sort_keys=True, separators=(",", ":")).encode()


def request_of(kind: str, app_a: str, app_b: str, body_b: bytes):
    """(method, path, body) of the three refused requests."""
    if kind == "deploy_b":
        return "POST", "/v3/deploy", body_b
    if kind == "stop_a":
        return "POST", f"/v3/apps/{app_a}:stop", b"{}"
    return "DELETE", f"/v3/apps/{app_a}", b""


def leader_of(m: str = "m1") -> str:
    st, d = jget(m, "/v3/cluster/status")
    return f"m{int(d['leader_id'])}" if d.get("leader_id") else ""


# ── readings ─────────────────────────────────────────────────────────────────────────────────────────────

INSPECT = ("ids=$(docker ps -aq --no-trunc); if [ -n \"$ids\" ]; then docker inspect --format "
           "'{{.Id}}|{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}' $ids 2>/dev/null; fi; true")


def inventory() -> dict:
    def one(m):
        rows = {}
        for line in live.mx(m, "sh", "-c", INSPECT).splitlines():
            cid, name, started, rc, status = line.split("|")
            rows[f"{m}:{cid[:16]}"] = (name, started, rc, status)
        return rows

    inv: dict = {}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for rows in pool.map(one, MACHINES):
            inv.update(rows)
    return inv


def app_containers(inv: dict, app_id: str) -> list:
    return [k for k, v in inv.items() if v[0].startswith(f"/nca-{app_id}-")]


def dbrow(m: str, key: str | None) -> dict:
    """Count of receipts and the row of ``key`` in the state database of controller ``m`` (read only)."""
    sql = "select count(*) from idempotency;"
    if key:
        assert all(c.isalnum() or c in "-_" for c in key)
        sql += f" select hex(request_hash)||':'||hex(response)||':'||token from idempotency where key='{key}';"
    out = live.mx(m, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).splitlines()
    row = None
    if len(out) > 1:
        h, resp, tok = out[1].split(":")
        row = {"request_hash": h, "response_sha": hashlib.sha256(resp.encode()).hexdigest()[:16],
               "token_sha": hashlib.sha256(tok.encode()).hexdigest()[:8]}
    return {"count": int(out[0]), "row": row}


def app_view(m: str, app_id: str):
    st, d = jget(m, f"/v3/apps/{app_id}")
    if st == 404:
        return "absent"
    s2, status = jget(m, f"/v3/apps/{app_id}/status")
    pods = paged(m, f"/v3/apps/{app_id}/pods")
    hist = paged(m, f"/v3/apps/{app_id}/history")
    keep = ("revision", "generation", "stopped", "state", "started_at", "desired_pods", "ready_pods", "running_pods",
            "pending_pods", "expires_at", "reason")
    return {"get": st, "version": d.get("version"), "status": {k: status.get(k) for k in keep},
            "history": [h["id"] for h in hist],
            "pods": sorted((p["id"], p["generation"], p["machine_id"], p["state"], p["ready"], tuple(p["addresses"] or ()),
                            p["created_at"]) for p in pods)}


def snapshot(ctrls: list[str], app_ids: list[str], key: str | None, via: str | None = None) -> dict:
    via = via or ctrls[0]
    s: dict = {"ctrls": list(ctrls), "rev": {}, "apps": {}, "events": {}, "db": {}}

    def one(m):
        rev = jget(m, "/v3/cluster/status")[1]["revision"]
        apps = sorted(a["id"] for a in paged(m, "/v3/apps"))
        events = [(e["id"], e["type"], e.get("app_id")) for e in paged(m, "/v3/events?cursor=0")]
        return m, rev, apps, events, dbrow(m, key)

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        views = pool.submit(lambda: {i: app_view(via, i) for i in app_ids})
        inv = pool.submit(inventory)
        for m, rev, apps, events, db in pool.map(one, ctrls):
            s["rev"][m], s["apps"][m], s["events"][m], s["db"][m] = rev, apps, events, db
        s["view"] = views.result()
        s["containers"] = inv.result()
    return s


def norm(s: dict, ctrls: list[str]) -> dict:
    n: dict = {}
    for m in ctrls:
        n[f"rev@{m}"] = s["rev"][m]
        n[f"apps@{m}"] = s["apps"][m]
        n[f"events@{m}"] = s["events"][m]
        n[f"db@{m}"] = s["db"][m]
    n["view"] = s["view"]
    n["containers"] = s["containers"]
    return n


def diff(a: dict, b: dict, ctrls: list[str]) -> str:
    """Parts in which snapshot ``b`` differs from ``a`` (empty when equal)."""
    na, nb = norm(a, ctrls), norm(b, ctrls)
    out = []
    for k in na:
        if na[k] == nb[k]:
            continue
        if k.startswith("events@"):
            new = [e for e in nb[k] if e not in na[k]]
            gone = [e for e in na[k] if e not in nb[k]]
            out.append(f"{k}: {len(na[k])} -> {len(nb[k])} (new {new[:4]}, gone {gone[:4]})")
        elif k == "containers":
            keys = sorted(set(na[k]) | set(nb[k]))
            ch = [x for x in keys if na[k].get(x) != nb[k].get(x)]
            out.append(f"containers: {len(ch)} differ, first {[(x, na[k].get(x), nb[k].get(x)) for x in ch[:2]]}")
        else:
            out.append(f"{k}: {str(na[k])[:200]} -> {str(nb[k])[:200]}")
    return "; ".join(out)


def agree(s: dict, ctrls: list[str]) -> str:
    """The controllers of snapshot ``s`` show the same revision, apps and events."""
    out = []
    for f in ("rev", "apps", "events"):
        vals = {json.dumps(s[f][m]) for m in ctrls}
        if len(vals) > 1:
            out.append(f"{f} differs between controllers")
    return "; ".join(out)


def events_stable(m: str, seconds: int = 90) -> bool:
    end = time.monotonic() + seconds
    prev, same = None, 0
    while time.monotonic() < end:
        cur = (jget(m, "/v3/cluster/status")[1]["revision"], [e["id"] for e in paged(m, "/v3/events?cursor=0")])
        same = same + 1 if cur == prev else 0
        prev = cur
        if same >= 3:
            return True
        time.sleep(1)
    return False


def deployment_ready(m: str, dep: str, seconds: int = 120) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        st, d = jget(m, f"/v3/deployments/{dep}")
        if st == 200 and d.get("state") == "ready":
            return True
        time.sleep(1)
    return False


def settle(m: str, dep: str | None) -> bool:
    ok = deployment_ready(m, dep) if dep else True
    return events_stable(m) and ok


def wait_gone(m: str, app_ids: list[str], seconds: int = 120) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        inv = inventory()
        if not any(app_containers(inv, i) for i in app_ids):
            return True
        time.sleep(2)
    return False


def quiet(m: str) -> None:
    """Before a seed: nothing of an earlier seed is still going away, and the event list is stable."""
    inv = inventory()
    for _ in range(60):
        if not any(v[0].startswith("/nca-i5") for v in inv.values()):
            break
        time.sleep(2)
        inv = inventory()
    events_stable(m)


def remove_app(m: str, app_id: str, seed_key: str) -> None:
    call(m, "DELETE", f"/v3/apps/{app_id}", None, seed_key)


def tally_line(s: dict) -> dict:
    return {"rev": s["rev"], "events": {m: (len(v), v[-1][0] if v else None) for m, v in s["events"].items()},
            "db_count": {m: v["count"] for m, v in s["db"].items()}, "containers": len(s["containers"]),
            "containers_sha": hashlib.sha256(json.dumps(sorted(s["containers"].items())).encode()).hexdigest()[:12]}


# ── part 1 ───────────────────────────────────────────────────────────────────────────────────────────────

def part1(seed: int) -> None:
    rng = random.Random(seed)
    A, B = f"i5a{seed:02d}", f"i5b{seed:02d}"
    K = f"idm005-{TAG}-1-{seed:02d}-{rng.getrandbits(40):010x}"
    leader = leader_of()
    c0 = rng.choice(CTRL)
    retry_c = rng.choice([m for m in CTRL if m != c0])
    order = ["deploy_b", "stop_a", "remove_a"]
    rng.shuffle(order)
    via = {k: rng.choice(CTRL) for k in order}
    read_via = {k: rng.choice(CTRL) for k in order + ["retry"]}
    rec = {"part": 1, "seed": seed, "key": K, "A": A, "B": B, "leader": leader, "c0": c0, "order": order, "via": via,
           "retry_via": retry_c, "load_start": load()}
    say(f"--- part 1 seed {seed} leader {leader} A via {c0}, refusals {[(k, via[k]) for k in order]}, retry via {retry_c}, load {load()}")
    quiet(c0)
    body_a, body_b = deploy_body(A, 1), deploy_body(B, 2)
    ans_a = do(open_conn(c0), "POST", "/v3/deploy", body_a, K)
    j = ans_a.json() or {}
    expect("E1.1", ans_a.status == 200 and j.get("action") == "created", f"seed {seed}: deploy A with K via {c0}: {ans_a.status} action {j.get('action')}")
    rec["a_status"], rec["a_body_sha"] = ans_a.status, hashlib.sha256(ans_a.body).hexdigest()[:16]
    ok = settle(c0, j.get("id"))
    sa = snapshot(CTRL, [A, B], K)
    va = sa["view"][A]
    pre = ok and va != "absent" and va["status"]["state"] == "ready" and not va["status"]["stopped"] and len(va["pods"]) == 1
    row_ok = all(sa["db"][m]["row"] and sa["db"][m]["row"]["request_hash"] == fingerprint("POST", "/v3/deploy", body_a) for m in CTRL)
    row_same = len({json.dumps(sa["db"][m]["row"], sort_keys=True) for m in CTRL}) == 1
    expect("P1.0", bool(pre) and row_ok and row_same and not agree(sa, CTRL) and sa["view"][B] == "absent",
           f"seed {seed}: precondition after A: ready with 1 pod {pre}, receipt of K on 3 controllers with A's request hash {row_ok} and identical {row_same}, controllers agree [{agree(sa, CTRL)}], B absent")
    rec["S_A"] = tally_line(sa)
    rec["refusals"] = []
    for kind in order:
        method, path, body = request_of(kind, A, B, body_b)
        t = time.perf_counter()
        a = do(open_conn(via[kind]), method, path, body if body else None, K)
        e = (a.json() or {}).get("error", {})
        okr = a.status == 409 and e.get("code") == "conflict" and "different request" in e.get("message", "")
        expect("E1.2", okr, f"seed {seed}: {kind} with K via {via[kind]} -> {a.status} {e.get('code')} '{e.get('message')}'")
        s = snapshot(CTRL, [A, B], K, via=read_via[kind])
        d = diff(sa, s, CTRL)
        expect("E1.3", not d, f"seed {seed}: after refused {kind}: state as after A{(': ' + d) if d else ''}")
        rec["refusals"].append({"kind": kind, "via": via[kind], "status": a.status, "code": e.get("code"), "message": e.get("message"),
                                "ms": round((a.t1 - a.t0) * 1000, 1), "state_equal": not d, "after": tally_line(s)})
    r = do(open_conn(retry_c), "POST", "/v3/deploy", body_a, K)
    same = r.status == 200 and r.body == ans_a.body
    expect("E1.4", same, f"seed {seed}: exact retry of A via {retry_c}: {r.status}, body identical to the first answer {r.body == ans_a.body} ({len(r.body)} bytes)")
    s = snapshot(CTRL, [A, B], K, via=read_via["retry"])
    d = diff(sa, s, CTRL)
    expect("E1.5", not d, f"seed {seed}: after the retry of A: state as after A{(': ' + d) if d else ''}")
    rec["retry"] = {"status": r.status, "identical": r.body == ans_a.body, "bytes": len(r.body), "after": tally_line(s)}
    r = call(c0, "DELETE", f"/v3/apps/{A}", None, f"idm005-{TAG}-1-{seed:02d}-rm")
    expect("E1.6", r.status == 200, f"seed {seed}: A removed with a fresh key: {r.status} (its container is waited for before the next seed)")
    rec["load_end"] = load()
    raw(rec)


# ── part 2 ───────────────────────────────────────────────────────────────────────────────────────────────

def part2(seed: int) -> None:
    rng = random.Random(seed)
    C, D = f"i5c{seed:02d}", f"i5d{seed:02d}"
    K = f"idm005-{TAG}-2-{seed:02d}-{rng.getrandbits(40):010x}"
    X, Y = PAIRS[(seed - 1) % len(PAIRS)]
    jit = (rng.uniform(0, 0.015), rng.uniform(0, 0.015))
    retry_w, retry_l = rng.choice(CTRL), rng.choice(CTRL)
    leader = leader_of()
    rec = {"part": 2, "seed": seed, "key": K, "C": C, "D": D, "leader": leader, "pair": [X, Y],
           "jitter_ms": [round(j * 1000, 2) for j in jit], "retry_via": [retry_w, retry_l], "load_start": load()}
    say(f"--- part 2 seed {seed} leader {leader}: {C} via {X} (+{jit[0] * 1000:.1f} ms) and {D} via {Y} (+{jit[1] * 1000:.1f} ms), load {load()}")
    quiet(X)
    s0 = snapshot(CTRL, [C, D], K)
    body = {C: deploy_body(C, 1), D: deploy_body(D, 2)}
    conns = {C: open_conn(X), D: open_conn(Y)}
    barrier = threading.Barrier(3)
    res: dict = {}

    def run(app, delay):
        barrier.wait()
        time.sleep(delay)
        res[app] = do(conns[app], "POST", "/v3/deploy", body[app], K)

    th = [threading.Thread(target=run, args=(C, jit[0])), threading.Thread(target=run, args=(D, jit[1]))]
    for t in th:
        t.start()
    barrier.wait()
    for t in th:
        t.join()
    t_min = min(r.t0 for r in res.values())
    off = {a: [round((r.t0 - t_min) * 1000, 2), round((r.t1 - t_min) * 1000, 2)] for a, r in res.items()}
    overlap = max(r.t0 for r in res.values()) < min(r.t1 for r in res.values())
    expect("E2.1", overlap, f"seed {seed}: both requests in flight together: sent/answered at ms {off} (load {load()})")
    codes = {a: (r.status, ((r.json() or {}).get("error") or {}).get("code"), ((r.json() or {}).get("error") or {}).get("message", "")) for a, r in res.items()}
    wins = [a for a, c in codes.items() if c[0] == 200]
    loses = [a for a, c in codes.items() if c[0] == 409 and c[1] == "conflict" and "different request" in c[2]]
    expect("E2.2", len(wins) == 1 and len(loses) == 1 and wins[0] != loses[0],
           f"seed {seed}: answers {({a: (c[0], c[1]) for a, c in codes.items()})}: one 200 and one conflict")
    rec.update({"offsets_ms": off, "overlap": overlap, "answers": {a: [c[0], c[1], c[2]] for a, c in codes.items()}})
    win = wins[0] if len(wins) == 1 else (C if codes[C][0] == 200 else D)
    lose = D if win == C else C
    rec["winner"] = win
    dep = (res[win].json() or {}).get("id") if res[win].status == 200 else None
    settle(X, dep)
    s1 = snapshot(CTRL, [C, D], K)
    bad = []
    if any(s1["rev"][m] != s0["rev"][CTRL[0]] + 1 for m in CTRL):
        bad.append(f"revision {s0['rev']} -> {s1['rev']}")
    gained = sorted(set(s1["apps"][CTRL[0]]) - set(s0["apps"][CTRL[0]]))
    lost = sorted(set(s0["apps"][CTRL[0]]) - set(s1["apps"][CTRL[0]]))
    if gained != [win] or lost:
        bad.append(f"apps gained {gained} lost {lost}")
    if s1["view"][lose] != "absent" or app_containers(s1["containers"], lose):
        bad.append(f"loser {lose} exists or has containers")
    if not app_containers(s1["containers"], win) or s1["view"][win] == "absent":
        bad.append(f"winner {win} has no app or no container")
    new_events = [e for e in s1["events"][CTRL[0]] if e not in s0["events"][CTRL[0]]]
    if not new_events or any(e[2] == lose for e in new_events) or any(e[2] not in (None, win) for e in new_events):
        bad.append(f"new events {len(new_events)}: {[e for e in new_events if e[2] != win][:3]}")
    if any(s1["db"][m]["count"] != s0["db"][m]["count"] + 1 for m in CTRL):
        bad.append(f"receipts {[s0['db'][m]['count'] for m in CTRL]} -> {[s1['db'][m]['count'] for m in CTRL]}")
    rows = {json.dumps(s1["db"][m]["row"], sort_keys=True) for m in CTRL}
    row = s1["db"][CTRL[0]]["row"]
    if len(rows) != 1 or not row or row["request_hash"] != fingerprint("POST", "/v3/deploy", body[win]):
        bad.append("receipt of K differs between controllers or does not carry the winner's request hash")
    if agree(s1, CTRL):
        bad.append(agree(s1, CTRL))
    expect("E2.3", not bad, f"seed {seed}: one commit: revision {s0['rev'][CTRL[0]]} -> {s1['rev'][CTRL[0]]}, winner {win}, {len(new_events)} new events, loser absent{(': ' + '; '.join(bad)) if bad else ''}")
    rw = do(open_conn(retry_w), "POST", "/v3/deploy", body[win], K)
    rl = do(open_conn(retry_l), "POST", "/v3/deploy", body[lose], K)
    el = (rl.json() or {}).get("error", {})
    ok_r = rw.status == 200 and rw.body == res[win].body and rl.status == 409 and el.get("code") == "conflict"
    expect("E2.4", ok_r, f"seed {seed}: retry of the winner via {retry_w}: {rw.status}, identical {rw.body == res[win].body}; retry of the loser via {retry_l}: {rl.status} {el.get('code')}")
    s2 = snapshot(CTRL, [C, D], K)
    d = diff(s1, s2, CTRL)
    expect("E2.5", not d, f"seed {seed}: after both retries: state as after the race{(': ' + d) if d else ''}")
    rec.update({"S0": tally_line(s0), "S1": tally_line(s1), "S2": tally_line(s2), "new_events": len(new_events),
                "retry_winner": [rw.status, rw.body == res[win].body], "retry_loser": [rl.status, el.get("code")]})
    for app in (C, D):  # the loser is 404; on a daemon that answers both 200, either may be the one that exists
        remove_app(X, app, f"idm005-{TAG}-2-{seed:02d}-rm-{app}")
    rec["load_end"] = load()
    raw(rec)


# ── part 3 (addition: a leader change between the two requests) ──────────────────────────────────────────

def part3(rnd: int) -> None:
    rng = random.Random(rnd)
    A, B = f"i5e{rnd:02d}", f"i5f{rnd:02d}"
    K = f"idm005-{TAG}-3-{rnd:02d}-{rng.getrandbits(40):010x}"
    old = leader_of()
    followers = [m for m in CTRL if m != old]
    say(f"--- part 3 round {rnd}: leader {old}, A via {followers[0]}, B via {followers[1]}, load {load()}")
    quiet(followers[0])
    body_a, body_b = deploy_body(A, 1), deploy_body(B, 2)
    a = do(open_conn(followers[0]), "POST", "/v3/deploy", body_a, K)
    j = a.json() or {}
    expect("E3.1", a.status == 200, f"round {rnd}: deploy A with K via follower {followers[0]}: {a.status}")
    settle(followers[0], j.get("id"))
    sa = snapshot(CTRL, [A, B], K)
    live.mx(old, "systemctl", "stop", "nca")
    new = ""
    end = time.monotonic() + 90
    while time.monotonic() < end:
        try:
            st, d = jget(followers[0], "/v3/cluster/status")
            if st == 200 and d.get("leader_id") and f"m{int(d['leader_id'])}" != old and d.get("quorum_available"):
                new = f"m{int(d['leader_id'])}"
                break
        except Exception:
            pass
        time.sleep(1)
    expect("E3.2", bool(new) and new != old, f"round {rnd}: the leader changed from {old} to {new or 'none within 90 s'}")
    live_c = [m for m in CTRL if m != old]
    b = None
    if new:
        b = do(open_conn(followers[1]), "POST", "/v3/deploy", body_b, K)
        e = (b.json() or {}).get("error", {})
        expect("E3.3", b.status == 409 and e.get("code") == "conflict" and "different request" in e.get("message", ""),
               f"round {rnd}: deploy B with K via {followers[1]} after the change: {b.status} {e.get('code')}")
        r = do(open_conn(new), "POST", "/v3/deploy", body_a, K)
        expect("E3.4", r.status == 200 and r.body == a.body, f"round {rnd}: exact retry of A via the new leader {new}: {r.status}, identical {r.body == a.body}")
        s = snapshot(live_c, [A, B], K)
        d = diff(sa, s, live_c)
        expect("E3.5", not d, f"round {rnd}: live controllers as after A{(': ' + d) if d else ''}")
    live.mx(old, "systemctl", "start", "nca")
    back = False
    end = time.monotonic() + 120
    while time.monotonic() < end and not back:
        try:
            st, d = jget(old, "/v3/cluster/status")
            back = st == 200 and d.get("quorum_available") and d["revision"] == sa["rev"][CTRL[0]]
        except Exception:
            pass
        if not back:
            time.sleep(2)
    events_stable(CTRL[0] if CTRL[0] != old else CTRL[1])
    s = snapshot(CTRL, [A, B], K)
    d = diff(sa, s, CTRL)
    expect("E3.6", back and not d, f"round {rnd}: old leader {old} back, three controllers as after A{(': ' + d) if d else ''}")
    raw({"part": 3, "round": rnd, "key": K, "old_leader": old, "new_leader": new, "followers": followers,
         "b_status": b.status if b else None, "S_A": tally_line(sa), "S_end": tally_line(s)})
    lead = leader_of(CTRL[0] if CTRL[0] != old else CTRL[1])
    remove_app(lead, A, f"idm005-{TAG}-3-{rnd:02d}-rm")
    wait_gone(lead, [A, B])


def main() -> int:
    say(f"IDM-005 check, tag {TAG}, parts {sorted(PARTS)}, seeds {ARGS.seeds}")
    say(f"uptime start: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    st, d = jget("m1", "/v3/cluster/status")
    say(f"cluster: leader m{int(d['leader_id'])}, voters {[f'm{int(v)}' for v in d['voter_ids']]}, revision {d['revision']}")
    if "1" in PARTS:
        for seed in range(1, ARGS.seeds + 1):
            part1(seed)
    if "2" in PARTS:
        for seed in range(1, ARGS.seeds + 1):
            part2(seed)
    if "3" in PARTS:
        for rnd in range(1, 4):
            part3(rnd)
    say(f"uptime end: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    say("tally (sentence: checks, held):")
    for k in sorted(TALLY):
        say(f"  {k}: {TALLY[k][0]} checks, {TALLY[k][1]} held")
    say(f"failed checks: {len(FAILS)}")
    for f in FAILS[:40]:
        say(f"  {f[:300]}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
