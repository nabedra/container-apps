"""RES-014 evaluation of the raw files of one run. Usage: evaluate.py OUT_DIR [BOUND_SECONDS]
Prints one CHECK line per sentence of the criteria, with the measured values, and writes OUT_DIR/results.json.
Exit code 0 only when every CHECK line is true. The numbers that decide a check are the constants below, and
were written before the run:
  CONTAINER_BOUND  one machine reconcile pass (5 s, installed config) + 10 s
  RETENTION        the image retention period the machines were configured with (2 minutes)
  IMAGE_BOUND      RETENTION + 5 minutes (the record's bound for the removal of an unused image)
  RETENTION_WAIT   7 minutes after the last update
  MIN_PULLED       distinct images each machine pulled
"""
import glob
import json
import os
import re
import sys
from collections import defaultdict

OUT = sys.argv[1]
CONTAINER_BOUND = float(sys.argv[2]) if len(sys.argv) > 2 else 15.0
RETENTION = 120.0
IMAGE_BOUND = RETENTION + 300.0
RETENTION_WAIT = 420.0
MIN_PULLED = 10
MACHINES = ["m1", "m2", "m3"]
results = {}
ok_all = True


def check(name, ok, **values):
    global ok_all
    ok_all = ok_all and bool(ok)
    results[name] = {"ok": bool(ok), **values}
    print("CHECK", name, "TRUE" if ok else "FALSE", json.dumps(values, sort_keys=True)[:1500])


def jl(path):
    out = []
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("{"):
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    return out


# ---- snapshots -------------------------------------------------------------------------------------------------
def snap(label, m):
    p = os.path.join(OUT, f"snap-{label}-{m}.txt")
    if not os.path.exists(p):
        return None
    sec, cur = {}, None
    with open(p) as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("## time "):
                sec["time"] = [line[8:]]
                cur = None
            elif line.startswith("## "):
                cur = line[3:].split(":")[0].split(" (")[0]
                sec[cur] = []
            elif cur is not None and line:
                sec[cur].append(line)
    s = {"time": float(sec["time"][0].split()[0]) if sec.get("time") else None, "images": {}, "digests": {}, "containers": {}, "raw": sec}
    for line in sec.get("images", []):
        iid, ref, size = (line.split("|") + ["", ""])[:3]
        s["images"][iid] = {"ref": ref, "size": size}
    for line in sec.get("image details", []):
        iid, dg, tags = (line.split("|") + ["", ""])[:3]
        s["digests"][iid] = dg + " " + tags
    for line in sec.get("containers", []):
        f = line.split("|")
        if len(f) >= 10:
            s["containers"][f[0]] = {"name": f[1].lstrip("/"), "image": f[2], "state": f[3], "started": f[4], "finished": f[5],
                                     "exit": f[6], "restarts": f[7], "alloc": f[8], "op": f[9]}
    lay = sec.get("layers", [])
    s["layers"] = [int(x) for x in lay[:3] if x.isdigit()]
    s["dangling"] = sec.get("dangling images", [])
    return s


S = {lab: {m: snap(lab, m) for m in MACHINES} for lab in ["S0", "S1", "S2", "S3", "S4", "S5"]}

driver = jl(os.path.join(OUT, "driver.log"))
ev = defaultdict(list)
for d in driver:
    ev[d.get("ev")].append(d)
last_update = ev["last_update"][0]["t"] if ev["last_update"] else None
manual = set()
mp = os.path.join(OUT, "manual-pulls.txt")
if os.path.exists(mp):
    manual = {l.split()[-1] for l in open(mp) if l.strip()}

# ---- events ------------------------------------------------------------------------------------------------------
E = {m: jl(os.path.join(OUT, f"events-{m}.jsonl")) for m in MACHINES}
REGLIVE = re.compile(r"/live/")


