#!/usr/bin/env python3
"""VLINK-007: the numbers of a run, by the definitions of EXPECTED.md. `analyze.py OUTDIR`."""
import json
import math
import os
import sys

OUT = sys.argv[1]


def load(name):
    path = os.path.join(OUT, name + ".json")
    if not os.path.exists(path):
        return None
    with open(path) as file:
        return json.load(file)


def calls_of(name):
    with open(os.path.join(OUT, name + ".calls.jsonl")) as file:
        return sorted((json.loads(line) for line in file), key=lambda c: c["t"])


def rank(values, q):
    values = sorted(values)
    return values[math.ceil(q * len(values)) - 1]


def stats(values):
    if not values:
        return None
    return {"n": len(values), "min": min(values), "p50": rank(values, 0.5), "p95": rank(values, 0.95),
            "max": max(values)}


def common(name, info, calls):
    samples = info["samples"]
    return {"gate": {k: info["gate"][k] for k in ("forced", "waited_s", "load1", "uptime")},
            "uptime_end": info["uptime_end"],
            "load1_max_in_part": max((s["load1"] for s in samples), default=None),
            "samples_with_compile": sum(1 for s in samples if s["compile"]),
            "samples": len(samples),
            "link_before": [l.get("state") for l in info["before"]["links"].get("items", [])],
            "link_after": [l.get("state") for l in info["after"]["links"].get("items", [])],
            "leader_term": [[info[k]["leader_id"], info[k]["term"]] for k in ("before", "after")],
            "violations": info["after"]["violations"],
            "calls": len(calls),
            "calls_not_200": [c["seq"] for c in calls if not c.get("open") and (c.get("sent") or {}).get("status") != 200],
            "calls_client_gone": [c["seq"] for c in calls if c.get("client_gone")],
            "max_concurrent": max((c.get("concurrent", 0) for c in calls), default=None)}


def requests(name):
    info = load(name)
    if info is None:
        return None
    calls, results = calls_of(name), info["results"]
    ok = [r for r in results if r.get("answered") and r.get("status") == 200 and r.get("lists_app")]
    latencies = [r["latency_ms"] if r in ok else math.inf for r in results]
    bound = {"atonce": 3000, "control": 3000, "hold": 500}[name]
    gaps = [(b["handed_ms"] - (a["handed_ms"] + a["driver_ms"])) / 1000 for a, b in zip(results, results[1:])]
    ready, after_requests, on_answer_call = [], [], 0
    for r in results:
        rid = r["id"]
        gave = next((c for c in calls if rid in ((c.get("sent") or {}).get("requests") or [])), None)
        brought = next((c for c in calls if any(a.get("id") == rid for a in c.get("answers") or [])), None)
        if gave and brought:
            ready.append(brought["t"] - gave["sent"]["t"])
        if gave:
            if not gave.get("wait"):
                on_answer_call += 1
                continue
            following = next((c for c in calls if c.get("wait") and c["t"] >= gave["sent"]["t"]), None)
            if following:
                after_requests.append(following["t"] - gave["sent"]["t"])
    out = common(name, info, calls)
    out.update({
        "requests": len(results), "failed": len(results) - len(ok), "latency_ms": stats(latencies),
        "bound_ms": bound, "over_bound": sum(1 for v in latencies if v > bound),
        "given": sorted({r.get("given") for r in results}), "count": sorted({r.get("count") for r in results}),
        "first_given_ms": stats([r["first_given_ms"] for r in results if r.get("first_given_ms") is not None]),
        "pause_between_answer_and_next_s": stats([round(g, 3) for g in gaps]),
        "driver_minus_website_ms": stats([round(r["driver_ms"] - r["latency_ms"], 1) for r in ok]),
        "request_sent_to_answer_call_ms": stats(ready),
        "answer_sent_with_requests_to_next_asking_call_ms": stats(after_requests),
        "requests_given_on_an_answer_call": on_answer_call,
    })
    return out


def idle(name):
    info = load(name)
    if info is None:
        return None
    lo, hi = info["window_from_ms"], info["window_to_ms"]
    everything = calls_of(name)
    calls = [c for c in everything if lo <= c["t"] < hi]
    bins = [sum(1 for c in calls if lo + i * 60000 <= c["t"] < lo + (i + 1) * 60000) for i in range(5)]
    sliding = max((sum(1 for d in calls if c["t"] <= d["t"] < c["t"] + 60000) for c in calls), default=0)
    pairs = [(a, b) for a, b in zip(calls, calls[1:]) if not a.get("open")]
    out = common(name, info, calls)
    out.update({
        "window_s": (hi - lo) / 1000, "open_at_mark": info["open_at_mark"], "calls_in_window": len(calls),
        "per_minute": bins, "max_in_any_60s": sliding,
        "kinds": sorted({c["kind"] for c in calls}), "waits": sorted({c.get("wait") for c in calls}),
        "requests_in_answers": sum(len((c.get("sent") or {}).get("requests") or []) for c in calls),
        "held_ms": stats([c["held_ms"] for c in calls if not c.get("open") and "held_ms" in c]),
        "arrival_to_next_arrival_ms": stats([b["t"] - a["t"] for a, b in pairs]),
        "answer_sent_to_next_arrival_ms": stats([b["t"] - a["sent"]["t"] for a, b in pairs if a.get("sent")]),
    })
    return out


summary = {}
direct = load("direct")
if direct:
    summary["direct"] = {"ms": stats(direct["ms"]), "status": sorted(set(direct["status"])),
                         "uptime": direct["gate"]["uptime"], "uptime_end": direct["uptime_end"]}
for part in ("atonce", "idle_atonce", "hold", "idle_hold", "control"):
    value = requests(part) if part in ("atonce", "hold", "control") else idle(part)
    if value:
        summary[part] = value
if "control" in summary:
    calls = calls_of("control")
    asking = [c for c in calls if c.get("wait")]
    summary["control"]["asking_arrival_to_next_ms"] = stats([b["t"] - a["t"] for a, b in zip(asking, asking[1:])])
print(json.dumps(summary, indent=1, default=str))
