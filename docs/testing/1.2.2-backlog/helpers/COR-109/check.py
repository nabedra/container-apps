#!/usr/bin/env python3
"""COR-109 judgement. Reads the raw data of one run and prints one line per check; exit 0 when every required check holds.

    check.py OUTDIR            (files may be gzipped: round-NN.json.gz, rx.jsonl.gz, ...)

The definitions are those of EXPECTATIONS.md, written before the run. Per seed (the 20 seeds, or those seeds.json names):
  S1 received ids equal the matching ids of the event list, in cursor order (list equality, both in the order the receiver got the
     complete requests and in the order it answered them after its seeded pause)
     - with the counts it is made of: missing, duplicates, out of order (a receipt whose id is lower than an earlier one's), counted in
       each of the two orders
  S2 each body, parsed, equals the event of that id in GET /v3/events (dict equality)
  S3 every receipt is within 5000 ms of the event's commit time (receipt time at the receiver minus the event's timestamp)
  S4 the next request reached the receiver only after the receiver had answered the previous one (0 overlaps)
  S5 the event list after the webhook's start holds at least 500 events, of all 10 types, and the webhook's 4 types matched at least once
  S6 the delivery list of the API holds one row per matching event, state delivered, attempts 1, and no other row
  S7 the stored state of the three controllers agrees: the cursor is the same on all three and at or past the last matching id,
     the delivery rows are all delivered with 1 attempt, 0 dead letters, 0 open claims, the newest event is the same on all three
  S8 every request is a POST with a JSON body, X-NCA-Event-Id = the body's id, X-NCA-Delivery-Id = "<webhook>:<id>", signed, from a machine address
Live part: L1 the receiver outside the cluster got exactly the pod.ready events of the deploy, in cursor order, none twice, none missing;
  L2 bodies equal the listed events; L3 each within 5 s; L4 from machine addresses; L5 the events name the pods the app listed.
"""
import gzip
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.117")
MACHINES = {f"{SUBNET}.1{i}" for i in range(1, 5)}
BOUND_MS = 5000


def read(name):
    for p in (OUT / name, OUT / (name + ".gz")):
        if p.exists():
            return (gzip.open(p, "rt", encoding="utf-8") if p.suffix == ".gz" else open(p, encoding="utf-8")).read()
    raise FileNotFoundError(name)


def jread(name):
    return json.loads(read(name))


def jlines(name):
    return [json.loads(x) for x in read(name).splitlines() if x.strip()]


def body_of(row):
    try:
        b = json.loads(row["body"])
        return b if isinstance(b, dict) else None
    except ValueError:
        return None


