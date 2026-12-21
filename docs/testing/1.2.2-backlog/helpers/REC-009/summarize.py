#!/usr/bin/env python3
"""REC-009: one table of all seeds of one or more output directories, from the raw seed files only.

    summarize.py BOUND_JSON DIR [DIR...] > table.tsv
Columns: kind, seed, drained machine, layout (stateless split / disk split), interruption seconds after the call, pods moved and left at
that moment, drain seconds (call to the first `completed` reading), bound, the six rules (1 = holds), failed reads, state readings,
load at start and end. Then a summary per kind.
"""
import gzip
import json
import os
import statistics
import sys

argv = sys.argv[1:]
import importlib.util  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.argv = ["check.py", "lib", os.path.join(os.environ.get("TMPDIR", "/tmp"), "rec009-lib")]  # check.py reads its mode and output directory at import
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
spec = importlib.util.spec_from_file_location("rec009check", os.path.join(HERE, "check.py"))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def disk_phases(rec):
    """Where each of the 2 disk pods was when the interruption was sent: B before its original stopped, D stopped and the detach
    not yet confirmed, A detach confirmed and the replacement not started, S replacement started (all by the timestamps of the events and
    of the handler). Empty for an uninterrupted seed."""
    i = rec.get("interrupt") or {}
    if "at" not in i:
        return ""
    t = (rec["t_call"] + i["at"]) * 1000
    ev = [e for e in rec["events"] if e["id"] > rec["cursor_call"] and e.get("app_id") in set(rec["apps"])]
    out = []
    for pid, (app, slot) in sorted(rec["orig"].items()):
        if not app.startswith(rec["tag_prefix"] + "k"):
            continue
        st = next((e["timestamp"] for e in ev if e["type"] == "pod.stopped" and e["data"]["pod_id"] == pid), None)
        rep = next((e["data"]["pod_id"] for e in ev if e["type"] == "pod.scheduled" and check.slot_of(e["data"]["pod_id"]) == (app, slot)), None)
        started = next((e["timestamp"] for e in ev if e["type"] == "pod.started" and e["data"]["pod_id"] == rep), None)
        det = next((h["t_done_ms"] for h in rec["handler"] if h.get("op") == "detaching" and h.get("app_id") == app and h.get("slot") == slot), None)
        out.append("B" if st is None or t < st else "D" if det is None or t < det else "A" if started is None or t < started else "S")
    return "".join(out)


def disk_margins(rec):
    """For each disk pod: (detach confirmed - original stopped, replacement started - detach confirmed, replacement started - attach confirmed) in ms,
    and the machine and zone the replacement started on."""
    ev = [e for e in rec["events"] if e["id"] > rec["cursor_call"] and e.get("app_id") in set(rec["apps"])]
    out = []
    for pid, (app, slot) in sorted(rec["orig"].items()):
        if not app.startswith(rec["tag_prefix"] + "k"):
            continue
        st = next(e["timestamp"] for e in ev if e["type"] == "pod.stopped" and e["data"]["pod_id"] == pid)
        rep = next(e for e in ev if e["type"] == "pod.scheduled" and check.slot_of(e["data"]["pod_id"]) == (app, slot))
        started = next(e["timestamp"] for e in ev if e["type"] == "pod.started" and e["data"]["pod_id"] == rep["data"]["pod_id"])
        det = next(h["t_done_ms"] for h in rec["handler"] if h.get("op") == "detaching" and h.get("app_id") == app and h.get("slot") == slot)
        att = next(h["t_done_ms"] for h in rec["handler"] if h.get("op") == "attaching" and h.get("app_id") == app and h.get("slot") == slot and h["t_done_ms"] >= det)
        out.append((det - st, started - det, started - att, rep["data"]["machine_id"], rec["zones"].get(rep["data"]["machine_id"])))
    return out


def main():
    bound = json.load(open(argv[0]))["B"]
    rows = []
    for d in argv[1:]:
        for fn in sorted(os.listdir(d)):
            if not (fn.startswith("seed-") and fn.endswith(".json.gz")):
                continue
            rec = json.load(gzip.open(os.path.join(d, fn), "rt"))
            res = check.analyze_seed(rec, bound)
            rd = rec["readings"]
            fails = sum(1 for r in rd if r["t"] >= rec["t_call"] and any(k.startswith("err") for k in r))
            n_state = sum(1 for r in rd if "mstate" in r and r["t"] >= rec["t_call"])
            i = rec.get("interrupt") or {}
            took = (rec.get("t_complete") or rec["t_end"]) - rec["t_call"]
            rows.append({"kind": rec["kind"], "seed": rec["idx"], "machine": rec["lane"], "layout": f"{rec['split']}/{rec['dsplit']}",
                         "t_interrupt": i.get("at"), "moved": i.get("moved"), "left": i.get("pods_left"), "drain_s": took,
                         "rules": "".join("1" if res[k][0] else "0" for k in sorted(res)), "failed_reads": fails, "state_readings": n_state,
                         "load": f"{rec['load_start']}-{rec['load_end']}", "disk": disk_phases(rec), "pass": check.verdict(res), "leader": f"{i.get('leader_before')}>{i.get('leader_after')}" if "leader_before" in i else ""})
    print("kind\tseed\tmachine\tlayout\tinterrupt_s\tmoved\tleft\tdrain_s\tbound_s\trules1-6\tfailed_reads\tstate_readings\tload\tleader\tdisk_pods_at_interruption")
    for r in rows:
        print("\t".join(str(x) for x in (r["kind"], r["seed"], r["machine"], r["layout"], "" if r["t_interrupt"] is None else f"{r['t_interrupt']:.1f}",
                                         r["moved"] if r["moved"] is not None else "", r["left"] if r["left"] is not None else "", f"{r['drain_s']:.1f}", f"{bound:.1f}",
                                         r["rules"], r["failed_reads"], r["state_readings"], r["load"], r["leader"], r["disk"])))
    print()
    allm = []
    for d in argv[1:]:
        for fn in sorted(os.listdir(d)):
            if fn.startswith("seed-") and fn.endswith(".json.gz"):
                allm += disk_margins(json.load(gzip.open(os.path.join(d, fn), "rt")))
    print(f"disk pods judged: {len(allm)}; detach confirmed minus original stopped (ms): min {min(m[0] for m in allm)}, median {statistics.median(m[0] for m in allm)}; "
          f"replacement started minus detach confirmed: min {min(m[1] for m in allm)}, median {statistics.median(m[1] for m in allm)}; "
          f"replacement started minus attach confirmed: min {min(m[2] for m in allm)}, median {statistics.median(m[2] for m in allm)}")
    zones = {}
    for m in allm:
        zones[m[4]] = zones.get(m[4], 0) + 1
    print(f"replacement zones of the disk pods: {zones}")
    print()
    for kind in sorted({r["kind"] for r in rows}):
        sel = [r for r in rows if r["kind"] == kind]
        ds = [r["drain_s"] for r in sel]
        print(f"{kind}: {len(sel)} seeds, {sum(r['pass'] for r in sel)} pass, drain s min {min(ds):.1f} median {statistics.median(ds):.1f} max {max(ds):.1f}, "
              f"state readings {sum(r['state_readings'] for r in sel)}, failed reads {sum(r['failed_reads'] for r in sel)}")
        ph = "".join(r["disk"] for r in sel)
        if ph:
            print(f"   disk pods at the interruption (2 per seed): before stop {ph.count('B')}, stopped and detach not confirmed {ph.count('D')}, "
                  f"detach confirmed and replacement not started {ph.count('A')}, replacement started {ph.count('S')}")


main()
