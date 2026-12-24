#!/usr/bin/env python3
"""A breakdown of one run of `check.py`, written after the counted run. It judges nothing: the
checks are `analyze.py`'s. It lists what is behind them.

    detail.py OUT_DIR        writes OUT_DIR/detail.json, unlisted-starts.tsv and unlisted-creates.tsv

`create-requests-<machine>.log[.gz]` and `stop-requests-<machine>.log[.gz]` (optional) are the
`Calling POST /containers/create` and `.../stop` or `/kill` lines of a machine's dockerd journal,
read from the cluster after the run. A create event is matched to the last create request for its
container name before it, a start to the first stop request for its container after it.
"""
import calendar
import gzip
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

from analyze import SLACK, View, key_of, rows


def lines(directory, name):
    for path, opener in ((os.path.join(directory, name), open), (os.path.join(directory, name + ".gz"), gzip.open)):
        if os.path.exists(path):
            with opener(path, "rt") as f:
                return f.read().splitlines()
    return []


def stamp(text):
    seconds, _, fraction = text.partition(".")
    return calendar.timegm(time.strptime(seconds.rstrip("Z"), "%Y-%m-%dT%H:%M:%S")) + float("0." + (fraction.rstrip("Z") or "0"))


def spread(values):
    v = sorted(values)
    if not v:
        return None
    at = lambda p: round(v[min(len(v) - 1, int(p * len(v)))], 4)  # noqa: E731
    return {"n": len(v), "min": at(0), "median": at(0.5), "p90": at(0.9), "p99": at(0.99), "max": at(1)}


def main():
    directory = sys.argv[1]
    machines = list(rows(directory, "meta.json")[0]["machines"])
    starts_out, creates_out = [], []
    margins, ran, asked_spread, windows, stop_after = [], [], [], [], []
    strays = {a["stray"] for a in rows(directory, "adoption.jsonl")}
    inside_window = 0
    for m in machines:
        raw = rows(directory, f"views-{m}.jsonl")
        view = View(raw)
        leaves = defaultdict(list)          # key -> [(lo, hi)] of the changes that ended `active`
        held = {}
        for line in raw:
            if "set" not in line:
                continue
            windows.append(line["hi"] - (line["lo"] or line["hi"]))
            gone = [k for k in line["del"]] + [k for k, s in line["set"].items() if s != "active"]
            for k in gone:
                if held.get(k) == "active":
                    leaves[k].append((line["lo"], line["hi"]))
            for k in line["del"]:
                held.pop(k, None)
            held.update(line["set"])
        events = sorted(rows(directory, f"events-{m}.jsonl"), key=lambda e: e["ns"])
        requests = defaultdict(list)
        for r in sorted(rows(directory, f"requests-{m}.jsonl"), key=lambda r: r["t"]):
            requests[r["id"]].append(r["t"])
        created = defaultdict(list)
        for text in lines(directory, f"create-requests-{m}.log"):
            found = re.search(r'time="([^"]+)".*containers/create\?name=([^" ]+)', text)
            if found:
                created[found[2]].append(stamp(found[1]))
        stops = defaultdict(list)
        for text in lines(directory, f"stop-requests-{m}.log"):
            found = re.search(r'time="([^"]+)".*containers/([0-9a-f]+)/(stop|kill)', text)
            if found:
                stops[found[2][:12]].append(stamp(found[1]))
        died = {}
        for e in events:
            if e["e"] == "die":
                died.setdefault((e["id"], "die"), []).append(e["ns"] / 1e9)
        since = {}
        for e in events:
            t, key, cid = e["ns"] / 1e9, key_of(e), e["id"]
            if e["e"] == "create":
                since[cid] = t
                name = f"nca-{e['alloc'].replace('/', '-')}-g{e['gen']}"
                before = [r for r in created[name] if r <= t + SLACK]
                request = before[-1] if before else None
                for r in before:
                    created[name].remove(r)
                if cid not in strays and not view.listed(key, t, t, "active"):
                    creates_out.append({
                        "m": m, "t": t, "key": key, "id": cid,
                        "dropped_before_create": view.dropped_before(key, t),
                        "asked_before_create": None if request is None else round(t - request, 4),
                        "listed_active_when_asked": request is not None
                        and view.listed(key, request, request, "active")})
            elif e["e"] == "die":
                since[cid] = t
            elif e["e"] == "start":
                before = [r for r in requests[cid] if r <= t + SLACK]
                request = before[-1] if before else None
                for r in before:
                    requests[cid].remove(r)
                left = [w for w in leaves[key] if request is not None and w[1] + SLACK >= request]
                if left:
                    # Seconds from the request to the last poll that still saw the old view.
                    margins.append(min(left)[0] - request)
                    inside_window += min(left)[0] <= request
                if view.listed(key, t, t, "active"):
                    continue
                later = [d for d in died.get((cid, "die"), []) if d >= t]
                asked_spread.append(t - request)
                if later:
                    ran.append(min(later) - t)
                asked_to_stop = [s for s in stops[cid] if s >= t - 0.5]
                if asked_to_stop:
                    stop_after.append(min(asked_to_stop) - t)
                starts_out.append({
                    "m": m, "t": round(t, 6), "key": key, "id": cid,
                    "asked_before_start": None if request is None else round(t - request, 4),
                    "view_dropped_before_start": view.dropped_before(key, t),
                    "create_or_exit_to_start": round(t - since.get(cid, t), 4),
                    "ran_after_start": round(min(later) - t, 4) if later else None})

    for name, table in (("unlisted-starts.tsv", starts_out), ("unlisted-creates.tsv", creates_out)):
        with open(os.path.join(directory, name), "w") as f:
            if table:
                f.write("\t".join(table[0]) + "\n")
                for row in table:
                    f.write("\t".join(str(v) for v in row.values()) + "\n")
    detail = {
        "unlisted_starts": {
            "count": len(starts_out),
            "view_dropped_before_start_s": spread([r["view_dropped_before_start"] for r in starts_out
                                                   if r["view_dropped_before_start"] is not None]),
            "request_before_start_s": spread(asked_spread),
            "container_ran_after_start_s": spread(ran),
            "never_died": sum(r["ran_after_start"] is None for r in starts_out),
            "stop_asked_after_start_s": spread(stop_after),
            "ran_under_5_s": sum(r["ran_after_start"] is not None and r["ran_after_start"] < 5 for r in starts_out),
            "by_machine": dict(Counter(r["m"] for r in starts_out)),
        },
        "request_to_the_view_dropping_the_key_s": spread(margins),
        "requests_inside_the_sampling_window_of_that_change": inside_window,
        "view_sampling_window_s": spread(windows),
        "unlisted_creates": {
            "count": len(creates_out),
            "matched_to_a_request": sum(r["asked_before_create"] is not None for r in creates_out),
            "listed_active_when_asked": sum(r["listed_active_when_asked"] for r in creates_out),
            "asked_before_create_s": spread([r["asked_before_create"] for r in creates_out
                                             if r["asked_before_create"] is not None]),
        },
    }
    with open(os.path.join(directory, "detail.json"), "w") as f:
        json.dump(detail, f, indent=1)
    print(json.dumps(detail, indent=1))


if __name__ == "__main__":
    main()
