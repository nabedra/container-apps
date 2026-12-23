#!/usr/bin/env python3
"""COR-210: judge what the in-process harness or the live collector wrote (EXPECTED.md).

    analyze.py OUT

OUT holds one directory per cluster or rollout: part.json, events.json, hosts.json, listings.json,
audit-mN.txt (any of them may be .gz). Prints one line per judged or reported value, writes
OUT/results.json and exits 1 when a judged line is false.
"""

import collections
import gzip
import json
import os
import sys

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3"]
INGRESS = ["m1", "m2"]
HOLD = 10.0
LINES = []


def say(kind, sid, what, value):
    LINES.append({"id": sid, "result": kind, "what": what, "value": value})
    print(f"{kind:4} {sid}: {what}: {json.dumps(value, default=str)}", flush=True)


def judge(sid, ok, what, value):
    say("ok" if ok else "FAIL", sid, what, value)
    return bool(ok)


def info(sid, what, value):
    say("info", sid, what, value)


def read(path):
    if os.path.exists(path + ".gz"):
        with gzip.open(path + ".gz", "rt") as f:
            return f.read()
    with open(path) as f:
        return f.read()


def app_of(inst):
    parts = inst.split("/")
    if len(parts) != 3 or "." in parts[1]:
        return None, None
    return parts[0], int(parts[2])


class Replay:
    """The allocation table after every commit, from one controller's record."""

    def __init__(self, text):
        self.history = collections.defaultdict(list)  # app -> [(seq, t, snapshot)]
        self.inserted, self.deleted = {}, {}
        self.ready = collections.defaultdict(list)  # pod -> [(t of the write, ready_since)]
        alloc = collections.defaultdict(dict)
        holds = set()
        touched, ins, dels = set(), [], []
        for line in text.splitlines():
            p = line.split("|")
            if len(p) != 11:
                continue
            seq, t, tbl, op = int(p[0]), int(p[1]) / 1000, p[2], p[3]
            if tbl == "commit":
                idx = int(p[10])
                for k in ins:
                    self.inserted[k] = (seq, t, idx)
                for k in dels:
                    self.deleted[k] = (seq, t, idx)
                for app in touched:
                    self.history[app].append((seq, t, self.snapshot(alloc[app], holds, app)))
                touched, ins, dels = set(), [], []
                continue
            app, slot = app_of(p[4])
            if app is None:
                continue
            key = (slot, int(p[5]), int(p[6]))
            full = (app, *key)
            touched.add(app)
            if tbl == "alloc":
                if op == "d":
                    alloc[app].pop(key, None)
                    holds.discard(full)
                    dels.append(full)
                else:
                    alloc[app][key] = {"state": p[7], "status": p[8], "machine": p[9]}
                    if op == "i":
                        ins.append(full)
            elif tbl == "detail":
                if p[10]:
                    since = int(p[10]) / 1000
                    if not self.ready[full] or self.ready[full][-1][1] != since:
                        self.ready[full].append((t, since))
            elif tbl == "hold":
                (holds.add if op == "i" else holds.discard)(full)

    @staticmethod
    def snapshot(rows, holds, app):
        per_slot = collections.Counter(k[0] for k in rows)
        up = {k for k, v in rows.items() if v["state"] == "active" and v["status"] == "ready"}
        through = {k for k in up if (app, *k) not in holds}
        return {"total": len(rows), "per_slot": max(per_slot.values(), default=0),
                "ready": len(up), "traffic": len(through),
                "ready_slots": len({k[0] for k in up}), "traffic_slots": len({k[0] for k in through})}

    def window(self, app, start, end):
        before = [h for h in self.history[app] if h[0] <= start]
        return ([before[-1]] if before else []) + [h for h in self.history[app] if start < h[0] <= end]


