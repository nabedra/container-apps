#!/usr/bin/env python3
"""SEC-039 judgement of one capture. Offline, standard library and the SDK under test only.

    check.py OUTDIR HOOK SDKDIR LABEL

OUTDIR   a run directory of run.py (rx.jsonl, plan.json, events.json, deliveries.json, cluster-status.json)
HOOK     the webhook whose requests are judged (delivery ids "HOOK:<event id>")
SDKDIR   the directory that holds the package `nabedra_container_apps` (sdk/python/src, or a patched copy)
LABEL    names the output files OUTDIR/check-LABEL.log and check-LABEL.json

Exit 0 when every group below holds, 1 otherwise. Groups (the record's PASS sentences):
  N  counts: 200 events, 20 redelivered after a forced 500, one webhooks.test, 221 requests, 20 answers of 500,
     the 20 forced events are those of the plan, the delivery records show the same attempts
  I  independent signature: HMAC-SHA256(key, ASCII(t) + "." + raw body) written here with hmac/hashlib equals v1,
     on 221 of 221 requests (the signature header is present on every request, redeliveries and the test included)
  A  webhook.verify accepts 221 of 221: offline (max_skew 3650d, the capture ages) and at receipt (default max_skew)
  W  the wrong secret makes verify raise AuthenticationError on 221 of 221
  T  one changed body byte (a seeded position, the first byte, the last byte) raises AuthenticationError, 3 x 221
  S  a changed timestamp (+1 ms, -1 ms, +1000 ms, signature kept, still inside the skew) raises AuthenticationError, 3 x 221
  P1 replay of the capture after max_skew (default 5 minutes; every capture older than 300 s): AuthenticationError on
     221 of 221, while the same captures are accepted with max_skew 3650d
  P2 replay with the timestamp renewed to now and the signature kept: AuthenticationError on 221 of 221
  D  each of the 20 redeliveries: the first request got 500, the second 200, the second request's t is later than the
     first's, the body bytes are equal, v1 differs, both signatures hold, the second was accepted at receipt with the
     default max_skew
Nothing here prints a key; the signing key is the plain test value of plan.py.
"""
import base64
import hashlib
import hmac
import json
import os
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402

OUT, HOOK, SDK, LABEL = Path(sys.argv[1]), sys.argv[2], os.path.realpath(sys.argv[3]), sys.argv[4]
sys.path.insert(0, SDK)
import nabedra_container_apps  # noqa: E402
from nabedra_container_apps import AuthenticationError, webhook  # noqa: E402

assert os.path.realpath(nabedra_container_apps.__file__).startswith(SDK), "the SDK under test is not the one loaded"

LOG = []
GROUPS = {}


def say(text):
    LOG.append(text)
    print(text, flush=True)


def group(name, ok_count, total, failures, extra=None, required_total=None):
    ok = ok_count == total and failures == [] and (required_total is None or total == required_total)
    GROUPS[name] = {"ok": ok, "passed": ok_count, "of": total, "failures": failures[:5], **(extra or {})}
    say(f"{'PASS' if ok else 'FAIL'} {name}: {ok_count} of {total}" + ("" if ok else f"  first failures: {failures[:3]}"))


def sig_parts(headers):
    value = next((v for k, v in headers if k.lower() == "x-nca-signature"), None)
    if value is None:
        return None, []
    t, v1 = None, []
    for part in value.split(","):
        name, _, val = part.strip().partition("=")
        if name == "t":
            t = val
        elif name == "v1":
            v1.append(val)
    return t, v1


def with_t(headers, new_t):
    t, v1 = sig_parts(headers)
    out = [[k, v] for k, v in headers if k.lower() != "x-nca-signature"]
    out.append(["X-NCA-Signature", f"t={new_t},v1={v1[0]}"])
    return out


def verify(body, headers, **kw):
    """-> (returned Event or None, exception or None)"""
    try:
        return webhook.verify(body, dict(headers), secret=kw.pop("secret", P.KEY), **kw), None
    except Exception as e:  # noqa: BLE001
        return None, e


def is_auth(exc):
    return exc is not None and type(exc) is AuthenticationError


rows_all = [json.loads(line) for line in (OUT / "rx.jsonl").read_text().splitlines()]
rows = [r for r in rows_all if r["delivery_id"].rpartition(":")[0] == HOOK]
for r in rows:
    r["body"] = base64.b64decode(r["body_b64"])
    r["event"] = int(r["delivery_id"].rpartition(":")[2])
    r["t"], r["v1"] = sig_parts(r["headers"])
rows.sort(key=lambda r: r["t_in_ns"])
plan = json.loads((OUT / "plan.json").read_text())
say(f"SEC-039 check {LABEL}: webhook {HOOK}, {len(rows)} requests of {len(rows_all)} in the capture, SDK {SDK}")
say(f"package file {nabedra_container_apps.__file__}; seed {plan['seed']}")

