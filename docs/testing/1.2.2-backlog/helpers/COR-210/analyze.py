#!/usr/bin/env python3
"""COR-210: judge what `collect.py` wrote. `analyze.py OUT PART...`; prints one line per judged or
reported value, writes OUT/results.json and exits 1 when a judged line is false.
The expectations are in expectations.md."""

import collections
import gzip
import json
import os
import re
import sys

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m4"]
INGRESS = ["m1", "m2"]
LINES = []


def load(name):
    with gzip.open(os.path.join(OUT, name + ".json.gz"), "rt") as f:
        return json.load(f)


EVENTS = load("events")
HOSTS = load("hosts")
LISTINGS = load("listings")


def judge(sid, ok, what, value):
    LINES.append({"id": sid, "verdict": "PASS" if ok else "FAIL", "what": what, "value": value})
    print(f"{'ok  ' if ok else 'FAIL'} {sid}: {what}: {value}", flush=True)


def info(sid, what, value):
    LINES.append({"id": sid, "verdict": "info", "what": what, "value": value})
    print(f"info {sid}: {what}: {value}", flush=True)


# ── the committed record ───────────────────────────────────────────────────────────────────────
def read_audit(machine):
    rows = []
    with gzip.open(os.path.join(OUT, f"audit-{machine}.txt.gz"), "rt") as f:
        for line in f:
            p = line.rstrip("\n").split("|")
            if len(p) != 11:
                continue
            rows.append({"seq": int(p[0]), "t": int(p[1]) / 1000, "tbl": p[2], "op": p[3], "inst": p[4],
                         "gen": int(p[5]) if p[5] else None, "at": int(p[6]) if p[6] else None, "state": p[7],
                         "status": p[8], "machine": p[9], "num": int(p[10]) if p[10] else None})
    return rows


AUDITS = {m: read_audit(m) for m in MACHINES}


def app_of(inst):
    a, pod, n = inst.split("/")
    return (a, int(n)) if "." not in pod else (None, None)


class Replay:
    """The allocation table after every commit, for one controller's record."""

    def __init__(self, rows):
        self.commits = []  # (seq, t, log_idx, {app: snapshot}) for the apps the commit touched
        self.history = collections.defaultdict(list)  # app -> [(seq, t, snapshot)]
        self.inserted, self.deleted, self.ready = {}, {}, {}
        alloc = collections.defaultdict(dict)  # app -> {(slot, gen, at): row}
        holds = set()
        touched, pending_ins, pending_del = set(), [], []
        for r in rows:
            if r["tbl"] == "commit":
                for k in pending_ins:
                    self.inserted[k] = (r["seq"], r["t"], r["num"])
                for k in pending_del:
                    self.deleted[k] = (r["seq"], r["t"], r["num"])
                for app in touched:
                    self.history[app].append((r["seq"], r["t"], self.snapshot(alloc[app], holds, app)))
                touched, pending_ins, pending_del = set(), [], []
                continue
            app, slot = app_of(r["inst"])
            if app is None:
                continue
            key = (slot, r["gen"], r["at"])
            full = (app, *key)
            touched.add(app)
            if r["tbl"] == "alloc":
                if r["op"] == "d":
                    alloc[app].pop(key, None)
                    holds.discard(full)
                    pending_del.append(full)
                else:
                    old = alloc[app].get(key, {})
                    alloc[app][key] = {**old, "state": r["state"], "status": r["status"], "machine": r["machine"]}
                    if r["op"] == "i":
                        pending_ins.append(full)
            elif r["tbl"] == "detail":
                if r["num"] is not None:
                    self.ready.setdefault(full, r["num"] / 1000)
            elif r["tbl"] == "hold":
                (holds.add if r["op"] == "i" else holds.discard)(full)

    @staticmethod
    def snapshot(rows, holds, app):
        per_slot = collections.Counter(k[0] for k in rows)
        ready = {k[0] for k, v in rows.items() if v["state"] == "active" and v["status"] == "ready"}
        traffic = {k[0] for k, v in rows.items()
                   if v["state"] == "active" and v["status"] == "ready" and (app, *k) not in holds}
        return {"total": len(rows), "per_slot": max(per_slot.values(), default=0), "ready": len(ready),
                "traffic": len(traffic)}

    def window(self, app, start, end):
        """The state at `start` and after every later commit up to `end` that touched the app."""
        before = [h for h in self.history[app] if h[0] <= start]
        inside = [h for h in self.history[app] if start < h[0] <= end]
        return ([before[-1]] if before else []) + inside