class Part:
    def __init__(self, name):
        self.name = name
        self.dir = os.path.join(OUT, name)
        self.res = json.loads(read(os.path.join(self.dir, "part.json")))

    def load_rest(self):
        res = self.res
        self.app, self.scale = res["app"], res["scale"]
        self.events = json.loads(read(os.path.join(self.dir, "events.json")))
        hosts = json.loads(read(os.path.join(self.dir, "hosts.json")))
        self.hosts = [(h["t"], h["m"], h["table"]) if isinstance(h, dict) else tuple(h) for h in hosts]
        self.hosts.sort(key=lambda h: h[0])
        self.listings = json.loads(read(os.path.join(self.dir, "listings.json")))
        self.rp = Replay(read(os.path.join(self.dir, f"audit-{res['audit_machine']}.txt")))
        self.old = max(p["gen"] for p in res["before"])
        self.window = self.rp.window(self.app, res["seq_start"], res["seq_end"])
        self.samples = res["samples"]
        self.cons = self.containers()
        self.old_cons = [c for c in self.cons if c["gen"] <= self.old]
        self.new_cons = sorted((c for c in self.cons if c["gen"] > self.old), key=lambda c: c.get("create", 0))

    def containers(self):
        out = {}
        for e in sorted(self.events, key=lambda e: e["t"]):
            a, slot = app_of(e["alloc"])
            if a != self.app:
                continue
            c = out.setdefault(e["c"], {"c": e["c"], "m": e["m"], "slot": slot, "gen": e["gen"], "at": e["at"]})
            if e["a"] == "kill":
                if str(e.get("signal")) in ("15", "SIGTERM"):
                    c.setdefault("sigterm", e["t"])
            else:
                c.setdefault(e["a"], e["t"])
            for k in ("mounts", "image", "ip", "first_ready_pass"):
                if e.get(k) is not None:
                    c[k] = e[k]
        return list(out.values())

    def commit(self, key, fn):
        vals = [s[key] for _, _, s in self.window]
        return fn(vals) if vals else None

    def margin(self, old, new):
        """Old container's SIGTERM minus the replacement's `ready_since` as committed by then."""
        if not new or "sigterm" not in old:
            return None
        seen = [s for t, s in self.rp.ready.get((self.app, new["slot"], new["gen"], new["at"]), [])
                if t <= old["sigterm"]]
        return round(old["sigterm"] - seen[-1], 3) if seen else None

    def margins(self):
        new = {c["slot"]: c for c in self.new_cons}
        return {o["slot"]: self.margin(o, new.get(o["slot"])) for o in self.old_cons}

    def hosts_window(self, machine):
        start, end = self.res["t_window_start"], self.res["t_window_end"]
        mine = [(t, table.get(self.app, [])) for t, m, table in self.hosts if m == machine]
        before = [h for h in mine if h[0] < start]
        return before[-1:] + [h for h in mine if start <= h[0] <= end]

    def listing_maxima(self):
        """Each listing of one machine with the latest listing of the others."""
        last, per_slot, total, ticks = {}, 0, 0, 0
        for t, m, rows in sorted(self.listings, key=lambda x: x[0]):
            last[m] = rows
            if not self.res["t_window_start"] <= t <= self.res["t_window_end"] or len(last) < 3:
                continue
            ticks += 1
            slots = collections.Counter(app_of(r[1])[1] for rs in last.values() for r in rs
                                        if len(r) > 1 and app_of(r[1])[0] == self.app)
            per_slot, total = max(per_slot, max(slots.values(), default=0)), max(total, sum(slots.values()))
        return {"per_slot": per_slot, "total": total, "ticks": ticks}

    def done_after(self):
        """Seconds from the deploy call until a poll showed every slot new, ready and on v2's
        digest and every old container was gone."""
        res = self.res
        gone = [c.get("destroy") for c in self.old_cons]
        seen = next((s["t_end"] for s in self.samples
                     if s["t"] >= res["t_deploy"] and len(s["pods"]) == self.scale
                     and all(p["gen"] > self.old and p["ready"] and str(p["image"]).endswith(res["digest_v2"])
                             for p in s["pods"])), None)
        if seen is None or not gone or None in gone:
            return None
        return round(max(seen, max(gone)) - res["t_deploy"], 2)


