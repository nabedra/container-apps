#!/usr/bin/env python3
"""COR-065, analysis step: reads ``raw.json`` written by collect.py and prints one CHECK line per
sentence of the pass criteria, plus the label tables.

Usage: analyze.py OUT_DIR      (writes OUT_DIR/labels-<step>.tsv, OUT_DIR/allocations.tsv, OUT_DIR/checks.json)
Exit status 1 when a check that the record requires fails; job lines are reported but never decide it.
"""
import collections
import json
import os
import sys

OUT = sys.argv[1]
RAW = json.load(open(os.path.join(OUT, "raw.json")))
APPS = ("ca", "cb")
JOB = "cj"
FOUR = ("nca.alloc", "nca.generation", "nca.allocated_at", "nca.op")
CHECKS = []


def check(name, ok, required=True, **data):
    CHECKS.append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(CHECKS[-1], sort_keys=True, default=str), flush=True)


def split_alloc(alloc):
    """The app and the slot named by nca.alloc: first and last segment of `<app>/<name>/<slot>`."""
    parts = alloc.split("/")
    return parts[0], parts[-1]


def m_of(machine_id):
    return "m" + str(int(machine_id))


def workload_containers(dump):
    """(machine, container) for every container the runtime lists with an nca.alloc label."""
    return [(m, r) for m, rows in dump["docker"].items() for r in rows if "nca.alloc" in r["labels"]]


def app_pods(dump):
    return [p for a in APPS for p in dump["control_before"]["apps"][a]["pods"]]


def job_pods(dump):
    return [(m, p) for m, ps in dump["control_before"]["machine_pods"].items() for p in ps if p["job_id"]]


def label_table(dump):
    """One row per workload container, paired with the pod it should run."""
    pods = {(p["app_id"], p["slot"]): p for p in app_pods(dump)}
    rows = []
    for m, r in workload_containers(dump):
        lab = r["labels"]
        app, slot = split_alloc(lab["nca.alloc"])
        pod = pods.get((app, int(slot))) if slot.isdigit() else None
        rows.append({"machine": m, "container": r["id"][:12], "state": r["state"], "alloc": lab["nca.alloc"],
                     "generation": lab.get("nca.generation"), "allocated_at": lab.get("nca.allocated_at"),
                     "op": lab.get("nca.op"), "app": app, "slot": slot, "pod": pod})
    return rows


by_step = {d["step"]: d for d in RAW["dumps"]}
print(f"steps: {[d['step'] for d in RAW['dumps']]}; load at each dump: {[d['uptime'] for d in RAW['dumps']]}")

