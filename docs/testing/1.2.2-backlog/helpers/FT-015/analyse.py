#!/usr/bin/env python3
"""FT-015 analysis of a run directory (written by run.py): python3 analyse.py DIR

Reads timeline.json (phases with the wall-clock time the fault began and the time it was healed, and the machines
that must stay untouched), samples-<m>.txt.gz and events-<m>.jsonl.gz and prints one CHECK line per verdict and
analysis.json. For every phase and machine in the phase's strict set, between fault start and heal:
  - a container (any container with an nca label) of the last sample before the fault that is missing, has another
    StartedAt or RestartCount, or is not running in any sample is a violation;
  - a container that appears which was not there before is a violation (created);
  - a Docker event of type container with action die, stop, kill, start, create, destroy, restart or oom is a violation.
Other machines of the phase (voters in phase 2, which have a quorum and may receive committed orders) are listed, not
judged. Events after the heal are listed with their offset from the heal, for the note.
"""
import collections
import gzip
import json
import os
import sys

ACTIONS = {"die", "stop", "kill", "start", "create", "destroy", "restart", "oom"}


def read_samples(path):
    """[(epoch, {id: (started, restarts, status, name, op, alloc)}, [error lines])]"""
    out, cur, errs = [], None, []
    with gzip.open(path, "rt", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("T "):
                if cur is not None:
                    out.append(cur)
                try:
                    cur = [float(line[2:]), {}, []]
                except ValueError:
                    cur = None
                continue
            if cur is None:
                continue
            parts = line.split(" ")
            if len(parts) >= 7 and len(parts[0]) == 64:
                op = parts[5][3:]
                alloc = parts[6][6:]
                cur[1][parts[0]] = (parts[1], parts[2], parts[3], parts[4].lstrip("/"), op, alloc)
            elif line.strip():
                cur[2].append(line)
    if cur is not None:
        out.append(cur)
    return out


def read_events(path):
    out = []
    with gzip.open(path, "rt", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("Type") != "container":
                continue
            action = e.get("Action", "").split(":")[0]
            attrs = e.get("Actor", {}).get("Attributes", {})
            out.append({"t": e.get("timeNano", 0) / 1e9, "action": action, "id": e.get("Actor", {}).get("ID", ""),
                        "name": attrs.get("name", ""), "exit": attrs.get("exitCode"), "op": attrs.get("nca.op", ""),
                        "alloc": attrs.get("nca.alloc", "")})
    return out


def nca_row(row):
    return bool(row[4] or row[5])


def window_report(samples, events, a, b):
    before = [s for s in samples if s[0] <= a]
    if not before:
        return {"error": "no sample before the fault"}
    base = {i: r for i, r in before[-1][1].items() if nca_row(r)}
    inwin = [s for s in samples if a < s[0] <= b]
    changes = collections.defaultdict(set)
    for _, rows, _ in inwin:
        seen = {i: r for i, r in rows.items() if nca_row(r)}
        for i, r in base.items():
            if i not in seen:
                changes[i].add("missing")
            else:
                n = seen[i]
                if n[0] != r[0]:
                    changes[i].add("started_at_changed")
                if n[1] != r[1]:
                    changes[i].add("restart_count_changed")
                if n[2] != "running":
                    changes[i].add("state_" + n[2])
        for i in seen:
            if i not in base:
                changes[i].add("new_container")
    evs = [e for e in events if a - 0.5 <= e["t"] <= b and e["action"] in ACTIONS and (e["op"] or e["alloc"])]
    all_evs = [e for e in events if a - 0.5 <= e["t"] <= b and e["action"] in ACTIONS]
    gaps = [inwin[k + 1][0] - inwin[k][0] for k in range(len(inwin) - 1)]
    return {
        "baseline_containers": len(base),
        "baseline_by_op": dict(collections.Counter(r[4] for r in base.values())),
        "samples_in_window": len(inwin),
        "max_gap_s": round(max(gaps), 3) if gaps else None,
        "mean_gap_s": round(sum(gaps) / len(gaps), 3) if gaps else None,
        "sample_error_lines": sum(len(s[2]) for s in inwin),
        "changed_containers": {i[:12]: sorted(v) for i, v in changes.items()},
        "violating_events": [{**e, "t_rel": round(e["t"] - a, 2)} for e in evs],
        "all_container_events_listed": len(all_evs),
        "event_counts": dict(collections.Counter(e["action"] for e in all_evs)),
    }


def after_heal(events, b, end):
    evs = [e for e in events if b <= e["t"] <= end and e["action"] in ACTIONS]
    return [{"t_rel_heal": round(e["t"] - b, 1), "action": e["action"], "name": e["name"], "exit": e["exit"]} for e in evs]


def probe_report(dirname, tag, machine, a, b):
    path = os.path.join(dirname, f"probes-{tag}-{machine}.txt.gz")
    if not os.path.exists(path):
        return None
    per = collections.defaultdict(lambda: [0, 0, 0.0])
    with gzip.open(path, "rt", errors="replace") as f:
        for line in f:
            p = line.split(" ", 2)
            if len(p) < 3:
                continue
            try:
                t = float(p[0])
            except ValueError:
                continue
            if not (a < t <= b):
                continue
            ok = p[2].startswith("HTTP/") and " 200" in p[2][:16]
            per[p[1]][0] += 1
            per[p[1]][1] += 0 if ok else 1
    return {ip: {"probes": v[0], "not_200": v[1]} for ip, v in sorted(per.items())}


def main(d):
    tl = json.load(open(os.path.join(d, "timeline.json")))
    machines = tl["machines"]
    samples = {m: read_samples(os.path.join(d, f"samples-{m}.txt.gz")) for m in machines}
    events = {m: read_events(os.path.join(d, f"events-{m}.jsonl.gz")) for m in machines}
    result = {"phases": {}}
    ok_all = True
    for ph in tl["phases"]:
        a, b = ph["t_fault"], ph["t_heal"]
        rep = {"strict": {}, "listed": {}, "after_heal": {}, "probes": {}}
        for m in machines:
            r = window_report(samples[m], events[m], a, b)
            (rep["strict"] if m in ph["strict_machines"] else rep["listed"])[m] = r
            rep["after_heal"][m] = after_heal(events[m], b, ph.get("t_observe_end", b + 600))
            rep["probes"][m] = probe_report(d, ph["name"], m, a, b)
        viol = sum(len(r.get("changed_containers", {})) + len(r.get("violating_events", [])) for r in rep["strict"].values())
        pre = sum(r.get("baseline_containers", 0) for r in rep["strict"].values())
        rep["violations"] = viol
        rep["strict_containers_watched"] = pre
        ok = viol == 0 and pre > 0
        ok_all &= ok
        result["phases"][ph["name"]] = rep
        print("CHECK " + json.dumps({"check": f"{ph['name']}: no container of {sorted(ph['strict_machines'])} changed between fault and heal",
                                     "ok": ok, "violations": viol, "containers_watched": pre,
                                     "window_s": round(b - a, 1)}, sort_keys=True), flush=True)
    result["ok"] = ok_all
    json.dump(result, open(os.path.join(d, "analysis.json"), "w"), indent=1, sort_keys=True)
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
