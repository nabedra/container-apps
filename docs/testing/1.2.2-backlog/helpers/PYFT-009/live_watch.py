#!/usr/bin/env python3
"""PYFT-009, live part: python3 live_watch.py probe | run --run A|B|CONTROL [--out DIR]   (WSL host; SDK of this clone or $NCA_SDK_SRC)

Run by live.sh against the fixture cluster (controllers m1, m2, m4, worker m3, binary nca-99c364ed). Expectations: expectations.md (L0 to L3),
fixed before the first run. The key is read from the live work directory and never printed.

Every watch is made inside this process, on its own thread, and its connection goes through a byte-for-byte TCP forwarder (proxy.py) of
the controller it names: the address redirect below makes (controller address, 7400) resolve to the forwarder, for that thread only, so the SDK
verifies the controller's own certificate and every other thread (the driver, the raw log) connects directly.

  A        watches on m1, m2 and m4 from cursor C; the driver writes (apps with scale=0) one change a second; the daemon of m1 is restarted at 70 s,
           200 s (systemctl restart nca) and 250 s (systemctl kill -s KILL nca); the forwarder of m1 resets its connections at 40 s and 120 s and cuts
           idle ones (8 s) in a quiet window of 25 s at 160 s.
  B        the same watches and driver; the daemon of the controller that leads at 70 s, 200 s (restart) and 250 s (kill) is restarted.
  CONTROL  (with a patched copy of the SDK) watches on m1, m2, m4; the forwarder of m1 resets its connections at 20, 40, 60 and 80 s; 100 s.
The run ends when the raw log (GET /v3/events?cursor=C, all pages of 100) holds at least 300 events (CONTROL: 100) and 300 s (CONTROL: 100 s) have passed,
and the last chaos action is over. Then every watch must reach the last id of the raw log, and its list is compared with the raw log.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
ap = argparse.ArgumentParser()
ap.add_argument("mode", choices=["probe", "run"])
ap.add_argument("--run", choices=["A", "B", "CONTROL"], default="A")
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()

import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402
from proxy import Forwarder  # noqa: E402

nca = use_sdk()
import nabedra_container_apps._transport as T  # noqa: E402

CTRL = ["m1", "m2", "m4"]
IP = {m: live.ip_of(m) for m in CTRL}
PORT = live.ADMIN_PORT
KEY = live.api_key()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
OUT = Path(ARGS.out) if ARGS.out else HERE
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
LOCK = threading.Lock()


def say(text):
    with LOCK:
        print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


# ---- the redirect, for the threads that ask for it -------------------------------------------------
_TLS = threading.local()
_real_getaddrinfo = socket.getaddrinfo


def _getaddrinfo(host, port, *args, **kw):
    via = getattr(_TLS, "via", None)
    if via and (host, port) in via:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", via[(host, port)]))]
    return _real_getaddrinfo(host, port, *args, **kw)


socket.getaddrinfo = _getaddrinfo

# ---- the observer of the attempts (calls the original) ---------------------------------------------
_orig_stream = T.Transport.stream


def _stream(self, path, *, query=None, **kw):
    t = time.time()
    cursor = next((int(v) for k, v in (query or []) if k == "cursor"), None)
    calls = getattr(threading.current_thread(), "calls", None)
    try:
        s = _orig_stream(self, path, query=query, **kw)
    except BaseException as exc:
        if calls is not None:
            calls.append((t, cursor, type(exc).__name__))
        raise
    if calls is not None:
        calls.append((t, cursor, "opened"))
    return s


T.Transport.stream = _stream


def direct(machine, timeout="20s"):
    return nca.Cluster(f"https://{IP[machine]}:{PORT}", api_key=KEY, timeout=timeout)


def any_call(fn, order=("m4", "m2", "m1"), attempts=30):
    """Runs fn(cluster) on the first controller that answers (a fresh client each time)."""
    last = None
    for _ in range(attempts):
        for m in order:
            c = direct(m, "5s")
            try:
                return fn(c), m
            except nca.errors.ContainerAppsError as exc:
                last = exc
            finally:
                c.close()
        time.sleep(1.0)
    raise last


def read_log(c, cursor, page=100):
    """All events with id > cursor, page by page; returns (items, number of pages)."""
    items, pages, token = [], 0, None
    while True:
        q = [("cursor", cursor), ("limit", page)] + ([("page_token", token)] if token else [])
        r = c._transport.request("GET", "/v3/events", query=q)
        pages += 1
        items += r["items"]
        token = r.get("next_page_token")
        if not token:
            return items, pages


def last_id():
    items, _ = any_call(lambda c: read_log(c, 0))[0]
    return items[-1]["id"] if items else 0


def machine_names(c):
    out = {}
    for m in c.machines.list():
        for name in CTRL:
            if IP[name] in m.address:
                out[m.id] = (name, m.role, m.raft_role)
    return out


def leader_now():
    def f(c):
        for m in c.machines.list():
            if m.raft_role == "leader":
                for name in CTRL:
                    if IP[name] in m.address:
                        return name
        raise nca.errors.UnavailableError("no leader known")

    return any_call(f)[0]


def ready(machine):
    c = direct(machine, "3s")
    try:
        s = c.status()
        return s.quorum_available and len(s.voter_ids) == 3
    except nca.errors.ContainerAppsError:
        return False
    finally:
        c.close()


# ---- the watches ----------------------------------------------------------------------------------
class Watcher(threading.Thread):
    def __init__(self, machine, fwd, cursor):
        super().__init__(daemon=True, name=f"watch-{machine}")
        self.machine, self.fwd, self.cursor = machine, fwd, cursor
        self.rows: list[tuple] = []  # (id, type, app_id, machine_id, t)
        self.calls: list[tuple] = []  # (t, cursor, outcome) per attempt, kept by the observer
        self.error = None
        self.opened = threading.Event()
        self.watch = None

    def run(self):
        _TLS.via = {(IP[self.machine], PORT): self.fwd.port}
        cluster = nca.Cluster(f"https://{IP[self.machine]}:{PORT}", api_key=KEY)
        try:
            self.watch = cluster.watch(cursor=self.cursor)
            self.opened.set()
            for ev in self.watch:
                self.rows.append((ev.id, ev.type, ev.app_id, ev.machine_id, time.time()))
        except BaseException as exc:  # noqa: BLE001
            self.error = (type(exc).__name__, str(exc)[:300], time.time())
        finally:
            self.opened.set()
            cluster.close()

    def close(self):
        if self.watch is not None:
            self.watch.close()


# ---- the driver: one change a second on apps with scale=0 -------------------------------------------
class Driver(threading.Thread):
    def __init__(self, order):
        super().__init__(daemon=True, name="driver")
        self.order = list(order)
        self.clusters = {m: direct(m) for m in order}
        self.stop = threading.Event()
        self.quiet = threading.Event()
        self.log: list[tuple] = []  # (t, op, app, controller, ok, error)
        self.skip: dict[str, float] = {}
        self.i = 0

    def run(self):
        t_next = time.monotonic()
        while not self.stop.is_set():
            t_next += 1.0
            delay = t_next - time.monotonic()
            if delay > 0:
                self.stop.wait(delay)
            if self.stop.is_set():
                break
            if self.quiet.is_set():
                t_next = time.monotonic()
                continue
            op, app = self.i % 3, f"pyft009-{(self.i // 3) % 4}"
            done = False
            rotated = self.order[self.i % len(self.order):] + self.order[: self.i % len(self.order)]
            # a controller that failed a write is skipped for 20 s (its restart takes about that long), unless none is left
            candidates = [m for m in rotated if self.skip.get(m, 0) < time.time()] or rotated
            for m in candidates:
                c, t = self.clusters[m], time.time()
                try:
                    if op == 2:
                        try:
                            c.apps.remove(app)
                        except nca.errors.NotFoundError:
                            pass
                    else:
                        c.deploy(nca.App(app, image=IMAGE, scale=0, env={"V": str(self.i)}, reserved_cpu=0.1, reserved_memory="32Mi"))
                    self.log.append((t, op, app, m, True, ""))
                    done = True
                    break
                except nca.errors.ContainerAppsError as exc:
                    self.log.append((t, op, app, m, False, type(exc).__name__))
                    self.skip[m] = time.time() + 20
            if done:
                self.i += 1

    def close(self):
        for c in self.clusters.values():
            c.close()


# ---- the chaos --------------------------------------------------------------------------------------
SCHEDULES = {
    "A": [(40, "reset m1"), (70, "restart m1"), (120, "reset m1"), (160, "quiet m1"), (200, "restart m1"), (250, "kill m1")],
    "B": [(70, "restart leader"), (200, "restart leader"), (250, "kill leader")],
    "CONTROL": [(20, "reset m1"), (40, "reset m1"), (60, "reset m1"), (80, "reset m1")],
}


class Chaos(threading.Thread):
    def __init__(self, run, t0, fwds, driver):
        super().__init__(daemon=True, name="chaos")
        self.schedule, self.t0, self.fwds, self.driver = SCHEDULES[run], t0, fwds, driver
        self.log: list[dict] = []
        self.done = threading.Event()

    def wait_ready(self, machine, limit=120):
        t = time.time()
        while time.time() - t < limit:
            if ready(machine):
                return round(time.time() - t, 1)
            time.sleep(1.0)
        return None

    def run(self):
        for at, action in self.schedule:
            delay = self.t0 + at - time.time()
            if delay > 0:
                time.sleep(delay)
            verb, target = action.split()
            rec = {"planned": at, "action": action, "t_start": time.time()}
            if target == "leader":
                rec["leader"] = target = leader_now()
            try:
                if verb == "reset":
                    rec["cut"] = self.fwds[target].cut_all("reset")
                elif verb == "quiet":
                    self.fwds[target].idle_cut = 8.0
                    self.driver.quiet.set()
                    time.sleep(25)
                    self.driver.quiet.clear()
                    self.fwds[target].idle_cut = None
                elif verb == "restart":
                    live.mx(target, "systemctl", "restart", "nca", timeout=180)
                    rec["back_after_s"] = self.wait_ready(target)
                elif verb == "kill":
                    live.mx(target, "systemctl", "kill", "-s", "KILL", "nca", timeout=60)
                    time.sleep(1.0)
                    rec["back_after_s"] = self.wait_ready(target)
            except Exception as exc:  # noqa: BLE001
                rec["error"] = f"{type(exc).__name__}: {exc}"[:200]
            rec["target"], rec["t_end"] = target, time.time()
            self.log.append(rec)
            say(f"chaos: {rec}")
        self.done.set()


# ---- compare ----------------------------------------------------------------------------------------
def compare(rows, raw_items):
    raw_last = raw_items[-1]["id"] if raw_items else 0
    raw_ids = [e["id"] for e in raw_items]
    mine = [r for r in rows if r[0] <= raw_last]
    ids = [r[0] for r in mine]
    attrs = [(r[0], r[1], r[2], r[3]) for r in mine]
    raw_attrs = [(e["id"], e["type"], e.get("app_id"), e.get("machine_id")) for e in raw_items]
    return {
        "yielded": len(rows), "yielded_up_to_raw_last": len(ids), "raw": len(raw_ids),
        "equal_ids": ids == raw_ids, "equal_attributes": attrs == raw_attrs,
        "repeats": len(ids) - len(set(ids)), "gaps": len(set(raw_ids) - set(ids)),
        "in_order": ids == sorted(ids), "beyond_raw_last": len(rows) - len(ids),
    }


def reconnect_report(w, fwd):
    calls = w.calls
    opened_after_first = [c for c in calls[1:] if c[2] == "opened"]
    failed_attempts = [c for c in calls[1:] if c[2] != "opened"]
    # the cursor of every call after the first must be the id of the last event yielded before it (or C)
    bad = []
    for t, cursor, _ in calls[1:]:
        before = [r[0] for r in w.rows if r[4] < t]
        want = before[-1] if before else w.cursor
        if cursor != want:
            bad.append((round(t - T0, 1), cursor, want))
    streams = [c for c in fwd.conns if c["down"] > 0]
    unreachable = [c for c in fwd.conns if c["ended_by"] == "upstream_unreachable"]
    delays = []
    for a, b in zip(streams, streams[1:]):
        if a["t_close"]:
            delays.append(round(b["t_open"] - a["t_close"], 2))
    return {
        "forwarder_connections": len(fwd.conns), "forwarder_streams": len(streams), "forwarder_unreachable": len(unreachable),
        "reconnections_by_forwarder": max(0, len(streams) - 1), "reconnections_by_sdk_calls": len(opened_after_first),
        "failed_attempts_by_sdk_calls": len(failed_attempts), "reconnect_cursor_mismatches": bad,
        "ended_by": {k: sum(1 for c in fwd.conns if c["ended_by"] == k) for k in sorted({str(c["ended_by"]) for c in fwd.conns})},
        "break_to_next_connection_s": delays,
        "error": w.error,
    }


def write_tsv(path, header, rows):
    path.write_text("\t".join(header) + "\n" + "\n".join("\t".join(str(x) for x in r) for r in rows) + "\n", encoding="utf-8")


# ---- probe --------------------------------------------------------------------------------------------
def probe():
    say(f"uptime {os.getloadavg()}")
    c = direct("m4")
    names = machine_names(c)
    say("machines " + json.dumps({k: list(v) for k, v in names.items()}))
    st = c.status()
    say(f"cluster: voters {len(st.voter_ids)} quorum {st.quorum_available} leader {st.leader_id}")
    base = last_id()
    rows = []
    for i, (op, label) in enumerate([("deploy", "create"), ("deploy", "update"), ("deploy", "update"), ("remove", "remove")] * 3):
        before = last_id()
        if op == "deploy":
            c.deploy(nca.App("pyft009-probe", image=IMAGE, scale=0, env={"V": str(i)}, reserved_cpu=0.1, reserved_memory="32Mi"))
        else:
            c.apps.remove("pyft009-probe")
        time.sleep(0.6)
        items, _ = read_log(c, before)
        rows.append((i, label, [e["type"] for e in items]))
        say(f"op {i} {label}: events {[e['type'] for e in items]}")
    total, pages = read_log(c, base, page=5)
    say(f"{len(total)} events since {base} in {pages} pages of 5")
    (OUT / "probe.json").write_text(json.dumps({"ops": rows, "machines": {k: list(v) for k, v in names.items()}}, indent=1), encoding="utf-8")
    c.close()


# ---- run ----------------------------------------------------------------------------------------------
def run():
    control = ARGS.run == "CONTROL"
    min_events, min_seconds = (100, 100.0) if control else (300, 300.0)
    say(f"run {ARGS.run}: uptime {os.getloadavg()}; sdk {nca.__file__}")
    names = any_call(machine_names)[0]
    say("machines " + json.dumps({k: list(v) for k, v in names.items()}))
    leader0 = leader_now()
    say(f"leader at the start: {leader0}")
    cursor = last_id()
    say(f"C = {cursor}")
    fwds = {m: Forwarder(m, (IP[m], PORT)).start() for m in CTRL}
    watchers = {m: Watcher(m, fwds[m], cursor) for m in CTRL}
    for w in watchers.values():
        w.calls = []
        w.start()
    for w in watchers.values():
        w.opened.wait(30)
    say("watches opened: " + ", ".join(f"{m} {'ok' if w.watch is not None else w.error}" for m, w in watchers.items()))
    order = ["m4", "m2"] if ARGS.run != "B" else ["m2", "m4", "m1"]  # in A the driver never writes through m1, whose daemon is restarted
    driver = Driver(order)
    t0 = time.time()
    driver.start()
    chaos = Chaos(ARGS.run, t0, fwds, driver)
    chaos.start()
    count = 0
    while True:
        time.sleep(5)
        try:
            items, _ = any_call(lambda c: read_log(c, cursor), attempts=3)[0]
            count = len(items)
        except nca.errors.ContainerAppsError:
            pass
        el = time.time() - t0
        say(f"t={el:.0f}s events since C {count}; driver writes ok {sum(1 for r in driver.log if r[4])} failed {sum(1 for r in driver.log if not r[4])}; "
            f"watch ids " + " ".join(f"{m}:{len(w.rows)}" for m, w in watchers.items()) + f"; chaos done {chaos.done.is_set()}")
        if el >= min_seconds and count >= min_events and chaos.done.is_set():
            break
        if el > 900:
            say("giving up the run at 900 s")
            break
    driver.stop.set()
    driver.join(30)
    t_driver_end = time.time()
    time.sleep(8)
    raw, pages = any_call(lambda c: read_log(c, cursor))[0]
    raw_last = raw[-1]["id"] if raw else cursor
    raw_b, _ = any_call(lambda c: read_log(c, cursor), order=("m1", "m2", "m4"))[0]
    say(f"raw log: {len(raw)} events after C in {pages} pages, last id {raw_last}; second read equal: {[e['id'] for e in raw] == [e['id'] for e in raw_b]}")
    deadline = time.time() + 90
    while time.time() < deadline and any((w.rows[-1][0] if w.rows else cursor) < raw_last for w in watchers.values() if w.error is None):
        time.sleep(1.0)
    t_caught_up = time.time()
    for w in watchers.values():
        w.close()
    for w in watchers.values():
        w.join(10)
    time.sleep(0.5)
    summary = {
        "run": ARGS.run, "cursor": cursor, "raw_events": len(raw), "raw_pages": pages, "raw_last_id": raw_last,
        "seconds_driver": round(t_driver_end - t0, 1), "events_per_second": round(len(raw) / (t_driver_end - t0), 3),
        "driver_writes_ok": sum(1 for r in driver.log if r[4]), "driver_writes_failed": sum(1 for r in driver.log if not r[4]),
        "leader_at_start": leader0, "raw_types": {t: sum(1 for e in raw if e["type"] == t) for t in sorted({e["type"] for e in raw})},
        "chaos": chaos.log, "watchers": {}, "caught_up_after_driver_end_s": round(t_caught_up - t_driver_end, 1),
    }
    restarted = {r["target"] for r in chaos.log if r["action"].split()[0] in ("restart", "kill")}
    for m, w in watchers.items():
        fwd = fwds[m]
        cmp = compare(w.rows, raw)
        rep = reconnect_report(w, fwd)
        summary["watchers"][m] = {"restarted_in_run": sum(1 for r in chaos.log if r["target"] == m and r["action"].split()[0] in ("restart", "kill")),
                                  "was_leader_at_start": m == leader0, **cmp, **rep}
        (OUT / f"ids-{m}.json").write_text(json.dumps([r[0] for r in w.rows]), encoding="utf-8")
        write_tsv(OUT / f"forwarder-{m}.tsv", ["id", "t_open", "t_close", "up", "down", "t_first_down", "t_last_down", "ended_by"],
                  [[c["id"], round(c["t_open"] - T0, 2), None if c["t_close"] is None else round(c["t_close"] - T0, 2), c["up"], c["down"],
                    None if c["t_first_down"] is None else round(c["t_first_down"] - T0, 2),
                    None if c["t_last_down"] is None else round(c["t_last_down"] - T0, 2), c["ended_by"]] for c in fwd.conns])
        write_tsv(OUT / f"attempts-{m}.tsv", ["t", "cursor_asked", "outcome"], [[round(t - T0, 2), cur, out] for t, cur, out in w.calls])
    # the second watch of the record: on a controller that was not restarted, one connection for the whole run, no error
    ref = [m for m in ("m2", "m4") if m not in restarted and len(fwds[m].conns) == 1 and watchers[m].error is None]
    summary["second_watch"] = ref[0] if ref else None
    summary["second_watch_note"] = ("none of m2, m4 qualified" if not ref else
                                    f"{ref[0]}: restarted 0 times, 1 forwarder connection ({fwds[ref[0]].conns[0]['up']} bytes up, {fwds[ref[0]].conns[0]['down']} down), "
                                    f"raft role at start {'leader' if ref[0] == leader0 else 'follower'}")
    if ref:
        summary["w1_equals_second_watch"] = [r[0] for r in watchers["m1"].rows if r[0] <= raw_last] == [r[0] for r in watchers[ref[0]].rows if r[0] <= raw_last]
    summary["reconnections_total_all_watches"] = sum(v["reconnections_by_forwarder"] for v in summary["watchers"].values())
    summary["reconnections_w1"] = summary["watchers"]["m1"]["reconnections_by_forwarder"]
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    write_tsv(OUT / "driver.tsv", ["t", "op", "app", "controller", "ok", "error"], [[round(t - T0, 2), op, app, m, ok, err] for t, op, app, m, ok, err in driver.log])
    (OUT / "raw.json").write_text(json.dumps([[e["id"], e["type"], e.get("app_id"), e.get("machine_id")] for e in raw]), encoding="utf-8")
    for f in fwds.values():
        f.stop()
    driver.close()
    say("summary " + json.dumps({k: v for k, v in summary.items() if k not in ("chaos", "watchers", "raw_types")}, default=str))
    bad = 0
    for m, v in summary["watchers"].items():
        line = {k: v[k] for k in ("restarted_in_run", "yielded", "equal_ids", "equal_attributes", "repeats", "gaps", "in_order", "reconnections_by_forwarder",
                                  "reconnections_by_sdk_calls", "failed_attempts_by_sdk_calls", "forwarder_unreachable", "reconnect_cursor_mismatches", "ended_by", "error")}
        say(f"watch {m}: {json.dumps(line, default=str)}")
        if not (v["equal_ids"] and v["equal_attributes"] and v["repeats"] == 0 and v["gaps"] == 0 and v["in_order"]) or v["reconnect_cursor_mismatches"]:
            bad += 1
    say(f"uptime {os.getloadavg()}")
    say(f"second watch: {summary['second_watch_note']}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    probe() if ARGS.mode == "probe" else run()
