#!/usr/bin/env python3
"""FT-022 analysis of a run directory (written by run.py): python3 analyse.py DIR [--samples FILE] [--out NAME]

Reads timeline.json, samples.jsonl.gz (poll.py) and events-m*.jsonl.gz (``docker events`` of each machine) and prints one
CHECK line per verdict and analysis.json. The cut window is [t_cut_done, t_lift]; the heal window is (t_lift, t_heal_end]
and is reported, not judged. The checks are fixed here and read nothing from the result:

  precondition   m3's ``docker ps`` right before the cut exited 0 and listed >= 2 instances (label nca.op=instance)
  held           the cut lasted >= 3 times the installed reschedule delay
  leaders        the leader id seen by the voters changed >= 2 times inside the cut window
  m3_ps          in every sample of the window, ``docker ps`` on m3 exited 0 (and the docker exec too) and listed every
                 old copy under the id it had before the cut
  pods_once      in every sample that a voter answered, ``nca app pods svc`` lists exactly 9 pods, each id and each slot
                 once, slots 0..8; once a slot of m3 was seen on another machine it is never listed on m3 again
  pods_moved     at the end of the window every slot of m3 is listed ready, once, on m1 or m2
  committed      in every sample, for every instance and generation the committed ``allocation`` rows of a voter
                 number at most one; from the first sample that shows an instance of m3 on m1 or m2 its rows are exactly
                 that one (machine, generation, allocated_at), state active, in every later sample; both voters
                 agree on it
  new_ids        from the first sample in which a new copy is listed ready and visible in its machine's ``docker ps``, it is
                 listed under the same container id in every later sample, and the Docker events of that machine show no
                 die, kill, stop, destroy, restart or oom for that id
"""
import collections
import gzip
import json
import os
import sys

M3 = "0000000000000003"
VOTERS = ["m1", "m2"]
BAD = {"die", "kill", "stop", "destroy", "restart", "oom"}
SCALE = 9


def mname(machine_id):
    return "m%d" % int(machine_id)


def load_samples(path):
    out = []
    with gzip.open(path, "rt") as f:
        for line in f:
            if line.strip():
                out.append(json.loads(line))
    return out


def load_events(d):
    out = {}
    for m in ("m1", "m2", "m3"):
        p = os.path.join(d, f"events-{m}.jsonl.gz")
        evs = []
        if os.path.exists(p):
            with gzip.open(p, "rt", errors="replace") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if e.get("Type") == "container":
                        evs.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e.get("Actor", {}).get("ID", ""),
                                    "name": e.get("Actor", {}).get("Attributes", {}).get("name", "")})
        out[m] = evs
    return out


