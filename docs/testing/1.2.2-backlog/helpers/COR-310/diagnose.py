#!/usr/bin/env python3
"""COR-310: written after the counted run, to say what the refusals of the two whole-run checks are. It reads the
raw files only and changes no check.

    python3 diagnose.py DIR

It asks two things of every refused sample and event: what states the pods were in, and whether the refusal stays
when (a) a pod of a removed app that is still stopping ("draining") needs no new home, and (b) an event is judged
against the last sample before it instead of the first one after it.
"""
import bisect
import collections
import contextlib
import io
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
A = {"__file__": str(HERE / "analyze.py"), "__name__": "analyze"}
sys.argv = [sys.argv[0], sys.argv[1]]
with contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(SystemExit):
    exec(compile((HERE / "analyze.py").read_text(), "analyze.py", "exec"), A)
SAMPLES, EVENTS, MARKS, TIMES = A["SAMPLES"], A["EVENTS"], A["MARKS"], A["TIMES"]
removable, held, signature, state_of, oracle = (A[k] for k in ("removable", "held", "signature", "state_of",
                                                                "oracle"))


def without_stopping(sample, chosen):
    """As the oracle, but a "draining" pod on a removed machine needs no new home (it still takes room elsewhere)."""
    if not chosen:
        return True
    state = state_of(sample)
    state["pods"] = [p for p, row in zip(state["pods"], sample["p"]) if not (row[5] == "draining" and p["m"] in chosen)]
    return oracle.removable(state, sorted(chosen))


def open_set(sample, event):
    """The machines whose open episode had its event when `event` was made, and the event's machine."""
    return {x["machine"] for x in EVENTS if x["timestamp"] <= event["timestamp"]
            and sample["m"].get(x["machine"], {}).get("idle_since") == x["data"]["idle_since"]} | {event["machine"]}


start = [u[0] for u in A["META"]["uptime"] if u[1] == "random start"]
RANDOM_FROM = start[0] if start else float("inf")
phase = lambda t: "random" if t >= RANDOM_FROM else "fixtures"

previous, since = None, None
count = collections.Counter()
stretch = []
for s in SAMPLES:
    sig = signature(s)
    if sig != previous:
        previous, since = sig, s["t"]
    stable = "stable" if s["t"] - since >= A["STABLE"] else "changing"
    count[phase(s["t"]), stable, "samples"] += 1
    if removable(s, held(s)):
        continue
    count[phase(s["t"]), stable, "refused"] += 1
    states = collections.Counter(p[5] for p in s["p"])
    if not without_stopping(s, held(s)):
        count[phase(s["t"]), stable, "refused also without stopping pods"] += 1
    elif stable == "stable":
        stretch.append((round(s["t"], 1), sorted(held(s)), dict(states)))
print("samples by phase and stability:")
for key in sorted(count):
    print("  ", " / ".join(key), count[key])
print("stable samples refused and accepted once stopping pods need no home (time, set, states of all pods):")
for row in stretch:
    print("  ", row)

print("refused events (id, machine, set, accepted by the sample before, by it without stopping pods, "
      "accepted by the sample after, pod states before, after, phase):")
refused = before_ok = 0
for e in EVENTS:
    t = e["timestamp"] / 1000
    i = bisect.bisect_left(TIMES, t)
    if i >= len(SAMPLES):
        continue
    b, a = SAMPLES[i - 1], SAMPLES[i]
    if removable(a, open_set(a, e)):
        continue
    refused += 1
    ok = removable(b, open_set(b, e))
    ok2 = ok or without_stopping(b, open_set(b, e))
    before_ok += ok2
    print("  ", e["id"], e["machine"], sorted(open_set(a, e)), f"before {ok} ({b['t'] - t:+.2f} s)", ok2,
          f"after {removable(a, open_set(a, e))} ({a['t'] - t:+.2f} s)",
          dict(collections.Counter(p[5] for p in b["p"])), dict(collections.Counter(p[5] for p in a["p"])), phase(t))
print(f"{refused} refused events; {before_ok} of them accepted by the sample before once stopping pods need no home")
ev = collections.Counter(phase(e["timestamp"] / 1000) for e in EVENTS)
print("events by phase:", dict(ev))
sizes = collections.Counter((m["kind"], len(m["reported"])) for m in MARKS if "reported" in m)
print("windows by (kind, number reported):", dict(sorted(sizes.items())))
print("a1 reported:", dict(collections.Counter(m["reported"][0] for m in MARKS if m["kind"] == "a1" and m["reported"])))
print("b reported:", dict(collections.Counter(",".join(m["reported"]) for m in MARKS if m["kind"] == "b")))