# --- per dump: quiet, labels present, multisets -------------------------------------------------------------
allocs = collections.defaultdict(set)   # (app, slot, generation) -> {allocated_at seen}
seen = collections.defaultdict(set)     # (app, slot, generation) -> {(step, container id)}
tuples = set()                          # (app, slot, allocated_at) seen anywhere
job_seen = []
for step in ("deploy", "scale", "roll", "liveness"):
    d = by_step.get(step)
    if d is None:
        check(f"{step}: dump taken", False)
        continue
    cb, ca = d["control_before"], d.get("control_after")
    quiet_note = {"quiet": d["quiet"], "attempt": d["attempt"],
                  "status": {a: (cb["apps"][a]["status"]["state"], cb["apps"][a]["status"]["generation"],
                                 cb["apps"][a]["status"]["ready_pods"], cb["apps"][a]["status"]["desired_pods"])
                             for a in APPS}}
    check(f"{step}: nothing rolling when the dump was taken", d["quiet"], **quiet_note)

    rows = label_table(d)
    with open(os.path.join(OUT, f"labels-{step}.tsv"), "w") as f:
        f.write("machine\tcontainer\tstate\tnca.alloc\tnca.generation\tnca.allocated_at\tnca.op\tpod_id\tpod_slot\tpod_generation\tpod_machine\n")
        for r in sorted(rows, key=lambda r: (r["machine"], r["alloc"])):
            p = r["pod"]
            f.write("\t".join(str(x) for x in (r["machine"], r["container"], r["state"], r["alloc"], r["generation"],
                                               r["allocated_at"], r["op"], p["id"] if p else "-", p["slot"] if p else "-",
                                               p["generation"] if p else "-", m_of(p["machine_id"]) if p else "-")) + "\n")

    # all four labels on every container with nca.alloc
    wl = workload_containers(d)
    missing = {r["id"][:12]: [k for k in FOUR if not r["labels"].get(k)] for _, r in wl if any(not r["labels"].get(k) for k in FOUR)}
    expected_total = sum(len(cb["apps"][a]["pods"]) for a in APPS) + len(job_pods(d))
    check(f"{step}: all four labels on every container with nca.alloc", wl and not missing and len(wl) == expected_total,
          containers=len(wl), expected_containers=expected_total, missing=missing)
    check(f"{step}: every container is running", all(r["state"] == "running" for _, r in wl),
          states=dict(collections.Counter(r["state"] for _, r in wl)))

    # (app, generation) multiset per VM equals the apps.pods entries with that machine_id
    app_rows = [r for r in rows if r["app"] in APPS]
    all_ok, per_vm = True, {}
    for m in d["docker"]:
        got = collections.Counter((r["app"], r["generation"]) for r in app_rows if r["machine"] == m)
        want = collections.Counter((p["app_id"], str(p["generation"])) for p in app_pods(d) if m_of(p["machine_id"]) == m)
        per_vm[m] = {"containers": sum(got.values()), "pods": sum(want.values()), "equal": got == want}
        if got != want:
            per_vm[m]["containers_only"] = {f"{k[0]}@{k[1]}": v for k, v in (got - want).items()}
            per_vm[m]["pods_only"] = {f"{k[0]}@{k[1]}": v for k, v in (want - got).items()}
        all_ok &= got == want
    n_match = sum(v["containers"] for v in per_vm.values() if v["equal"])
    check(f"{step}: per-VM multiset of (app, generation) equals apps.pods", all_ok and app_rows, per_vm=per_vm,
          containers_in_equal_vms=n_match, app_containers=len(app_rows),
          percent=round(100.0 * n_match / max(1, len(app_rows)), 1))

    # the slot: nca.alloc names app and slot, compare with Pod.slot (and the pod's machine)
    bad = [(r["machine"], r["container"], r["alloc"]) for r in app_rows
           if not r["pod"] or r["app"] != r["pod"]["app_id"] or r["slot"] != str(r["pod"]["slot"])
           or r["machine"] != m_of(r["pod"]["machine_id"]) or r["generation"] != str(r["pod"]["generation"])]
    slots = sorted((r["app"], r["slot"], r["generation"], r["machine"]) for r in app_rows)
    check(f"{step}: nca.alloc names the app and slot of Pod.app_id and Pod.slot, on Pod.machine_id", app_rows and not bad,
          mismatched=bad, alloc_examples=sorted({r["alloc"] for r in app_rows})[:3], pairs=len(app_rows))

    # labels also on the infrastructure containers? (reported, not part of the record)
    others = [(m, r["name"], r["image"].split("@")[0][:40], sorted(k for k in r["labels"] if k.startswith("nca.")))
              for m, rs in d["docker"].items() for r in rs if "nca.alloc" not in r["labels"]]
    check(f"{step}: containers listed without nca.alloc (reported)", True, required=False, others=others)

    # the job
    jrows = [r for r in rows if r["app"] not in APPS]
    jp = job_pods(d)
    jinfo = {"pods": [{"machine": m, "id": p["id"], "job_id": p["job_id"], "run_id": p["run_id"], "app_id": p["app_id"],
                       "slot": p["slot"], "generation": p["generation"], "state": p["state"]} for m, p in jp],
             "containers": [{k: r[k] for k in ("machine", "container", "alloc", "generation", "allocated_at", "op", "state")}
                            for r in jrows]}
    jok = len(jp) == 1 and len(jrows) == 1
    if jok:
        m, p = jp[0]
        r = jrows[0]
        jinfo["on_pod_machine"] = r["machine"] == m
        jinfo["generation_equals_Pod.generation"] = r["generation"] == str(p["generation"])
        jinfo["alloc_contains_job_id"] = p["job_id"] in r["alloc"]
        jinfo["alloc_contains_run_id"] = p["run_id"] in r["alloc"]
        job_seen.append((step, r["alloc"], r["allocated_at"], r["generation"], r["op"]))
    check(f"{step}: the running job's container and its Pod fields (reported)", jok, required=False, **jinfo)

    # remember every allocation
    for r in app_rows:
        key = (r["app"], r["slot"], r["generation"])
        allocs[key].add(r["allocated_at"])
        seen[key].add((step, r["container"]))
        tuples.add((r["app"], r["slot"], r["allocated_at"]))

