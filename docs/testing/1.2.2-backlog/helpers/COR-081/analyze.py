#!/usr/bin/env python3
"""COR-081: judge a run of run.py. Usage: analyze.py OUT_DIR (reads raw.json, truth.json, req_m1.jsonl, req_m2.jsonl).

Definitions, fixed before the run:

* Truth. The time of a committed change is the `at` of the raft log entry that carries it (the leader's clock, stamped
  when it proposes the entry; one voter commits it at once), read from the leader's raft.db:
    - a `record_pod_detail` of a web pod with status Ready  -> the pod is ready from that moment;
    - a `record_pod_detail` of a web pod with any other status (a pod failing its ready probe is written as
      Starting, message "container running: readiness check failing") -> not ready;
    - the event `pod.draining` of the pod (the `ts` of the event, the `at` of the entry that releases it) and
      `pod.stopped` -> released, not ready.
  A change is checked against the API: the polls of `apps.pods` (a pod is listed when ready is true and state is
  `ready`) bracket it: `lo` is the start of the last read that still showed the old state, `hi` the end of the first
  that showed the new one.
* A request is judged by the pod it names (the `pod` of the backend's answer, `main-<slot>`) and by the time it was
  sent: `t_start`, before the connection was opened. It is sent *after a change* when t_start is at or after the
  change's time, and *outside the 5 s* when t_start is at or after the time + 5.000 s.
* A violation: a response from a pod that was not ready when the request was sent, to a request sent outside the 5 s
  after the pod stopped being ready (a pod that was never ready has no 5 s). The count is made twice: with the
  window from the entry's `at` (strict) and with the window from `hi + 5 s` (wide, for the poll bracket).
* A pod becoming ready is served when a request sent at or after the change, through the ingress machine, is answered
  by it no more than 5.000 s after the change (`t_done - at <= 5`).
* The set of pods that answer equals the ready set: in each settled segment (from a change + 5 s to the next change,
  at least 2 s long) the set of pods named by the requests sent in it, through each ingress machine, equals the set
  of pods ready in it.
Exit status 1 when a check fails.
"""
import collections
import datetime
import json
import math
import os
import sys

OUT = os.path.abspath(sys.argv[1])
WINDOW = 5.0
MIN_SEGMENT = 2.0
MIN_TOTAL = 4000
INGRESS = ["m1", "m2"]
CHECKS = []