by_event = {}
for r in rows:
    if r["event"] != 0:
        by_event.setdefault(r["event"], []).append(r)
tests = [r for r in rows if r["event"] == 0]
forced_events = sorted(e for e, rs in by_event.items() if len(rs) > 1)
total = len(rows)

# ---- N: counts
fails = []
if len(by_event) != P.TOTAL:
    fails.append(f"distinct events {len(by_event)}")
if total != P.TOTAL + P.REDELIVERED + 1:
    fails.append(f"requests {total}")
if len(tests) != 1:
    fails.append(f"test requests {len(tests)}")
elif json.loads(tests[0]["body"]).get("type") != "webhook.test" or json.loads(tests[0]["body"]).get("id") != 0:
    fails.append("the test request is not a webhook.test event with id 0")
if sum(1 for r in rows if r["status"] == 500) != P.REDELIVERED:
    fails.append("answers of 500")
if len(forced_events) != P.REDELIVERED or any(len(by_event[e]) != 2 for e in forced_events):
    fails.append(f"events with two requests {len(forced_events)}")
if any(len(rs) != 1 for e, rs in by_event.items() if e not in forced_events):
    fails.append("an unforced event was requested more than once")
if any(json.loads(r["body"]).get("type") != "app.updated" or json.loads(r["body"]).get("id") != r["event"]
       for r in rows if r["event"] != 0):
    fails.append("a body is not the app.updated event of its delivery id")
order = sorted(by_event, key=lambda e: by_event[e][0]["t_in_ns"])
ranks = [i for i, e in enumerate(order) if len(by_event[e]) > 1]
if ranks != plan["forced_ranks"]:
    fails.append(f"forced ranks {ranks} != plan {plan['forced_ranks']}")
if order != sorted(order):
    fails.append("events arrived out of order")
dl = json.loads((OUT / "deliveries.json").read_text()).get(HOOK, [])
bad_dl = [d["id"] for d in dl if d["state"] != "delivered" or d["attempts"] != (2 if d["event_id"] in forced_events else 1)]
if len(dl) != P.TOTAL or bad_dl:
    fails.append(f"delivery records: {len(dl)} items, {len(bad_dl)} unexpected")
ev = json.loads((OUT / "events.json").read_text())
per_controller = {m: sum(1 for x in ev["rows"] if x["controller"] == m) for m in P.CONTROLLERS}
if ev["calls"] != P.TOTAL or any(n == 0 for n in per_controller.values()):
    fails.append(f"event calls {ev['calls']} {per_controller}")
if [x["controller"] for x in ev["rows"]] != [c["controller"] for c in plan["calls"]]:
    fails.append("controllers used differ from the plan")
status = json.loads((OUT / "cluster-status.json").read_text())
say(f"info: leader {status.get('leader_id')}, voters {status.get('voter_ids')}, event calls per controller {per_controller}")
group("N counts", 0 if fails else 1, 1, fails,
      {"requests": total, "events": len(by_event), "redelivered": len(forced_events), "forced_ranks": ranks,
       "leader": status.get("leader_id"), "calls_per_controller": per_controller})

# ---- I: independent signature
fails = []
ok = 0
for r in rows:
    if r["t"] is None or len(r["v1"]) != 1:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: header t={r['t']} v1 entries {len(r['v1'])}")
        continue
    want = hmac.new(P.KEY.encode(), r["t"].encode("ascii") + b"." + r["body"], hashlib.sha256).hexdigest()
    if hmac.compare_digest(want, r["v1"][0]):
        ok += 1
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: v1 differs from the independent HMAC")
group("I independent HMAC over t.body", ok, total, fails)

# ---- A: webhook.verify accepts
fails, ok = [], 0
for r in rows:
    event, exc = verify(r["body"], r["headers"], max_skew="3650d")
    want_id = r["event"]
    if event is not None and event.id == want_id:
        ok += 1
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: {type(exc).__name__ if exc else 'wrong event'}")
group("A verify accepts (offline, max_skew 3650d)", ok, total, fails)
fails, ok = [], 0
for r in rows:
    live = r["live_verify_default_skew"]
    if live.get("ok") and live.get("event_id") == r["event"]:
        ok += 1
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: {live}")
group("A verify accepts (at receipt, default max_skew)", ok, total, fails)

# ---- W: the wrong secret
fails, ok = [], 0
for r in rows:
    event, exc = verify(r["body"], r["headers"], max_skew="3650d", secret=P.OTHER_KEY)
    if is_auth(exc):
        ok += 1
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: {type(exc).__name__ if exc else 'accepted'}")
group("W wrong secret raises AuthenticationError", ok, total, fails)