# --- the roll and the scale: generation and allocated_at ------------------------------------------------------
def table(step):
    return {(r["app"], r["slot"]): r for r in label_table(by_step[step]) if r["app"] in APPS}

if all(s in by_step for s in ("deploy", "scale", "roll", "liveness")):
    t1, t2, t3, t4 = (table(s) for s in ("deploy", "scale", "roll", "liveness"))
    same = lambda a, b, keys: all(a[k]["generation"] == b[k]["generation"] and a[k]["allocated_at"] == b[k]["allocated_at"]
                                  and a[k]["container"] == b[k]["container"] for k in keys)
    ca_old = [("ca", str(i)) for i in range(3)]
    check("scale: the 3 old pods of ca keep container, generation and nca.allocated_at; slots 3 and 4 are new",
          same(t1, t2, ca_old) and not ({("ca", "3"), ("ca", "4")} & set(t1)) and {("ca", "3"), ("ca", "4")} <= set(t2),
          old={k[1]: (t2[k]["generation"], t2[k]["allocated_at"]) for k in ca_old},
          new={k[1]: (t2[k]["generation"], t2[k]["allocated_at"]) for k in (("ca", "3"), ("ca", "4"))})
    cb_slots = [("cb", str(i)) for i in range(3)]
    old_at = {t2[k]["allocated_at"] for k in cb_slots}
    old_gen = {t2[k]["generation"] for k in cb_slots}
    new_at = {t3[k]["allocated_at"] for k in cb_slots}
    new_gen = {t3[k]["generation"] for k in cb_slots}
    img = lambda step: sorted({p["image"] for p in by_step[step]["control_before"]["apps"]["cb"]["pods"]})
    check("roll: the image of cb changed (different digest in Pod.image)", img("scale") != img("roll"),
          image_old=img("scale"), image_new=img("roll"))
    check("roll: every new container of cb has a new nca.generation and a new nca.allocated_at (per slot)",
          len(new_gen) == 1 and not (new_gen & old_gen) and not (new_at & old_at)
          and all(t3[k]["generation"] != t2[k]["generation"] and t3[k]["allocated_at"] != t2[k]["allocated_at"]
                  and t3[k]["container"] != t2[k]["container"] for k in cb_slots),
          old_generation=sorted(old_gen), new_generation=sorted(new_gen),
          old_allocated_at={k[1]: t2[k]["allocated_at"] for k in cb_slots},
          new_allocated_at={k[1]: t3[k]["allocated_at"] for k in cb_slots})
    check("roll: ca (not rolled) keeps container, generation and nca.allocated_at on all 5 pods",
          same(t2, t3, [k for k in t2 if k[0] == "ca"]), generation=sorted({t3[k]["generation"] for k in t3 if k[0] == "ca"}))

    # the liveness restart
    lv = RAW["liveness"] or {}
    b, a = lv.get("before"), lv.get("after")
    restarted = bool(a) and (a["id"] != b["id"] or a["started_at"] != b["started_at"])
    log = lv.get("probe_log_before_restart") or []
    tail_fail = 0
    for line in reversed(log):
        if line.split()[-1:] == ["500"] and "probe=live" in line:
            tail_fail += 1
        elif "probe=live" in line:
            break
    pod_before = lv.get("pod", {})
    pod_after = next((p for p in by_step["liveness"]["control_before"]["apps"]["ca"]["pods"] if p["slot"] == 0), {})
    check("liveness: the pod is older than 2 minutes and its live answer failed at least 3 times in a row before the restart",
          lv.get("age_s", 0) >= 120 and tail_fail >= 3, age_s=lv.get("age_s"), consecutive_500_in_probe_log=tail_fail,
          last_probe_lines=log[-5:])
    check("liveness: the container restarted (new StartedAt or id, new process start ticks)",
          restarted and lv.get("pid1_start_ticks_after") != lv.get("pid1_start_ticks_before"),
          restart_seen_after_s=lv.get("restart_seen_after_s"), same_container_id=bool(a) and a["id"] == b["id"],
          started_at_before=b and b["started_at"], started_at_after=a and a["started_at"],
          restart_count_before=b and b["restart_count"], restart_count_after=a and a["restart_count"],
          ticks=(lv.get("pid1_start_ticks_before"), lv.get("pid1_start_ticks_after")))
    k0 = ("ca", "0")
    check("liveness: pod 0 of ca keeps nca.allocated_at, nca.alloc, nca.generation and nca.op",
          restarted and (t3[k0]["allocated_at"], t3[k0]["alloc"], t3[k0]["generation"], t3[k0]["op"])
          == (t4[k0]["allocated_at"], t4[k0]["alloc"], t4[k0]["generation"], t4[k0]["op"]),
          before=(t3[k0]["alloc"], t3[k0]["generation"], t3[k0]["allocated_at"], t3[k0]["op"]),
          after=(t4[k0]["alloc"], t4[k0]["generation"], t4[k0]["allocated_at"], t4[k0]["op"]))
    check("liveness: same pod id, machine, generation and address in apps.pods",
          all(pod_before.get(k) == pod_after.get(k) for k in ("id", "machine_id", "generation", "addresses", "slot")),
          before={k: pod_before.get(k) for k in ("id", "machine_id", "generation", "addresses")},
          after={k: pod_after.get(k) for k in ("id", "machine_id", "generation", "addresses")})
    check("liveness: no other pod changed container, generation or nca.allocated_at between the roll dump and this one",
          same(t3, t4, [k for k in t3 if k != k0]), changed=[k for k in t3 if k != k0 and not same(t3, t4, [k])])

