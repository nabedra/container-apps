#!/usr/bin/env python3
"""CON-008: judge what ``driver.py`` recorded against ``expectations.md``.

    analyze.py DIR [--journals FILE ...] [--attribute-unanswered]

Writes ``summary.json`` and ``seeds.tsv`` into DIR. Exit 0 when every expectation holds.

``--attribute-unanswered`` is a second reading, added after the counted run (not part of the expectations): a deploy that was
answered ``504 unknown_outcome`` is taken as committed at a history revision of its app that no answered deploy claims and that
carries the value it sent, one to one. It writes ``summary-attributed.json`` and leaves the first reading alone. The check
``1a every deploy answered 200`` is judged the same in both."""
import argparse
import bisect
import collections
import gzip
import json
import re
import sys
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("dir")
ap.add_argument("--journals", nargs="*", default=[])
ap.add_argument("--attribute-unanswered", action="store_true")
A = ap.parse_args()
D = Path(A.dir)


def rows(name):
    with gzip.open(D / f"{name}.jsonl.gz", "rt") as f:
        return [json.loads(line) for line in f]


meta = json.load(open(D / "meta.json"))
deploys, events, reads, samples, history, settles, noops, removals, retries = (
    rows(n) for n in ("deploys", "events", "reads", "samples", "history", "settle", "noop", "removals", "retries"))

fails = collections.defaultdict(list)  # check -> [detail]
checked = collections.Counter()


def check(name, ok, detail=""):
    checked[name] += 1
    if not ok:
        fails[name].append(detail)
    return ok


def pct(values, q):
    v = sorted(values)
    return None if not v else v[min(len(v) - 1, int(q * len(v)))]


apps = sorted({d["app"] for d in deploys})
seed_of = {d["app"]: d["seed"] for d in deploys}
attributed = []
if A.attribute_unanswered:
    seen = collections.defaultdict(dict)
    for h in history:
        for rev, scale in h["items"]:
            seen[h["app"]][rev] = scale
    unknown = [d for d in deploys if d["status"] == 504 and d["error"]["error"]["code"] == "unknown_outcome"]
    for app in sorted({d["app"] for d in unknown}):
        claimed = {d["revision"] for d in deploys if d["app"] == app and d["status"] == 200 and d["action"] != "unchanged"}
        free = [d for d in unknown if d["app"] == app]
        for rev in sorted(set(seen[app]) - claimed):
            match = next((d for d in free if d["scale"] == seen[app][rev]), None)
            check("0e every unclaimed history revision is an unanswered deploy with that value", match is not None, (app, rev))
            if match:
                free.remove(match)
                match.update(revision=rev, action="updated")
                attributed.append((app, match["burst"], match["client"], rev, match["scale"]))
changed = collections.defaultdict(dict)  # app -> revision -> scale
all_revs = []
for d in deploys:
    check("1a every deploy answered 200", d["status"] == 200, (d["app"], d["burst"], d["client"], d["status"], str(d.get("error"))[:200]))
    if d.get("action", "unchanged") != "unchanged":
        check("1b no two changed deploys of an app share a revision", d["revision"] not in changed[d["app"]], (d["app"], d["revision"]))
        changed[d["app"]][d["revision"]] = d["scale"]
        all_revs.append(d["revision"])
revs = {a: sorted(changed[a]) for a in apps}


def scale_at(app, revision):
    i = bisect.bisect_right(revs[app], revision)
    return None if i == 0 else changed[app][revs[app][i - 1]]


# overlap of a burst
bursts = collections.defaultdict(list)
for d in deploys:
    if d["burst"]:
        bursts[(d["app"], d["burst"])].append(d)
spread, margin, not_together, not_three_machines = [], [], [], 0
for key, ds in bursts.items():
    s = [d["t_send"] for d in ds]
    e = [d["t_answer"] for d in ds]
    spread.append((max(s) - min(s)) * 1000)
    margin.append((min(e) - max(s)) * 1000)
    check("1c the three requests of a burst are in flight together", len(ds) == 3 and max(s) < min(e), (key, spread[-1], margin[-1]))
    check("1d the three requests of a burst go to three controllers", len({d["machine"] for d in ds}) == 3, key)

# cluster revision
removed_revs = [r["answer"]["revision"] for r in removals if r["status"] == 200 and r["answer"].get("removed")]
got = sorted(all_revs + removed_revs)
want = list(range(meta["revision_start"] + 1, meta["revision_end"] + 1))
check("1e cluster revisions of changed deploys and removals are exactly (start, end]", got == want,
      dict(start=meta["revision_start"], end=meta["revision_end"], changed=len(all_revs), removals=len(removed_revs),
           missing=sorted(set(want) - set(got))[:20], extra=sorted(set(got) - set(want))[:20], duplicates=len(got) - len(set(got))))