REPLAYS = {}


def replay(machine):
    if machine not in REPLAYS:
        REPLAYS[machine] = Replay(AUDITS[machine])
    return REPLAYS[machine]


# ── containers ─────────────────────────────────────────────────────────────────────────────────
def containers(app):
    out = {}
    for e in EVENTS:
        a, slot = app_of(e["alloc"])
        if a != app:
            continue
        c = out.setdefault(e["c"], {"c": e["c"], "m": e["m"], "slot": slot, "gen": e["gen"], "at": e["at"]})
        if e["a"] == "kill":
            if e.get("signal") == "15":
                c.setdefault("sigterm", e["t"])
            elif e.get("signal") == "9":
                c.setdefault("sigkill", e["t"])
        else:
            c[e["a"]] = e["t"]
        if "mounts" in e:
            c["mounts"], c["image"] = e["mounts"], e.get("image")
        if "inspect_error" in e:
            c["inspect_error"] = e["inspect_error"]
    return list(out.values())


def concurrency(cons, start="create", end="destroy"):
    marks = sorted([(c[start], 1) for c in cons if start in c] + [(c[end], -1) for c in cons if end in c],
                   key=lambda x: (x[0], x[1]))
    n = best = 0
    for _, d in marks:
        n += d
        best = max(best, n)
    return best


def per_slot_concurrency(cons, start="create", end="destroy"):
    slots = {c["slot"] for c in cons}
    return max((concurrency([c for c in cons if c["slot"] == s], start, end) for s in slots), default=0)