def pulls(m):
    out = []
    for e in E[m]:
        if e.get("Type") == "image" and e.get("Action") == "pull":
            ref = e["Actor"]["ID"]
            if REGLIVE.search(ref) and ref not in manual and "/live/busybox" not in ref:
                out.append((e["timeNano"] / 1e9, ref))
    return out


# ---- precondition and workload ------------------------------------------------------------------------------------
distinct = {m: sorted({r for _, r in pulls(m)}) for m in MACHINES}
roll = ev["rollout"]
rerr = ev["rollout_error"] + ev["job_run_error"]
jobs = ev["job_run"]
spread = [i["i"] for i in roll if len({p["machine"] for p in i["pods"]}) == 3 and len(i["pods"]) == 3]
check("workload_30_rollouts_30_runs", len(roll) == 30 and len(jobs) == 30 and not rerr and all(j["state"] == "succeeded" for j in jobs),
      rollouts=len(roll), runs=len(jobs), errors=len(rerr), runs_succeeded=sum(j["state"] == "succeeded" for j in jobs),
      rollouts_with_one_pod_on_each_machine=len(spread))
check("precondition_each_machine_pulled_10_images", all(len(distinct[m]) >= MIN_PULLED for m in MACHINES),
      pulled_by_daemon={m: len(distinct[m]) for m in MACHINES},
      by_repo={m: {r: sum(1 for x in distinct[m] if f"/live/{r}@" in x) for r in ("rollapp", "job", "steady", "stopapp")} for m in MACHINES})

# ---- containers: exit to removal ------------------------------------------------------------------------------------
cont = {}
for m in MACHINES:
    for e in E[m]:
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        if "nca.op" not in a and "nca.alloc" not in a:
            continue
        if a.get("nca.op", "").startswith("proxy"):
            continue
        cid = e["id"] if "id" in e else e["Actor"]["ID"]
        c = cont.setdefault((m, cid), {"name": a.get("name"), "op": a.get("nca.op"), "alloc": a.get("nca.alloc")})
        t = e["timeNano"] / 1e9
        if e["Action"] == "die":
            c["die"] = t
            c["exit"] = a.get("exitCode")
        elif e["Action"] == "destroy":
            c["destroy"] = t
        elif e["Action"] == "start":
            c["start"] = t
        elif e["Action"] == "create":
            c["create"] = t
delays = []
orphans = []
end_obs = max((r["t"] for m in MACHINES for r in jl(os.path.join(OUT, f"ps-{m}.jsonl"))), default=0)
for (m, cid), c in cont.items():
    if "die" in c and "destroy" in c:
        delays.append((c["destroy"] - c["die"], m, c["name"], c.get("exit"), c.get("op")))
    elif "die" in c:
        orphans.append((round(end_obs - c["die"], 1), m, c["name"], c.get("exit")))
delays.sort(reverse=True)
over = [d for d in delays if d[0] > CONTAINER_BOUND]
by_op = defaultdict(int)
for d in delays:
    by_op[d[4]] += 1
