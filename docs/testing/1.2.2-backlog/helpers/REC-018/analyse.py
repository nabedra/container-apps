#!/usr/bin/env python3
"""REC-018: the judgement. `python3 analyse.py CASEDIR` reads what run.py saved (CASEDIR = OUT/c1, c2 or c3) and prints one CHECK
line per expectation. The expectations are fixed here, before any run:

  BOUND  = view poll timeout 30 s + machine reconcile interval 5 s + stop grace 30 s = 65 s (BOUND.md has file and line of each).
  The clock starts at the end of the cut (c1, c3: LIFT_END, the last iptables rule removed; c2: `docker start` returned),
  and is also reported from the first answered poll (`nca status` view_age_ms resets) and from the view change.

  1  precondition      at least 2 web pods (no volume, exit on SIGTERM) run on m3, plus stubborn, probe, vol, keep; `docker ps` exit 0.
  2  hold              the cut (or the stop) lasts at least 2 reschedule delays; curl to each voter exits 28 at both proofs.
  3  reallocation      c1, c2: every stateless pod of m3 has a ready replacement on another machine before the heal.
                       c3: no pod of web, stubborn or probe exists anywhere and no container of them on m1, m2, m4.
  4  docker ps         every `docker ps` and `docker ps -a` of m3's sampler and of the watch exits 0 (else the run is void).
  5  removal           no container of a released allocation (same alloc, generation, allocated_at) is left on m3 from
                       t_zero on, with t_zero - heal <= BOUND.
  6  stops             web and probe exit on SIGTERM (exit code 0, within 10 s); stubborn ignores it (ends by SIGKILL, exit 137,
                       29 to 32 s after SIGTERM).
  7  keepers           c1, c3: vol, keep (and the proxy and resolver containers) keep their id, run in every sample, keep StartedAt,
                       and Docker shows no kill, die, stop or destroy for them. c2: the ids stay (no destroy).
  8  dns               no answer of m3's resolver (asked from the pods keep and probe) lists a stale address later than 5 s after
                       the view of m3 changed; and the answers during the cut are reported.
  9  ingress           the same for the upstream file the daemon writes for the proxy (hosts).
 10  route             the same for the answers of a request through m3's proxy to web and stub.
"""
import collections
import gzip
import json
import os
import re
import sys

import common

POLL, RECON, GRACE = 30.0, 5.0, 30.0
BOUND = POLL + RECON + GRACE
DROP_WITHIN = 5.0


def gz(path):
    p = path if os.path.exists(path) else path + ".gz"
    if not os.path.exists(p):
        return ""
    with gzip.open(p, "rt", errors="replace") as f:
        return f.read()


def jload(path):
    with open(path) as f:
        return json.load(f)


def active_rate(ts):
    """Samples per second over the time the stream was running: the gaps over 2 s (an outage) are left out."""
    ts = sorted(ts)
    act = sum(b - a for a, b in zip(ts, ts[1:]) if b - a <= 2.0)
    return len(ts) / act if act > 0 else None


def r1(x):
    return None if x is None else round(x, 2)


