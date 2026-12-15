#!/usr/bin/env python3
"""PYCOR-028: webhook.verify returns the Event of a genuine delivery (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record and docs/api/v2.md section 14 (v3.md has no webhook section: it says
deliveries keep the earlier scheme), not from the SDK source. Nothing here uses the SDK to sign.

Inputs (recorded by live.sh on a live cluster, committed):
  fixtures/deliveries.jsonl   every delivery the receiver got: raw body (base64), headers as received,
                              signed by the daemon with the test value of the signing key (KEY below)
  $WATCH (default ../../evidence/assets/PYCOR-028/watch.jsonl)  every event cluster.watch() yielded in the same run

Sections (one interpreter, one process):
  F  the fixture is genuine: for every recorded delivery an independent HMAC-SHA256 of ASCII(t) + "." + body under KEY
     equals its v1 (the scheme of v2.md section 14)
  R  every recorded delivery, verified with an explicit max_skew of 3650d, returns an Event whose fields equal the
     event of the same id that cluster.watch() yielded (the delivery of the test event, id 0, has no watch
     counterpart: it is compared with the fields of its own JSON); the same two Events are also equal to the
     Event that the receiver's own live verify call returned (default max_skew)
  S  the same bodies re-signed here with a key generated for this run, with a fresh t, default max_skew (each also
     compared with the watch event of its id); plus re-spelled bodies (indented, unknown top-level fields, non-ASCII,
     unknown type, padded with white space, extreme ids and timestamps) whose expected fields are read from the
     JSON text by this script (the 3 that keep the event's content are also compared with the watch event)
  W  headers: 4 spellings of the name, dict / OrderedDict / MappingProxyType / a collections.abc.Mapping /
     email.message.Message / http.client.HTTPMessage, all give the same Event
  K  skew in either direction (4 min 50 s, default; 20 s with "30s") accepted
  V  validly signed bodies that are not events raise ValidationError (and never JSONDecodeError)
  H  all the calls of sections R, S, W, K and V run twice in the same process: first unobserved (warm-up, so that the
     standard library imports done on first use do not count), then under sys.addaudithook. The record asks for 0
     socket, open and thread-start events in the second pass; the thread count must be unchanged. The hook is then
     shown to see an open, a socket and a thread start done by this script.
Exit 0 when all hold.
"""

from __future__ import annotations

import argparse
import base64
import collections
import collections.abc
import dataclasses
import email.message
import hashlib
import hmac
import http.client
import io
import json
import os
import secrets
import socket
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
KEY = "test-signing-key-pycor028"  # the value the recorded deliveries were signed with (a plain test value)
SPELLINGS = ("X-NCA-Signature", "x-nca-signature", "X-Nca-Signature", "X-NCA-SIGNATURE")
FIELDS = ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data", "job_id", "run_id")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

src = Path(os.environ.get("NCA_SDK_SRC") or REPO / "sdk" / "python" / "src").resolve()
sys.path.insert(0, str(src))
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import errors as E  # noqa: E402
from nabedra_container_apps import webhook  # noqa: E402
from nabedra_container_apps.events import Event  # noqa: E402

failures: list[str] = []
rows: list[tuple[str, str, str, str]] = []  # case, group, outcome, detail


def fail(label: str, text: str) -> None:
    failures.append(f"{label}: {text}")
    print(f"FAIL {label}: {text}")