# --- differs for every new allocation ------------------------------------------------------------------------
n_alloc = len(allocs)
stable = all(len(v) == 1 for v in allocs.values())
values = [next(iter(v)) for v in allocs.values() if len(v) == 1]
with open(os.path.join(OUT, "allocations.tsv"), "w") as f:
    f.write("app\tslot\tgeneration\tnca.allocated_at\tdumps_seen\n")
    for (app, slot, gen), v in sorted(allocs.items()):
        f.write(f"{app}\t{slot}\t{gen}\t{','.join(sorted(map(str, v)))}\t{len(seen[(app, slot, gen)])}\n")
per_slot = collections.defaultdict(list)   # (app, slot) -> allocated_at of each of its allocations, by generation
for (app, slot, gen), v in sorted(allocs.items(), key=lambda kv: (kv[0][0], int(kv[0][1]), int(kv[0][2]))):
    if len(v) == 1:
        per_slot[(app, slot)].append(next(iter(v)))
slots_renewed = {f"{a}/{s}": v for (a, s), v in per_slot.items() if len(v) > 1}
check("allocated_at: constant for each allocation across all dumps", stable, allocations=n_alloc,
      changing={f"{k[0]}/{k[1]}@{k[2]}": sorted(map(str, v)) for k, v in allocs.items() if len(v) != 1})
check("allocated_at: differs for every new allocation of the same pod (app, slot)",
      stable and all(len(v) == len(set(v)) for v in per_slot.values()) and len(slots_renewed) >= 3,
      slots_with_two_allocations=slots_renewed, allocations=n_alloc, app_slot_value_tuples=len(tuples))
check("allocated_at: no value repeats across ALL allocations of the run (reported: values are shared by pods committed together)",
      len(values) == len(set(values)) == n_alloc, required=False, allocations=n_alloc, distinct_values=len(set(values)),
      repeated_values={v: sorted(f"{k[0]}/{k[1]}@{k[2]}" for k, vs in allocs.items() if v in vs)
                       for v, c in collections.Counter(values).items() if c > 1})
job_at = {x[2] for x in job_seen}
check("allocated_at: the job container's value is constant over the run and differs from every app allocation (reported)",
      len(job_at) == 1 and not (job_at & set(values)), required=False, job_values=sorted(map(str, job_at)), dumps=len(job_seen))

bad = [c["check"] for c in CHECKS if c["required"] and not c["ok"]]
print(f"SUMMARY {len(CHECKS)} checks, {len(bad)} required checks failed")
for b in bad:
    print("FAILED " + b)
json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1, default=str)
sys.exit(1 if bad else 0)