class Case:
    def __init__(self, d):
        self.d = d
        self.tl = jload(os.path.join(d, "timeline.json"))
        self.pre = jload(os.path.join(d, "pre.json"))
        self.name = self.tl["case"]
        self.post = jload(os.path.join(d, "post-pods.json"))
        self.committed = jload(os.path.join(d, "committed-events.json"))
        self.ps = common.parse_ps(gz(os.path.join(d, "m3", "ps.txt")))
        self.view, self.hosts = common.parse_view(gz(os.path.join(d, "m3", "view.txt")))
        self.route = common.parse_route(gz(os.path.join(d, "m3", "route.txt")))
        self.events = common.parse_events(gz(os.path.join(d, "m3", "events.jsonl")))
        self.watch = [json.loads(line) for line in open(os.path.join(d, "watch.jsonl")) if line.strip()]
        self.names = {}
        for s in self.ps:
            for i, v in s["ps"].items():
                self.names[i] = v["name"]
        self.dns = {}
        dd = os.path.join(d, "m3", "dns")
        if os.path.isdir(dd):
            for fn in sorted(os.listdir(dd)):
                cid = fn.split(".")[0]
                self.dns[cid] = common.parse_dns(gz(os.path.join(dd, fn)))
        t = self.tl
        self.t_fault = t["t_fault_begin"]
        self.t_heal = t["t_heal"]
        self.t_hold_lo = t.get("t_cut_end", t.get("t_stopped"))
        self.t_hold_hi = t.get("t_lift_begin", t.get("t_start_cmd"))
        self.stale_keys = {tuple(k) for k in t["stale_keys"]}
        self.stale_ids = {x["id"] for x in self.pre["stale"]}
        self.stale_ips = self.pre["stale_ips"]
        self.t_end = t["t_watch_end"]
        self.cursor_pre = None
        for tt, cur, age, ld in self.view:
            if tt < self.t_fault and cur is not None:
                self.cursor_pre = cur
        self.t_vc = None
        self.t_vc_lo = None
        prev = None
        for tt, cur, age, ld in self.view:
            if tt > self.t_heal and cur is not None and cur != self.cursor_pre:
                self.t_vc = tt
                self.t_vc_lo = prev
                break
            if tt > self.t_heal:
                prev = tt
        self.t_answer = None
        for tt, cur, age, ld in self.view:
            if tt > self.t_heal and age is not None and tt - age / 1000.0 > self.t_heal:
                self.t_answer = tt - age / 1000.0
                break


def mk(name, ok, info=False, **kw):
    d = {"check": name, "ok": bool(ok)}
    if info:
        d["info"] = True
    d.update(kw)
    return d


def check_pre(c):
    st = [x for x in c.pre["stale"]]
    by = collections.Counter(x["alloc"].split("/")[0] for x in st)
    run_ = [x for x in st if x["state"] == "running"]
    kp = [x for x in c.pre["keepers"] if x["state"] == "running"]
    names = c.tl["docker_ps_immediately_before"]["names"]
    ok = (len(run_) == len(st) and by["web"] >= 2 and by["stubborn"] >= 1 and by["probe"] >= 1 and len(kp) == 2
          and c.pre["docker_ps_rc"] == 0 and c.tl["docker_ps_immediately_before"]["rc"] == 0
          and sum(1 for n in names if n.startswith("nca-web-")) >= 2)
    return mk("1 precondition: m3 runs >= 2 web pods (no volume) and a stubborn, a probe, vol and keep; docker ps exits 0", ok,
              stateless_on_m3=dict(by), running=len(run_), keepers_running=len(kp), docker_ps_immediately_before=names, load=c.pre["load"])


def check_hold(c):
    out = []
    t = c.tl
    delay = t["delay_s"]
    if c.name in ("c1", "c3"):
        held = t["t_lift_begin"] - t["t_cut_end"]
        pr = t["probes"]
        curl = {k: pr[k]["curl_rc"] for k in ("proof_20s", "proof_end")}
        ok = held >= 2 * delay and all(v == 28 for k in curl.values() for v in k.values())
        # the cursor does not move and the age grows while the cut holds
        vs = [(tt, cur, age) for tt, cur, age, _ in c.view if t["t_cut_end"] + 3 <= tt <= t["t_lift_begin"] and cur is not None]
        cursors = sorted({cur for _, cur, _ in vs})
        ages = [age for _, _, age in vs if age is not None]
        mono = all(b >= a for a, b in zip(ages, ages[1:]))
        ok = ok and len(cursors) == 1 and mono and len(vs) > 50
        out.append(mk("2 hold: m3 cut off for >= 2 reschedule delays (curl to each voter exits 28 twice, view cursor fixed, age growing)", ok,
                      held_s=r1(held), reschedule_delay_s=delay, curl_rc=curl, cursors_in_hold=cursors, view_samples=len(vs),
                      age_first_last_ms=[ages[0], ages[-1]] if ages else None,
                      drop_counters_20s=pr["proof_20s"]["drop_counters"], drop_counters_end=pr["proof_end"]["drop_counters"]))
    else:
        down = t["t_start_cmd"] - t["t_stopped"]
        pr = t["probes"]
        ok = down >= 2 * delay and all(pr[k]["machine_container"] == "exited" for k in ("down_20s", "down_end")) and t["stop_rc"] == 0 and t["start_rc"] == 0
        out.append(mk("2 hold: m3's machine container stopped for >= 2 reschedule delays", ok, down_s=r1(down), reschedule_delay_s=delay,
                      stop_seconds=t["stop_seconds"], states=[pr[k]["machine_container"] for k in ("down_20s", "down_end")]))
    return out