def judge_rows(rows, events_by_id, expected, hook):
    """The checks that are the same for a seed and for the live part. rows are in arrival order."""
    bodies = [body_of(r) for r in rows]
    got = [b.get("id") if b else None for b in bodies]
    missing = sorted(set(expected) - set(got))
    dup = len(got) - len(set(got))
    extra = sorted(set(g for g in got if g not in expected), key=lambda x: (x is None, x))
    def inversions(ids):
        """Receipts whose id is lower than the id of an earlier receipt."""
        n, top = 0, None
        for g in ids:
            if g is None:
                continue
            if top is not None and g < top:
                n += 1
            top = g if top is None else max(top, g)
        return n

    ooo = inversions(got)
    got_ack = [(body_of(r) or {}).get("id") for r in sorted(rows, key=lambda r: r["m"])]
    ooo_ack = inversions(got_ack)
    body_bad = [g for g, b in zip(got, bodies) if b is None or g not in events_by_id or b != events_by_id[g]]
    lat = [r["t_in_ns"] / 1e6 - events_by_id[g]["timestamp"] for r, g in zip(rows, got) if g in events_by_id]
    overlaps = sum(1 for a, b in zip(rows, rows[1:]) if b["t_in_ns"] < a["t_out_ns"])
    hdr_bad = []
    for r, g in zip(rows, got):
        ok = (r["method"] == "POST" and (r["content_type"] or "").startswith("application/json")
              and r["event_id_header"] == str(g) and r["delivery_id_header"] == f"{hook}:{g}" and r["signed"]
              and r["source"] in MACHINES) if hook else (r["method"] == "POST" and r["source"] in MACHINES)
        if not ok:
            hdr_bad.append(g)
    return {"received": len(rows), "got": got, "got_in_answer_order": got_ack, "ids_equal": got == expected and got_ack == expected,
            "missing": missing, "duplicates": dup, "extra": extra,
            "out_of_order_arrival": ooo, "out_of_order_answered": ooo_ack, "out_of_order": ooo + ooo_ack, "bodies_bad": body_bad, "latency_ms_max": round(max(lat), 1) if lat else None,
            "latency_ms_min": round(min(lat), 1) if lat else None,
            "latency_ms_median": round(sorted(lat)[len(lat) // 2], 1) if lat else None,
            "latency_over_bound": sum(1 for x in lat if x > BOUND_MS), "overlaps": overlaps, "headers_bad": hdr_bad,
            "sources": sorted({r["source"] for r in rows})}


def ran():
    """The seeds and the live part this directory holds (all of them when it says nothing)."""
    try:
        return jread("seeds.json")
    except FileNotFoundError:
        return {"seeds": list(P.SEEDS), "live": True}


def main():
    rx = jlines("rx.jsonl")
    seeds, live = ran()["seeds"], ran()["live"]
    res = {"seeds": {}, "live": {}}
    fails = []
    for seed in seeds:
        hook = P.wid(seed)
        rd = jread(f"round-{seed:02d}.json")
        st = jread(f"state-{seed:02d}.json")
        types = rd["plan"]["events"]
        events = rd["events"]
        by_id = {e["id"]: e for e in events}
        expected = sorted(e["id"] for e in events if e["type"] in types)
        rows = sorted((r for r in rx if r["path"] == f"/s{seed:02d}"), key=lambda r: r["n"])
        j = judge_rows(rows, by_id, expected, hook)
        type_counts = {t: sum(1 for e in events if e["type"] == t) for t in P.TYPES}
        j["events"] = len(events)
        j["matching"] = len(expected)
        j["type_counts"] = type_counts
        j["other_types"] = sorted({e["type"] for e in events} - set(P.TYPES))
        j["topup_pairs"] = rd["topup_pairs"]
        j["worker_errors"] = len(rd["errors"])
        j["delay_ms_max"] = max((r["delay_ms"] for r in rows), default=None)
        dl = {d["event_id"]: d for d in rd["deliveries"]}
        j["deliveries_bad"] = sorted(i for i in expected if not (i in dl and dl[i]["state"] == "delivered" and dl[i]["attempts"] == 1))
        j["deliveries_extra"] = sorted(set(dl) - set(expected))
        last = max(expected) if expected else 0
        newest = max(by_id) if by_id else 0
        cur = {m: [x["seq"] for x in st[m]["cursor"]] for m in P.CONTROLLERS}
        same_cursor = len({json.dumps(v) for v in cur.values()}) == 1
        cur_val = cur["m1"][0] if cur["m1"] else None
        deliv_ok = all(st[m]["delivery"] == [{"state": "delivered", "attempts": 1, "n": len(expected)}] for m in P.CONTROLLERS)
        j["stored"] = {"cursor": cur, "same_on_three": same_cursor, "delivery_rows_ok": deliv_ok,
                       "dead_letters": [st[m]["dead_letters"][0]["n"] for m in P.CONTROLLERS],
                       "open_claims": [st[m]["claims"][0]["n"] for m in P.CONTROLLERS],
                       "newest_event": [st[m]["newest_event"][0]["seq"] for m in P.CONTROLLERS]}
        s = {
            "S1": j["ids_equal"],
            "S2": not j["bodies_bad"] and len(rows) > 0,
            "S3": j["latency_over_bound"] == 0 and j["latency_ms_max"] is not None,
            "S4": j["overlaps"] == 0,
            "S5": len(events) >= P.TARGET_EVENTS and all(v > 0 for v in type_counts.values()) and len(expected) > 0
                  and rd["delivered_all_seen"],
            "S6": not j["deliveries_bad"] and not j["deliveries_extra"] and len(rd["deliveries"]) == len(expected),
            "S7": same_cursor and cur_val is not None and last <= cur_val <= newest and deliv_ok
                  and set(j["stored"]["dead_letters"]) == {0} and set(j["stored"]["open_claims"]) == {0}
                  and len(set(j["stored"]["newest_event"])) == 1 and j["stored"]["newest_event"][0] >= newest,
            "S8": not j["headers_bad"],
        }
        j["checks"] = s
        res["seeds"][seed] = j
        for k, v in s.items():
            if not v:
                fails.append(f"seed {seed} {k}")
    # live part
    if live:
        lv = jread("live.json")
        by_id = {e["id"]: e for e in lv["events"]}
        expected = sorted(e["id"] for e in lv["events"] if e["type"] == "pod.ready")
        rows = sorted((r for r in rx if r["path"] == "/live"), key=lambda r: r["n"])
        j = judge_rows(rows, by_id, expected, None)
        pod_ids = set()
        for p in lv["pods"]:
            pod_ids.add(p.get("id") or p.get("pod_id"))
        named = {e["data"].get("pod_id") for e in lv["events"] if e["type"] == "pod.ready"}
        machines = sorted({p.get("machine_id") for p in lv["pods"]})
        j.update({"pod_ready_events": len(expected), "pod_ids_listed": sorted(x for x in pod_ids if x), "pod_ids_named": sorted(x for x in named if x),
                  "machines_of_pods": machines, "delays_ms_max": max((r["delay_ms"] for r in rows), default=None),
                  "types_received": sorted({(body_of(r) or {}).get("type") for r in rows})})
        lc = {"L1": j["ids_equal"] and len(expected) >= 3, "L2": not j["bodies_bad"] and len(rows) > 0,
              "L3": j["latency_over_bound"] == 0 and j["latency_ms_max"] is not None, "L4": not j["headers_bad"],
              "L5": named == {x for x in pod_ids if x} or named <= {x for x in pod_ids if x},
              "L6": j["types_received"] == ["pod.ready"]}
        j["checks"] = lc
        res["live"] = j
        for k, v in lc.items():
            if not v:
                fails.append(f"live {k}")
    tot = lambda key: sum(res["seeds"][s][key] for s in seeds)  # noqa: E731
    res["totals"] = {"events_listed": tot("events"), "matching": tot("matching"), "received": tot("received"),
                     "missing": sum(len(res["seeds"][s]["missing"]) for s in seeds), "duplicates": tot("duplicates"),
                     "out_of_order": tot("out_of_order"), "out_of_order_arrival": tot("out_of_order_arrival"),
                     "out_of_order_answered": tot("out_of_order_answered"), "overlaps": tot("overlaps"),
                     "seeds_with_out_of_order": sum(1 for s in seeds if res["seeds"][s]["out_of_order"] > 0),
                     "latency_ms_max": max(res["seeds"][s]["latency_ms_max"] or 0 for s in seeds),
                     "seeds_passing_all": sum(1 for s in seeds if all(res["seeds"][s]["checks"].values()))}
    res["fails"] = fails
    (OUT / "results.json").write_text(json.dumps(res, indent=1, sort_keys=True))
    for s in seeds:
        j = res["seeds"][s]
        print(f"seed {s:2d} types={','.join(P.plan(s)['events'])} events={j['events']} matching={j['matching']} received={j['received']} "
              f"missing={len(j['missing'])} dup={j['duplicates']} ooo_arrival={j['out_of_order_arrival']} ooo_answered={j['out_of_order_answered']} "
              f"overlaps={j['overlaps']} "
              f"lat_max={j['latency_ms_max']}ms checks={''.join('1' if v else '0' for v in j['checks'].values())}")
    print("live", {k: v for k, v in res["live"].items() if k not in ("got",)} if live else "not run here")
    print("totals", res["totals"])
    print("failed checks:", fails if fails else "none")
    print("NEGATIVE-CONTROL SIGNAL: out-of-order receipts =", res["totals"]["out_of_order"], "in", res["totals"]["seeds_with_out_of_order"], "of", len(seeds), "seeds")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