def analyse(samples, tl, events):
    t_cut, t_cut_done, t_lift, t_end = tl["t_cut"], tl["t_cut_done"], tl["t_lift"], tl["t_heal_end"]
    pre = tl["pre_cut"]
    old_copies = pre["old_copies"]                     # name -> container id on m3 before the cut
    old_instances = pre["old_instances"]               # "svc/main/2" -> name
    old_slots = pre["old_slots"]
    D = tl["delay_s"]
    viol = collections.defaultdict(list)               # check -> [(phase, t_rel, text)]
    stats = collections.Counter()
    unanswered = collections.Counter()

    def phase(t):
        if t_cut_done <= t <= t_lift:
            return "cut"
        if t_lift < t <= t_end:
            return "heal"
        return None

    def bad(check, ph, t, text):
        viol[check].append({"phase": ph, "t_rel_cut_s": round(t - t_cut, 1), "text": text})

    moved = {v: set() for v in VOTERS}                 # slots seen off m3 by the pods of that voter
    new_row = {v: {} for v in VOTERS}                  # instance -> (machine, generation, allocated_at) first seen off m3
    t_new_row = {}
    ref = {}                                           # name -> (container id, machine, t of first ready+visible)
    ready_since = {}                                   # slot -> t the pods API first listed it ready off m3
    last_answer = {}
    gone_from_m3 = {}                                  # name -> first t absent from a good m3 docker ps after the lift
    leader_seq = []
    in_cut = in_heal = 0
    gaps = []
    prev_t = None
    for s in samples:
        ph = phase(s["t"])
        if ph is None:
            continue
        if prev_t is not None:
            gaps.append(s["t"] - prev_t)
        prev_t = s["t"]
        stats[ph] += 1
        # m3's docker ps
        m3 = s["m"].get("m3", {})
        ps3 = m3.get("ps")
        if m3.get("exec_rc") != 0 or not ps3 or ps3.get("rc") != 0:
            unanswered["m3_ps_" + ph] += 1
            if ph == "cut":
                bad("m3_ps", ph, s["t"], f"docker ps on m3 did not exit 0: exec_rc={m3.get('exec_rc')} ps={ps3 and ps3.get('rc')} {m3.get('stderr', '')}")
        else:
            ids = {r[1]: r[0] for r in ps3["rows"] if len(r) >= 2}
            for name, cid in old_copies.items():
                if ph == "cut" and ids.get(name) != cid:
                    bad("m3_ps", ph, s["t"], f"old copy {name}: {'missing' if name not in ids else 'id ' + ids[name][-12:] + ' instead of ' + cid[-12:]}")
                if ph == "heal" and name not in ids and name not in gone_from_m3:
                    gone_from_m3[name] = s["t"]
                if ph == "heal" and name in ids and ids[name] != cid and name not in gone_from_m3:
                    bad("m3_ps_heal_id_changed", ph, s["t"], f"old copy {name} has another id")
        # the voters
        leader_here = []
        for v in VOTERS:
            r = s["m"].get(v, {})
            cl = r.get("cluster")
            if cl and cl.get("rc") == 0 and cl.get("leader"):
                leader_here.append(mname(cl["leader"]))
            # pods
            p = r.get("pods")
            if r.get("exec_rc") != 0 or not p or p.get("rc") != 0 or p.get("items") is None:
                unanswered[f"pods_{v}_{ph}"] += 1
            else:
                items = p["items"]
                ids = [x["id"] for x in items]
                slots = [x["slot"] for x in items]
                if len(items) != SCALE or len(set(ids)) != len(ids) or len(set(slots)) != len(slots) or sorted(slots) != list(range(SCALE)):
                    bad("pods_once", ph, s["t"], f"{v}: {len(items)} pods, {len(set(ids))} distinct ids, slots {sorted(slots)}")
                for x in items:
                    sl = x["slot"]
                    if sl in old_slots:
                        if x["machine_id"] != M3:
                            moved[v].add(sl)
                            if x["ready"]:
                                ready_since.setdefault(sl, s["t"])
                        elif sl in moved[v]:
                            bad("pods_once", ph, s["t"], f"{v}: slot {sl} listed on m3 again after it was listed elsewhere")
                last_answer[(v, ph)] = (s["t"], {x["slot"]: x for x in items})
            # committed allocations
            q = r.get("sql")
            if r.get("exec_rc") != 0 or not q or q.get("rc") != 0:
                unanswered[f"sql_{v}_{ph}"] += 1
            else:
                rows = collections.defaultdict(list)
                for row in q["rows"]:
                    if len(row) >= 6:
                        rows[row[0]].append(row)
                per_gen = collections.Counter((row[0], row[2]) for rs in rows.values() for row in rs)
                for (inst, gen), n in per_gen.items():
                    if n > 1:
                        bad("committed", ph, s["t"], f"{v}: {n} allocation rows for {inst} generation {gen}")
                for inst in old_instances:
                    rs = rows.get(inst, [])
                    off = [x for x in rs if x[1] != M3]
                    if inst not in new_row[v]:
                        if len(off) == 1 and len(rs) == 1:
                            new_row[v][inst] = (off[0][1], off[0][2], off[0][3])
                            t_new_row.setdefault(inst, s["t"])
                            if off[0][4] != "active":
                                bad("committed", ph, s["t"], f"{v}: first new row of {inst} has state {off[0][4]}")
                            if off[0][1] not in (mid1, mid2):
                                bad("committed", ph, s["t"], f"{v}: new row of {inst} on {off[0][1]}")
                        elif off:
                            bad("committed", ph, s["t"], f"{v}: {inst} has {len(rs)} rows when first seen off m3: {rs}")
                    else:
                        exp = new_row[v][inst]
                        if len(rs) != 1 or (rs[0][1], rs[0][2], rs[0][3]) != exp or rs[0][4] != "active":
                            bad("committed", ph, s["t"], f"{v}: rows of {inst} are {rs}, expected only {exp} active")
        if ph == "cut" and leader_here:
            if len(set(leader_here)) == 1:
                if not leader_seq or leader_seq[-1] != leader_here[0]:
                    leader_seq.append(leader_here[0])
        # new copies: id of each, from first ready and visible on its machine
        for inst, name in old_instances.items():
            slot = int(inst.rsplit("/", 1)[1])
            row = new_row["m1"].get(inst) or new_row["m2"].get(inst)
            if not row:
                continue
            nm = mname(row[0])
            r = s["m"].get(nm, {})
            psn = r.get("ps")
            if r.get("exec_rc") != 0 or not psn or psn.get("rc") != 0:
                continue
            found = [x for x in psn["rows"] if len(x) >= 2 and x[1] == name]
            if name not in ref:
                if slot in ready_since and found:
                    ref[name] = (found[0][0], nm, s["t"])
                continue
            if len(found) != 1 or found[0][0] != ref[name][0]:
                bad("new_ids", ph, s["t"], f"new copy {name} on {nm}: {[x[0][-12:] for x in found] or 'missing'} instead of {ref[name][0][-12:]}")
            other = [o for o in VOTERS if o != nm and any(len(x) >= 2 and x[1] == name for x in (s["m"].get(o, {}).get("ps") or {}).get("rows", []))]
            if other:
                bad("new_ids", ph, s["t"], f"new copy {name} also listed on {other}")
    # end of window: every old slot listed ready, once, on m1 or m2
    for v in VOTERS:
        if (v, "cut") not in last_answer:
            bad("pods_moved", "cut", t_lift, f"{v} answered no pods sample in the window")
            continue
        t, by = last_answer[(v, "cut")]
        for sl in old_slots:
            x = by.get(sl)
            if not x or not x["ready"] or x["machine_id"] == M3:
                bad("pods_moved", "cut", t, f"{v}: slot {sl} is {x and (x['machine_id'], x['ready'])} at the end of the window")
    for inst in old_instances:
        a, b = new_row["m1"].get(inst), new_row["m2"].get(inst)
        if a is None and b is None:
            bad("committed", "cut", t_lift, f"{inst}: no voter ever showed a row off m3")
        elif a is not None and b is not None and a != b:
            bad("committed", "cut", t_lift, f"{inst}: m1 shows {a}, m2 shows {b}")
    # Docker events
    old_ids = {cid: name for name, cid in old_copies.items()}
    for e in events.get("m3", []):
        if e["id"] in old_ids and e["action"] in BAD and t_cut_done <= e["t"] <= t_lift:
            bad("m3_ps", "cut", e["t"], f"docker event {e['action']} of old copy {old_ids[e['id']]} on m3")
    heal_events_old = [(round(e["t"] - t_lift, 1), e["action"], old_ids[e["id"]]) for e in events.get("m3", []) if e["id"] in old_ids and e["action"] in BAD and e["t"] > t_lift]
    for name, (cid, nm, t0) in ref.items():
        for e in events.get(nm, []):
            if e["id"] == cid and e["action"] in BAD and e["t"] >= t0:
                bad("new_ids", phase(e["t"]) or "outside", e["t"], f"docker event {e['action']} of new copy {name} on {nm}")

    def n(check, ph):
        return sum(1 for x in viol[check] if x["phase"] == ph)

    checks = []

    def add(name, ok, **info):
        checks.append({"check": name, "ok": bool(ok), **info})

    held = tl["t_lift"] - tl["t_cut_done"]
    add("precondition: m3 docker ps exited 0 and listed >= 2 ready stateless instances right before the cut",
        pre["rc"] == 0 and len(old_copies) >= 2, instances=sorted(old_copies), rc=pre["rc"])
    add(f"held: the cut lasted >= 3 x the installed reschedule delay ({D:g} s)", held >= 3 * D, held_s=round(held, 1), required_s=3 * D)
    lc = max(0, len(leader_seq) - 1)
    add("leaders: the leader seen by the voters changed >= 2 times inside the cut", lc >= 2, leader_sequence=leader_seq, changes=lc,
        restarts=[{k: r.get(k) for k in ("n", "leader_before", "leader_after", "changed")} for r in tl.get("leader_changes", [])])
    add("m3 docker ps: exit status 0 and the old copies unchanged in every sample of the cut", n("m3_ps", "cut") == 0 and stats["cut"] > 0,
        samples=stats["cut"], violations=n("m3_ps", "cut"), unanswered=unanswered["m3_ps_cut"], old_copies=len(old_copies))
    add("pods: each pod listed once in every answered sample of the cut", n("pods_once", "cut") == 0 and stats["cut"] > 0,
        samples=stats["cut"], answered={v: stats["cut"] - unanswered[f"pods_{v}_cut"] for v in VOTERS}, violations=n("pods_once", "cut"))
    add("pods: at the end of the cut every pod of m3 is listed ready, once, on m1 or m2", n("pods_moved", "cut") == 0 and len(last_answer) > 0,
        violations=n("pods_moved", "cut"))
    add("committed: one allocation per instance and generation, on the new machine, unchanged through the cut", n("committed", "cut") == 0 and len(t_new_row) == len(old_instances),
        instances_moved=len(t_new_row), of=len(old_instances), violations=n("committed", "cut"),
        answered={v: stats["cut"] - unanswered[f"sql_{v}_cut"] for v in VOTERS},
        new_allocation={i: new_row["m1"].get(i) or new_row["m2"].get(i) for i in old_instances})
    add("new copies: container id unchanged from first ready through the cut, no die/kill/stop/destroy/restart/oom event", n("new_ids", "cut") == 0 and len(ref) == len(old_instances),
        copies=len(ref), of=len(old_instances), violations=n("new_ids", "cut"),
        first_ready_s_after_cut={nm: round(t0 - t_cut, 1) for nm, (cid, mm, t0) in ref.items()})
    judged_ok = all(c["ok"] for c in checks)
    heal = {
        "samples": stats["heal"],
        "old_copies_gone_from_m3_s_after_lift": {name: (round(gone_from_m3[name] - t_lift, 1) if name in gone_from_m3 else None) for name in old_copies},
        "old_copy_events_on_m3_after_lift": heal_events_old,
        "pods_once_violations": n("pods_once", "heal"),
        "committed_violations": n("committed", "heal"),
        "new_ids_violations": n("new_ids", "heal"),
        "m3_ps_not_answered": unanswered["m3_ps_heal"],
        "pods_unanswered": {v: unanswered[f"pods_{v}_heal"] for v in VOTERS},
    }
    res = {"judged_ok": judged_ok, "checks": checks, "heal": heal, "unanswered": dict(unanswered), "samples": dict(stats),
           "sample_gap_s": {"mean": round(sum(gaps) / len(gaps), 2) if gaps else None, "max": round(max(gaps), 2) if gaps else None},
           "new_copy_ids": {name: {"id": cid, "machine": nm} for name, (cid, nm, t0) in ref.items()},
           "violations": {k: v[:20] for k, v in viol.items()}, "violation_counts": {k: len(v) for k, v in viol.items()}}
    return res


mid1, mid2 = "0000000000000001", "0000000000000002"


def main(d, samples_path=None, out="analysis.json", verbose=True):
    with open(os.path.join(d, "timeline.json")) as f:
        tl = json.load(f)
    samples = load_samples(samples_path or os.path.join(d, "samples.jsonl.gz"))
    res = analyse(samples, tl, load_events(d))
    with open(os.path.join(d, out), "w") as f:
        json.dump(res, f, indent=1, sort_keys=True, default=str)
    if verbose:
        for c in res["checks"]:
            print("CHECK " + json.dumps(c, sort_keys=True, default=str))
        print("HEAL " + json.dumps(res["heal"], sort_keys=True, default=str))
        print("SAMPLES " + json.dumps({"samples": res["samples"], "gap": res["sample_gap_s"], "unanswered": res["unanswered"]}, sort_keys=True))
        print("JUDGED_OK " + str(res["judged_ok"]))
    return 0 if res["judged_ok"] else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--samples")
    ap.add_argument("--out", default="analysis.json")
    a = ap.parse_args()
    sys.exit(main(a.dir, a.samples, a.out))