def check_realloc(c):
    t = c.tl
    api = t["hold_end_api"]
    pods = api.get("pods", {})
    lost = [e for e in c.committed if "lost" in str(e.get("type"))]
    if c.name in ("c1", "c2"):
        pre_slots = []
        for a in common.STATELESS:
            for pid, m, rdy, addrs in c.pre["pods"][a]:
                if m == "03":
                    pre_slots.append((a, pid.split(":")[1]))
        missing = []
        moved = []
        for a, slot in pre_slots:
            rows = [r for r in pods.get(a, []) if r[0].split(":")[1] == slot]
            good = [r for r in rows if r[1] != "03" and r[3] and r[2] == "ready"]
            (moved if good else missing).append((a, slot))
        ok = not missing and bool(pre_slots) and bool(lost)
        return mk("3 reallocation: every stateless pod of m3 has a ready replacement elsewhere before the heal, machine.lost committed", ok,
                  stale_slots=len(pre_slots), moved=len(moved), missing=missing, machine_lost_events=len(lost),
                  machine_states_at_hold_end=api.get("machines"), first_seen_elsewhere_s=first_seen_elsewhere(c, pre_slots))
    left = {a: pods.get(a, []) for a in common.STATELESS}
    elsewhere = t.get("elsewhere_docker_at_hold_end", {})
    ok = all(not v for v in left.values()) and all(x["rc"] == 0 and not x["containers"] for x in elsewhere.values())
    return mk("3 release: web, stubborn and probe scaled to 0 during the cut: no pod and no container of them on m1, m2, m4", ok,
              pods_listed=left, containers_elsewhere=elsewhere, machine_lost_events=len(lost), released_at_s=r1(t.get("t_released", 0) - t["t_cut_end"]))


def first_seen_elsewhere(c, slots):
    out = {}
    t0 = c.tl.get("t_cut_end", c.tl.get("t_stopped"))
    for poll in c.tl["api_polls_during_hold"]:
        for a, slot in slots:
            if (a, slot) in out:
                continue
            for r in poll.get("pods", {}).get(a, []):
                if r[0].split(":")[1] == slot and r[1] != "03" and r[3]:
                    out[(a, slot)] = r1(poll["at"] - t0)
    return {f"{a}:{s}": v for (a, s), v in sorted(out.items())}


def check_ps_rc(c):
    ss = [s for s in c.ps if c.t_fault - 5 <= s["t"] <= c.t_end]
    bad = [(r1(s["t"]), s["rc_ps"], s["rc_psa"]) for s in ss if s["rc_ps"] != 0 or s["rc_psa"] != 0]
    wbad = [w for w in c.watch if w["rc"] != 0]
    gaps = [b["t"] - a["t"] for a, b in zip(ss, ss[1:])]
    big = [(r1(a["t"]), r1(b["t"] - a["t"])) for a, b in zip(ss, ss[1:]) if b["t"] - a["t"] > 3]
    ok = not bad and not wbad and len(ss) > 100 and c.pre["docker_ps_rc"] == 0
    return mk("4 docker ps: every call of the 1 s sampler (docker ps and docker ps -a) and of the watch exits 0", ok, samples=len(ss),
              failed_samples=bad[:5], failed_watch=len(wbad), watch_polls=len(c.watch), max_gap_s=r1(max(gaps) if gaps else None), gaps_over_3s=big)


def stale_in(s, c):
    """Ids of released allocations' containers listed in a ps sample (by id or by alloc, generation, allocated_at)."""
    out = []
    for i, v in s["ps"].items():
        if i in c.stale_ids or (v["alloc"], v["gen"], v["at"]) in c.stale_keys:
            out.append(i)
    return out