# history
hist = collections.defaultdict(dict)
for h in history:
    for rev, scale in h["items"]:
        prev = hist[h["app"]].setdefault(rev, scale)
        check("1f history never changes an entry", prev == scale, (h["app"], rev, prev, scale))
for a in apps:
    check("1g history revisions are exactly the changed deploys, with their values", hist[a] == changed[a],
          (a, "missing", sorted(set(changed[a]) - set(hist[a]))[:10], "extra", sorted(set(hist[a]) - set(changed[a]))[:10],
           "other value", [(r, hist[a][r], changed[a][r]) for r in set(hist[a]) & set(changed[a]) if hist[a][r] != changed[a][r]][:10]))
    seq = [changed[a][r] for r in revs[a]]
    check("1h two successive changed deploys differ in value", all(x != y for x, y in zip(seq, seq[1:])),
          (a, [(revs[a][i], seq[i]) for i in range(1, len(seq)) if seq[i] == seq[i - 1]][:10]))

# events
events.sort(key=lambda e: e["id"])
decl = collections.defaultdict(list)  # app -> [(event id, revision)]
placed = collections.defaultdict(list)  # app -> [(event id, slot, log index)]
for e in events:
    if e["type"] in ("app.created", "app.updated") and e["app"] in seed_of:
        decl[e["app"]].append((e["id"], e["data"]["revision"]))
    elif e["type"] == "pod.scheduled" and e["app"] in seed_of:
        _, slot, at = e["data"]["pod_id"].rsplit(":", 2)
        placed[e["app"]].append((e["id"], int(slot), int(at)))
check("0a followed events equal the window read through each controller", meta["events_identical"], meta["events_per_controller"])
check("0b event ids are unique", len({e["id"] for e in events}) == len(events), len(events))
check("0c the followed events are the whole window", sum(1 for e in events if e["id"] <= meta["cursor_end"]) ==
      meta["events_per_controller"][meta["controllers"][0]], (len(events), meta["events_per_controller"]))
placements = top = violations = 0
log_order_bad = 0
for a in apps:
    got_revs = [r for _, r in decl[a]]
    check("1i app.created/app.updated carry exactly the changed revisions, once each, ascending", got_revs == revs[a],
          (a, "missing", sorted(set(revs[a]) - set(got_revs))[:10], "extra", sorted(set(got_revs) - set(revs[a]))[:10],
           "n", len(got_revs), len(revs[a])))
    ids = [i for i, _ in decl[a]]
    for eid, slot, at in placed[a]:
        i = bisect.bisect_left(ids, eid)
        count = None if i == 0 else changed[a].get(decl[a][i - 1][1])
        placements += 1
        ok = count is not None and slot < count
        violations += not ok
        top += count is not None and slot == count - 1
        check("4a every placement is for a slot below the committed count at its position", ok, (a, eid, slot, count))
    ats = [at for _, _, at in placed[a]]
    check("4b the log index in the pod ids ascends with the event ids", ats == sorted(ats), a)

# unchanged answers
unchanged = 0
for d in deploys:
    if d["status"] == 200 and d["action"] == "unchanged":
        unchanged += 1
        check("2a an unchanged answer has the count committed at its revision", scale_at(d["app"], d["revision"]) == d["scale"],
              (d["app"], d["burst"], d["client"], d["revision"], d["scale"], scale_at(d["app"], d["revision"])))
for n in noops:
    check("2b deploy of the current count after settling: unchanged, nothing moved",
          n["status"] == 200 and n["answer"]["action"] == "unchanged" and n["answer"]["revision"] == n["before"]["revision"]
          and n["before"] == n["after"] and not n["events"], n)
check("2c one such deploy for every seed", len(noops) == len(apps), (len(noops), len(apps)))

# committed count
for r in reads:
    if A.attribute_unanswered:
        r["want_revision"], r["want_desired"] = max(
            (d["revision"], d["scale"]) for d in deploys
            if d["app"] == r["app"] and d["burst"] <= r["burst"] and d.get("action", "unchanged") != "unchanged")
    check("3a the read after a burst shows the latest committed deploy", r["revision"] == r["want_revision"]
          and r["desired"] == r["want_desired"], r)
for s in samples:
    check("3b every status sample has the count of its revision", s["revision"] in changed[s["app"]]
          and changed[s["app"]][s["revision"]] == s["desired"], s)

# end state
final = {}
secs = []
for s in settles:
    last = s["burst"] == meta["bursts"]
    name = "5a after the last burst: slots 0..r-1, all running, r containers, within 60 s" if last else \
        "6a after a burst: r containers and slots 0..r-1 within 60 s"
    r_expected = None
    ds = [d for d in deploys if d["app"] == s["app"] and d["burst"] <= s["burst"] and d.get("action", "unchanged") != "unchanged"]
    r_expected = max(ds, key=lambda d: d["revision"])["scale"]
    check(name, s["r"] == r_expected and s["seconds"] is not None and s["seconds"] <= 60, (s["app"], s["burst"], s["r"], r_expected, s["seconds"]))
    secs.append(s["seconds"])
    if last:
        final[s["app"]] = s
        check("5b the same holds some seconds later", s.get("later_ok") is True, (s["app"], str(s.get("later"))[:300]))