def concurrency(cons, start="create", end="destroy"):
    marks = sorted([(c[start], 1) for c in cons if start in c] + [(c[end], -1) for c in cons if end in c])
    n = best = 0
    for _, d in marks:
        n += d
        best = max(best, n)
    return best


def per_slot_concurrency(cons, start="create", end="destroy"):
    return max((concurrency([c for c in cons if c["slot"] == s], start, end) for s in {c["slot"] for c in cons}),
               default=0)


def intervals(ts):
    d = sorted(b - a for a, b in zip(ts, ts[1:]))
    if not d:
        return {"n": len(ts)}
    return {"n": len(ts), "median_ms": round(d[len(d) // 2] * 1000), "p99_ms": round(d[int(len(d) * .99)] * 1000),
            "max_ms": round(d[-1] * 1000)}


def load_facts(res):
    load = res.get("load") or []
    bad = [r for r in load if r.get("status") != 200]
    if len(load) < 2:
        return {"requests": len(load), "failed": len(bad), "since_deploy": 0}
    span = max(r["t"] for r in load) - min(r["t"] for r in load)
    return {"requests": len(load), "rps": round((len(load) - 1) / span, 2),
            "since_deploy": sum(res["t_deploy"] <= r["t"] <= res["t_window_end"] for r in load),
            "failed": len(bad), "first_failures": [{k: r.get(k) for k in ("t", "in", "status", "error", "body")}
                                                     for r in sorted(bad, key=lambda r: r["t"])[:8]],
            "versions": dict(collections.Counter(str(r.get("v")) for r in load))}


# ── what every rollout must show ───────────────────────────────────────────────────────────────
def common(p):
    res, sid = p.res, p.name
    judge(sid + ".ran", "error" not in res and res.get("deployment_state") == "ready",
          "the rollout ran to a ready deployment", res.get("error", res.get("deployment_state")))
    info(sid, "leader, pod samples, commits in the window",
         {"leader": [res.get("leader_start"), res.get("leader_end")], "samples": intervals([s["t"] for s in p.samples]),
          "sample_errors": len(res.get("sample_errors", [])), "commits": len(p.window)})
    after = res.get("after", [])
    gens = sorted({x["gen"] for x in after})
    judge(sid + ".new-generation",
          len(after) == p.scale and len(gens) == 1 and gens[0] > p.old
          and all(x["ready"] and str(x["image"]).endswith(res["digest_v2"]) for x in after),
          "every pod runs one new generation, ready, on v2's digest",
          {"old": p.old, "new": gens, "pods": len(after), "v2": res["digest_v2"][:19]})
    listed = [f"{m}: {line}" for m, lines in res.get("containers_after", {}).items() for line in lines
              if len(line.split()) > 2 and line.split()[1].startswith(p.app + "/") and int(line.split()[2]) <= p.old]
    judge(sid + ".no-old", not listed and all("destroy" in c for c in p.old_cons) and len(p.old_cons) == p.scale
          and "containers_after" in res,
          "no old container remains on any machine", {"listed": listed, "old_containers": len(p.old_cons)})
    hb, ha = res.get("history_before", []), res.get("history_after", [])
    judge(sid + ".history", len(ha) == len(hb) + 1, "the history gains exactly one revision",
          {"before": len(hb), "after": len(ha)})


# ── apps without a persistent volume ───────────────────────────────────────────────────────────
def surge_bounds(p):
    n = p.scale
    sizes = [len(s["pods"]) for s in p.samples]
    listed = p.listing_maxima()
    judge(p.name + ".total",
          max(sizes) <= 2 * n and p.commit("total", max) <= 2 * n and concurrency(p.cons) <= 2 * n
          and listed["total"] <= 2 * n,
          f"at most {2 * n} pods at a time (twice the count)",
          {"polls": max(sizes), "commits": p.commit("total", max), "containers": concurrency(p.cons),
           "listings": listed["total"]})
    judge(p.name + ".extra-per-old",
          p.commit("per_slot", max) <= 2 and per_slot_concurrency(p.cons) <= 2 and listed["per_slot"] <= 2,
          "at most 1 extra pod for each old pod (per slot)",
          {"commits": p.commit("per_slot", max), "containers": per_slot_concurrency(p.cons),
           "listings": listed["per_slot"]})
    ready = [len({x["slot"] for x in s["pods"] if x["ready"]}) for s in p.samples]
    ready_all = [sum(bool(x["ready"]) for x in s["pods"]) for s in p.samples]
    judge(p.name + ".ready", min(ready_all) >= n and p.commit("ready", min) >= n,
          f"ready pods never fewer than {n}, in every poll and at every commit",
          {"polls_min": min(ready_all), "slots_polls_min": min(ready), "commits_min": p.commit("ready", min)})
    traffic = {"commits_min_not_held": p.commit("traffic", min)}
    ok = p.commit("traffic", min) >= n
    if p.res.get("domain"):
        for m in INGRESS:
            counts = [len(a) for _, a in p.hosts_window(m)]
            traffic[m] = {"min_upstreams": min(counts, default=None), "max": max(counts, default=None),
                          "entries": len(counts)}
            ok = ok and bool(counts) and min(counts) >= n
    judge(p.name + ".traffic", ok, f"pods that are ready and receiving traffic never fewer than {n}", traffic)


def hold_before_drain(p):
    ms = p.margins()
    judge(p.name + ".hold-drain", len(ms) == p.scale and all(v is not None and v >= HOLD for v in ms.values()),
          "every old pod got SIGTERM at least 10 s after its replacement became ready (s, by slot)", ms)
    info(p.name, "SIGTERM to the container's end (s), by slot",
         {o["slot"]: round(o["die"] - o["sigterm"], 3) for o in p.old_cons if "die" in o and "sigterm" in o})


def hold_before_traffic(p):
    """Each new pod's first traffic against its own first passed `ready`."""
    rows = []
    for c in p.new_cons:
        answers = [r for r in p.res.get("load") or [] if r.get("v") == "v2" and str(r.get("slot")) == str(c["slot"])]
        ip = c.get("ip") or next((r.get("ip") for r in answers), None) or next(
            (a.split("/")[0] for s in p.samples for x in s["pods"]
             if x["slot"] == c["slot"] and x["gen"] == c["gen"] for a in (x["addr"] or [])), None)
        seen = [t for t, _, table in p.hosts if t >= c["create"] and ip in table.get(p.app, [])]
        passes = [r["ready_at"] for r in answers if r.get("ready_at")]
        passed = c.get("ready", min(passes) if passes else None)
        firsts = seen + [r["now"] for r in answers if r.get("now")]
        rows.append({"slot": c["slot"], "ip": ip, "first_ready_pass": passed,
                     "first_traffic": min(firsts) if firsts else None,
                     "traffic_after_pass_s": round(min(firsts) - passed, 3) if firsts and passed else None})
    judge(p.name + ".hold-traffic",
          len(rows) == p.scale and all(r["traffic_after_pass_s"] is not None and r["traffic_after_pass_s"] >= HOLD
                                        for r in rows),
          "each new pod first gets traffic at least 10 s after it first passed `ready`", rows)


def surge_order(p):
    new = {c["slot"]: c for c in p.new_cons}
    lead = {o["slot"]: round(o["sigterm"] - new[o["slot"]]["create"], 3)
            if o["slot"] in new and "sigterm" in o else None for o in p.old_cons}
    judge(p.name + ".surge", len(lead) == p.scale and all(v is not None and v > 0 for v in lead.values()),
          "every replacement was created before the old pod of its slot got SIGTERM (s before)", lead)


def all_new_first(p):
    creates = [c["create"] for c in p.new_cons if "create" in c]
    stops = [c["sigterm"] for c in p.old_cons if "sigterm" in c]
    ok = len(creates) == p.scale and len(stops) == p.scale and max(creates) < min(stops)
    judge(p.name + ".all-new-first", ok, f"all {p.scale} new pods exist before the first old one stops",
          {"new": len(creates), "last_new_created_before_first_old_sigterm_s":
           round(min(stops) - max(creates), 3) if creates and stops else None,
           "spread_of_new_creations_s": round(max(creates) - min(creates), 3) if creates else None})


def done_line(p, limit):
    end = p.done_after()
    if limit is None:
        info(p.name, "seconds from the deploy call to all new and no old container", end)
    else:
        judge(p.name + ".done", end is not None and end <= limit,
              f"all on the new generation, old containers gone, within {limit} s", end)


def waves(p):
    """Room for one extra pod: the k-th replacement exists only after k-1 old pods left."""
    left = sorted(c["die"] for c in p.old_cons if "die" in c)
    creates = [c["create"] for c in p.new_cons]
    running = concurrency(p.cons, "start", "die")
    ok = len(creates) == p.scale and len(left) == p.scale and running <= p.scale + 1 \
        and all(creates[k] > left[k - 1] for k in range(1, p.scale))
    judge(p.name + ".waves", ok, "the rest of the new pods start only as old pods leave; never more than 5",
          {"max_running": running, "max_containers": concurrency(p.cons),
           "new_created_after_previous_old_left_s": [round(creates[k] - left[k - 1], 3)
                                                     for k in range(1, min(len(creates), len(left) + 1))]})
    judge(p.name + ".room-total",
          max(len(s["pods"]) for s in p.samples) <= p.scale + 1 and p.commit("total", max) <= p.scale + 1,
          "never more pods than the machines have room for",
          {"polls": max(len(s["pods"]) for s in p.samples), "commits": p.commit("total", max)})


def surge_part(p, *, live, roomy=True, limit=None):
    common(p)
    surge_bounds(p)
    hold_before_drain(p)
    if p.res.get("domain"):
        hold_before_traffic(p)
    if roomy:
        surge_order(p)
        all_new_first(p)
    else:
        waves(p)
    done_line(p, limit)
    if live and p.res.get("domain"):
        f = load_facts(p.res)
        judge(p.name + ".no-failed-request", f["failed"] == 0 and f.get("since_deploy", 0) > 0,
              "0 failed requests at 20 per second during the rollout", f)


# ── apps with a persistent volume ──────────────────────────────────────────────────────────────
def source(c):
    return next((m["source"] for m in c.get("mounts", []) if m["destination"] == "/data"), None)


def persistent_part(p):
    common(p)
    res, n, sid = p.res, p.scale, p.name
    judge(sid + ".mounts-known", all(source(c) for c in p.cons) and len(p.cons) == 2 * n,
          "every container of the app and its mount at /data was recorded", {"containers": len(p.cons)})
    groups = collections.defaultdict(list)
    for c in p.cons:
        groups[(c["m"], source(c))].append(c)
    at_once = [concurrency(g) for g in groups.values()]
    judge(sid + ".one-per-volume", len(groups) == n and all(v <= 1 for v in at_once),
          "at most 1 container per slot volume at any instant",
          {"volumes": len(groups), "max_containers": at_once,
           "max_running": [concurrency(g, "start", "die") for g in groups.values()]})
    info(sid, "mount timeline", [{"machine": m, "source": s, "containers": [
        {k: c.get(k) for k in ("c", "slot", "gen", "create", "start", "sigterm", "die", "destroy")}
        for c in sorted(g, key=lambda c: c.get("create", 0))]} for (m, s), g in sorted(groups.items(), key=str)])
    old = {c["slot"]: c for c in p.old_cons}
    new = {c["slot"]: c for c in p.new_cons}
    order = []
    for slot, o in sorted(old.items()):
        c = new.get(slot)
        if not c:
            order.append({"slot": slot, "new": None})
            continue
        gone = p.rp.deleted.get((p.app, slot, o["gen"], o["at"]))
        made = p.rp.inserted.get((p.app, slot, c["gen"], c["at"]))
        order.append({"slot": slot, "old_end_to_new_create_s": round(c["create"] - o["die"], 3) if "die" in o else None,
                      "old_row_deleted_at_log": gone and gone[2], "new_row_inserted_at_log": made and made[2],
                      "same_machine": o["m"] == c["m"], "same_source": source(o) == source(c)})
    judge(sid + ".confirmed-stop",
          len(order) == n and all(r.get("old_end_to_new_create_s") is not None and r["old_end_to_new_create_s"] > 0
                                  and r["old_row_deleted_at_log"] and r["new_row_inserted_at_log"]
                                  and r["old_row_deleted_at_log"] < r["new_row_inserted_at_log"] for r in order),
          "each slot's old pod has a confirmed stop before its replacement is created", order)
    steps = []
    for o in sorted((c for c in p.old_cons if "sigterm" in c), key=lambda c: c["sigterm"]):
        c = new.get(o["slot"])
        since = p.rp.ready.get((p.app, o["slot"], c["gen"], c["at"])) if c else None
        steps.append((o["slot"], o["sigterm"], since[0][1] if since else None))
    gaps = [round(steps[i + 1][1] - steps[i][2], 3) if steps[i][2] else None for i in range(len(steps) - 1)]
    judge(sid + ".one-at-a-time", len(steps) == n and all(g is not None and g > 0 for g in gaps),
          "slots are replaced one at a time: the next old pod is stopped after the previous replacement is ready (s)",
          gaps)
    listed = p.listing_maxima()
    polls_slot = max(max(collections.Counter(x["slot"] for x in s["pods"]).values(), default=0) for s in p.samples)
    judge(sid + ".one-per-slot",
          max(listed["per_slot"], per_slot_concurrency(p.cons), polls_slot, p.commit("per_slot", max)) <= 1,
          "a slot never has two containers",
          {"listings": listed["per_slot"], "ticks": listed["ticks"], "events": per_slot_concurrency(p.cons),
           "polls": polls_slot, "commits": p.commit("per_slot", max)})
    polls_total = max(len(s["pods"]) for s in p.samples)
    judge(sid + ".no-more-than-pods",
          max(listed["total"], concurrency(p.cons), polls_total, p.commit("total", max)) <= n,
          f"never more than {n} containers or pods",
          {"listings": listed["total"], "events": concurrency(p.cons), "polls": polls_total,
           "commits": p.commit("total", max), "n_polls": len(p.samples)})
    not_ready = max(n - len({x["slot"] for x in s["pods"] if x["ready"]}) for s in p.samples)
    down = {"polls_not_ready": not_ready, "commits_not_ready": n - p.commit("ready_slots", min)}
    ok = not_ready <= 1 and down["commits_not_ready"] <= 1
    if res.get("domain"):
        down["commits_without_traffic"] = n - p.commit("traffic_slots", min)
        ok = ok and down["commits_without_traffic"] <= 1
        for m in INGRESS:
            counts = [len(a) for _, a in p.hosts_window(m)]
            down[m + "_min_upstreams"] = min(counts, default=None)
            down[m + "_entries_with_2_or_more_down"] = sum(n - c >= 2 for c in counts)
            ok = ok and bool(counts) and min(counts) >= n - 1
    judge(sid + ".one-down", ok, "at most 1 slot is down at a time (the others keep serving)", down)
    before = {v["slot"]: (v["machine"], v["id"]) for v in res.get("volumes_before", [])}
    after = {v["slot"]: (v["machine"], v["id"]) for v in res.get("volumes_after", [])}
    judge(sid + ".same-machine-volume",
          len(before) == n and before == after
          and all(s in new and old[s]["m"] == new[s]["m"] and source(old[s]) == source(new[s]) for s in old),
          "every slot on the same machine and volume before and after",
          {"volumes_before": res.get("volumes_before"), "volumes_after": res.get("volumes_after"),
           "containers": {s: [old[s]["m"], new.get(s, {}).get("m")] for s in old}})
    done_line(p, 180)
    if res.get("domain") and res.get("load"):
        info(sid, "load on the route during the rollout of the persistent app (not judged)", load_facts(res))
    if "persistent_without_handler" in res:
        info(sid, "a `persistent` volume with no volume handler gets", res["persistent_without_handler"])


KIND = {
    "p1": lambda p, live: surge_part(p, live=live),
    "p2": lambda p, live: surge_part(p, live=live),
    "p3": lambda p, live: persistent_part(p),
    "p4e": lambda p, live: surge_part(p, live=live),
    "p4s": lambda p, live: surge_part(p, live=live),
    "four": lambda p, live: surge_part(p, live=live, limit=60),
    "p5live": lambda p, live: surge_part(p, live=live, limit=60),
    "room": lambda p, live: surge_part(p, live=live, roomy=False),
    "s5": lambda p, live: surge_part(p, live=live, limit=60),
    "s6": lambda p, live: persistent_part(p),
    "p6live": lambda p, live: persistent_part(p),
}


def analyse(name, live):
    kind = name.split("-")[0]
    try:
        p = Part(name)
        if p.res.get("crash") or "audit_machine" not in p.res:
            judge(name + ".ran", False, "the part ran", str(p.res.get("crash") or p.res.get("error"))[-800:])
            return
        p.load_rest()
        KIND[kind](p, live)
    except Exception:
        import traceback
        judge(name + ".analysis", False, "the part could be judged", traceback.format_exc()[-800:])


def main():
    names = sorted(d for d in os.listdir(OUT) if os.path.isdir(os.path.join(OUT, d))
                   and d.split("-")[0] in KIND)
    live = os.path.exists(os.path.join(OUT, "live"))
    wanted = os.environ.get("COR210_EXPECT", "")
    for name in [w for w in wanted.split(",") if w and w not in names]:
        judge(name + ".ran", False, "the part ran", "no data")
    seeded = [n for n in names if n.startswith(("s5-", "s6-"))]
    for name in names:
        if name not in seeded:
            analyse(name, live)
    for kind, title in (("s5", "stateless, scale 1 to 6: the bounds of (5) at every commit"),
                        ("s6", "persistent volumes, scale 3: the checks of (6) at every commit")):
        mine = [n for n in seeded if n.startswith(kind)]
        if not mine:
            continue
        table = []
        with open(os.path.join(OUT, f"{kind}-seeds.log"), "w") as log:
            stdout, sys.stdout = sys.stdout, log
            try:
                for name in mine:
                    mark = len(LINES)
                    analyse(name, live)
                    res = json.loads(read(os.path.join(OUT, name, "part.json")))
                    table.append({"seed": res.get("seed"), "scale": res.get("scale"), "routed": bool(res.get("domain")),
                                  "bad": [l["id"].split(".", 1)[1] for l in LINES[mark:] if l["result"] == "FAIL"]})
            finally:
                sys.stdout = stdout
        judge(kind + ".all-seeds", len(table) == 50, "all 50 seeds ran", len(table))
        judge(kind + ".bounds", not any(r["bad"] for r in table), title,
              {"seeds": len(table), "held": sum(not r["bad"] for r in table),
               "scales": dict(collections.Counter(r["scale"] for r in table)),
               "routed": sum(r["routed"] for r in table),
               "failed": [r for r in table if r["bad"]]})
        worst = collections.defaultdict(list)
        for line in LINES:
            if line["id"].startswith(kind + "-"):
                what = line["id"].split(".", 1)[-1]
                if what == "hold-drain":
                    worst["smallest_ready_to_sigterm_s"] += [v for v in line["value"].values() if v is not None]
                if what == "done" and line["value"] is not None:
                    worst["longest_rollout_s"].append(line["value"])
                if what == "hold-traffic":
                    worst["smallest_pass_to_traffic_s"] += [r["traffic_after_pass_s"] for r in line["value"]
                                                             if r["traffic_after_pass_s"] is not None]
        info(kind, "over the seeds", {k: (max if k.startswith("longest") else min)(v) for k, v in worst.items() if v})
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(LINES, f, default=str)
    failed = [l["id"] for l in LINES if l["result"] == "FAIL"]
    print(f"{sum(l['result'] == 'ok' for l in LINES)} judged lines held, {len(failed)} failed: {failed[:60]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