def check_removal(c):
    after = [s for s in c.ps if s["t"] >= c.t_heal]
    last_present = None
    for s in after:
        if stale_in(s, c):
            last_present = s["t"]
    t_zero = None
    if after:
        if last_present is None:
            t_zero = after[0]["t"]
        else:
            nxt = [s["t"] for s in after if s["t"] > last_present]
            t_zero = nxt[0] if nxt else None
    final = stale_in(after[-1], c) if after else None
    run_free = None
    last_run = None
    for s in after:
        if any(i in s["run"] for i in c.stale_ids):
            last_run = s["t"]
    if after:
        nxt = [s["t"] for s in after if last_run is None or s["t"] > last_run]
        run_free = nxt[0] if nxt else None
    d = {}
    if t_zero is not None:
        d["zero_s_after_heal"] = r1(t_zero - c.t_heal)
        d["zero_s_after_first_answered_poll"] = r1(t_zero - c.t_answer) if c.t_answer else None
        d["zero_s_after_view_change"] = r1(t_zero - c.t_vc) if c.t_vc else None
    ok = t_zero is not None and (t_zero - c.t_heal) <= BOUND and not final
    destroys = {}
    for e in c.events:
        if e["action"] == "destroy" and e["id"] in c.stale_ids:
            destroys[c.names.get(e["id"], e["id"][:12])] = r1(e["t"] - c.t_heal)
    return mk(f"5 removal: zero containers of the released allocations on m3 within {BOUND:.0f} s of the heal, docker ps exits 0", ok,
              bound_s=BOUND, stale_containers=len(c.stale_ids), still_listed_in_last_sample=final and [c.names.get(i, i[:12]) for i in final],
              docker_ps_running_list_free_of_them_s_after_heal=r1(run_free - c.t_heal) if run_free else None,
              first_answered_poll_s_after_heal=r1(c.t_answer - c.t_heal) if c.t_answer else None,
              view_change_s_after_heal=r1(c.t_vc - c.t_heal) if c.t_vc else None,
              view_change_between_samples_s_after_heal=[r1(c.t_vc_lo - c.t_heal), r1(c.t_vc - c.t_heal)] if c.t_vc and c.t_vc_lo else None,
              destroy_event_s_after_heal=dict(sorted(destroys.items())), load_end=c.tl["load_end"], **d)


def stops(c):
    """Per stale container: SIGTERM (kill event, signal 15), die (exit code), destroy, from Docker's events on m3."""
    res = {}
    for i in c.stale_ids:
        ev = sorted([e for e in c.events if e["id"] == i and e["t"] >= c.t_fault], key=lambda e: e["t"])
        term = next((e for e in ev if e["action"] == "kill" and str(e.get("signal")) == "15"), None)
        kill9 = next((e for e in ev if e["action"] == "kill" and str(e.get("signal")) == "9"), None)
        die = next((e for e in ev if e["action"] == "die" and (term is None or e["t"] >= term["t"])), None)
        dest = next((e for e in ev if e["action"] == "destroy"), None)
        res[c.names.get(i, i[:12])] = {"term": term and term["t"], "kill9": kill9 and kill9["t"], "die": die and die["t"], "exit": die and die["exit"],
                                        "destroy": dest and dest["t"], "events": [e["action"] for e in ev]}
    return res


def check_stops(c):
    res = stops(c)
    web, stub = [], []
    for n, r in res.items():
        app = n.split("-")[1] if n.startswith("nca-") else n
        if r["term"] is None or r["die"] is None:
            continue
        dur = r["die"] - r["term"]
        (stub if app == "stubborn" else web).append((n, r1(dur), r["exit"]))
    web_ok = bool(web) and all(d < 10 and str(e) == "0" for _, d, e in web)
    stub_ok = bool(stub) and all(29.0 <= d <= 32.0 and str(e) == "137" for _, d, e in stub)
    never = {n: r["events"] for n, r in res.items() if r["term"] is None}
    return mk("6 stops: web and probe exit on SIGTERM; stubborn ignores it and is killed after the 30 s stop grace", web_ok and stub_ok,
              sigterm_to_die_web_probe=web, sigterm_to_die_stubborn=stub, no_sigterm_seen=never,
              terms_s_after_heal={n: r1(r["term"] - c.t_heal) for n, r in sorted(res.items()) if r["term"]},
              terms_s_after_view_change={n: r1(r["term"] - c.t_vc) for n, r in sorted(res.items()) if r["term"] and c.t_vc})