def out(*a):
    print(*a, flush=True)


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))
    out(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def note(*a):
    out("NOTE", *a)


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


raw = json.load(open(os.path.join(OUT, "raw.json")))
truth = json.load(open(os.path.join(OUT, "truth.json")))
reqs = {m: [json.loads(l) for l in open(os.path.join(OUT, f"req_{m}.jsonl"))] for m in INGRESS}
marks = {}
for mk in raw["marks"]:
    marks.setdefault(mk["name"], mk)
machines = {m["id"]: m for m in raw["machines"]}
ingress_by_name = {"m" + str(int(i)): m["ingress"] for i, m in machines.items()}

# ----------------------------------------------------------------------------------------------------------------
# truth: per slot, the transitions of readiness, from the log and the events
trans = collections.defaultdict(list)       # slot -> [(t, state, why, idx)]
for r in truth["log"]:
    if r["type"] == "record_pod_detail" and r.get("instance", "").startswith("web/main/"):
        slot = int(r["instance"].rsplit("/", 1)[1])
        st = "on" if r["status"] == "Ready" else "off"
        why = "ready" if st == "on" else (r.get("message") or r["status"])
        trans[slot].append((r["at"] / 1000, st, why, r["idx"]))
idx_of_at = {}
for r in truth["log"]:
    idx_of_at.setdefault(r["at"], r["idx"])
for e in truth["events"]:
    if e["type"] in ("pod.draining", "pod.stopped") and e["data"].get("app_id") == "web":
        slot = int(e["data"]["pod_id"].split(":")[1])
        trans[slot].append((e["ts"] / 1000, "off", "released" if e["type"] == "pod.draining" else "stopped", idx_of_at.get(e["ts"])))
pod_transitions = {}
for slot, lst in trans.items():
    lst.sort(key=lambda x: x[0])
    ded = []
    for t in lst:
        if not ded or ded[-1][1] != t[1]:
            ded.append(t)
    pod_transitions[slot] = ded

req_all = [r for m in INGRESS for r in reqs[m]]
t_first = min(r["t_start"] for r in req_all)
t_last = max(r["t_start"] for r in req_all)
t_steps_end = marks["end_of_steps"]["t"]


def state_at(slot, t):
    """(state, t_change, graced) of the pod at time t: graced when an off was reached from on (5 s apply)."""
    last = None
    prev = None
    for tr in pod_transitions.get(slot, []):
        if tr[0] <= t:
            prev, last = last, tr
        else:
            break
    if last is None:
        return "off", None, False
    return last[1], last[0], (last[1] == "off" and prev is not None and prev[1] == "on")


# ----------------------------------------------------------------------------------------------------------------
# the changes during the load
action_marks = [("c1_off_asked", "cycle 1: pod on an ingress machine not ready"), ("c1_on_asked", "cycle 1: ready again"),
                ("c2_off_asked", "cycle 2: pod on the machine without ingress not ready"), ("c2_on_asked", "cycle 2: ready again"),
                ("scale5_asked", "scale 3 to 5"), ("scale2_asked", "scale 5 to 2 (redeploy)")]
step_marks = [("load_start", "before the first toggle")] + action_marks + [("end_of_steps", "after the last step")]


def step_of(t):
    name = "before the load"
    for key, label in step_marks:
        if key in marks and marks[key]["t"] <= t:
            name = label
    return name


changes = []
for slot, lst in pod_transitions.items():
    prev = None
    for tr in lst:
        # a change of readiness: ready again, or not ready/released after having been ready (a pod that was never
        # ready, such as a new pod before its first Ready, is not "a pod that stopped being ready")
        if t_first <= tr[0] <= t_steps_end + 1 and (tr[1] == "on" or (prev is not None and prev[1] == "on")):
            changes.append({"t": tr[0], "slot": slot, "state": tr[1], "why": tr[2], "idx": tr[3]})
        prev = tr
changes.sort(key=lambda c: (c["t"], c["slot"]))
for i, c in enumerate(changes, 1):
    c["n"] = f"C{i}"
    c["step"] = step_of(c["t"])

# the pod machine and addresses, from the polls
sigs = raw["poll"]["sigs"]
polls = raw["poll"]["polls"]
slot_machine = {}
slot_addrs = collections.defaultdict(set)
for sig in sigs:
    for (pid, slot, mach, state, ready, addrs) in sig:
        slot_machine[slot] = mach
        for a in addrs:
            slot_addrs[slot].add(a)


def listed_in(sig, slot):
    return any(r[1] == slot and r[4] and r[3] == "ready" for r in sig)


listed_cache = [None] * len(sigs)


def listed_sig(i, slot):
    return listed_in(sigs[i], slot)


def bracket2(c):
    want = c["state"] == "on"
    prev_cur, prev_t0 = None, None
    for (t0, t1, i) in polls:
        cur = listed_sig(i, c["slot"])
        if prev_cur is not None and prev_cur != want and cur == want and t1 >= c["t"] - 1.0:
            return prev_t0, t1
        prev_cur, prev_t0 = cur, t0
    return None


out("== committed changes during the load (times of this host's clock, UTC; at = the log entry's own time)")
out("n    step                                                 slot machine  change            at(UTC)       idx   lo..hi poll bracket (at-lo, hi-at)")
for c in changes:
    br = bracket2(c)
    c["lo"], c["hi"] = br if br else (None, None)
    c["machine"] = slot_machine.get(c["slot"], "?")
    c["ingress_pod"] = ingress_by_name.get(c["machine"])
    out(f"{c['n']:<4} {c['step'][:52]:<52} {c['slot']:>4} {c['machine']:<7} {c['state']:<3} {c['why'][:28]:<28} {iso(c['t'])} {str(c['idx']):>5}   "
        + (f"{iso(c['lo'])}..{iso(c['hi'])} ({c['t'] - c['lo']:+.3f}, {c['hi'] - c['t']:+.3f})" if br else "no bracket")
)

# ----------------------------------------------------------------------------------------------------------------
# checks about the setup
pre = raw.get("precondition", {})
pre_ready = sorted(p["slot"] for p in pre.get("pods", []) if p["ready"] and p["state"] == "ready")
t_off1 = marks["c1_off_asked"]["t"]
check("precondition: 3 pods listed ready in the API read just before the first toggle", pre_ready == [0, 1, 2] and 0 <= t_off1 - pre["t_after"] < 2.0,
      f"ready slots {pre_ready}, read ended {t_off1 - pre['t_after']:.3f} s before the toggle was asked")
slot_a = marks["c1_off_asked"]["slot"]
slot_b = marks["c2_off_asked"]["slot"]
check("cycle 1 toggles a pod on an ingress machine, cycle 2 one on the machine without ingress",
      ingress_by_name.get(slot_machine[slot_a]) is True and ingress_by_name.get(slot_machine[slot_b]) is False,
      f"slot {slot_a} on {slot_machine[slot_a]} (ingress {ingress_by_name.get(slot_machine[slot_a])}), slot {slot_b} on {slot_machine[slot_b]} (ingress {ingress_by_name.get(slot_machine[slot_b])})")
check("the machines m1 and m2 are ingress machines and m3 is not", ingress_by_name.get("m1") and ingress_by_name.get("m2") and ingress_by_name.get("m3") is False,
      str(ingress_by_name))
missing = [c["n"] for c in changes if c["lo"] is None]
off_ok = [c for c in changes if c["lo"] is not None and not (-0.3 <= c["t"] - c["lo"] and c["t"] - c["hi"] <= 0.05)]
check("every committed change has its poll bracket and its log time lies inside it (within 0.3 s before lo, 0.05 s after hi)", not missing and not off_ok,
      f"no bracket: {missing}; outside: {[(c['n'], round(c['t'] - c['lo'], 3), round(c['hi'] - c['t'], 3)) for c in off_ok]}")
expected_changes = 2 + 2 + 2 + 3   # two toggles each way, two pods ready, three released
check("the log holds the nine changes of the sequence (4 toggle changes, 2 pods ready, 3 pods released)",
      len(changes) == expected_changes and [c["why"] for c in changes].count("released") == 3,
      f"{len(changes)} changes: {[(c['n'], c['slot'], c['state'], c['why'][:12]) for c in changes]}")

# ----------------------------------------------------------------------------------------------------------------
# requests
n_by = {m: len(reqs[m]) for m in INGRESS}
total = sum(n_by.values())
dur = {m: max(r["planned"] for r in reqs[m]) - min(r["planned"] for r in reqs[m]) + 0.05 for m in INGRESS}
late = {m: sorted(r["t_start"] - r["planned"] for r in reqs[m]) for m in INGRESS}
for m in INGRESS:
    out(f"{m}: {n_by[m]} requests over {dur[m]:.1f} s planned = {n_by[m] / dur[m]:.2f} per second; lateness of the send: median {late[m][len(late[m]) // 2] * 1000:.1f} ms, "
        f"p99 {late[m][int(len(late[m]) * .99)] * 1000:.1f} ms, max {late[m][-1] * 1000:.1f} ms, {sum(1 for x in late[m] if x > 0.05)} later than 50 ms")
check(f"at least {MIN_TOTAL} requests in all", total >= MIN_TOTAL, f"{total} ({n_by})")
check("20 requests per second were planned through each ingress machine and all were sent", all(abs(n_by[m] / dur[m] - 20) < 0.5 for m in INGRESS),
      ", ".join(f"{m} {n_by[m] / dur[m]:.2f}/s" for m in INGRESS))
ends = {m: (min(r["t_start"] for r in reqs[m]), max(r["t_start"] for r in reqs[m])) for m in INGRESS}
check("the load ran from before the first toggle until after the last step", all(ends[m][0] < marks["c1_off_asked"]["t"] - 10 and ends[m][1] > t_steps_end for m in INGRESS),
      ", ".join(f"{m} {ends[m][0] - marks['c1_off_asked']['t']:+.1f} s .. {ends[m][1] - t_steps_end:+.1f} s" for m in INGRESS))


def slot_of(r):
    e = r.get("echo")
    if r.get("status") == 200 and e and e.get("app") == "web" and str(e.get("pod", "")).startswith("main-"):
        return int(e["pod"].split("-")[1])
    return None


ok_reqs = {m: [r for r in reqs[m] if slot_of(r) is not None] for m in INGRESS}
failed = {m: [r for r in reqs[m] if slot_of(r) is None] for m in INGRESS}
mismatch = [r for m in INGRESS for r in ok_reqs[m] if r["echo"].get("target") != r["sent"] or r["echo"].get("addr") not in slot_addrs[slot_of(r)]]
check("every answer carries the target sent and the address of the pod it names (API addresses of that slot)", not mismatch,
      f"{len(mismatch)} mismatches" + (f", e.g. {mismatch[0]['echo']}" if mismatch else ""))

# ----------------------------------------------------------------------------------------------------------------
# judging each request by the pod it names and the time it was sent
off_changes = [c for c in changes if c["state"] == "off"]
on_changes = [c for c in changes if c["state"] == "on" and c["t"] > marks["load_start"]["t"] + 3]
hi_of_off = {(c["slot"], c["t"]): (c["hi"] if c["hi"] else c["t"]) for c in off_changes}


def judge(r, wide=False):
    """'ok' | 'window' (sent within 5 s after the pod stopped being ready) | 'violation'."""
    slot = slot_of(r)
    st, tchg, graced = state_at(slot, r["t_start"])
    if st == "on":
        return "ok", None, tchg
    if graced and tchg is not None:
        end = (hi_of_off.get((slot, tchg), tchg) if wide else tchg) + WINDOW
        if r["t_start"] < end:
            return "window", r["t_start"] - tchg, tchg
    return "violation", (r["t_start"] - tchg) if tchg else None, tchg


viol = {m: [] for m in INGRESS}
viol_wide = {m: [] for m in INGRESS}
inwin = {m: [] for m in INGRESS}
for m in INGRESS:
    for r in ok_reqs[m]:
        j, lag, tchg = judge(r)
        if j == "violation":
            viol[m].append((r, lag, tchg))
        elif j == "window":
            inwin[m].append((r, lag, tchg))
        if judge(r, wide=True)[0] == "violation":
            viol_wide[m].append((r, lag, tchg))
judged = {m: sum(1 for r in ok_reqs[m] if judge(r)[0] != "window") for m in INGRESS}
check("outside the 5 s after each committed change, 0 responses come from a not-ready or released pod (strict windows from the log time)",
      all(not viol[m] for m in INGRESS),
      ", ".join(f"{m}: {len(viol[m])} of {judged[m]} judged responses" for m in INGRESS) + f"; wide windows (to the poll bracket's hi + 5 s): {', '.join(f'{m} {len(viol_wide[m])}' for m in INGRESS)}")
if any(viol[m] for m in INGRESS):
    out("violations by change (the last committed change of the pod before the request was sent):")
    for m in INGRESS:
        cnt = collections.Counter()
        for r, lag, tchg in viol[m]:
            cc = next((c["n"] for c in changes if c["slot"] == slot_of(r) and abs(c["t"] - tchg) < 1e-6), "never ready") if tchg else "never ready"
            cnt[(cc)] += 1
        out(f"  {m}: {dict(cnt)}; first at {iso(min(r['t_start'] for r, _, _ in viol[m]))}")
        for r, lag, tchg in viol[m][:3]:
            out(f"    e.g. n={r['n']} sent {iso(r['t_start'])} named main-{slot_of(r)} (not ready since {iso(tchg) if tchg else '-'}, {lag if lag is None else round(lag, 3)} s before)")

# per change and ingress: how long a not-ready or released pod went on getting requests, and what was in flight
out("== pods that stopped being ready: requests through each ingress machine that named the pod (n = response count)")
out("change slot why                      ingress | sent before the change, answered after (n, max after) | sent after the change inside 5 s (n, last sent after) | outside 5 s (n) | last answer after the change")
stop_rows = []
for c in off_changes:
    for m in INGRESS:
        named = [r for r in ok_reqs[m] if slot_of(r) == c["slot"]]
        # requests of this off period only: until the next time the pod is ready again
        nxt = next((x["t"] for x in changes if x["slot"] == c["slot"] and x["state"] == "on" and x["t"] > c["t"]), float("inf"))
        before = [r for r in named if r["t_req"] < c["t"] and r["t_done"] > c["t"]]
        inw = [r for r in named if c["t"] <= r["t_start"] < min(c["t"] + WINDOW, nxt)]
        outw = [r for r in named if c["t"] + WINDOW <= r["t_start"] < nxt]
        vals = [r["t_done"] - c["t"] for r in named if c["t"] <= r["t_done"] < nxt]
        lastans = max(vals) if vals else None
        row = {"change": c["n"], "slot": c["slot"], "why": c["why"][:24], "ingress": m, "before_n": len(before),
               "before_max": max([r["t_done"] - c["t"] for r in before], default=None),
               "inwin_n": len(inw), "inwin_last_sent": max([r["t_start"] - c["t"] for r in inw], default=None),
               "outwin_n": len(outw), "last_answer": lastans}
        stop_rows.append(row)
        f = lambda x: "-" if x is None else f"{x:.3f}"
        out(f"{c['n']:<6} {c['slot']:>4} {row['why']:<24} {m:<7} | {row['before_n']:>3}, {f(row['before_max']):>7} s | {row['inwin_n']:>3}, {f(row['inwin_last_sent']):>7} s | {row['outwin_n']:>3} | {f(row['last_answer'])}")
for m in INGRESS:
    rows = [x for x in stop_rows if x["ingress"] == m]
    ls = [x["inwin_last_sent"] for x in rows if x["inwin_last_sent"] is not None]
    la = [x["last_answer"] for x in rows if x["last_answer"] is not None]
    out(f"{m}: real maximum, after a pod stopped being ready: last request sent to it {max(ls) if ls else 0:.3f} s after the change; last answer from it {max(la) if la else 0:.3f} s after the change (limit {WINDOW} s)")
    check(f"{m}: no request sent 5 s or more after a change was answered by the pod that stopped being ready", all(x["outwin_n"] == 0 for x in rows),
          f"max request sent {max(ls) if ls else 0:.3f} s after, last answer {max(la) if la else 0:.3f} s after")

# pods that became ready: first answer through each ingress machine
out("== pods that became ready: first request sent at or after the change that the pod answered, through each ingress machine")
out("change slot machine ingress | first sent after (s) | answered after (s) | requests through the ingress machine before it")
start_rows = []
for c in on_changes:
    for m in INGRESS:
        named = sorted((r for r in ok_reqs[m] if slot_of(r) == c["slot"] and r["t_start"] >= c["t"]), key=lambda r: r["t_start"])
        first = named[0] if named else None
        seq_before = sum(1 for r in reqs[m] if c["t"] <= r["t_start"] < (first["t_start"] if first else 1e18))
        row = {"change": c["n"], "slot": c["slot"], "ingress": m, "sent_lag": first["t_start"] - c["t"] if first else None,
               "done_lag": first["t_done"] - c["t"] if first else None, "requests_before": seq_before if first else None}
        start_rows.append(row)
        out(f"{c['n']:<6} {c['slot']:>4} {c['machine']:<7} {m:<7} | {row['sent_lag'] if row['sent_lag'] is None else round(row['sent_lag'], 3)} | "
            f"{row['done_lag'] if row['done_lag'] is None else round(row['done_lag'], 3)} | {row['requests_before']}")
for m in INGRESS:
    rows = [x for x in start_rows if x["ingress"] == m]
    worst = max((x["done_lag"] if x["done_lag"] is not None else math.inf) for x in rows)
    check(f"{m}: each of the {len(rows)} pods that became ready answered at least once within 5 s", all(x["done_lag"] is not None and x["done_lag"] <= WINDOW for x in rows),
          f"real maximum {worst:.3f} s after the change (answered); by time sent {max((x['sent_lag'] if x['sent_lag'] is not None else math.inf) for x in rows):.3f} s")
out("the three pods ready before the load: first answer after the start of the load")
for m in INGRESS:
    seen = {}
    for r in sorted(ok_reqs[m], key=lambda r: r["t_start"]):
        if slot_of(r) in (0, 1, 2):
            seen.setdefault(slot_of(r), r["t_done"] - ends[m][0])
    out(f"  {m}: seconds from the first request to the first answer of each pod {({k: round(v, 3) for k, v in sorted(seen.items())})}; first answers {[slot_of(r) for r in sorted(ok_reqs[m], key=lambda r: r['t_start'])[:9]]}")

# settled segments
out("== settled segments: the pods that answered against the ready set")
bounds = sorted({c["t"] for c in changes})
seg_edges = [t_first] + [b + WINDOW for b in bounds]
seg_ends = bounds + [t_steps_end]
seg_rows = []
for k, (a, b) in enumerate(zip(seg_edges, seg_ends)):
    if k == 0:
        a = t_first   # the pods were ready before the load began
        b = bounds[0]
    if b - a < MIN_SEGMENT:
        note(f"segment {iso(a)}..{iso(b)} is {b - a:.2f} s long, shorter than {MIN_SEGMENT} s: not judged")
        continue
    ready_set = sorted(s for s in pod_transitions if state_at(s, a + 1e-6)[0] == "on")
    for m in INGRESS:
        rs = [r for r in ok_reqs[m] if a <= r["t_start"] < b]
        cnt = collections.Counter(slot_of(r) for r in rs)
        answered = sorted(cnt)
        # largest gap between consecutive answers of the same pod, in seconds and in requests of this ingress machine
        gap_s, gap_n = 0.0, 0
        if rs:
            lo_n, hi_n = min(r["n"] for r in rs), max(r["n"] for r in rs)
            for s_ in ready_set:
                mine = sorted((r for r in rs if slot_of(r) == s_), key=lambda r: r["t_start"])
                pts_t = [a] + [r["t_start"] for r in mine] + [b]
                gap_s = max(gap_s, max(y - x for x, y in zip(pts_t, pts_t[1:])))
                pts_n = [lo_n - 1] + sorted(r["n"] for r in mine) + [hi_n + 1]
                gap_n = max(gap_n, max(y - x for x, y in zip(pts_n, pts_n[1:])))
        row = {"from": a, "to": b, "ingress": m, "ready": ready_set, "answered": answered, "requests": len(rs), "per_pod": dict(sorted(cnt.items())),
               "max_gap_s": gap_s, "max_gap_requests": gap_n, "equal": answered == ready_set}
        seg_rows.append(row)
        out(f"{iso(a)}..{iso(b)} ({b - a:5.1f} s) {m}: ready {ready_set} answered {answered} requests {len(rs)} per pod {row['per_pod']} "
            f"longest wait between answers of one pod {gap_s:.2f} s / {gap_n} requests {'equal' if row['equal'] else 'NOT EQUAL'}")
for m in INGRESS:
    rows = [x for x in seg_rows if x["ingress"] == m]
    check(f"{m}: in each of the {len(rows)} settled segments the set of pods that answered equals the ready set", all(x["equal"] for x in rows),
          f"{sum(1 for x in rows if x['equal'])} of {len(rows)}; longest wait between two answers of one ready pod {max(x['max_gap_s'] for x in rows):.2f} s ({max(x['max_gap_requests'] for x in rows)} requests)")
five = [x for x in seg_rows if len(x["ready"]) == 5]
if five:
    mn = min(min(x["per_pod"].get(s, 0) / (x["to"] - x["from"]) for s in x["ready"]) for x in five)
    out(f"with 5 pods ready: the least-served pod got {mn:.2f} requests per second through one ingress machine (20 / 5 = 4.00 expected)")

# ----------------------------------------------------------------------------------------------------------------
# failed requests (reported, not judged)
out("== failed requests (no 200 from a web pod), by ingress machine and step; window = within 5 s after a committed change")
tot_failed = 0
for m in INGRESS:
    byst = collections.defaultdict(list)
    for r in failed[m]:
        byst[step_of(r["t_start"])].append(r)
    tot_failed += len(failed[m])
    out(f"{m}: {len(failed[m])} of {n_by[m]} failed")
    for st, rs in byst.items():
        kinds = collections.Counter((r.get("status"), (r.get("error") or r.get("body") or "")[:60]) for r in rs)
        out(f"   step '{st}': {len(rs)} ({dict(kinds)})")
    for r in failed[m][:12]:
        w = next((c["n"] for c in changes if 0 <= r["t_start"] - c["t"] < WINDOW), "outside every 5 s window")
        out(f"   n={r['n']} sent {iso(r['t_start'])} status {r.get('status')} {r.get('error', '')} {(r.get('body') or '')[:40]} -> {w}")
by_step = collections.defaultdict(lambda: collections.Counter())
for m in INGRESS:
    for r in reqs[m]:
        by_step[step_of(r["t_start"])][m] += 1
out("requests per step: " + json.dumps({k: dict(v) for k, v in by_step.items()}))
note(f"{tot_failed} requests of {total} did not get a 200 from a web pod (not part of the criteria)")

# ----------------------------------------------------------------------------------------------------------------
# the pods' own record: every request and probe a pod received, with the time its own process read it
import glob
import gzip
import re
out("== the pods' own logs (docker logs of each container: REQ = a request received, PROBE = a health probe answered)")
podlog = {}
for fn in sorted(glob.glob(os.path.join(OUT, "podlogs", "*.log.gz"))):
    mt = re.match(r"^(before_scale_down|end)_(m\d)_web-main-(\d+)@(\d+)\.log\.gz$", os.path.basename(fn))
    if not mt:
        continue
    tag, mach, slot = mt.group(1), mt.group(2), int(mt.group(3))
    if slot in podlog and podlog[slot][0] == "end":
        continue
    # the backend prints from several threads, so two lines may run together without a newline: read by pattern
    text = gzip.open(fn, "rt").read()
    reqs_p = [(float(t), int(q), g, int(n)) for t, q, g, n in re.findall(r"REQ (\d+\.\d+) (\d+) /\?ing=(m\d)&n=(\d+)", text)]
    probes_p = [(float(t), k, int(c)) for t, k, c in re.findall(r"PROBE (\d+\.\d+) (ready|live) (\d+)", text)]
    podlog[slot] = (tag, mach, reqs_p, probes_p)
client_by_slot = collections.defaultdict(dict)
for m in INGRESS:
    for r in ok_reqs[m]:
        client_by_slot[slot_of(r)][(m, r["n"])] = r["echo"]["t_pod"]
for slot, (tag, mach, reqs_p, probes_p) in sorted(podlog.items()):
    t_end = max([x[0] for x in reqs_p] + [x[0] for x in probes_p])
    pod_set = {(x[2], x[3]) for x in reqs_p}
    cli_set = {k for k, tp in client_by_slot[slot].items() if tp <= t_end}
    check(f"pod {slot} ({mach}, log '{tag}'): the requests in its own log are the requests that answers name it for (up to the end of the log)",
          pod_set == cli_set, f"{len(pod_set)} in the log, {len(cli_set)} named in answers; only in the log {len(pod_set - cli_set)}, only in answers {len(cli_set - pod_set)}")
    bad = []
    for (tp, seq, ing, n) in reqs_p:
        st, tchg, graced = state_at(slot, tp)
        if st != "on" and not (graced and tchg is not None and tp < tchg + WINDOW):
            bad.append((ing, n, tp, tchg))
    check(f"pod {slot}: no request reached it, by the time its own process read it, outside the 5 s after it stopped being ready (or before it was ready)", not bad,
          f"{len(bad)} of {len(reqs_p)} requests in its log" + (f", e.g. {bad[0]}" if bad else ""))
    for c in [c for c in changes if c["slot"] == slot and c["state"] == "off" and c["why"] != "released"]:
        fails = [x for x in probes_p if x[1] == "ready" and x[2] != 200 and c["t"] - 16 <= x[0] <= c["t"] + 0.5]
        out(f"  pod {slot}, change {c['n']}: its ready probes that answered 503 before the commit at {iso(c['t'])}: {[iso(x[0]) for x in fails[-4:]]}; "
            f"the commit came {c['t'] - fails[-1][0]:.3f} s after the last of them" if fails else f"  pod {slot}, change {c['n']}: no 503 probe seen")
    for c in [c for c in changes if c["slot"] == slot and c["state"] == "on" and c["why"] == "ready" and c["t"] > marks["load_start"]["t"] + 3]:
        passes = [x for x in probes_p if x[1] == "ready" and x[2] == 200 and c["t"] - 6 <= x[0] <= c["t"] + 0.5]
        if passes:
            out(f"  pod {slot}, change {c['n']}: the first ready probe answered 200 at {iso(passes[0][0])}, the commit at {iso(c['t'])} ({c['t'] - passes[0][0]:.3f} s later)")
live_probe = collections.Counter(x[2] for (_, _, _, probes_p) in podlog.values() for x in probes_p if x[1] == "live")
out(f"live probes answered in the pods' logs: {dict(live_probe)}")

# ----------------------------------------------------------------------------------------------------------------
# summary table for the notes
with open(os.path.join(OUT, "changes.tsv"), "w") as f:
    f.write("n\tstep\tslot\tmachine\tchange\twhy\tat_utc\tlog_idx\tlo_utc\thi_utc\n")
    for c in changes:
        f.write("\t".join(str(x) for x in (c["n"], c["step"], c["slot"], c["machine"], c["state"], c["why"], iso(c["t"]), c["idx"],
                                           iso(c["lo"]) if c["lo"] else "", iso(c["hi"]) if c["hi"] else "")) + "\n")
with open(os.path.join(OUT, "segments.tsv"), "w") as f:
    f.write("from_utc\tto_utc\tingress\tready\tanswered\trequests\tper_pod\tmax_gap_s\tmax_gap_requests\tequal\n")
    for x in seg_rows:
        f.write("\t".join(str(v) for v in (iso(x["from"]), iso(x["to"]), x["ingress"], x["ready"], x["answered"], x["requests"], x["per_pod"],
                                           round(x["max_gap_s"], 3), x["max_gap_requests"], x["equal"])) + "\n")
with open(os.path.join(OUT, "violations.tsv"), "w") as f:
    f.write("ingress\tn\tsent_utc\tdone_utc\tpod\tnot_ready_since_utc\tsent_after_s\n")
    for m in INGRESS:
        for r, lag, tchg in viol[m]:
            f.write(f"{m}\t{r['n']}\t{iso(r['t_start'])}\t{iso(r['t_done'])}\tmain-{slot_of(r)}\t{iso(tchg) if tchg else ''}\t{lag if lag is None else round(lag, 3)}\n")

failed_checks = [c for c in CHECKS if not c[1]]
out(f"checks: {len(CHECKS) - len(failed_checks)} passed, {len(failed_checks)} failed")
for c in failed_checks:
    out("FAILED:", c[0])
sys.exit(1 if failed_checks else 0)
