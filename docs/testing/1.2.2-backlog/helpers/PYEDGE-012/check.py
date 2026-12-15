#!/usr/bin/env python3
"""PYEDGE-012: unknown event types are delivered (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone

Expectations come from the record, not from the SDK source.

A scripted HTTPS endpoint (shared/endpoint.py) answers GET /v3/events with an NDJSON stream of 100
events, cursors 7001..7100, as the daemon sends them (the envelope of docs/api/v2.md 12.1: id, cursor,
type, timestamp, cluster_id, app_id, machine_id, data). 80 events have types the daemon documents
(12.2); 20 (every 5th, so also the 50th and the 100th) have 5 unknown types, 4 events each:
`machine.hibernated`, `x.y`, a type of 200 characters, a type with non-ASCII letters (2 events sent as
raw UTF-8, 2 with \\u escapes), and `app.empty_data` whose data is `{}`. Blank keepalive lines are
sent before every 3rd event, at the start and at the end.

Per flavour (sync `for`, async `async for`):
  plain     one stream of all 100 events: 100 yielded in order, each with its type string and data
            unchanged (type bytes compared as UTF-8, data compared as canonical JSON), id = cursor =
            the cursor sent; `watch.cursor` after the last equals the last event's cursor, and the
            reconnect that follows asks for that cursor (nothing was skipped, the cursor moved past
            every unknown event).
  cut50     the stream is cut without a terminating chunk right after event 50 (an unknown one) and
            trailing blank lines: the watch reconnects asking cursor 7050, gets 7051..7100; 100
            events in all, no duplicate, no gap.
  blank     a stream of 5 blank lines only, then cut: the reconnect asks the same cursor as before
            (blank lines moved nothing); then the 100 events.
  filter    watch(events=[unknown types incl. the 200-char and the non-ASCII one, unknown patterns]) puts the
            `types` query on the wire exactly as given (percent-decoded bytes equal the UTF-8 bytes), and the 100 events still arrive.
Webhook: each of the 5 unknown types, signed here with hmac/hashlib by the scheme of docs/api/v2.md
14 (not with the SDK's code), as a UTF-8 body and as an ASCII-escaped body, goes through
webhook.verify and returns an Event with the type and data unchanged; a known type does too (the
control that the signer is right); an altered unknown-type body is refused with AuthenticationError.
Exit 0 when every check holds.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote_to_bytes

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, stream, use_sdk  # noqa: E402

nca = use_sdk()
E = nca.errors

BASE = 7000
COUNT = 100
LAST = BASE + COUNT
T0 = 1_765_275_243_000
SECRET = "whsec-Zq7!pL4xV9kT2mNbR8"
LONG_TYPE = "future." + "t" * 193
UNKNOWN_TYPES = ["machine.hibernated", "x.y", LONG_TYPE, "app.überlastet.日本語", "app.empty_data"]
assert len(LONG_TYPE) == 200
failures: list[str] = []


def fail(label, text):
    failures.append(f"{label}: {text}")
    print(f"FAIL {label}: {text}")


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- the events ----------------------------------------------------------------------------------
KNOWN_TYPES = ["app.created", "app.ready", "pod.started", "machine.ready", "route.ready", "run.succeeded"]


def known_event(i, cluster_id):
    kind = KNOWN_TYPES[i % len(KNOWN_TYPES)]
    data = {
        "app.created": {"app_id": f"web-{i}", "revision": i, "generation": 1},
        "app.ready": {"app_id": f"web-{i}", "generation": 2, "ready_pods": 3},
        "pod.started": {"pod_id": f"p-{i}", "app_id": f"web-{i}", "machine_id": "m-2", "generation": 2},
        "machine.ready": {"machine_id": f"m-{i}"},
        "route.ready": {"app_id": f"web-{i}", "route_id": f"r-{i}", "domain": "example.com", "path": "/"},
        "run.succeeded": {"run_id": f"run-{i}", "cron_id": "nightly", "attempt": 1, "exit_code": 0, "message": ""},
    }[kind]
    app = data.get("app_id")
    machine = data.get("machine_id")
    return {"id": BASE + i, "cursor": BASE + i, "type": kind, "timestamp": T0 + i * 1000, "cluster_id": cluster_id,
            "app_id": app, "machine_id": machine, "data": data}


def unknown_event(i, cluster_id):
    j = i // 5  # 1..20
    kind = UNKNOWN_TYPES[(j - 1) % 5]
    if kind == "app.empty_data":
        data = {}
    elif kind == "machine.hibernated":
        data = {"machine_id": f"m-{j}", "since": T0 + i, "reason": "idle", "labels": {"zone": "a", "n": j}}
    elif kind == "x.y":
        data = {"n": j, "ok": True, "none": None, "list": [1, 2.5, "three", [4]], "nested": {"k": {"k": j}}}
    elif kind == LONG_TYPE:
        data = {"note": "a type of 200 characters", "j": j}
    else:
        data = {"nachricht": "Größe ≥ 3 µs", "zeichen": "日本語 ✓", "j": j}
    return {"id": BASE + i, "cursor": BASE + i, "type": kind, "timestamp": T0 + i * 1000, "cluster_id": cluster_id,
            "app_id": None, "machine_id": None, "data": data}


def build_events(cluster_id):
    out = []
    for i in range(1, COUNT + 1):
        out.append(unknown_event(i, cluster_id) if i % 5 == 0 else known_event(i, cluster_id))
    return out


def wire(event) -> bytes:
    """The NDJSON line: raw UTF-8, except the later 2 non-ASCII-type events, sent with \\u escapes."""
    escaped = event["type"] == UNKNOWN_TYPES[3] and event["id"] - BASE > 50
    return json.dumps(event, ensure_ascii=escaped, separators=(",", ":")).encode("utf-8")


def lines_for(events, trailing_blanks=1):
    out = [b""]  # a keepalive before the first event
    for event in events:
        if (event["id"] - BASE) % 3 == 0:
            out.append(b"")
        out.append(wire(event))
    out += [b""] * trailing_blanks
    return out


def canon(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


# -- the scripted endpoint -----------------------------------------------------------------------
class Script:
    def __init__(self, ep: Endpoint):
        self.ep = ep
        self.events = build_events(ep.cluster_id)
        self.mode = "plain"
        self.asked: list[int] = []
        ep.on("GET", "/v3/events", self.answer)

    def reset(self, mode):
        self.ep.clear()
        self.ep.on("GET", "/v3/events", self.answer)
        self.mode, self.asked = mode, []

    def answer(self, request):
        q = parse_qs(request.query)
        cursor = int(q["cursor"][0])
        self.asked.append(cursor)
        n = len(self.asked)
        if self.mode == "blank" and n == 1:
            return stream([b""] * 5, end=False, hold=0.2)  # keepalive lines only, then a cut
        pending = [e for e in self.events if e["id"] > cursor]
        if not pending:
            return stream([b""], end=False, hold=3.0)  # nothing new: a stream held open
        if self.mode == "cut50" and n == 1:
            return stream(lines_for([e for e in pending if e["id"] <= BASE + 50], trailing_blanks=3), end=False, hold=0.3)
        return stream(lines_for(pending), end=True)

    def requests(self):
        return [r for r in self.ep.log if r.path == "/v3/events"]


# -- driving a watch -----------------------------------------------------------------------------
class Outcome:
    def __init__(self):
        self.events = []
        self.error = None
        self.cursor_after = None
        self.tail = None  # what one more step gave after the last event: "stop" (closed by the check)


def drive_sync(cluster, events_arg) -> Outcome:
    out = Outcome()
    try:
        w = cluster.watch(events=events_arg, cursor=BASE)
    except Exception as exc:  # noqa: BLE001
        out.error = exc
        return out
    guard = threading.Timer(20.0, w.close)
    guard.start()
    try:
        for event in w:
            out.events.append(event)
            if event.id >= LAST:
                break
        out.cursor_after = w.cursor
        threading.Timer(1.0, w.close).start()  # the step below reconnects; closing ends it
        try:
            next(w)
            out.tail = "event"
        except StopIteration:
            out.tail = "stop"
    except Exception as exc:  # noqa: BLE001
        out.error = exc
    finally:
        guard.cancel()
        w.close()
    return out


async def drive_async_inner(cluster, events_arg) -> Outcome:
    out = Outcome()
    try:
        w = cluster.watch(events=events_arg, cursor=BASE)
    except Exception as exc:  # noqa: BLE001
        out.error = exc
        return out
    guard = threading.Timer(20.0, w.close)
    guard.start()
    try:
        async for event in w:
            out.events.append(event)
            if event.id >= LAST:
                break
        out.cursor_after = w.cursor
        threading.Timer(1.0, w.close).start()
        try:
            await w.__anext__()
            out.tail = "event"
        except StopAsyncIteration:
            out.tail = "stop"
    except Exception as exc:  # noqa: BLE001
        out.error = exc
    finally:
        guard.cancel()
        w.close()
    return out


def drive(flavour, cluster, events_arg=None) -> Outcome:
    if flavour == "sync":
        return drive_sync(cluster, events_arg)
    return asyncio.run(drive_async_inner(cluster, events_arg))


# -- the checks ----------------------------------------------------------------------------------
def check_events(label, out: Outcome, script: Script):
    """The 100 events, in order, each as sent. Returns the number of unknown-type events delivered."""
    if out.error is not None:
        fail(label, f"raised {type(out.error).__name__}: {out.error}")
    want = script.events
    ids = [e.id for e in out.events]
    if ids != [w["id"] for w in want]:
        missing = sorted(set(w["id"] for w in want) - set(ids))
        fail(label, f"yielded {len(ids)} events, expected 100 in order; missing {missing[:25]}")
    unknown = 0
    bad = 0
    for event, sent in zip(out.events, want):
        unknown += event.type in UNKNOWN_TYPES
        problems = []
        if type(event.type) is not str or event.type.encode("utf-8") != sent["type"].encode("utf-8"):
            problems.append(f"type {event.type!r}")
        if canon(event.data) != canon(sent["data"]):
            problems.append("data")
        if event.id != sent["id"] or event.cursor != sent["cursor"]:
            problems.append(f"id/cursor {event.id}/{event.cursor}")
        if int(event.timestamp.timestamp() * 1000) != sent["timestamp"]:
            problems.append("timestamp")
        if event.cluster_id != sent["cluster_id"] or event.app_id != sent["app_id"] or event.machine_id != sent["machine_id"]:
            problems.append("envelope")
        if problems:
            bad += 1
            if bad <= 5:
                fail(label, f"event {sent['id']} ({sent['type'][:30]!r}) differs: {', '.join(problems)}")
    if bad > 5:
        fail(label, f"{bad} events differ in all")
    return unknown


def check_tail(label, out: Outcome, script: Script, asked_expected):
    if out.cursor_after != LAST:
        fail(label, f"watch.cursor after the last event is {out.cursor_after}, expected {LAST}")
    if out.tail != "stop":
        fail(label, f"the step after the last event gave {out.tail!r}")
    time.sleep(0.2)
    if script.asked != asked_expected:
        fail(label, f"cursors asked {script.asked}, expected {asked_expected}")


def scenarios(v, ep, cluster, script):
    filt = ["machine.hibernated", "x.y", LONG_TYPE, UNKNOWN_TYPES[3], "app.überlastet.*", "future.*", "x.*", "unknown.thing"]
    for flavour in ("sync", "async"):
        for mode in ("plain", "cut50", "blank", "filter"):
            label = f"{flavour} {mode}"
            script.reset("plain" if mode == "filter" else mode)
            t0 = time.monotonic()
            out = drive(flavour, cluster, filt if mode == "filter" else None)
            seconds = time.monotonic() - t0
            unknown = check_events(label, out, script)
            asked = {"plain": [BASE, LAST], "filter": [BASE, LAST], "cut50": [BASE, BASE + 50, LAST],
                     "blank": [BASE, BASE, LAST]}[mode]
            check_tail(label, out, script, asked)
            if unknown != 20:
                fail(label, f"{unknown} unknown-type events delivered, expected 20")
            if mode == "cut50" and len(out.events) > 50 and out.events[50].id != BASE + 51:
                fail(label, f"the event after the cut is {out.events[50].id}, expected {BASE + 51}")
            if mode == "filter":
                reqs = script.requests()
                raw = [parse_qs(r.query).get("types", [None])[0] for r in reqs]
                if raw[0] != ",".join(filt) or any(t != ",".join(filt) for t in raw):
                    fail(label, f"types on the wire {raw!r}, expected {','.join(filt)!r}")
                want_bytes = ",".join(filt).encode("utf-8")
                got_bytes = [unquote_to_bytes(re.search(r"(?:^|&)types=([^&]*)", r.query).group(1)) for r in reqs]
                if len(reqs) != 2 or any(b != want_bytes for b in got_bytes):
                    fail(label, f"types on the wire as bytes {got_bytes!r}, expected {want_bytes!r}")
            v.append((label, len(out.events), unknown, out.cursor_after, ",".join(map(str, script.asked)), out.tail,
                      f"{seconds:.2f}"))
            print(f"{label:<14} yielded {len(out.events):>3} (unknown {unknown}) cursor after {out.cursor_after} "
                  f"asked {script.asked} next-step {out.tail} in {seconds:.2f} s")


# -- webhook -------------------------------------------------------------------------------------
def sign(secret: str, t: str, body: bytes) -> str:
    """Written from the documented scheme, not from the SDK."""
    return hmac.new(secret.encode("utf-8"), t.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def delivery(body: bytes):
    t = str(time.time_ns() // 1_000_000)
    return {"X-NCA-Signature": f"t={t},v1={sign(SECRET, t, body)}"}


def webhooks(rows, events):
    firsts = {}
    for event in events:
        firsts.setdefault(event["type"], event)
    known = known_event(1, events[0]["cluster_id"])
    cases = [(kind, firsts[kind]) for kind in UNKNOWN_TYPES] + [("known:" + known["type"], known)]
    for kind, sent in cases:
        for style, ascii_only in (("utf-8", False), ("escaped", True)):
            label = f"webhook {kind[:24]!r} {style}"
            body = json.dumps(sent, ensure_ascii=ascii_only, separators=(",", ":")).encode("utf-8")
            try:
                event = nca.webhook.verify(body, delivery(body), secret=SECRET)
            except BaseException as exc:  # noqa: BLE001
                fail(label, f"raised {type(exc).__name__}: {exc}")
                rows.append((label, f"raised {type(exc).__name__}"))
                continue
            problems = []
            if event.type.encode("utf-8") != sent["type"].encode("utf-8"):
                problems.append("type")
            if canon(event.data) != canon(sent["data"]):
                problems.append("data")
            if (event.id, event.cursor) != (sent["id"], sent["cursor"]):
                problems.append("id/cursor")
            if problems:
                fail(label, f"differs in {problems}")
            rows.append((label, "Event " + str(event.id) if not problems else "differs " + ",".join(problems)))
            print(f"{label:<52} -> Event id {event.id}, type length {len(event.type)}, data {canon(event.data)[:40]}")
    # an altered unknown-type body is still refused (the signature is checked, not bypassed)
    sent = firsts["machine.hibernated"]
    body = json.dumps(sent, separators=(",", ":")).encode()
    headers = delivery(body)
    altered = body.replace(b'"reason":"idle"', b'"reason":"busy"')
    assert altered != body
    try:
        nca.webhook.verify(altered, headers, secret=SECRET)
        fail("webhook altered", "an altered body was accepted")
        rows.append(("webhook altered unknown-type body", "accepted"))
    except E.AuthenticationError:
        rows.append(("webhook altered unknown-type body", "AuthenticationError"))
        print("webhook altered unknown-type body                    -> AuthenticationError")
    except BaseException as exc:  # noqa: BLE001
        fail("webhook altered", f"raised {type(exc).__name__}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYEDGE-012"))
    args = parser.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    run_rows: list[tuple] = []
    hook_rows: list[tuple] = []
    with Endpoint() as ep:
        script = Script(ep)
        events = script.events
        kinds = {}
        for e in events:
            kinds[e["type"]] = kinds.get(e["type"], 0) + 1
        unknown_sent = sum(kinds[k] for k in UNKNOWN_TYPES)
        print(f"script: {len(events)} events, cursors {events[0]['cursor']}..{events[-1]['cursor']}, "
              f"{unknown_sent} of unknown types {[len(k) if len(k) > 40 else k for k in UNKNOWN_TYPES]}, "
              f"type lengths of the unknown: {[len(k) for k in UNKNOWN_TYPES]}")
        assert len(events) == 100 and unknown_sent == 20 and all(kinds[k] == 4 for k in UNKNOWN_TYPES)
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            scenarios(run_rows, ep, cluster, script)
        webhooks(hook_rows, events)
        with open(out_dir / "events.tsv", "w", encoding="utf-8") as handle:
            handle.write("n\tcursor\ttype\ttype_chars\tunknown\tdata_json\n")
            for e in events:
                shown = e["type"] if len(e["type"]) <= 40 else e["type"][:20] + "..." + e["type"][-5:]
                handle.write(f"{e['id'] - BASE}\t{e['cursor']}\t{shown}\t{len(e['type'])}\t"
                             f"{'yes' if e['type'] in UNKNOWN_TYPES else 'no'}\t{canon(e['data'])[:80]}\n")
    with open(out_dir / "runs.tsv", "w", encoding="utf-8") as handle:
        handle.write("scenario\tyielded\tunknown_yielded\tcursor_after\tcursors_asked\tstep_after_last\tseconds\n")
        for row in run_rows:
            handle.write("\t".join(str(c) for c in row) + "\n")
    with open(out_dir / "webhooks.tsv", "w", encoding="utf-8") as handle:
        handle.write("case\tresult\n")
        for row in hook_rows:
            handle.write("\t".join(str(c) for c in row) + "\n")
    print(f"{'PASS' if not failures else 'FAIL'}: {len(run_rows)} watch runs, {len(hook_rows)} webhook rows, {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
