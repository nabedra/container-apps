#!/usr/bin/env python3
"""PYCOR-020, live part: `cluster.watch()` against the real daemon of a 4-machine fixture cluster.

Expectations are in expectations.md (fixed before the run). Run inside the client container, which
has Python 3.11 and the SDK source (PYTHONPATH picks the SDK under test):

    live client m2 env PYCOR020_SUBNET=172.31.251 python3 - PHASE OUTDIR < live_check.py

PHASE `all`: set up, cause the events, read the raw log, observe (the product run).
PHASE `observe`: observe again on the recorded cursor C and reference (the control, on a patched SDK).
STATE is /tmp/pycor020-state.json in the container. Stdlib plus the SDK only; the reference is read by
a plain http.client/ssl client, not by the SDK. The API key is read from the environment and never
printed. Exit code 0 only when every row is OK.
"""

import asyncio
import base64
import hashlib
import http.client
import json
import os
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster

PHASE = sys.argv[1]
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)
STATE = Path("/tmp/pycor020-state.json")
SUBNET = os.environ["PYCOR020_SUBNET"]
IP = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13", "m4": f"{SUBNET}.14"}
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi", "port": None}
CMD = ["sleep", "3600"]
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
T0 = time.monotonic()
ROWS: list[tuple[str, bool, str]] = []
LOGF = open(OUT / "run.log", "w", encoding="utf-8")


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:8.2f}s] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def row(label: str, ok: bool, text: str) -> bool:
    ROWS.append((label, ok, text))
    say(f"{'OK  ' if ok else 'FAIL'} {label}: {text}")
    return ok


def loadavg() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def endpoint(machine: str) -> str:
    return f"https://{IP[machine]}:7400"


def cluster_of(machine: str) -> Cluster:
    return Cluster(endpoint(machine), api_key=KEY)