def intervals(ts):
    d = sorted(b - a for a, b in zip(ts, ts[1:]))
    if not d:
        return {}
    return {"n": len(ts), "median_ms": round(d[len(d) // 2] * 1000, 1), "p99_ms": round(d[int(len(d) * .99)] * 1000, 1),
            "max_ms": round(d[-1] * 1000, 1)}


def old_new(cons, old_gen):
    old = {c["slot"]: c for c in cons if c["gen"] == old_gen}
    new = {c["slot"]: c for c in cons if c["gen"] > old_gen}
    return old, new


def margins(rp, app, cons, old_gen):
    """Per slot: old container's SIGTERM minus the replacement's committed `ready_since`."""
    old, new = old_new(cons, old_gen)
    out = {}
    for slot, o in old.items():
        n = new.get(slot)
        ready = rp.ready.get((app, slot, n["gen"], n["at"])) if n else None
        out[slot] = round(o["sigterm"] - ready, 3) if ready is not None and "sigterm" in o else None
    return out


def pod_addresses(res, old_gen):
    return sorted({a.split("/")[0] for s in res["samples"] for p in s["pods"] if p["gen"] > old_gen for a in p["addr"]})


def hosts_window(res, machine):
    app = res["app"]
    return [(t, table.get(app, [])) for t, m, table in HOSTS
            if m == machine and res["t_window_start"] <= t <= res["t_window_end"]]


def common(sid, res):
    """What every live rollout reports, and whether it ran at all."""
    judge(sid + ".ran", "error" not in res and res.get("deployment_state") == "ready",
          "the rollout ran to a ready deployment", res.get("error", res.get("deployment_state"))[-600:]
          if res.get("error") else res.get("deployment_state"))
    info(sid, "load and leader", {"start": res.get("uptime_start"), "end": res.get("uptime_end"),
                                   "quiet": res.get("quiet"), "leader": [res.get("leader_start"), res.get("leader_end")]})
    info(sid, "pod samples", {**intervals([s["t"] for s in res["samples"]]), "errors": len(res["sample_errors"])})
    if res.get("domain"):
        for m in INGRESS:
            info(sid, f"hosts samples on {m}", intervals([t for t, _ in hosts_window(res, m)]))
    judge(sid + ".rec", all(res["recorders_alive"]), "every recorder was alive at the end", res["recorders_alive"])


def rollout_facts(res):
    app, scale = res["app"], res["scale"]
    rp = replay(res["audit_machine"])
    cons = containers(app)
    old_gen = max(p["gen"] for p in res["before"])
    window = rp.window(app, res["seq_start"], res["seq_end"])
    return app, scale, rp, cons, old_gen, window


def commit_values(window, key, fn):
    vals = [snap[key] for _, _, snap in window]
    return fn(vals) if vals else None


def load_failures(res):
    bad = [r for r in res["load"] if r.get("status") != 200]
    inside = [r for r in res["load"] if res["t_deploy"] <= r["t"] <= res["t_window_end"]]
    span = max(r["t"] for r in res["load"]) - min(r["t"] for r in res["load"])
    return {"requests": len(res["load"]), "since_deploy": len(inside), "rps": round((len(res["load"]) - 1) / span, 2),
            "failed": len(bad), "first_failures": [{k: r.get(k) for k in ("t", "in", "status", "error", "body")}
                                                     for r in sorted(bad, key=lambda r: r["t"])[:8]],
            "max_latency_ms": round(max(r["done"] - r["t"] for r in res["load"]) * 1000),
            "versions": dict(collections.Counter(r.get("v") for r in res["load"]))}


def surge_lines(sid, res):
    """The bounds of (1): every sample, every commit, every container event."""
    app, scale, rp, cons, old_gen, window = rollout_facts(res)
    sizes = [len(s["pods"]) for s in res["samples"]]
    judge(sid + ".total", max(sizes) <= scale + 1,
          f"pods in total at most {scale + 1} in every sample of apps.pods", {"max": max(sizes), "samples": len(sizes)})
    for m in INGRESS:
        counts = [len(a) for _, a in hosts_window(res, m)]
        judge(sid + f".traffic-{m}", min(counts) >= scale,
              f"ready pods with traffic at least {scale} in every sample of {m}'s upstreams",
              {"min": min(counts), "max": max(counts), "samples": len(counts),
               "below": sum(c < scale for c in counts)})
    judge(sid + ".commit-total", commit_values(window, "total", max) <= scale + 1,
          f"allocation rows at most {scale + 1} at every commit",
          {"max": commit_values(window, "total", max), "commits": len(window)})
    judge(sid + ".commit-traffic", commit_values(window, "traffic", min) >= scale,
          f"slots ready and not held from traffic at least {scale} at every commit",
          {"min": commit_values(window, "traffic", min), "commits": len(window)})
    judge(sid + ".containers", concurrency(cons) <= scale + 1, f"containers on all machines at most {scale + 1}",
          {"max": concurrency(cons), "running_max": concurrency(cons, "start", "die")})
    info(sid, "old SIGTERM minus replacement's ready_since (s), by slot", margins(rp, app, cons, old_gen))


def first_traffic_lines(sid, res):
    app, scale, rp, cons, old_gen, _ = rollout_facts(res)
    rows = []
    for ip in pod_addresses(res, old_gen):
        seen = [t for t, m, table in HOSTS if ip in table.get(app, []) and t >= res["t_deploy"]]
        answers = [r for r in res["load"] if r.get("ip") == ip and r.get("v") == "v2"]
        ready = min((r["ready_at"] for r in answers if r.get("ready_at")), default=None)
        firsts = ([min(seen)] if seen else []) + ([min(r["now"] for r in answers)] if answers else [])
        rows.append({"ip": ip, "first_ready_pass": ready, "first_in_upstreams": min(seen) if seen else None,
                     "first_answer": min((r["now"] for r in answers), default=None),
                     "upstreams_after_pass_s": round(min(seen) - ready, 3) if seen and ready else None,
                     "traffic_after_pass_s": round(min(firsts) - ready, 3) if firsts and ready else None})
    ok = len(rows) == scale and all(r["traffic_after_pass_s"] is not None and r["traffic_after_pass_s"] >= 10.0 for r in rows)
    judge(sid + ".hold", ok, f"each of the {scale} new pods first gets traffic at least 10 s after its first ready pass", rows)


def part_p1(res, sid="S1", hold="S2", name="p1"):
    common(sid, res)
    surge_lines(sid, res)
    first_traffic_lines(hold, res)
    f = load_failures(res)
    judge(f"S4.{name}", f["failed"] == 0 and f["since_deploy"] > 0,
          f"0 failed requests at 20 per second during the rollout of the {res['scale']}-pod app", f)


def part_p2(res):
    part_p1(res, "S3", "S3", "p2")


def mount_source(c):
    return next((m["source"] for m in c.get("mounts", []) if m["destination"] == "/data"), None)


def part_p3(res):
    common("S5", res)
    app, scale, rp, cons, old_gen, window = rollout_facts(res)
    judge("S5.mounts-known", all(mount_source(c) for c in cons) and len(cons) == 2 * scale,
          "every container of the app and its mount at /data was recorded",
          {"containers": len(cons), "errors": [c.get("inspect_error") for c in cons if c.get("inspect_error")]})
    groups = collections.defaultdict(list)
    for c in cons:
        groups[(c["m"], mount_source(c))].append(c)
    table = [{"machine": m, "source": src, "max_at_once": concurrency(g), "max_running": concurrency(g, "start", "die"),
              "timeline": [{k: c.get(k) for k in ("c", "slot", "gen", "create", "start", "sigterm", "die", "destroy")}
                           for c in sorted(g, key=lambda c: c.get("create", 0))]} for (m, src), g in sorted(groups.items(), key=str)]
    judge("S5.one-per-volume", len(groups) == scale and all(t["max_at_once"] <= 1 for t in table),
          f"at most 1 container on each of the {scale} slot volumes at any instant",
          {"volumes": len(groups), "max_at_once": [t["max_at_once"] for t in table],
           "max_running": [t["max_running"] for t in table]})
    info("S5", "mount timeline", table)
    old, new = old_new(cons, old_gen)
    order = []
    for slot in sorted(old):
        o, n = old[slot], new.get(slot)
        if not n:
            order.append({"slot": slot, "new": None})
            continue
        deleted = rp.deleted.get((app, slot, o["gen"], o["at"]))
        inserted = rp.inserted.get((app, slot, n["gen"], n["at"]))
        order.append({"slot": slot, "die_to_create_s": round(n["create"] - o["die"], 3) if "die" in o else None,
                      "old_row_deleted_log_idx": deleted and deleted[2], "new_row_inserted_log_idx": inserted and inserted[2],
                      "same_machine": o["m"] == n["m"], "same_source": mount_source(o) == mount_source(n)})
    ok = len(order) == scale and all(
        r.get("die_to_create_s") is not None and r["die_to_create_s"] > 0 and r["old_row_deleted_log_idx"]
        and r["new_row_inserted_log_idx"] and r["old_row_deleted_log_idx"] < r["new_row_inserted_log_idx"] for r in order)
    judge("S6.confirmed-stop", ok, "each slot's old pod stopped, confirmed, before its replacement was created", order)
    judge("S7.commit-down", scale - commit_values(window, "traffic", min) <= 1,
          "at most 1 slot without a ready pod that receives traffic, at every commit",
          {"most_down": scale - commit_values(window, "traffic", min), "commits": len(window),
           "seconds_with_2_or_more_down": round(sum(
               (window[i + 1][1] if i + 1 < len(window) else res["t_window_end"]) - t
               for i, (_, t, s) in enumerate(window) if scale - s["traffic"] >= 2), 3)})
    for m in INGRESS:
        h = hosts_window(res, m)
        counts = [len(a) for _, a in h]
        judge(f"S7.traffic-{m}", min(counts) >= scale - 1,
              f"at most 1 slot missing from {m}'s upstreams in every sample",
              {"min_addresses": min(counts), "samples": len(counts), "samples_with_2_or_more_down": sum(scale - c >= 2 for c in counts),
               "samples_with_0_addresses": counts.count(0)})
    not_ready = [scale - len({p["slot"] for p in s["pods"] if p["ready"]}) for s in res["samples"]]
    info("S7", "narrow reading, slots with no pod `ready: true`: most in any sample and at any commit",
         {"samples": max(not_ready), "commits": scale - commit_values(window, "ready", min)})
    info("S7", "load on the route during the rollout of the persistent app", load_failures(res))
    info("S5", "rows per slot and in total, most at any commit",
         {"per_slot": commit_values(window, "per_slot", max), "total": commit_values(window, "total", max)})
    info("S5", "volumes before and after", [res.get("volumes_before"), res.get("volumes_after")])
    info("S5", "what /data/history of each new pod held (the volume is kept)",
         sorted({(r["slot"], tuple(r["history"])) for r in res["load"] if r.get("v") == "v2"}))


def part_p4(res):
    for kind in ("ephemeral", "shared"):
        r = res.get(kind)
        if not r:
            judge(f"S8.{kind}", False, "the part ran", res.get("crash", "missing")[-600:])
            continue
        common(f"S8.{kind}", r)
        app, scale, rp, cons, old_gen, window = rollout_facts(r)
        old, new = old_new(cons, old_gen)
        before_stop = {s: round(old[s]["sigterm"] - new[s]["create"], 3) if s in new and "sigterm" in old[s] else None for s in old}
        judge(f"S8.{kind}.surge", len(before_stop) == scale and all(v is not None and v > 0 for v in before_stop.values()),
              f"{kind}: every new container was created before the old one of its slot got SIGTERM (s before)", before_stop)
        ms = margins(rp, app, cons, old_gen)
        judge(f"S8.{kind}.hold", all(v is not None and v >= 10.0 for v in ms.values()),
              f"{kind}: SIGTERM at least 10 s after the replacement became ready", ms)
        surge_lines(f"S8.{kind}", r)
        info(f"S8.{kind}", "most containers at once (scale 3; 4 is a surge)", concurrency(cons))
        info(f"S8.{kind}", "mount sources at /data by (slot, generation)",
             [(c["slot"], c["gen"], c["m"], mount_source(c)) for c in sorted(cons, key=lambda c: (c["slot"], c["gen"]))])
        info(f"S8.{kind}", "load", load_failures(r))
        if r.get("volumes_before"):
            info(f"S8.{kind}", "volumes", [r["volumes_before"], r.get("volumes_after")])
    info("S8", "volume handler answers", res.get("handler"))


def rollout_end(res, app, cons, old_gen, digest_key="digest_v2"):
    """When every slot first ran the new generation, ready, on v2's digest, and no old container was left."""
    scale = res["scale"]
    old_gone = [c.get("destroy") for c in cons if c["gen"] == old_gen]
    seen = next((s["t_end"] for s in res["samples"] if s["t"] >= res["t_deploy"] and len(s["pods"]) == scale
                 and all(p["gen"] > old_gen and p["ready"] and p["image"].endswith(res[digest_key]) for p in s["pods"])), None)
    if seen is None or not old_gone or None in old_gone:
        return None
    return round(max(seen, max(old_gone)) - res["t_deploy"], 2)


def old_listed(res, old_gen, app):
    return [f"{m}: {line}" for m, lines in res["containers_after"].items() for line in lines
            if line.split()[1:2] and line.split()[1].startswith(app + "/") and int(line.split()[2]) <= old_gen]


def part_p5live(res):
    common("S10", res)
    app, scale, rp, cons, old_gen, window = rollout_facts(res)
    sizes = [len(s["pods"]) for s in res["samples"]]
    ready = [sum(p["ready"] for p in s["pods"]) for s in res["samples"]]
    machines = sorted({p["m"] for p in res["before"]})
    info("S10", "machines that held the 4 pods before the rollout", machines)
    judge("S10.pods", max(sizes) <= 5, "at most 5 pods in every 200 ms poll", {"max": max(sizes), "polls": len(sizes)})
    judge("S10.extra", concurrency(cons) <= 5 and commit_values(window, "total", max) <= 5,
          "at most 1 extra: containers on all machines and allocation rows at every commit",
          {"containers_max": concurrency(cons), "rows_max": commit_values(window, "total", max), "commits": len(window)})
    judge("S10.ready", min(ready) >= 4 and commit_values(window, "traffic", min) >= 4,
          "ready count never below 4, in every poll and at every commit",
          {"polls_min": min(ready), "commits_min": commit_values(window, "traffic", min)})
    ms = margins(rp, app, cons, old_gen)
    judge("S11.hold", len(ms) == 4 and all(v is not None and v >= 10.0 for v in ms.values()),
          "every old pod got SIGTERM at least 10 s after its replacement became ready (s)", ms)
    old, new = old_new(cons, old_gen)
    info("S11", "SIGTERM to the container's end (s), by slot",
         {s: round(c["die"] - c["sigterm"], 3) for s, c in old.items() if "die" in c and "sigterm" in c})
    end = rollout_end(res, app, cons, old_gen)
    judge("S12.done", end is not None and end <= 180, "all 4 on the new generation with v2's digest within 180 s (s)", end)
    info("S12", "v2 digest, images and generations of the pods after",
         [res["digest_v2"], sorted({(p["gen"], p["image"].split("@")[-1]) for p in res["after"]}), "v1 " + res["digest_v1"]])
    info("S12", "generations of all containers of the app", sorted({c["gen"] for c in cons}))
    hb, ha = res["history_before"], res["history_after"]
    judge("S13.history", len(ha) == len(hb) + 1, "the history gains exactly one revision", {"before": hb, "after": ha})
    listed = old_listed(res, old_gen, app)
    judge("S14.no-old", not listed and all("destroy" in c for c in cons if c["gen"] == old_gen),
          "no machine lists an old container", listed)


def part_p6live(res):
    common("S17", res)
    app, scale, rp, cons, old_gen, window = rollout_facts(res)
    # the listings: each tick of one machine with the latest listing of the other two
    last, per_slot, total, ticks = {}, 0, 0, 0
    for t, m, rows in sorted(LISTINGS, key=lambda x: x[0]):
        last[m] = (t, rows)
        if not res["t_window_start"] <= t <= res["t_window_end"] or len(last) < 3:
            continue
        ticks += 1
        slots = collections.Counter(app_of(r[1])[1] for _, rs in last.values() for r in rs
                                    if len(r) > 1 and app_of(r[1])[0] == app)
        per_slot, total = max(per_slot, max(slots.values(), default=0)), max(total, sum(slots.values()))
    api_slot = max(max(collections.Counter(p["slot"] for p in s["pods"]).values()) for s in res["samples"])
    judge("S17.one-per-slot", per_slot <= 1 and per_slot_concurrency(cons) <= 1 and api_slot <= 1
          and commit_values(window, "per_slot", max) <= 1, "never two containers for one slot",
          {"listings": per_slot, "listing_ticks": ticks, "events": per_slot_concurrency(cons), "polls": api_slot,
           "commits": commit_values(window, "per_slot", max)})
    sizes = [len(s["pods"]) for s in res["samples"]]
    judge("S18.three", total <= 3 and concurrency(cons) <= 3 and max(sizes) <= 3 and commit_values(window, "total", max) <= 3,
          "never more than 3", {"listings": total, "events": concurrency(cons), "polls": max(sizes),
                                 "commits": commit_values(window, "total", max), "n_polls": len(sizes)})
    not_ready = [scale - len({p["slot"] for p in s["pods"] if p["ready"]}) for s in res["samples"]]
    judge("S19.one-not-ready", max(not_ready) <= 1 and scale - commit_values(window, "ready", min) <= 1,
          "at most 1 slot not ready, in every poll and at every commit",
          {"polls": max(not_ready), "commits": scale - commit_values(window, "ready", min), "n_commits": len(window)})
    info("S19", "listing intervals per machine", {m: intervals([t for t, mm, _ in LISTINGS if mm == m and
         res["t_window_start"] <= t <= res["t_window_end"]]) for m in MACHINES})
    before = {v["slot"]: v["machine"] for v in res["volumes_before"]}
    after = {v["slot"]: v["machine"] for v in res["volumes_after"]}
    old, new = old_new(cons, old_gen)
    judge("S20.same-vm", len(before) == 3 and before == after and all(s in new and old[s]["m"] == new[s]["m"] for s in old),
          "every slot on the same machine before and after (volumes and containers)",
          {"volumes_before": res["volumes_before"], "volumes_after": res["volumes_after"],
           "containers": {s: [old[s]["m"], new.get(s, {}).get("m")] for s in old}})
    end = rollout_end(res, app, cons, old_gen)
    judge("S21.done", end is not None and end <= 180, "all 3 on the new generation within 180 s (s)", end)
    info("S21", "history before and after", [res["history_before"], res["history_after"]])
    info("S21", "old containers still listed", old_listed(res, old_gen, app))
    info("S17", "what `type=\"persistent\"` with no volume handler gets on 1.2", res.get("persistent_without_handler"))


def seed_facts(run, lm_cache):
    app, scale = run["app"], run["scale"]
    rp = replay(run["leader"])
    cons = containers(app)
    old_gen = max(p["gen"] for p in run["before"])
    window = rp.window(app, run["seq_start"], run["seq_end"])
    return app, scale, rp, cons, old_gen, window


def seed_table(res, kind):
    table = []
    for run in res["runs"]:
        row = {"seed": run["seed"], "scale": run["scale"], "through": [run["v1_through"], run["v2_through"]],
               "routed": run["routed"], "leader": run.get("leader")}
        if "error" in run or "seq_end" not in run:
            row["error"] = run.get("error", "no end")[-400:]
            row["bad"] = ["did not finish"]
            table.append(row)
            continue
        app, scale, rp, cons, old_gen, window = seed_facts(run, {})
        row.update(commits=len(window), total_max=commit_values(window, "total", max),
                   per_slot_max=commit_values(window, "per_slot", max), ready_min=commit_values(window, "ready", min),
                   traffic_min=commit_values(window, "traffic", min), containers_max=concurrency(cons),
                   containers_per_slot_max=per_slot_concurrency(cons))
        bad = []
        new_ok = all(p["gen"] > old_gen and p["ready"] and p["image"].endswith(res["digest_v2"]) for p in run["after"]) \
            and len(run["after"]) == scale
        if not new_ok:
            bad.append("not all new")
        listed = old_listed(dict(res), old_gen, app)
        if listed or any("destroy" not in c for c in cons):
            bad.append("old container listed or left")
        if "remove_error" in run:
            bad.append("removal failed")
        if kind == 5:
            ms = margins(rp, app, cons, old_gen)
            row["margin_min_s"] = min((v for v in ms.values() if v is not None), default=None)
            row["history_gain"] = len(run["history_after"]) - len(run["history_before"])
            if row["total_max"] > scale + 1 or row["containers_max"] > scale + 1:
                bad.append("more than scale+1")
            if row["traffic_min"] < scale:
                bad.append("fewer than scale ready")
            if len(ms) != scale or any(v is None or v < 10.0 for v in ms.values()):
                bad.append("old stopped less than 10 s after the replacement was ready")
            if row["history_gain"] != 1:
                bad.append("history")
        else:
            before = {v["slot"]: v["machine"] for v in run["volumes_before"]}
            after = {v["slot"]: v["machine"] for v in run["volumes_after"]}
            old, new = old_new(cons, old_gen)
            row["same_machine"] = before == after and all(s in new and old[s]["m"] == new[s]["m"] for s in old)
            if row["per_slot_max"] > 1 or row["containers_per_slot_max"] > 1:
                bad.append("two containers for one slot")
            if row["total_max"] > 3 or row["containers_max"] > 3:
                bad.append("more than 3")
            if scale - row["ready_min"] > 1:
                bad.append("more than 1 slot not ready")
            if not row["same_machine"] or len(before) != 3:
                bad.append("slot moved")
        row["bad"] = bad
        table.append(row)
    return table


def seed_lines(sid, res, kind, bounds):
    info(sid, "seeds, parallel, load, leader", {"seeds": len(res["runs"]), "parallel": res["parallel"],
         "start": res["uptime_start"], "end": res["uptime_end"], "leader": [res["leader_start"], res["leader_end"]],
         "seconds": res["seconds"]})
    table = seed_table(res, kind)
    finished = [r for r in table if "commits" in r]
    judge(sid + ".seeds", sorted(res["seeds"]) == list(range(1, 51)), "all 50 seeds were run", len(res["seeds"]))
    judge(sid + ".bounds", len(finished) == len(table) and not any(r["bad"] for r in table), bounds,
          {"seeds": len(table), "held": sum(not r["bad"] for r in table),
           "failed": [{"seed": r["seed"], "scale": r["scale"], "bad": r["bad"], "error": r.get("error")} for r in table if r["bad"]]})
    if finished:
        summary = {"commits": sum(r["commits"] for r in finished),
                   "scales": dict(collections.Counter(r["scale"] for r in finished)),
                   "routed": sum(r["routed"] for r in finished),
                   "through": dict(collections.Counter(m for r in finished for m in r["through"])),
                   "rows_over_scale_max": max(r["total_max"] - r["scale"] for r in finished),
                   "containers_over_scale_max": max(r["containers_max"] - r["scale"] for r in finished),
                   "ready_below_scale_max": max(r["scale"] - r["ready_min"] for r in finished),
                   "traffic_below_scale_max": max(r["scale"] - r["traffic_min"] for r in finished),
                   "containers_per_slot_max": max(r["containers_per_slot_max"] for r in finished)}
        if kind == 5:
            summary["margin_min_s"] = min(r["margin_min_s"] for r in finished if r["margin_min_s"] is not None)
        info(sid, "summary over the seeds", summary)
    info(sid, "table", table)


def part_p5seeds(res):
    seed_lines("S15", res, 5, "at every commit at most scale+1 pods, never fewer than scale ready with traffic; old "
                              "stops 10 s after its replacement was ready; new generation and digest; one revision; no old container")


def part_p6seeds(res):
    seed_lines("S22", res, 6, "at every commit never two containers for one slot, never more than 3, at most 1 slot not "
                              "ready; same machine; new generation; no old container")


def follower_lines():
    """The three controllers recorded the same changes in the same order."""
    keys = {}
    for m, rows in AUDITS.items():
        keys[m] = [(r["tbl"], r["op"], r["inst"], r["gen"], r["at"], r["state"], r["status"], r["num"]) for r in rows
                   if r["tbl"] != "commit"]
    first = keys["m1"]
    info("record", "changes recorded per controller, and whether each equals m1's (up to the shorter)",
         {m: [len(k), k[:min(len(k), len(first))] == first[:min(len(k), len(first))]] for m, k in keys.items()})


FUNCS = {"p1": part_p1, "p2": part_p2, "p3": part_p3, "p4": part_p4, "p5live": part_p5live, "p5seeds": part_p5seeds,
         "p6live": part_p6live, "p6seeds": part_p6seeds}

meta = load("meta")
info("meta", "start", {"uptime": meta["uptime_start"], "quiet": meta["quiet_start"],
                        "machines": [(m.get("id"), m.get("state")) for m in meta["machines"]["items"]],
                        "leader": meta["cluster"].get("leader_id"), "voters": meta["cluster"].get("voter_ids")})
retries = []
for part in sys.argv[2:]:
    try:
        res = load(part)
    except FileNotFoundError:
        judge(part, False, "the part's data", "missing")
        continue
    retries = res.get("retries_503", retries)
    if res.get("crash"):
        judge(part, False, "the part ran", res["crash"][-800:])
        continue
    try:
        FUNCS[part](res)
    except Exception as exc:
        import traceback
        judge(part, False, "the analysis of the part", traceback.format_exc()[-800:])
follower_lines()
info("meta", "503 retries (no leader)", retries)
with open(os.path.join(OUT, "results.json"), "w") as f:
    json.dump(LINES, f, default=str)
failed = [l["id"] for l in LINES if l["verdict"] == "FAIL"]
print(f"{sum(l['verdict'] == 'PASS' for l in LINES)} judged lines held, {len(failed)} failed: {failed}")
sys.exit(1 if failed else 0)
