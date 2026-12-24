#!/usr/bin/env python3
"""COR-066: judge the recorded run of `check.py`.

    analyze.py OUT_DIR        writes OUT_DIR/summary.json and OUT_DIR/checks.txt; exit 1 if a
                              required check fails

How a container is matched to an allocation: its labels `nca.alloc` ("app/pod/slot"),
`nca.generation` and `nca.allocated_at` are together the key; a view row has the same three
(`record.instance`, `record.generation`, `record.allocated_at`).

What the view listed at a moment: a view version was written after the last poll that did not see
it (`lo`) and before it was read (`hi`), so a key holds a state from the `lo` of the version that
brought it to the `hi` of the version that changed it, widened by 2 ms on each side for the
millisecond clock of SQLite. A start at time T (the Docker event) is of a listed allocation when the
key is `active` in that machine's view at T. A start that is not is also looked at over the whole
start, from the container's create (or its last exit) to T, how long before T the view had dropped
the key, and at the moment the machine's dockerd logged the `POST /containers/{id}/start` that asked
for it (the second reading; the check at T is the first).
"""
import gzip
import json
import os
import sys
from collections import Counter, defaultdict

SLACK = 0.002
KINDS = ["deploy", "scale", "update", "restart", "stop", "start", "remove", "drain"]


def rows(directory, name):
    path = os.path.join(directory, name)
    opener = open
    if not os.path.exists(path):
        path, opener = path + ".gz", gzip.open
        if not os.path.exists(path):
            return []
    with opener(path, "rt") as f:
        return [json.loads(line) for line in f if line.strip()]


class View:
    """For each key of one machine's view, the times it may have held each state."""

    def __init__(self, lines):
        self.spans = defaultdict(list)      # key -> [[from, to, state]]
        self.versions, self.errors, self.end = 0, 0, {}
        held = {}
        for line in lines:
            if "error" in line:
                self.errors += 1
                continue
            if "end" in line:
                self.end = line
                continue
            self.versions += 1
            for key in line["del"]:
                if key in held:
                    held.pop(key)[1] = line["hi"] + SLACK
            for key, state in line["set"].items():
                if key in held:
                    held[key][1] = line["hi"] + SLACK
                span = [(line["lo"] or line["hi"]) - SLACK, float("inf"), state]
                self.spans[key].append(span)
                held[key] = span

    def listed(self, key, t0, t1, state=None):
        return any(a <= t1 and t0 <= b and (state is None or s == state)
                   for a, b, s in self.spans.get(key, ()))

    def dropped_before(self, key, t):
        """Seconds between the end of the key's last `active` span before t and t."""
        ends = [b for a, b, s in self.spans.get(key, ()) if s == "active" and b < t]
        return round(t - max(ends), 4) if ends else None


def key_of(event):
    if None in (event["alloc"], event["gen"], event["at"]):
        return None
    return f"{event['alloc']}|{event['gen']}|{event['at']}"