def check_keepers(c):
    t_lo = c.t_fault - 12  # the baseline before the fault is part of the window
    ids = {k["id"]: k for k in c.pre["keepers"]}
    infra = {k["id"]: k for k in c.pre["infra"]}
    allids = dict(ids)
    allids.update(infra)
    samples = [s for s in c.ps if t_lo <= s["t"] <= c.t_end]
    bad = []
    started = collections.defaultdict(set)
    for s in samples:
        for i in allids:
            v = s["ps"].get(i)
            if v is None:
                bad.append((r1(s["t"]), allids[i]["name"], "missing"))
            elif c.name != "c2" and v["state"] != "running":
                bad.append((r1(s["t"]), allids[i]["name"], v["state"]))
            if i in s["in"]:
                started[i].add(s["in"][i]["started"])
    evs = [(r1(e["t"] - c.t_heal), e["action"], allids[e["id"]].get("name")) for e in c.events
           if e["id"] in allids and e["t"] >= c.t_fault - 1 and e["action"] in ("kill", "die", "stop", "destroy", "restart")]
    api_keep = {a: [(p[0], p[1], p[2]) for p in c.post[a]] for a in common.KEEPERS}
    pre_keep = {a: [(p[0], p[1], p[2]) for p in c.pre["pods"][a]] for a in common.KEEPERS}
    if c.name != "c2":
        same_start = all(len(v) == 1 for v in started.values())
        ok = not bad and not evs and same_start and api_keep == pre_keep and len(samples) > 100
        return mk("7 keepers: vol, keep and the proxy and resolver containers keep id and start time, run in every sample, no stop or removal event", ok,
                  samples=len(samples), problems=bad[:6], events=evs, distinct_StartedAt={allids[i]["name"]: len(v) for i, v in started.items()},
                  keepers=[(k["name"], k["id"][:12], k["started_at"]) for k in c.pre["keepers"]], pods_before=pre_keep, pods_after=api_keep)
    gone = [b for b in bad if b[2] == "missing" and b[0] is not None and b[0] >= c.t_heal]
    destroyed = [e for e in evs if e[1] == "destroy"]
    ok = not gone and not destroyed and len(samples) > 20
    return mk("7 keepers (c2): the containers of vol and keep are not removed (same id before and after the boot)", ok, samples=len(samples),
              missing_after_boot=gone[:5], destroy_events=destroyed, distinct_StartedAt={allids[i]["name"]: sorted(r1(x - c.t_heal) for x in v if x) for i, v in started.items()},
              events=evs, pods_before=pre_keep, pods_after=api_keep)


def fmt_set(ips, stale):
    return f"{len(ips)} addresses, {len(set(ips) & stale)} stale"