check("5c an end state was observed for every seed", sorted(final) == apps, (len(final), len(apps)))
if meta["settle_each"]:
    check("6b an end state was observed for every burst", len(settles) == len(apps) * meta["bursts"], (len(settles), meta["bursts"]))
check("0d no seed stopped on an error", not meta["seed_errors"], meta["seed_errors"])

# stale scheduler passes, from the controllers' journals
passes = dict(lines=0, placed=0, rejected=0, lost=0, lines_first_rejection_ordinal_outside=0)
for path in A.journals:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", errors="replace") as f:
        for line in f:
            m = re.search(r"SCHED pass: placed=(\d+) rejected=(\d+) lost=(\d+) first_rejection=(.*)", line)
            if not m:
                continue
            passes["lines"] += 1
            passes["placed"] += int(m[1])
            passes["rejected"] += int(m[2])
            passes["lost"] += int(m[3])
            passes["lines_first_rejection_ordinal_outside"] += "ordinal outside" in m[4]

per_seed = []
for a in apps:
    ds = [d for d in deploys if d["app"] == a and d["burst"]]
    s = final.get(a)
    per_seed.append([seed_of[a], a, len({d["burst"] for d in ds}), len(ds), sum(d.get("action") == "unchanged" for d in ds),
                     len(revs[a]), len(hist[a]), len(decl[a]), len(placed[a]), s and s["r"], s and s["seconds"], s and s.get("later_ok")])
suffix = "-attributed" if A.attribute_unanswered else ""
with open(D / f"seeds{suffix}.tsv", "w") as f:
    f.write("seed\tapp\tbursts\tdeploys\tunchanged\tchanged_incl_create\thistory_revisions\tdecl_events\tplacements\tfinal_r\tsettle_s\tlater_ok\n")
    for r in sorted(per_seed):
        f.write("\t".join(str(x) for x in r) + "\n")

values = collections.Counter(d["scale"] for d in deploys if d["burst"])
summary = dict(
    meta={k: v for k, v in meta.items() if k != "seeds"}, seeds=len(meta["seeds"]), apps=len(apps), bursts=len(bursts),
    burst_deploys=sum(1 for d in deploys if d["burst"]), changed_incl_create=len(all_revs), unchanged=unchanged,
    removals=len(removed_revs), values_sent=dict(sorted(values.items())),
    by_controller=dict(sorted(collections.Counter(d["machine"] for d in deploys if d["burst"]).items())),
    send_spread_ms=dict(p50=pct(spread, .5), p99=pct(spread, .99), max=max(spread)),
    overlap_margin_ms=dict(min=min(margin), p1=pct(margin, .01), p50=pct(margin, .5)),
    latency_ms=dict(p50=pct([(d["t_answer"] - d["t_send"]) * 1000 for d in deploys if d["burst"]], .5),
                    max=max((d["t_answer"] - d["t_send"]) * 1000 for d in deploys if d["burst"])),
    reads=len(reads), samples=len(samples), events=len(events),
    event_types=dict(sorted(collections.Counter(e["type"] for e in events).items())),
    placements=placements, placements_in_highest_slot=top, placement_violations=violations,
    scheduler_passes=passes, retries=len(retries), noops=len(noops),
    settle_seconds=dict(n=len(secs), min=min((x for x in secs if x is not None), default=None),
                        p50=pct([x for x in secs if x is not None], .5), p99=pct([x for x in secs if x is not None], .99),
                        max=max((x for x in secs if x is not None), default=None), none=sum(x is None for x in secs)),
    checks={n: dict(checked=checked[n], failed=len(fails[n]), first_failures=fails[n][:5]) for n in sorted(checked)},
    result="PASS" if not any(fails.values()) else "FAIL",
)
if A.attribute_unanswered:
    summary["attributed"] = attributed
with open(D / f"summary{suffix}.json", "w") as f:
    json.dump(summary, f, indent=1, sort_keys=True, default=str)
print(json.dumps({k: v for k, v in summary.items() if k != "checks"}, default=str))
for n in sorted(checked):
    print(f"{'ok  ' if not fails[n] else 'FAIL'} {n}: {checked[n] - len(fails[n])}/{checked[n]}" +
          (f"  e.g. {str(fails[n][:3])[:600]}" if fails[n] else ""))
print("RESULT", summary["result"])
sys.exit(0 if summary["result"] == "PASS" else 1)