def tree_hash(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*.py")):
        h.update(str(p.relative_to(path)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# -- the signer: written from the text of v2.md section 14, not from the SDK -------------------------
#   "v1 = lowercase hex(HMAC-SHA256(key = UTF-8 bytes of the secret value, msg = ASCII(t) + "." + raw body bytes)),
#    t = send time in Unix ms."   "X-NCA-Signature: t=1765275243000,v1=5f2b9c...e1"
def sign(secret: str, t: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), t.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def header_value(secret: str, body: bytes, t_ms: int | None = None) -> str:
    t = str(now_ms() if t_ms is None else t_ms)
    return f"t={t},v1={sign(secret, t, body)}"


def expected_from_json(body: bytes) -> dict:
    """What the Event must hold, read from the JSON text by json.loads here (ms to an aware UTC datetime by
    arithmetic from the epoch; ``cursor`` is the id when absent, as the specification says id = cursor)."""
    obj = json.loads(body)
    ms = obj["timestamp"]
    return {"id": obj["id"], "cursor": obj.get("cursor", obj["id"]), "type": obj["type"],
            "timestamp": EPOCH + timedelta(milliseconds=ms), "cluster_id": obj["cluster_id"],
            "app_id": obj.get("app_id"), "machine_id": obj.get("machine_id"), "data": obj.get("data", {}),
            "job_id": obj.get("job_id"), "run_id": obj.get("run_id")}


def expected_from_watch(row: dict) -> dict:
    out = {f: row[f] for f in FIELDS}
    out["timestamp"] = datetime.fromisoformat(row["timestamp"])
    return out


# -- the cases ------------------------------------------------------------------------------------------------
class Case:
    def __init__(self, cid, group, body, headers, kwargs=None, expect="event", expected=None, watch=None, live=None):
        self.cid, self.group, self.body, self.headers = cid, group, body, headers
        self.kwargs = kwargs or {}
        self.secret = self.kwargs.pop("secret", None)
        self.expect = expect  # "event" or "validation"
        self.expected, self.watch, self.live = expected, watch, live


class SpellingMapping(collections.abc.Mapping):
    """A mapping whose lookups are case sensitive and that has no other method than the abstract three."""

    def __init__(self, data):
        self._d = dict(data)

    def __getitem__(self, key):
        return self._d[key]

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)


def header_forms(value: str) -> dict:
    """The same signature header in every container the record names, with unrelated headers beside it."""
    other = {"Host": "hooks.example.test:9443", "Content-Type": "application/json", "User-Agent": "nca/1.2.2",
             "X-NCA-Event-Id": "1042", "X-NCA-Delivery-Id": "ops:1042"}
    forms: dict[str, object] = {}
    for spelling in SPELLINGS:
        forms[f"dict {spelling}"] = {**other, spelling: value}
    forms["dict only the signature"] = {SPELLINGS[0]: value}
    forms["dict signature first"] = {SPELLINGS[1]: value, **other}
    forms["OrderedDict"] = collections.OrderedDict([*other.items(), (SPELLINGS[2], value)])
    forms["MappingProxyType"] = types.MappingProxyType({**other, SPELLINGS[1]: value})
    forms["abc.Mapping (case sensitive lookups)"] = SpellingMapping({**other, SPELLINGS[0]: value})
    msg = email.message.Message()
    for k, v in other.items():
        msg[k] = v
    msg[SPELLINGS[0]] = value
    forms["email.message.Message"] = msg
    msg2 = email.message.Message()
    msg2[SPELLINGS[3]] = value
    forms["email.message.Message upper case name"] = msg2
    raw = "".join(f"{k}: {v}\r\n" for k, v in {**other, SPELLINGS[2]: value}.items()).encode() + b"\r\n"
    forms["http.client.HTTPMessage (parsed from bytes)"] = http.client.parse_headers(io.BytesIO(raw))
    return forms


def load_inputs(watch_path: Path):
    deliveries = [json.loads(line) for line in (HERE / "fixtures" / "deliveries.jsonl").read_text("utf-8").splitlines()]
    watched = {}
    for line in watch_path.read_text("utf-8").splitlines():
        row = json.loads(line)
        watched[row["id"]] = row
    return deliveries, watched


def build_cases(deliveries, watched) -> list[Case]:
    cases: list[Case] = []
    run_key = secrets.token_urlsafe(24)  # generated for this run, never printed or written
    # R: the recorded deliveries as received
    for i, d in enumerate(deliveries):
        body = base64.b64decode(d["body_b64"])
        headers = {k: v for k, v in d["headers"]}
        exp = expected_from_json(body)
        cases.append(Case(f"R{i:02d}", "R", body, headers, {"secret": KEY, "max_skew": "3650d"}, "event", exp,
                          watched.get(exp["id"]), d["live_verify_default_skew"]))
    # S: the same bodies, re-signed by this script with a fresh t
    for i, d in enumerate(deliveries):
        body = base64.b64decode(d["body_b64"])
        exp = expected_from_json(body)
        cases.append(Case(f"S{i:02d}", "S", body, {"X-NCA-Signature": header_value(run_key, body)},
                          {"secret": run_key}, "event", exp, watched.get(exp["id"])))
    base = json.loads(base64.b64decode(next(d for d in deliveries if json.loads(base64.b64decode(d["body_b64"]))["type"] == "pod.failed")["body_b64"]))
    variants = {
        "indented, keys sorted": json.dumps(base, indent=2, sort_keys=True).encode(),
        "unknown top-level fields": json.dumps({**base, "seq": 7, "ts": 1, "cell": "c1", "extra": {"n": [1, 2, {"a": None}]}}).encode(),
        "non-ASCII as UTF-8": json.dumps({**base, "data": {"message": "café ☃ \U0001F600 über", "l": ["\u0000a"]}}, ensure_ascii=False).encode(),
        "non-ASCII as escapes": json.dumps({**base, "data": {"message": "café ☃ \U0001F600"}}, ensure_ascii=True).encode(),
        "unknown type, null owners": json.dumps({**base, "type": "custom.thing.v9", "app_id": None, "machine_id": None, "data": {}}).encode(),
        "white space around": b"  \r\n" + json.dumps(base).encode() + b"\n\n",
        "timestamp 1 ms": json.dumps({**base, "timestamp": 1}).encode(),
        "timestamp 4102444800123": json.dumps({**base, "timestamp": 4102444800123}).encode(),
        "id 2**53+1": json.dumps({**base, "id": 2**53 + 1, "cursor": 2**53 + 1}).encode(),
        "job_id and run_id set": json.dumps({**base, "job_id": "nightly", "run_id": "r-0123456789abcdef"}).encode(),
    }
    same_event = {"indented, keys sorted", "unknown top-level fields", "white space around"}  # same event as the watched one
    for i, (name, body) in enumerate(variants.items()):
        cases.append(Case(f"S2{i:02d}", "S", body, {"X-NCA-Signature": header_value(run_key, body)},
                          {"secret": run_key}, "event", expected_from_json(body),
                          watched.get(base["id"]) if name in same_event else None))
    # W: header containers and spellings, over one fresh genuine delivery
    wbody = json.dumps(base).encode()
    wexp = expected_from_json(wbody)
    for i, (name, headers) in enumerate(header_forms(header_value(run_key, wbody)).items()):
        cases.append(Case(f"W{i:02d}", "W", wbody, headers, {"secret": run_key}, "event", wexp))
    # W on a recorded delivery too (explicit skew), one container per kind
    rec = deliveries[3]
    rbody = base64.b64decode(rec["body_b64"])
    rvalue = {k: v for k, v in rec["headers"]}["x-nca-signature"]
    for i, (name, headers) in enumerate(header_forms(rvalue).items()):
        cases.append(Case(f"W1{i:02d}", "W", rbody, headers, {"secret": KEY, "max_skew": "3650d"}, "event", expected_from_json(rbody)))
    # K: skew both ways
    for name, delta_ms, kw in (("4m50s old", -290_000, {}), ("4m50s ahead", +290_000, {}), ("20s old, 30s", -20_000, {"max_skew": "30s"}),
                               ("20s ahead, 30s", +20_000, {"max_skew": "30s"}), ("23h old, 1d", -82_800_000, {"max_skew": "1d"})):
        cases.append(Case(f"K{len([c for c in cases if c.group == 'K']):02d}", "K", wbody,
                          {"X-NCA-Signature": header_value(run_key, wbody, now_ms() + delta_ms)}, {"secret": run_key, **kw}, "event", wexp))
    # V: validly signed, not an event
    for i, body in enumerate((b"[]", b'"x"', b"{not json", b"", b"null", b"1", b"true", b"{}", b'{"id": 1}',
                              b'{"id":1,"cursor":1,"type":"a","timestamp":"x","cluster_id":"c","data":{}}', b"\xff\xfe", b"[" * 5000)):
        cases.append(Case(f"V{i:02d}", "V", body, {"X-NCA-Signature": header_value(run_key, body)}, {"secret": run_key}, "validation"))
    for c in cases:
        c.secret = c.secret or run_key
    run_key_holder.append(run_key)
    return cases


run_key_holder: list[str] = []


def run(cases):
    out = []
    for c in cases:
        try:
            out.append(("event", webhook.verify(c.body, c.headers, secret=c.secret, **c.kwargs)))
        except BaseException as exc:  # noqa: BLE001
            out.append(("exc", exc))
    return out


# -- the audit hook -------------------------------------------------------------------------------------------
BUCKET = "off"
seen = {"measure": [], "sanity": []}
names_seen: collections.Counter = collections.Counter()
FORBIDDEN_EXACT = {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.chmod",
                   "os.system", "os.posix_spawn", "os.fork", "os.forkpty", "subprocess.Popen",
                   "_thread.start_new_thread", "_thread.start_joinable_thread", "http.client.connect", "urllib.Request",
                   "glob.glob", "shutil.copyfile", "tempfile.mkstemp"}


def hook(name, args):
    if BUCKET == "off":
        return
    names_seen[(BUCKET, name)] += 1
    if name in FORBIDDEN_EXACT or name.startswith(("socket.", "ssl.", "os.exec", "os.spawn", "shutil.")):
        seen[BUCKET].append((name, repr(args)[:80]))


def check_equal(label: str, got, want, what: str) -> bool:
    if type(got) is not type(want) or got != want:
        fail(label, f"{what}: got {got!r}, expected {want!r}")
        return False
    return True


def evaluate(cases, results, group_counts, compared):
    for c, (kind, value) in zip(cases, results):
        if c.expect == "validation":
            ok = kind == "exc" and type(value) is E.ValidationError and not isinstance(value, json.JSONDecodeError) \
                and run_key_holder[0] not in str(value) and run_key_holder[0] not in repr(value)
            detail = type(value).__name__ if kind == "exc" else f"returned {type(value).__name__}"
            rows.append((c.cid, c.group, "ok" if ok else "FAIL", f"{c.body[:24]!r} -> {detail}"))
            if not ok:
                fail(c.cid, f"expected ValidationError for {c.body[:24]!r}, got {detail}")
            group_counts[c.group] += ok
            continue
        if kind != "event" or type(value) is not Event:
            detail = f"{type(value).__name__}: {value}" if kind == "exc" else type(value).__name__
            rows.append((c.cid, c.group, "FAIL", detail))
            fail(c.cid, f"expected an Event, got {detail}")
            continue
        good = True
        ts = value.timestamp
        if ts.tzinfo is None or ts.utcoffset() != timedelta(0):
            fail(c.cid, f"timestamp is not aware UTC: {ts!r}")
            good = False
        for field in FIELDS:
            good &= check_equal(c.cid, getattr(value, field), c.expected[field], f"{field} against the JSON text")
            compared["json"] += 1
        if c.watch is not None:
            want = expected_from_watch(c.watch)
            for field in FIELDS:
                good &= check_equal(c.cid, getattr(value, field), want[field], f"{field} against watch event {c.watch['id']}")
                compared["watch"] += 1
        if c.live is not None:
            if not c.live.get("ok"):
                fail(c.cid, f"the receiver's live verify call failed: {c.live}")
                good = False
            else:
                live = c.live["event"]
                live["timestamp"] = datetime.fromisoformat(live["timestamp"])
                for field in FIELDS:
                    good &= check_equal(c.cid, getattr(value, field), live[field], f"{field} against the receiver's live verify")
                    compared["live"] += 1
        rows.append((c.cid, c.group, "ok" if good else "FAIL",
                     f"id={value.id} type={value.type} ts={value.timestamp.isoformat()}"
                     + (f" watch={'yes' if c.watch is not None else 'no'}" if c.group == "R" else "")))
        group_counts[c.group] += good


def main() -> int:
    global BUCKET
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(REPO / "docs/testing/1.2.2-backlog/evidence/assets/PYCOR-028"))
    ap.add_argument("--tag", default=f"py{sys.version_info.major}.{sys.version_info.minor}")
    ap.add_argument("--watch", default=os.environ.get("WATCH") or str(REPO / "docs/testing/1.2.2-backlog/evidence/assets/PYCOR-028/watch.jsonl"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pkg = Path(nca.__file__).resolve().parent
    print(f"SDK under test: {pkg}  package tree sha256 {tree_hash(pkg)}")
    print(f"python {sys.version.split()[0]}  TZ={os.environ.get('TZ')}  time.tzname={time.tzname}  local UTC offset now "
          f"{datetime.now().astimezone().utcoffset()}")
    print(f"Event fields: {[f.name for f in dataclasses.fields(Event)]}")
    if tuple(f.name for f in dataclasses.fields(Event)) != FIELDS:
        fail("fields", f"Event has fields {[f.name for f in dataclasses.fields(Event)]}, the check compares {list(FIELDS)}")

    deliveries, watched = load_inputs(Path(args.watch))
    print(f"fixture: {len(deliveries)} deliveries, {len(watched)} watched events")

    # F: the fixture is genuine
    bad = 0
    for d in deliveries:
        h = {k.lower(): v for k, v in d["headers"]}
        parts = dict(p.split("=", 1) for p in h["x-nca-signature"].split(","))
        if sign(KEY, parts["t"], base64.b64decode(d["body_b64"])) != parts["v1"]:
            bad += 1
    print(f"F: {len(deliveries) - bad} of {len(deliveries)} recorded signatures equal HMAC-SHA256(KEY, t.body) computed here")
    if bad:
        fail("F", f"{bad} recorded signatures do not match")

    cases = build_cases(deliveries, watched)
    print(f"cases: {len(cases)} " + str(dict(collections.Counter(c.group for c in cases))))

    # H: warm-up pass, then the same calls under the hook
    warm = run(cases)
    # Python 3.11 emits no audit event for a thread start, so Thread.start is also wrapped by a counter (3.12+: both).
    starts = [0]
    original_start = threading.Thread.start

    def counting_start(self, *a, **k):
        starts[0] += 1
        return original_start(self, *a, **k)

    sys.addaudithook(hook)
    threading.Thread.start = counting_start  # type: ignore[method-assign]
    threads_before = threading.active_count()
    BUCKET = "measure"
    results = run(cases)
    BUCKET = "off"
    threads_after = threading.active_count()
    starts_measured = starts[0]
    BUCKET = "sanity"
    open(os.devnull, "rb").close()
    s = socket.socket()
    s.close()
    t = threading.Thread(target=lambda: None)
    t.start()
    t.join()
    BUCKET = "off"
    threading.Thread.start = original_start  # type: ignore[method-assign]

    group_counts: collections.Counter = collections.Counter()
    compared: collections.Counter = collections.Counter()
    evaluate(cases, results, group_counts, compared)
    totals = collections.Counter(c.group for c in cases)
    for g in sorted(totals):
        print(f"{g}: {group_counts[g]} of {totals[g]} cases as expected")
        if group_counts[g] != totals[g]:
            fail(g, f"{group_counts[g]} of {totals[g]}")
    print(f"fields compared: {compared['json']} against the JSON text, {compared['watch']} against cluster.watch(), "
          f"{compared['live']} against the receiver's live verify")
    wc = sum(1 for c in cases if c.watch is not None)
    print(f"recorded deliveries with a watch counterpart: {wc} of {len(deliveries)}; no counterpart: "
          f"{[json.loads(base64.b64decode(d['body_b64']))['type'] for d in deliveries if json.loads(base64.b64decode(d['body_b64']))['id'] not in watched]}")
    # the warm-up pass and the measured pass agree
    for c, (k1, v1), (k2, v2) in zip(cases, warm, results):
        same = k1 == k2 and (v1 == v2 if k1 == "event" else type(v1) is type(v2) and str(v1) == str(v2))
        if not same:
            fail(c.cid, "the warm-up pass and the measured pass differ")
    types_seen = sorted({json.loads(base64.b64decode(d["body_b64"]))["type"] for d in deliveries})
    print(f"event types among the recorded deliveries: {len(types_seen)}: {types_seen}")

    # H: verdict
    print(f"H: calls under the hook: {len(cases)}; audit events of the forbidden kinds (socket.*, ssl.*, open, os.listdir, "
          f"os.scandir, subprocess, thread start, ...): {len(seen['measure'])} {seen['measure'][:3]}")
    print(f"H: all audit event names seen under the hook: "
          f"{dict(sorted((n, c) for (b, n), c in names_seen.items() if b == 'measure')) or 'none (no audit event of any name)'}")
    print(f"H: threads before {threads_before}, after {threads_after}; Thread.start calls during the measured pass: {starts_measured}")
    if seen["measure"]:
        fail("H", f"{len(seen['measure'])} forbidden audit events: {seen['measure'][:5]}")
    if threads_before != threads_after or starts_measured:
        fail("H", "the thread count changed or Thread.start was called")
    sanity = {n for (n, _) in seen["sanity"]}
    thread_audit = bool(sanity & {"_thread.start_new_thread", "_thread.start_joinable_thread"})
    print(f"H: detector sanity (an open, a socket and a thread start done by this script after the measured pass): "
          f"audit events {sorted(sanity)}; Thread.start calls counted {starts[0] - starts_measured}; "
          f"audit event for the thread start: {'yes' if thread_audit else 'no (this interpreter emits none)'}")
    if "open" not in sanity or not any(n.startswith("socket.") for n in sanity) or starts[0] - starts_measured != 1:
        fail("H sanity", f"the detectors did not see an open, a socket and a thread start: {sorted(sanity)}, {starts[0]}")
    if sys.version_info >= (3, 12) and not thread_audit:
        fail("H sanity", "the audit hook did not see the thread start")

    with (out / f"cases-{args.tag}.tsv").open("w", encoding="utf-8") as f:
        f.write("case\tgroup\toutcome\tdetail\n")
        for r in rows:
            f.write("\t".join(r) + "\n")
    print(f"{'PASS' if not failures else 'FAIL'}: {len(cases)} cases, {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