def dns_checks(c):
    out = []
    t_ref = c.t_vc
    hold = (c.t_hold_lo + 2, c.t_hold_hi) if c.name != "c2" else None
    per = []
    during = {}
    for cid, samples in sorted(c.dns.items()):
        nm = c.names.get(cid, cid[:12])
        for name in ("web", "stubborn"):
            stale = set(c.stale_ips.get(name, []))
            ss = [x for x in samples if x[1] == name and c.t_fault - 12 <= x[0] <= c.t_end]
            if not ss:
                continue
            h = [x for x in ss if hold and hold[0] <= x[0] < hold[1]]
            hold_stale = sum(1 for x in h if set(x[3]) & stale)
            sets = collections.Counter(tuple(x[3]) and (len(x[3]), len(set(x[3]) & stale)) for x in h if x[3])
            rcs = collections.Counter(("rc=" + x[2], "empty" if not x[3] else "addr") for x in h)
            after_stale = [x[0] for x in ss if x[0] >= c.t_heal and set(x[3]) & stale]
            last_stale = max(after_stale) if after_stale else None
            first = ss[0][0]
            span = ss[-1][0] - first
            ok_drop = c.t_vc is not None and (last_stale is None or last_stale <= c.t_vc + DROP_WITHIN)
            # the resolver sometimes answers with a subset of its addresses (or none), so the final set is the union of the
            # answers of the last 20 s of the watch
            final = [x for x in ss if x[0] >= c.t_end - 20 and x[3]] if c.t_vc else []
            per.append({"stream": nm, "name": name, "samples": len(ss), "per_second": r1(active_rate([x[0] for x in ss])), "first_s_before_fault": r1(c.t_fault - first),
                        "last_s_after_heal": r1(ss[-1][0] - c.t_heal), "hold_samples": len(h), "hold_with_stale": hold_stale,
                        "hold_answers": {str(k): v for k, v in sets.most_common(4)}, "hold_rc": {str(k): v for k, v in rcs.items()},
                        "last_stale_s_after_view_change": r1(last_stale - c.t_vc) if (last_stale and c.t_vc) else None,
                        "answers_with_stale_after_heal": len(after_stale),
                        "answers_with_stale_after_view_change_plus_5s": sum(1 for x in ss if c.t_vc and x[0] > c.t_vc + DROP_WITHIN and set(x[3]) & stale),
                        "final_union": sorted({ip for x in final for ip in x[3]}) if final else None, "ok_drop": ok_drop})
    keep = [p for p in per if p["stream"].startswith("nca-keep")]
    seen_stale = {n: any(p["hold_with_stale"] > 0 for p in per if p["name"] == n) for n in ("web", "stubborn")}
    expected = {a: sorted(ip for p in c.post[a] if p[2] for ip in p[3]) for a in ("web", "stubborn")}
    final_ok = all(p["final_union"] == expected[p["name"]] for p in per if p["stream"].startswith("nca-keep") and p["final_union"] is not None) if c.name != "c3" else all(p["final_union"] in (None, []) for p in per if p["stream"].startswith("nca-keep"))
    observed = c.name != "c2" and all(seen_stale.values()) or sum(p["answers_with_stale_after_heal"] for p in per) > 0
    ok = (c.t_vc is not None and per and all(p["ok_drop"] for p in per) and bool(keep) and observed and final_ok
          and all(p["first_s_before_fault"] >= 5 and p["last_s_after_heal"] >= 60 for p in keep))
    out.append(mk("8 dns: m3's resolver, asked from the pods keep and probe, lists no stale address later than 5 s after m3's view changed", ok,
                  view_change_s_after_heal=r1(c.t_vc - c.t_heal) if c.t_vc else None,
                  view_change_between_samples_s_after_heal=[r1(c.t_vc_lo - c.t_heal), r1(c.t_vc - c.t_heal)] if c.t_vc and c.t_vc_lo else None,
                  first_answered_poll_s_after_heal=r1(c.t_answer - c.t_heal) if c.t_answer else None,
                  stale_addresses=c.stale_ips, stale_seen_in_hold=seen_stale, stale_observable=observed, final_matches_api=final_ok, expected_final=expected, streams=per))
    out.append(mk("8b dns rate: the keep stream asks for each name at least 5 times a second (samples per second of running time)",
                  bool(keep) and all(p["per_second"] and p["per_second"] >= 5 for p in keep), rates={f'{p["stream"]} {p["name"]}': p["per_second"] for p in per}))
    return out


def hosts_check(c):
    res = {}
    for key, app in (("web", "web"), ("stubborn", "stubborn")):
        stale = set(c.stale_ips.get(app, []))
        hs = [(t, mt, r.get(key, [])) for t, mt, r in c.hosts if c.t_fault - 12 <= t <= c.t_end]
        h = [x for x in hs if c.name != "c2" and c.t_hold_lo + 2 <= x[0] < c.t_hold_hi]
        hold_stale = sum(1 for x in h if set(x[2]) & stale)
        after = [x[0] for x in hs if x[0] >= c.t_heal and set(x[2]) & stale]
        last_stale = max(after) if after else None
        base = hs[0][2] if hs else None
        change = next((x for x in hs if x[0] >= c.t_heal and x[2] != base), None)
        res[key] = {"samples": len(hs), "hold_samples": len(h), "hold_with_stale": hold_stale, "first_set_size": len(base) if base else None,
                    "last_stale_s_after_view_change": r1(last_stale - c.t_vc) if (last_stale and c.t_vc) else None,
                    "first_change_s_after_view_change": r1(change[0] - c.t_vc) if (change and c.t_vc) else None,
                    "first_change_file_mtime_s_after_view_change": r1(change[1] - c.t_vc) if (change and c.t_vc) else None,
                    "final_set": hs[-1][2] if hs else None, "ok": c.t_vc is not None and (last_stale is None or last_stale <= c.t_vc + DROP_WITHIN) and (c.name == "c2" or hold_stale > 0)}
    expected = {a: sorted(ip for p in c.post[a] if p[2] for ip in p[3]) for a in ("web", "stubborn")}
    return mk("9 ingress: the upstream file of m3's proxy lists no stale address later than 5 s after m3's view changed", all(v["ok"] for v in res.values()),
              per_route=res, expected_final=expected)