def main():
    directory = sys.argv[1]
    meta = rows(directory, "meta.json")[0]
    machines = list(meta["machines"])
    marks = {m["mark"]: m for m in rows(directory, "marks.jsonl")}
    views = {m: View(rows(directory, f"views-{m}.jsonl")) for m in machines}
    events = {m: sorted(rows(directory, f"events-{m}.jsonl"), key=lambda e: e["ns"])
              for m in machines}
    requests = {m: sorted(rows(directory, f"requests-{m}.jsonl"), key=lambda r: r["t"])
                for m in machines}
    api = defaultdict(list)
    for answer in rows(directory, "api.jsonl"):
        api[answer["m"]].append(answer)
    ops = rows(directory, "ops.jsonl")
    seeds = rows(directory, "seeds.jsonl")
    live = rows(directory, "live.jsonl")
    listings = rows(directory, "listings.jsonl")
    idle = rows(directory, "idle.jsonl")
    adoption = rows(directory, "adoption.jsonl")
    final = rows(directory, "final.jsonl")
    retries = (rows(directory, "retries.jsonl") or [{"retries": []}])[0]["retries"]
    strays = {a["stray"] for a in adoption}
    live_window = (marks.get("live-start", {}).get("t", float("inf")),
                   marks.get("live-end", {}).get("t", float("inf")))
    seed_end = marks.get("seeds-end", {}).get("t", float("inf"))

    def part(t):
        if t <= seed_end:
            return "seeds"
        return "live" if live_window[0] <= t <= live_window[1] else "after"

    counts = defaultdict(Counter)
    app_starts = Counter()
    unlisted, explained, unlisted_creates, doubles = [], [], [], []
    existing_at_end, merged = {}, []
    asked_unlisted, unasked, ask_took = [], 0, []
    for m in machines:
        view = views[m]
        asked = defaultdict(list)           # id -> request times not yet matched to a start
        for r in requests[m]:
            asked[r["id"]].append(r["t"])
        existing = defaultdict(set)         # key -> container ids that exist
        ids = {}                            # id -> key
        since = {}                          # id -> create, or last exit
        for e in events[m]:
            t, key, cid = e["ns"] / 1e9, key_of(e), e["id"]
            counts[part(t)][e["e"]] += 1
            merged.append((e["ns"], e["e"], key, m, cid))
            if e["e"] == "create":
                ids[cid], since[cid] = key, t
                existing[key].add(cid)
                if len(existing[key]) > 1:
                    doubles.append({"m": m, "t": t, "key": key, "ids": sorted(existing[key])})
                if cid not in strays and not view.listed(key, t, t, "active"):
                    unlisted_creates.append({"m": m, "t": t, "key": key, "id": cid, "part": part(t)})
            elif e["e"] == "die":
                since[cid] = t
            elif e["e"] == "destroy":
                existing[ids.get(cid, key)].discard(cid)
                ids.pop(cid, None)
            elif e["e"] == "start":
                app_starts[e["alloc"].split("/")[0]] += 1
                # The last request for this container logged before the start: the one that did it.
                before = [r for r in asked[cid] if r <= t + SLACK]
                request = before[-1] if before else None
                for r in before:
                    asked[cid].remove(r)
                if request is None:
                    unasked += 1
                else:
                    ask_took.append(t - request)
                    if not view.listed(key, request, request, "active"):
                        asked_unlisted.append({"m": m, "t": t, "asked": round(request - t, 4), "key": key,
                                               "id": cid, "part": part(t),
                                               "dropped_before_asked": view.dropped_before(key, request),
                                               "ever_listed": bool(view.spans.get(key))})
                if not view.listed(key, t, t, "active"):
                    row = {"m": m, "t": t, "key": key, "id": cid, "part": part(t), "op": e["op"],
                           "asked": None if request is None else round(request - t, 4),
                           "listed_active_when_asked": request is not None
                           and view.listed(key, request, request, "active"),
                           "listed_active_during_start": view.listed(key, since.get(cid, t), t, "active"),
                           "start_took": round(t - since.get(cid, t), 4),
                           "dropped_before": view.dropped_before(key, t),
                           "ever_listed": bool(view.spans.get(key))}
                    unlisted.append(row)
        existing_at_end[m] = sorted(c for held in existing.values() for c in held)

    # The same allocation on two machines at once would be two containers of it as well.
    holders, across = defaultdict(set), []
    for ns, action, key, m, cid in sorted(merged):
        if action == "create":
            holders[key].add((m, cid))
            if len({h[0] for h in holders[key]}) > 1:
                across.append({"t": ns / 1e9, "key": key, "holders": sorted(holders[key])})
        elif action == "destroy":
            holders[key].discard((m, cid))

    absent, twice, api_absent, listed_entries = [], [], 0, 0
    states = Counter()
    gaps = defaultdict(float)
    last = {}
    intervals = []
    for entry in listings:
        m, view = entry["m"], views[entry["m"]]
        if m in last and entry["step"] != 1:
            gaps[m] = max(gaps[m], entry["t0"] - last[m])
            intervals.append(entry["t0"] - last[m])
        last[m] = entry["t0"]
        seen = Counter()
        near = set()
        for answer in api[m]:
            if answer["t0"] <= entry["t1"] + 2.5 and entry["t0"] - 2.5 <= answer["t1"]:
                for pod_id, app, slot, generation, state in answer["pods"] or []:
                    if app is not None:
                        near.add(f"{app}/main/{slot}|{generation}|{pod_id.rsplit(':', 1)[1]}")
        for cid, state, alloc, generation, allocated_at in entry["rows"]:
            key = f"{alloc}|{generation}|{allocated_at}"
            seen[key] += 1
            listed_entries += 1
            states[state] += 1
            if cid not in strays and not view.listed(key, entry["t0"], entry["t1"]):
                absent.append({"m": m, "step": entry["step"], "t0": entry["t0"], "key": key, "id": cid,
                               "state": state})
            api_absent += cid not in strays and key not in near
        twice += [{"m": m, "step": entry["step"], "t0": entry["t0"], "key": k}
                  for k, n in seen.items() if n > 1]

    target = meta["starts_per_seed"]
    per_seed = {s: app_starts.get(f"s{s}", 0) for s in meta["seeds"]}
    done_kinds = {s["seed"]: s["kinds"] for s in seeds}
    errors = Counter((o["op"], (o.get("answer") or "").split(" (request")[0])
                     for o in ops if not o["ok"])
    drains = Counter(o.get("mode") for o in ops if o["op"] == "drain")

    checks = []

    def check(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    check("every configured seed ran", len(seeds) == len(meta["seeds"]),
          f"{len(seeds)} of {len(meta['seeds'])}")
    check(f"at least {target} starts in every seed", per_seed and min(per_seed.values()) >= target,
          f"min {min(per_seed.values())}, median {sorted(per_seed.values())[len(per_seed) // 2]}, "
          f"max {max(per_seed.values())}, total {sum(per_seed.values())}")
    check("all eight operations in every seed",
          all(set(done_kinds.get(s, [])) >= set(KINDS) for s in meta["seeds"]),
          f"{sum(set(done_kinds.get(s, [])) >= set(KINDS) for s in meta['seeds'])} of {len(meta['seeds'])}")
    total_starts = sum(c["start"] for c in counts.values())
    by_part = Counter(u["part"] for u in unlisted)
    check("no start of an allocation the machine's view does not list as active", not unlisted,
          f"{len(unlisted)} of {total_starts} starts (seeds {by_part['seeds']}, live {by_part['live']}, "
          f"after {by_part['after']}); of these, listed active at some moment of the start: "
          f"{sum(u['listed_active_during_start'] for u in unlisted)}")
    check("every start matched to the request dockerd logged for it", total_starts and not unasked,
          f"{total_starts - unasked} of {total_starts}; from request to start: median "
          f"{sorted(ask_took)[len(ask_took) // 2] if ask_took else 0:.3f} s, "
          f"max {max(ask_took, default=0):.3f} s")
    check("(second reading) no start asked for while the view did not list its allocation as active",
          total_starts and not asked_unlisted and not unasked,
          f"{len(asked_unlisted)} of {total_starts - unasked} requests "
          f"(seeds {sum(u['part'] == 'seeds' for u in asked_unlisted)}, "
          f"live {sum(u['part'] == 'live' for u in asked_unlisted)}, "
          f"after {sum(u['part'] == 'after' for u in asked_unlisted)})")
    check("never two containers of one allocation on a machine", not doubles, f"{len(doubles)}")
    check("never one allocation's containers on two machines", not across, f"{len(across)}")
    check("live: 20 steps run and answered", len(live) == len(meta["live_steps"])
          and all(x["ok"] for x in live), f"{len(live)} steps, {sum(not x['ok'] for x in live)} not ok")
    check("live: no listed container of an allocation absent from the view", listings and not absent,
          f"{len(absent)} of {listed_entries} container rows in {len(listings)} listings")
    check("live: no allocation twice in one listing", listings and not twice, f"{len(twice)}")
    idle_events = sum(1 for m in machines for e in events[m]
                      if "idle-start" in marks and marks["idle-start"]["t"] <= e["ns"] / 1e9
                      <= marks["idle-end"]["t"])
    check("idle passes with no change: no container event, same containers",
          idle and idle[0]["before"] == idle[0]["after"] and idle_events == 0,
          f"{idle[0]['seconds'] if idle else 0} s, {idle_events} events")
    if adoption:
        good = 0
        for a in adoption:
            stray_started = any(e["id"] == a["stray"] and e["e"] == "start" for e in events[a["machine"]])
            after = a["of_slot_after"]
            good += (not stray_started and len(after) == 1 and after[0][0] not in (a["stray"], a["listed_before"])
                     and after[0][1] == "running" and after[0][4] == a["listed_at"]
                     and after[0][3] == a["generation"])
        check("(beside the criteria) another allocation of the slot and generation is not adopted",
              good == len(adoption), f"{good} of {len(adoption)} machines")
    check("events add up to the containers there at the end",
          final and all(existing_at_end[m] == sorted(r[0] for r in final[0][m]) for m in machines),
          {m: f"{len(existing_at_end[m])} by events, {len(final[0][m]) if final else '?'} listed"
           for m in machines})
    check("the view observers ran to the end without an error",
          all(v.end and v.errors == 0 for v in views.values()),
          {m: {"versions": v.versions, **v.end} for m, v in views.items()})

    summary = {
        "checks": checks,
        "events_by_part": {k: dict(v) for k, v in counts.items()},
        "starts_per_seed": per_seed,
        "ops": {"total": len(ops), "by_kind": dict(Counter(o["op"] for o in ops)),
                "waited_out": sum(o["wait"] for o in ops),
                "settle_timeouts": sum(o["settled"] is False for o in ops),
                "drains": dict(drains),
                "errors": [[*k, n] for k, n in errors.most_common()]},
        "live": live,
        "live_settle_timeouts": sum(x["settled"] is False for x in live),
        "listing": {"listings": len(listings), "rows": listed_entries, "states": dict(states),
                    "longest_interval_s": {m: round(g, 2) for m, g in gaps.items()},
                    "interval_s": {q: round(sorted(intervals)[min(len(intervals) - 1, int(p * len(intervals)))], 2)
                                   for q, p in (("median", 0.5), ("p99", 0.99))} if intervals else {},
                    "rows_in_no_api_answer_within_2_5_s": api_absent},
        "asked_while_unlisted": asked_unlisted[:200],
        "unlisted_starts": unlisted[:200],
        "creates_not_listed_active": {"count": len(unlisted_creates),
                                      "by_part": dict(Counter(u["part"] for u in unlisted_creates)),
                                      "first": unlisted_creates[:20]},
        "absent_listed": absent[:50], "twice_listed": twice[:50],
        "doubles": doubles[:50], "across": across[:50],
        "adoption": adoption,
        "retries": {"count": len(retries), "first": retries[:10]},
        "marks": list(marks.values()),
    }
    with open(os.path.join(directory, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    failed = 0
    with open(os.path.join(directory, "checks.txt"), "w") as f:
        for c in checks:
            line = f"{'PASS' if c['ok'] else 'FAIL'}  {c['check']}: {c['detail']}"
            failed += not c["ok"]
            print(line)
            f.write(line + "\n")
        print(f"{failed} of {len(checks)} required checks fail")
        f.write(f"{failed} of {len(checks)} required checks fail\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