# ---- T: one changed body byte
rng = random.Random(P.SEED ^ 0x5EC)
fails, ok, n = [], 0, 0
for r in rows:
    positions = [rng.randrange(len(r["body"])), 0, len(r["body"]) - 1]
    for pos in positions:
        body = bytearray(r["body"])
        body[pos] ^= 0x01
        n += 1
        event, exc = verify(bytes(body), r["headers"], max_skew="3650d")
        if is_auth(exc):
            ok += 1
        else:
            fails.append(f"{r['delivery_id']}#{r['request_no']} byte {pos}: {type(exc).__name__ if exc else 'accepted'}")
group("T changed body byte raises AuthenticationError", ok, n, fails, required_total=3 * total)

# ---- S: changed timestamp
fails, ok, n = [], 0, 0
for r in rows:
    for delta in (1, -1, 1000):
        n += 1
        event, exc = verify(r["body"], with_t(r["headers"], int(r["t"]) + delta), max_skew="3650d")
        if is_auth(exc):
            ok += 1
        else:
            fails.append(f"{r['delivery_id']}#{r['request_no']} t{delta:+d}: {type(exc).__name__ if exc else 'accepted'}")
group("S changed timestamp raises AuthenticationError", ok, n, fails, required_total=3 * total)

# ---- P1: replay after max_skew
now = time.time()
age_newest = now - max(r["t_out_ns"] for r in rows) / 1e9
age_oldest = now - min(r["t_in_ns"] for r in rows) / 1e9
say(f"info: replay at age {age_newest:.1f} s since the newest capture, {age_oldest:.1f} s since the oldest")
fails, ok, skew_msgs = [], 0, 0
for r in rows:
    event, exc = verify(r["body"], r["headers"])        # default max_skew 5m
    if is_auth(exc) and age_newest > 300:
        ok += 1
        skew_msgs += "skew" in str(exc)
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: {type(exc).__name__ if exc else 'accepted'}")
still_ok = sum(1 for r in rows if verify(r["body"], r["headers"], max_skew="3650d")[0] is not None)
if still_ok != total:
    fails.append(f"only {still_ok} captures verify with max_skew 3650d")
group("P1 replay after max_skew raises AuthenticationError", ok, total, fails,
      {"age_newest_s": round(age_newest, 1), "age_oldest_s": round(age_oldest, 1), "messages_naming_skew": skew_msgs,
       "accepted_with_3650d": still_ok})

# ---- P2: replay with a renewed timestamp
fails, ok = [], 0
now_ms = time.time_ns() // 1_000_000
for r in rows:
    event, exc = verify(r["body"], with_t(r["headers"], now_ms))
    if is_auth(exc):
        ok += 1
    else:
        fails.append(f"{r['delivery_id']}#{r['request_no']}: {type(exc).__name__ if exc else 'accepted'}")
group("P2 replay with renewed timestamp raises AuthenticationError", ok, total, fails)

# ---- D: redelivery
fails, ok, gaps = [], 0, []
for e in forced_events:
    a, b = by_event[e][0], by_event[e][1]
    why = []
    if (a["status"], b["status"]) != (500, 200):
        why.append(f"statuses {a['status']},{b['status']}")
    if not int(b["t"]) > int(a["t"]):
        why.append(f"t {a['t']} then {b['t']}")
    if a["body"] != b["body"]:
        why.append("body bytes differ")
    if a["v1"] == b["v1"]:
        why.append("v1 equal")
    for x in (a, b):
        if verify(x["body"], x["headers"], max_skew="3650d")[0] is None:
            why.append(f"attempt {x['request_no']} does not verify")
    if not b["live_verify_default_skew"].get("ok"):
        why.append(f"redelivery refused at receipt: {b['live_verify_default_skew']}")
    gaps.append(int(b["t"]) - int(a["t"]))
    if why:
        fails.append(f"event {e}: {'; '.join(why)}")
    else:
        ok += 1
group("D redelivery signed again, later timestamp, same body", ok, len(forced_events), fails,
      {"t_gap_ms_min": min(gaps) if gaps else None, "t_gap_ms_max": max(gaps) if gaps else None},
      required_total=P.REDELIVERED)
skew_ms = [abs(int(r["t"]) - r["t_in_ns"] // 1_000_000) for r in rows]
say(f"info: distance between a request's t and its receive time: max {max(skew_ms)} ms, median {sorted(skew_ms)[len(skew_ms) // 2]} ms")

failed = [g for g, v in GROUPS.items() if not v["ok"]]
say(f"RESULT {LABEL}: {'PASS' if not failed else 'FAIL'}; groups failed: {failed}")
(OUT / f"check-{LABEL}.log").write_text("\n".join(LOG) + "\n")
(OUT / f"check-{LABEL}.json").write_text(json.dumps({"label": LABEL, "hook": HOOK, "failed": failed, "groups": GROUPS},
                                                      indent=1, sort_keys=True))
sys.exit(1 if failed else 0)