check("exited_containers_removed_within_bound", delays and not over and not orphans,
      bound_s=CONTAINER_BOUND, containers_seen_to_exit=len(delays) + len(orphans), removed=len(delays), by_op=dict(by_op),
      max_exit_to_removal_s=round(delays[0][0], 2) if delays else None, median_s=round(delays[len(delays) // 2][0], 2) if delays else None,
      over_bound=[(round(d[0], 2), d[1], d[2], d[3]) for d in over[:10]], never_removed_by_end=orphans[:10])

# cross-check with the one-second samples: how long was each exited container seen
seen = {}
slow_ticks = 0
ticks = 0
for m in MACHINES:
    for r in jl(os.path.join(OUT, f"ps-{m}.jsonl")):
        ticks += 1
        if r.get("dur", 0) > 2:
            slow_ticks += 1
        for row in r.get("rows", []):
            f = row.split("|")
            if len(f) < 5 or "nca.alloc" not in row and "nca.op=" not in row or "nca.op=proxy" in row:
                continue
            if f[3] == "exited":
                s = seen.setdefault((m, f[0]), [r["t"], r["t"]])
                s[1] = r["t"]
long_seen = sorted(((round(v[1] - v[0], 1), k[0], k[1][:12]) for k, v in seen.items()), reverse=True)
results["sampler_crosscheck"] = {"ticks": ticks, "ticks_over_2s": slow_ticks, "exited_containers_seen": len(seen),
                                  "longest_seen_exited_s": long_seen[:5]}
print("INFO sampler", json.dumps(results["sampler_crosscheck"]))

# ---- job run logs kept ---------------------------------------------------------------------------------------------
logs = ev["run_logs"][0]["logs"] if ev["run_logs"] else {}
good = {}
for rid, lines in logs.items():
    good[rid] = bool(lines) and lines[0].startswith("run-") and rid in lines[0] and lines[-1] == "end" and len(lines) == 2
run_ids = [j["run"] for j in jobs]
three = [run_ids[i] for i in (0, 14, 29)] if len(run_ids) == 30 else []
gone = {}
for rid in three:
    cs = [c for c in cont.values() if (c.get("name") or "").find(rid) >= 0]
    gone[rid] = {"containers": len(cs), "all_destroyed": bool(cs) and all("destroy" in c for c in cs)}
check("job_logs_kept_after_containers_gone", three and all(good.get(r) for r in three) and all(g["all_destroyed"] for g in gone.values()),
      runs_read=len(logs), runs_with_own_complete_log=sum(good.values()), checked_runs=three, containers_gone=gone,
      first_lines={r: logs.get(r) for r in three})

# ---- images ---------------------------------------------------------------------------------------------------------
# One image is identified on one machine by the digest of its manifest (sha256:..): the name the daemon pulls it by
# (`repo@sha256:..`), the name of its containers' `image` attribute and of the daemon's pod list. The engine's own id
# (the config digest) is the key of a `delete` event and is mapped to the digests through the once-a-second image table.
DG = re.compile(r"sha256:[0-9a-f]{64}")
MID = {"0000000000000001": "m1", "0000000000000002": "m2", "0000000000000003": "m3"}
PS = {m: jl(os.path.join(OUT, f"ps-{m}.jsonl")) for m in MACHINES}
PODS = jl(os.path.join(OUT, "pods.jsonl"))
dg2id = {m: defaultdict(set) for m in MACHINES}
id2digs = {m: defaultdict(set) for m in MACHINES}
id2repo = {m: {} for m in MACHINES}
id2tags = {m: defaultdict(set) for m in MACHINES}
for m in MACHINES:
    for r in PS[m]:
        for row in r.get("img", []):
            iid, repo, tag, dg = (row.split("|") + ["", "", ""])[:4]
            id2repo[m][iid] = repo
            if tag and tag != "<none>":
                id2tags[m][iid].add(f"{repo}:{tag}")
            if dg.startswith("sha256:"):
                dg2id[m][dg].add(iid)
                id2digs[m][iid].add(dg)
D = {m: {} for m in MACHINES}  # daemon-pulled digest -> times of its pull events
for m in MACHINES:
    for t, ref in pulls(m):
        g = DG.search(ref)
        if g and "@" in ref:
            D[m].setdefault(g.group(0), []).append(t)
U = {m: defaultdict(list) for m in MACHINES}  # digest -> times at which something used it
for m in MACHINES:
    for e in E[m]:
        if e.get("Type") == "container":
            a = e.get("Actor", {}).get("Attributes", {})
            for g in DG.findall(a.get("image", "") + e.get("from", "")):
                U[m][g].append(e["timeNano"] / 1e9)
    for r in PS[m]:
        for row in r.get("rows", []):
            for g in DG.findall(row.split("|")[2]):
                U[m][g].append(r["t"])
for rec in PODS:
    for mid, lst in rec.get("pods", {}).items():
        for p in lst:
            for g in DG.findall(p.get("image", "")):
                if mid in MID:
                    U[MID[mid]][g].append(rec["t"])
removals = {m: [] for m in MACHINES}  # (t, digest, repo, gap, last_use)
unknown_deletes = {m: [] for m in MACHINES}
deleted_ids = {m: defaultdict(list) for m in MACHINES}
for m in MACHINES:
    for e in E[m]:
        if e.get("Type") == "image" and e.get("Action") == "delete":
            td = e["timeNano"] / 1e9
            iid = e["Actor"]["ID"]
            deleted_ids[m][iid].append(td)
            digs = id2digs[m].get(iid, set())
            if not digs:
                unknown_deletes[m].append((td, iid[:19]))
            for g in digs:
                uses = [t for t in U[m][g] if t <= td]
                last = max(uses) if uses else None
                removals[m].append({"t": td, "digest": g, "repo": id2repo[m].get(iid), "last_use": last,
                                    "gap": round(td - last, 1) if last else None, "daemon_pulled": g in D[m]})


def stats(vals):
    v = sorted(vals)
    return {"n": len(v), "min": v[0], "median": v[len(v) // 2], "max": v[-1]} if v else {"n": 0}


removed_pulled = {m: [r for r in removals[m] if r["daemon_pulled"]] for m in MACHINES}
removed_other = {m: [r for r in removals[m] if not r["daemon_pulled"]] for m in MACHINES}
early = {m: [(r["gap"], r["digest"][7:19]) for r in removed_pulled[m] if r["gap"] is None or r["gap"] < RETENTION] for m in MACHINES}
late = {m: [(r["gap"], r["digest"][7:19]) for r in removed_pulled[m] if r["gap"] is not None and r["gap"] > IMAGE_BOUND] for m in MACHINES}

# present at the end (S5) and unused: should they be gone by now?
def digs_present(label, m):
    s = S[label][m]
    if s is None:
        return {}
    out = {}
    for iid in s["images"]:
        for g in id2digs[m].get(iid, ()):
            out[g] = iid
    return out


def used_ids(label, m):
    s = S[label][m]
    return {c["image"] for c in s["containers"].values() if c["alloc"] or c["op"]} if s else set()


left = {m: [] for m in MACHINES}
table = []
for m in MACHINES:
    present5 = digs_present("S5", m)
    u5 = used_ids("S5", m)
    for g, times in sorted(D[m].items(), key=lambda kv: kv[1][0]):
        iid = present5.get(g)
        uses = U[m][g]
        last = max(uses) if uses else None
        tagged = bool(iid and id2tags[m].get(iid))
        rem = [r for r in removals[m] if r["digest"] == g]
        status = "removed" if rem and not iid else "present"
        if iid:
            if iid in u5:
                reason = "used by a running pod at the end"
            elif tagged:
                reason = "tagged by hand: " + ",".join(sorted(id2tags[m][iid]))
            elif last and end_obs - last <= IMAGE_BOUND:
                reason = "not yet due at the end of the observation"
            else:
                reason = "VIOLATION: unused and past the bound"
                left[m].append((g[7:19], round(end_obs - last, 1) if last else None))
            status = "present, " + reason
        table.append((m, g[7:19], times[0], len(times), min(uses) if uses else None, last,
                      rem[-1]["t"] if rem else None, rem[-1]["gap"] if rem else None, status))
with open(os.path.join(OUT, "images-table.tsv"), "w") as f:
    f.write("machine\tdigest\tfirst_pull_epoch\tpulls\tfirst_use_epoch\tlast_use_epoch\tremoved_epoch\tgap_s\tstatus\n")
    for row in table:
        f.write("\t".join("" if x is None else (f"{x:.1f}" if isinstance(x, float) else str(x)) for x in row) + "\n")

check("each_unused_daemon_pulled_image_removed_within_bound",
      all(removed_pulled[m] for m in MACHINES) and not any(left[m] for m in MACHINES) and not any(late[m] for m in MACHINES),
      bound_s=IMAGE_BOUND, daemon_pulled_images={m: len(D[m]) for m in MACHINES}, removed_by_the_daemon={m: len(removed_pulled[m]) for m in MACHINES},
      gap_last_use_to_removal_s={m: stats([r["gap"] for r in removed_pulled[m] if r["gap"] is not None]) for m in MACHINES},
      removed_later_than_bound=late, unused_and_still_present_past_bound=left,
      present_at_end={m: sorted({t[8] for t in table if t[0] == m and t[8].startswith("present")}) for m in MACHINES})
check("no_image_removed_before_the_retention_period",
      all(removed_pulled[m] for m in MACHINES) and not any(early[m] for m in MACHINES),
      retention_s=RETENTION, removals_compared={m: len(removed_pulled[m]) for m in MACHINES},
      shortest_gap_s={m: stats([r["gap"] for r in removed_pulled[m] if r["gap"] is not None]).get("min") for m in MACHINES}, removed_early=early,
      job_image_gap_s={m: [r["gap"] for r in removed_pulled[m] if r["repo"] and r["repo"].endswith("/job")] for m in MACHINES})
check("no_image_removed_that_the_daemon_did_not_pull", not any(removed_other[m] or unknown_deletes[m] for m in MACHINES),
      removed_not_pulled_by_daemon={m: [(r["repo"], r["digest"][7:19]) for r in removed_other[m]] for m in MACHINES},
      deletes_of_unmapped_ids={m: unknown_deletes[m] for m in MACHINES}, delete_events={m: sum(len(v) for v in deleted_ids[m].values()) for m in MACHINES})

# the record's own sentence: 7 minutes after the last update, at the snapshot S4
def image_report(label, m):
    s = S[label][m]
    if s is None:
        return None
    present = digs_present(label, m)
    used = used_ids(label, m)
    pulled_present = {g: i for g, i in present.items() if g in D[m]}
    unused = {g: i for g, i in pulled_present.items() if i not in used and not id2tags[m].get(i)}
    return {"images_total": len(s["images"]), "daemon_pulled_refs": len(D[m]), "daemon_pulled_still_present": len(pulled_present),
            "unused_by_any_container": len(set(unused.values())), "dangling_images": len(s["dangling"]),
            "layerdb_overlay2_content": s["layers"], "unused_sample": sorted(x[7:19] for x in set(unused.values()))[:5]}


rep = {lab: {m: image_report(lab, m) for m in MACHINES} for lab in ["S1", "S3", "S4", "S5"]}
results["image_reports"] = rep
t4 = S["S4"]["m1"]["time"] if S["S4"]["m1"] else None
check("seven_minutes_after_last_update", bool(t4 and last_update and t4 - last_update >= RETENTION_WAIT),
      seconds_between_last_update_and_snapshot=round(t4 - last_update, 1) if t4 and last_update else None)
unused4 = {m: rep["S4"][m]["unused_by_any_container"] if rep["S4"][m] else None for m in MACHINES}
check("no_daemon_pulled_image_unused_after_7_min", all(v == 0 for v in unused4.values()),
      unused_image_ids_per_machine=unused4,
      daemon_pulled_present={m: rep["S4"][m]["daemon_pulled_still_present"] for m in MACHINES if rep["S4"][m]},
      images_total_before_after={m: (rep["S1"][m]["images_total"], rep["S4"][m]["images_total"]) for m in MACHINES if rep["S4"][m]},
      dangling_before_after={m: (rep["S1"][m]["dangling_images"], rep["S4"][m]["dangling_images"]) for m in MACHINES if rep["S4"][m]},
      layerdb_overlay2_content_before_after={m: (rep["S1"][m]["layerdb_overlay2_content"], rep["S4"][m]["layerdb_overlay2_content"]) for m in MACHINES if rep["S4"][m]})

# images that must stay: everything that was on a machine before the daemon pulled anything for the loop (S1: the fixture's
# busybox, Caddy, CoreDNS, and the two images pulled by hand), and what was tagged by hand during the run
def ids_with(label, m, needle):
    s = S[label][m]
    return {i for i, v in s["images"].items() if needle in v["ref"]} if s else set()


kept = {}
for m in MACHINES:
    base = set(S["S1"][m]["images"]) if S["S1"][m] else set()
    kept[m] = {"ids_at_S1": len(base), "gone_at_S4": sorted(i[7:19] for i in base if i not in S["S4"][m]["images"]),
               "gone_at_S5": sorted(i[7:19] for i in base if i not in S["S5"][m]["images"]),
               "delete_events": sorted(i[7:19] for i in base if i in deleted_ids[m]),
               "operator_present_S4": bool(ids_with("S4", m, "/live/operator")), "rollapp01_tag_present_S4": bool(ids_with("S4", m, "/live/rollapp:01")),
               "caddy": bool(ids_with("S4", m, "caddy")), "coredns": bool(ids_with("S4", m, "coredns"))}
check("images_not_pulled_by_the_daemon_remain", all(not k["gone_at_S4"] and not k["gone_at_S5"] and not k["delete_events"] and k["operator_present_S4"]
                                                      and k["rollapp01_tag_present_S4"] for k in kept.values()),
      per_machine=kept)
op = {m: kept[m]["operator_present_S4"] for m in MACHINES}
results["operator_image_remains"] = op
tags = []
tp = os.path.join(OUT, "hand-tags.txt")
if os.path.exists(tp):
    for l in open(tp):
        f = l.split()
        if len(f) >= 5:
            tags.append((f[1], f[2], f[3], f[4]))
tag_state = {}
for m, ref, name, rc in tags:
    g = DG.search(ref).group(0)
    tag_state[m] = {"digest": g[7:19], "tag": name, "tag_rc": rc, "present_S4": g in digs_present("S4", m), "present_S5": g in digs_present("S5", m),
                    "delete_events": len(deleted_ids[m].get(next(iter(dg2id[m][g]), ""), [])), "used_by_a_container_at_S4": next(iter(dg2id[m][g]), "") in used_ids("S4", m),
                    "last_use_to_end_s": round(end_obs - max(U[m][g]), 1) if U[m][g] else None}
check("image_tagged_by_hand_remains", len(tag_state) == 3 and all(v["tag_rc"] == "rc=0" and v["present_S4"] and v["present_S5"] and not v["delete_events"]
                                                                   and not v["used_by_a_container_at_S4"] for v in tag_state.values()),
      per_machine=tag_state)
dlog = {}
for m in MACHINES:
    p = os.path.join(OUT, f"daemon-image-log-{m}.txt")
    lines = open(p).read().splitlines() if os.path.exists(p) else []
    dlog[m] = {"removed_an_image": sum("removed an image" in l for l in lines), "kept_never_removed": sum("kept and never removed" in l for l in lines),
               "removal_failed": sum("image removal failed" in l for l in lines),
               "engine_delete_events_of_daemon_pulled": len(removed_pulled[m]), "engine_deletes": sum(len(v) for v in deleted_ids[m].values())}
results["daemon_log_lines"] = dlog
print("INFO daemon log lines", json.dumps(dlog))

# images of running allocations never removed; containers unchanged
def running(label, m):
    s = S[label][m]
    return {} if s is None else {k: c for k, c in s["containers"].items() if c["state"] == "running" and c["alloc"]}


changes = []
n_cmp = 0
for m in MACHINES:
    for k, c in running("S3", m).items():
        n_cmp += 1
        after = S["S4"][m]["containers"].get(k) if S["S4"][m] else None
        if after is None or after["state"] != "running" or after["started"] != c["started"] or after["restarts"] != c["restarts"]:
            changes.append((m, c["name"], after and after["state"]))
    sreq = running("S2", m)
    for k, c in sreq.items():
        if c["alloc"].startswith("steady/"):
            n_cmp += 1
            after = S["S4"][m]["containers"].get(k) if S["S4"][m] else None
            if after is None or after["state"] != "running" or after["started"] != c["started"] or after["restarts"] != c["restarts"]:
                changes.append((m, c["name"], after and after["state"]))
steady_ids = {m: [k[:12] for k, c in running("S2", m).items() if c["alloc"].startswith("steady/")] for m in MACHINES}
in_use_missing = []
for m in MACHINES:
    if S["S4"][m]:
        for k, c in running("S4", m).items():
            if c["image"] not in S["S4"][m]["images"]:
                in_use_missing.append((m, c["name"]))
# any die event for those containers
die_ids = {(m, cid) for (m, cid), c in cont.items() if "die" in c}
dies = []
for m in MACHINES:
    for k, c in list(running("S2", m).items()) + list(running("S3", m).items()):
        if (m, k) in die_ids and (c["alloc"].startswith("steady/") or True):
            if k in running("S3", m) or c["alloc"].startswith("steady/"):
                dies.append((m, c["name"]))
# per-second presence of the steady containers
miss = 0
total = 0
steady_all = {(m, k) for m in MACHINES for k, c in running("S2", m).items() if c["alloc"].startswith("steady/")}
for m in MACHINES:
    for r in jl(os.path.join(OUT, f"ps-{m}.jsonl")):
        if "rows" not in r:
            continue
        ids = {row.split("|")[0]: row.split("|")[3] for row in r["rows"]}
        for (mm, k) in steady_all:
            if mm == m and r["t"] >= (S["S2"][m]["time"] or 0):
                total += 1
                if ids.get(k) != "running":
                    miss += 1
check("images_and_containers_in_use_never_removed", n_cmp > 0 and not changes and not in_use_missing and not dies and miss == 0,
      compared_running_containers=n_cmp, changed=changes, image_missing_for_running_container=in_use_missing, die_events=dies,
      steady_container_ids=steady_ids, steady_samples=total, steady_samples_not_running=miss)
check("no_instance_restarted_because_of_a_removal", not changes and not dies and all(
    c["restarts"] == "0" for m in MACHINES for c in running("S4", m).values()),
      restart_counts_at_7_min={m: sorted(c["restarts"] for c in running("S4", m).values()) for m in MACHINES})

# a stopped app, and a pod whose image was removed starts again (pulled again)
sp_start = ev["stopapp_started"][0] if ev["stopapp_started"] else {}
sp_stopped = ev["stopapp_stopped"][0] if ev["stopapp_stopped"] else {}
sp = {}
for m in MACHINES:
    for g, times in D[m].items():
        if any(r["digest"] == g and r["repo"] and r["repo"].endswith("/stopapp") for r in removals[m]):
            rem = [r["t"] for r in removals[m] if r["digest"] == g]
            t_call = sp_start.get("t_call")
            after = [round(t - t_call, 1) for t in times if t_call and t > t_call]
            sp[m] = {"digest": g[7:19], "pulls": len(times), "removed_at_after_stop_s": [round(t - (sp_stopped.get("t") or 0), 1) for t in rem],
                     "removed_before_start_call": bool(t_call and rem and min(rem) < t_call), "pulled_again_s_after_start_call": after,
                     "present_S5": g in digs_present("S5", m)}
check("pod_whose_image_was_removed_starts_again", bool(sp_start.get("ready")) and not sp_stopped.get("pods") and bool(sp) and
      all(v["removed_before_start_call"] and v["pulled_again_s_after_start_call"] and v["present_S5"] for v in sp.values()),
      stop_left_pods=sp_stopped.get("pods"), stopapp_status_after_stop=sp_stopped.get("status"), start_ready=sp_start.get("ready"),
      start_seconds=sp_start.get("seconds"), per_machine=sp)

with open(os.path.join(OUT, "results.json"), "w") as f:
    json.dump(results, f, indent=1, default=str)
print("RESULT", "ALL TRUE" if ok_all else "AT LEAST ONE FALSE")
sys.exit(0 if ok_all else 1)