def tree_sha256(src: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        digest.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


# -- the independent client: the raw event log ------------------------------------------------------
class Raw:
    """GET /v3/events by http.client and ssl, trusting only the CA inside the key's metadata."""

    def __init__(self) -> None:
        part = KEY.split(".")[1]
        meta = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        ca = meta["ca_certificate"].strip()
        if not ca.startswith("-----BEGIN"):
            body = base64.encodebytes(base64.b64decode(ca)).decode()
            ca = f"-----BEGIN CERTIFICATE-----\n{body}-----END CERTIFICATE-----\n"
        self.ctx = ssl.create_default_context(cadata=ca)
        self.requests = 0

    def _open(self, machine: str, query: dict) -> tuple[http.client.HTTPSConnection, http.client.HTTPResponse]:
        conn = http.client.HTTPSConnection(IP[machine], 7400, context=self.ctx, timeout=60)
        conn.request("GET", "/v3/events?" + urlencode(query),
                     headers={"Authorization": "Bearer " + KEY, "Accept": "application/json"})
        self.requests += 1
        return conn, conn.getresponse()

    def head(self, machine: str) -> int:
        """The cursor a follow request starts after (`X-NCA-Event-Cursor`) = the newest committed id."""
        conn, resp = self._open(machine, {"follow": "true"})
        try:
            if resp.status != 200:
                raise RuntimeError(f"head on {machine}: status {resp.status}")
            return int(resp.getheader("X-NCA-Event-Cursor"))
        finally:
            conn.close()

    def pages(self, machine: str, cursor: int, limit: int = 100) -> tuple[list[dict], int]:
        items: list[dict] = []
        token = None
        pages = 0
        while True:
            query = {"cursor": cursor, "limit": limit}
            if token:
                query["page_token"] = token
            conn, resp = self._open(machine, query)
            try:
                body = json.loads(resp.read())
                if resp.status != 200:
                    raise RuntimeError(f"pages on {machine}: status {resp.status} {body}")
            finally:
                conn.close()
            pages += 1
            items.extend(body["items"])
            token = body.get("next_page_token")
            if not token:
                return items, pages


# -- reading a watch in a thread ---------------------------------------------------------------------
class Reader:
    def __init__(self, watch) -> None:
        self.watch = watch
        self.events: list = []
        self.error: BaseException | None = None
        self.ended = threading.Event()
        self.cond = threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            for event in self.watch:
                with self.cond:
                    self.events.append(event)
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

    def finish(self, hold: float) -> dict:
        """Keep waiting `hold` s, then close the watch and see how it ends."""
        self.ended.wait(hold)
        waiting = not self.ended.is_set()
        started = time.monotonic()
        self.watch.close()
        self.ended.wait(5.0)
        return {"kept_waiting": waiting, "ended_after_close": self.ended.is_set(),
                "close_seconds": round(time.monotonic() - started, 3),
                "error": None if self.error is None else f"{type(self.error).__name__}: {self.error}"}


def ms_of(event) -> int:
    return (event.timestamp - EPOCH) // timedelta(milliseconds=1)


def field_mismatches(events: list, raws: list[dict]) -> list[str]:
    bad = []
    for ev, raw in zip(events, raws):
        got = (ev.id, ev.cursor, ev.type, ms_of(ev), ev.cluster_id, ev.app_id, ev.machine_id, ev.data)
        want = (raw["id"], raw["cursor"], raw["type"], raw["timestamp"], raw["cluster_id"],
                raw.get("app_id"), raw.get("machine_id"), raw["data"])
        if got != want:
            bad.append(f"id {raw['id']}")
    return bad


def sequence_text(want: list[int], got: list[int]) -> str:
    if got == want:
        return f"{len(got)} ids equal"
    missing = [i for i in want if i not in set(got)][:6]
    extra = [i for i in got if i not in set(want)][:6]
    return f"got {len(got)} want {len(want)}; missing {missing}; extra {extra}"


def until(description: str, fn, timeout: float, every: float = 0.5):
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError(f"{description}: not true after {timeout} s")
        time.sleep(every)


def quiet_head(raw: Raw, machine: str, quiet: float = 4.0, timeout: float = 120.0) -> int:
    """The head once it has not moved for `quiet` seconds."""
    last, since = raw.head(machine), time.monotonic()
    deadline = time.monotonic() + timeout
    while time.monotonic() - since < quiet:
        time.sleep(1.0)
        now = raw.head(machine)
        if now != last:
            last, since = now, time.monotonic()
        if time.monotonic() > deadline:
            raise TimeoutError("the event head never became quiet")
    return last


def make_app(app_id: str, scale: int) -> App:
    return App(app_id, image=IMAGE, command=CMD, scale=scale, **SMALL)


def deploy_and_settle(cl: Cluster, app_id: str, scale: int) -> None:
    cl.deploy(make_app(app_id, scale)).wait_ready(timeout="5m")
    if scale == 0:
        until(f"{app_id} pods gone", lambda: not cl.apps.pods(app_id), 180)
    else:
        until(f"{app_id} {scale} ready", lambda: len([p for p in cl.apps.pods(app_id) if p.ready]) == scale
              and len(cl.apps.pods(app_id)) == scale, 180)


# -- the cause --------------------------------------------------------------------------------------
def cause(cl: Cluster, raw: Raw) -> dict:
    sc = "pc20-sc"
    deploy_and_settle(cl, sc, 0)  # setup, before C
    machine_ids = sorted(m.id for m in cl.machines.list())
    say(f"setup done: app {sc} at scale 0; machines {machine_ids}")
    head = quiet_head(raw, "m1")
    steps: list[dict] = []
    calls = {"deploy": 1, "label": 0}  # the setup deploy is counted, its events are before C

    def step(name: str, fn) -> None:
        before = raw.head("m1")
        t = time.monotonic()
        fn()
        steps.append({"step": name, "head_before": before, "seconds": round(time.monotonic() - t, 2)})
        say(f"step {name}: head before {before}, {steps[-1]['seconds']} s, load {loadavg()}")

    for i in range(1, 21):
        scale = 4 if i % 2 else 0
        step(f"scale {i:02d} -> {scale}", lambda: deploy_and_settle(cl, sc, scale))
        calls["deploy"] += 1
        if i % 4 == 0:
            k = i // 4
            step(f"other deploy o{k} scale 2", lambda: deploy_and_settle(cl, f"pc20-o{k}", 2))
            calls["deploy"] += 1

            def label() -> None:
                cl.machines.label(machine_ids[(k - 1) % 4], {"pc20": f"v{i}"})
                time.sleep(1.0)
            step(f"label {k} on machine {machine_ids[(k - 1) % 4]}", label)
            calls["label"] += 1
    final = quiet_head(raw, "m1")
    return {"head_at_C": head, "final_head": final, "steps": steps, "calls": calls, "machines": machine_ids}


# -- the observations -------------------------------------------------------------------------------
def observe_sync(state: dict, raw: Raw, cl1: Cluster, cl4: Cluster, R: list[dict]) -> tuple[list, list]:
    C, ids = state["C"], [e["id"] for e in R]
    n = len(ids)
    # P3: from C on m1 and on m4
    r1, r4 = Reader(cl1.watch(cursor=C)), Reader(cl4.watch(cursor=C))
    ok1, ok4 = r1.wait_for(n, 120), r4.wait_for(n, 120)
    got = {"m1": r1.events[:n], "m4": r4.events[:n]}
    for name, reader, okx in (("m1", r1, ok1), ("m4", r4, ok4)):
        evs = got[name]
        gids = [e.id for e in evs]
        row(f"P3 sync from C on {name}: ids", okx and gids == ids, sequence_text(ids, gids))
        row(f"P3 sync from C on {name}: cursor == id and strictly increasing",
            all(e.cursor == e.id for e in evs) and all(a < b for a, b in zip(gids, gids[1:])) and all(i > C for i in gids),
            f"{sum(e.cursor == e.id for e in evs)} of {len(evs)} cursor==id; first {gids[:1]} last {gids[-1:]}; C {C}")
        bad = field_mismatches(evs, R)
        row(f"P3 sync from C on {name}: 8 fields equal the raw envelope", not bad and len(evs) == n,
            f"{len(evs) - len(bad)} of {len(evs)} events equal; mismatches {bad[:5]}; job_id/run_id set on "
            f"{sum(1 for e in evs if e.job_id or e.run_id)}")
    row("P3 the two watches yield the same ids", [e.id for e in got["m1"]] == [e.id for e in got["m4"]], f"{n} ids")
    hundredth = got["m1"][99] if len(got["m1"]) >= 100 else None
    # P4: they keep waiting, then close
    for name, reader in (("m1", r1), ("m4", r4)):
        end = reader.finish(3.0)
        extra = [e.id for e in reader.events[n:]]
        row(f"P4 {name} keeps waiting 3 s and closes",
            end["kept_waiting"] and end["ended_after_close"] and end["error"] is None and end["close_seconds"] <= 2.0
            and all(i > ids[-1] for i in extra) and extra == sorted(set(extra)),
            f"{end}; new events during the wait {extra}")
    return got["m1"], [hundredth]


def observe_filters(raw: Raw, cl1: Cluster, cl4: Cluster, R: list[dict], C: int) -> None:
    for patterns, want_fn, label in ((["app.updated"], lambda t: t == "app.updated", "exact app.updated"),
                                     (["pod.*"], lambda t: t.startswith("pod."), "pattern pod.*")):
        want = [e["id"] for e in R if want_fn(e["type"])]
        readers = {"m1": Reader(cl1.watch(events=patterns, cursor=C)), "m4": Reader(cl4.watch(events=patterns, cursor=C))}
        for name, reader in readers.items():
            ok = reader.wait_for(len(want), 120)
            got = [e.id for e in reader.events[:len(want)]]
            end = reader.finish(2.0)
            extra = reader.events[len(want):]
            row(f"P5 {label} from C on {name}", ok and got == want and len(want) >= (20 if patterns == ["app.updated"] else 1)
                and all(want_fn(e.type) and e.id > R[-1]["id"] for e in extra) and end["error"] is None,
                f"{sequence_text(want, got)}; reference subset {len(want)} of {len(R)}; later events {[e.id for e in extra]}")


def observe_resume(cl1: Cluster, R: list[dict], hundredth) -> None:
    ids = [e["id"] for e in R]
    n = len(ids)
    cursor100 = hundredth.cursor if hundredth is not None else None
    row("P7 cursor of the 100th event the first watch yielded equals the raw 100th id", cursor100 == ids[99],
        f"{cursor100} vs {ids[99]}")
    for k, cursor in ((100, cursor100), (1, ids[0]), (n - 1, ids[n - 2]), (n, ids[n - 1])):
        want = ids[k:]
        reader = Reader(cl1.watch(cursor=cursor))
        ok = reader.wait_for(len(want), 60) if want else True
        got = [e.id for e in reader.events[:len(want)]]
        end = reader.finish(2.0 if not want else 1.0)
        extra = [e.id for e in reader.events[len(want):]]
        row(f"P7 watch from the cursor of event {k} yields event {k + 1} onwards", ok and got == want and
            all(i > ids[-1] for i in extra) and end["error"] is None,
            f"cursor {cursor}: {sequence_text(want, got)}; first {got[:1]}; later events {extra}")


async def ticker_window(label: str, cl: Cluster | None, C: int, ids: list[int]) -> dict:
    watch, build_ms = None, None
    if cl is not None:
        t = time.monotonic()
        watch = cl.watch(cursor=C)
        build_ms = (time.monotonic() - t) * 1000
    gaps: list[tuple[float, float]] = []
    state = {"stop": False}
    load0 = loadavg()
    start = time.monotonic()

    async def tick() -> None:
        last = time.monotonic()
        while not state["stop"]:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append((last - start, now - last))
            last = now

    task = asyncio.create_task(tick())
    got: list = []
    done_at = None
    if watch is None:
        await asyncio.sleep(5.0)
    else:
        async for event in watch:
            got.append(event)
            if len(got) >= len(ids):
                break
        done_at = time.monotonic() - start
        try:
            event = await asyncio.wait_for(watch.__anext__(), max(0.1, 5.0 - (time.monotonic() - start)))
            got.append(event)
        except asyncio.TimeoutError:
            pass
        except StopAsyncIteration:
            got.append(None)
    state["stop"] = True
    await task
    if watch is not None:
        watch.close()
    over = [(round(at, 3), round(g, 4)) for at, g in gaps if g > 0.100]
    sizes = sorted(g for _, g in gaps)
    return {"label": label, "ticks": len(gaps), "max_gap_s": round(max(sizes), 4),
            "p99_gap_s": round(sizes[int(len(sizes) * 0.99)], 4), "median_gap_s": round(sizes[len(sizes) // 2], 4),
            "gaps_over_100ms": over, "load_start": load0, "load_end": loadavg(),
            "watch_build_ms": None if build_ms is None else round(build_ms, 1),
            "iteration_done_s": None if done_at is None else round(done_at, 3),
            "yielded": [e.id for e in got if e is not None], "ended": any(e is None for e in got)}


def observe_async(cl2: Cluster, R: list[dict], C: int) -> list[dict]:
    ids = [e["id"] for e in R]
    results = []
    for label, cl in (("ticker alone, before", None), ("ticker with async watch", cl2), ("ticker alone, after", None)):
        results.append(asyncio.run(ticker_window(label, cl, C, ids)))
    before, with_watch, after = results
    for r in results:
        say(f"window '{r['label']}': {r['ticks']} ticks, max gap {r['max_gap_s']} s, median {r['median_gap_s']} s, "
            f"gaps over 100 ms {r['gaps_over_100ms']}, load {r['load_start']} -> {r['load_end']}")
    yielded = with_watch["yielded"]
    row("P6 async watch from C on m2: ids", yielded[:len(ids)] == ids, sequence_text(ids, yielded[:len(ids)])
        + f"; iteration took {with_watch['iteration_done_s']} s; construction {with_watch['watch_build_ms']} ms")
    row("P6 async watch: no tick gap above 0.100 s", not with_watch["gaps_over_100ms"],
        f"max gap {with_watch['max_gap_s']} s over {with_watch['ticks']} ticks; gaps over 100 ms "
        f"{with_watch['gaps_over_100ms']}; ticker alone before: max {before['max_gap_s']} s ({len(before['gaps_over_100ms'])} over), "
        f"after: max {after['max_gap_s']} s ({len(after['gaps_over_100ms'])} over); load {with_watch['load_start']} -> {with_watch['load_end']}")
    return results


def observe_none(cl: Cluster, cl1: Cluster, cl4: Cluster, raw: Raw, R: list[dict], app_id: str) -> dict:
    ids_r = {e["id"] for e in R}
    hb = {"m1": raw.head("m1"), "m4": raw.head("m4")}
    w1 = cl1.watch()
    t1 = time.time()
    w4 = cl4.watch()
    t4 = time.time()
    ha = {"m1": raw.head("m1"), "m4": raw.head("m4")}
    cur1, cur4 = w1.cursor, w4.cursor
    say(f"cursor=None: head before {hb}, watch cursors m1 {cur1} m4 {cur4}, head after {ha}")
    row("P8 cursor=None watches were established before any new event: watch.cursor lies between raw heads read before and after",
        cur1 is not None and cur4 is not None and hb["m1"] <= cur1 <= ha["m1"] and hb["m4"] <= cur4 <= ha["m4"],
        f"m1 {hb['m1']} <= {cur1} <= {ha['m1']}; m4 {hb['m4']} <= {cur4} <= {ha['m4']}")
    row("P8 that cursor is not below the last of the earlier events", cur1 >= R[-1]["id"] and cur4 >= R[-1]["id"],
        f"cursors {cur1}, {cur4}; last earlier id {R[-1]['id']}; {len(R)} earlier events")
    r1, r4 = Reader(w1), Reader(w4)
    t_cause = time.time()
    deploy_and_settle(cl, app_id, 2)
    quiet_head(raw, "m1", quiet=3.0)
    N, _ = raw.pages("m1", cur1)
    n_ids = [e["id"] for e in N]
    row("P8 new events exist after the watches were established", len(N) >= 1,
        f"{len(N)} events after cursor {cur1}: {n_ids[:3]}..{n_ids[-1:]}; app {app_id} scale 2")
    for name, reader, cursor, built in (("m1", r1, cur1, t1), ("m4", r4, cur4, t4)):
        ok = reader.wait_for(len(N), 60)
        got = reader.events[:len(N)]
        gids = [e.id for e in got]
        end = reader.finish(1.0)
        row(f"P8 cursor=None on {name} yields exactly the events after it", ok and gids == n_ids,
            sequence_text(n_ids, gids))
        earlier = [e.id for e in reader.events if e.id <= cursor]
        in_r = [e.id for e in reader.events if e.id in ids_r]
        row(f"P8 cursor=None on {name} yields none of the {len(R)} earlier events", not earlier and not in_r,
            f"events at or before the cursor {cursor}: {earlier}; ids that are in the earlier set: {in_r}")
        first_ms = ms_of(got[0]) if got else None
        row(f"P8 cursor=None on {name}: first event not older than the moment cluster.watch() returned",
            first_ms is not None and first_ms >= int(built * 1000) and t_cause >= built,
            f"first event timestamp {first_ms} ms, watch returned at {int(built * 1000)} ms (+{None if first_ms is None else first_ms - int(built * 1000)} ms), "
            f"deploy started {int((t_cause - built) * 1000)} ms after")
    return {"head_before": hb, "head_after": ha, "cursors": [cur1, cur4], "new_ids": n_ids}


def main() -> int:
    say(f"python {sys.version.split()[0]}; sdk {nca.__version__} from {Path(nca.__file__).parent}; "
        f"tree sha256 {tree_sha256(Path(nca.__file__).parent)}; phase {PHASE}; load {loadavg()}")
    raw = Raw()
    cl = cluster_of("m1")
    cl1, cl2, cl4 = cluster_of("m1"), cluster_of("m2"), cluster_of("m4")
    summary: dict = {"phase": PHASE, "load_start": loadavg()}
    if PHASE == "all":
        cause_info = cause(cl, raw)
        C = cause_info["head_at_C"]
        R, pages = raw.pages("m1", C)
        R4, pages4 = raw.pages("m4", C)
        ids = [e["id"] for e in R]
        by_type: dict[str, int] = {}
        for e in R:
            by_type[e["type"]] = by_type.get(e["type"], 0) + 1
        # events per step: id range from this step's head_before to the next one's
        marks = [s["head_before"] for s in cause_info["steps"]] + [cause_info["final_head"]]
        for s, nxt in zip(cause_info["steps"], marks[1:]):
            s["events"] = sum(1 for i in ids if s["head_before"] < i <= nxt)
        label_events = sum(s["events"] for s in cause_info["steps"] if s["step"].startswith("label"))
        state = {"C": C, "R": R, "cause": cause_info}
        STATE.write_text(json.dumps(state))
        row("P1 raw log after C holds at least 200 events, ids above C and strictly increasing",
            len(R) >= 200 and all(i > C for i in ids) and all(a < b for a, b in zip(ids, ids[1:])),
            f"{len(R)} events in {pages} pages (limit 100), ids {ids[0]}..{ids[-1]}, C {C}; "
            f"{len(set(ids))} distinct; by type {dict(sorted(by_type.items()))}")
        row("P2 the reference read from m4 has the same ids", [e["id"] for e in R4] == ids,
            f"m1 {len(R)} ids in {pages} pages, m4 {len(R4)} ids in {pages4} pages")
        say("events by step: " + "; ".join(f"{s['step']}={s['events']}" for s in cause_info["steps"]))
        say(f"calls: {cause_info['calls']}; label calls caused {label_events} events; raw reads so far {raw.requests}")
        summary["cause"] = {k: v for k, v in cause_info.items()}
        summary["by_type"] = by_type
        none_app = "pc20-n"
    else:
        state = json.loads(STATE.read_text())
        C = state["C"]
        R, _ = raw.pages("m1", C)
        old = state["R"]
        row("P1 control: the recorded reference is still the prefix of the raw log from C",
            R[:len(old)] == old, f"{len(old)} recorded events, {len(R)} now")
        R = old
        none_app = "pc20-n2"
    ids = [e["id"] for e in R]
    first100, hundredth = observe_sync(state, raw, cl1, cl4, R)
    observe_filters(raw, cl1, cl4, R, C)
    windows = observe_async(cl2, R, C)
    observe_resume(cl1, R, hundredth[0])
    none_info = observe_none(cl, cl1, cl4, raw, R, none_app)
    summary.update({"windows": windows, "none": none_info, "ids": ids, "load_end": loadavg()})
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    (OUT / "reference.json").write_text(json.dumps(R))
    failed = [r for r in ROWS if not r[1]]
    say(f"{'PASS' if not failed else 'FAIL'}: {len(ROWS) - len(failed)} of {len(ROWS)} rows OK; raw reads {raw.requests}; load {loadavg()}")
    for label, _, text in failed:
        say(f"  FAILED {label}: {text[:300]}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException as error:  # noqa: BLE001
        say(f"HARNESS ERROR {type(error).__name__}: {error}")
        code = 3
    sys.exit(code)