def route_check(c):
    res = {}
    for key, app in (("web", "web"), ("stub", "stubborn")):
        stale = set(c.stale_ips.get(app, []))
        rs = [r for r in c.route if r[0] == key and c.t_fault - 12 <= r[1] <= c.t_end]
        h = [r for r in rs if c.name != "c2" and c.t_hold_lo + 2 <= r[1] < c.t_hold_hi]
        hold_bodies = collections.Counter(("stale" if r[4] in stale else ("other" if r[5] == "200" else "-"), r[5] or "rc%d" % r[3]) for r in h)
        stale_after = [r[2] for r in rs if r[1] >= c.t_heal and r[4] in stale and r[5] == "200"]
        last = max(stale_after) if stale_after else None
        late = sum(1 for r in rs if c.t_vc and r[1] > c.t_vc + DROP_WITHIN and r[4] in stale and r[5] == "200")
        observed = any(r[4] in stale and r[5] == "200" and c.t_hold_lo <= r[1] <= (c.t_vc or c.t_heal) + DROP_WITHIN for r in rs)
        span = (rs[-1][1] - rs[0][1]) if rs else 0
        rate = active_rate([r[1] for r in rs]) if rs else None
        early = collections.Counter(("stale" if r[4] in stale else "other") + "/" + (r[5] or "rc%d" % r[3]) for r in rs if c.t_heal <= r[1] <= (c.t_vc or c.t_heal) + DROP_WITHIN)
        after_status = collections.Counter(r[5] or "rc%d" % r[3] for r in rs if c.t_vc and r[1] > c.t_vc + DROP_WITHIN)
        res[key] = {"requests": len(rs), "per_second": r1(rate), "hold_requests": len(h), "answers_from_heal_to_view_change_plus_5s": dict(early),
                    "hold_answers": {f"{a}/{b}": n for (a, b), n in hold_bodies.most_common(6)},
                    "last_stale_answer_s_after_view_change": r1(last - c.t_vc) if (last and c.t_vc) else None,
                    "stale_answers_after_view_change_plus_5s": late, "stale_answer_observed_before_the_drop": observed, "status_after_view_change_plus_5s": dict(after_status),
                    "ok": c.t_vc is not None and late == 0 and (last is None or last <= c.t_vc + DROP_WITHIN) and bool(rs) and observed}
    # is the stale stubborn copy still running when the proxy should have dropped it? (then a stale answer would be possible)
    alive = None
    if c.t_vc:
        nxt = [s for s in c.ps if s["t"] > c.t_vc + DROP_WITHIN]
        if nxt:
            alive = sorted(c.names.get(i, i[:12]) for i in stale_in(nxt[0], c) if c.names.get(i, "").startswith("nca-stubborn-") and nxt[0]["ps"][i]["state"] == "running")
    return [mk("10 route: a request through m3's proxy is answered by no stale pod later than 5 s after m3's view changed", all(v["ok"] for v in res.values()),
               per_route=res, stale_stubborn_running_at_view_change_plus_5s=alive),
            mk("10b route rate: at least 4.5 requests a second to each route (requests per second of running time)",
               all(v["per_second"] and v["per_second"] >= 4.5 for v in res.values()), rates={k: v["per_second"] for k, v in res.items()})]


def analyse(d):
    c = Case(d)
    out = []
    if c.name == "c0":
        return [mk("c0 parse smoke", True, ps=len(c.ps), view=len(c.view), hosts=len(c.hosts), route=len(c.route), dns={k[:12]: len(v) for k, v in c.dns.items()})]
    out.append(check_pre(c))
    out += check_hold(c)
    out.append(check_realloc(c))
    out.append(check_ps_rc(c))
    out.append(check_removal(c))
    out.append(check_stops(c))
    out.append(check_keepers(c))
    out += dns_checks(c)
    out.append(hosts_check(c))
    out += route_check(c)
    with open(os.path.join(d, "analysis.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)
    return out


if __name__ == "__main__":
    for line in analyse(sys.argv[1]):
        print("CHECK", json.dumps(line, default=str))
