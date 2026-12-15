"""RES-014 evaluation of the raw files of one run. Usage: evaluate.py OUT_DIR [BOUND_SECONDS]
Prints one CHECK line per sentence of the criteria, with the measured values, and writes OUT_DIR/results.json.
Exit code 0 only when every CHECK line is true. The numbers that decide a check are the constants below, and
were written before the run:
  CONTAINER_BOUND  one machine reconcile pass (5 s, installed config) + 10 s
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


S = {lab: {m: snap(lab, m) for m in MACHINES} for lab in ["S0", "S1", "S2", "S3", "S4", "S5", "S6"]}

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
def image_report(label, m, extra_used=()):
    s = S[label][m]
    if s is None:
        return None
    by_digest = {}
    for iid, d in s["digests"].items():
        for dg in re.findall(r"[^\s\[\]]+@sha256:[0-9a-f]{64}", d):
            by_digest[dg] = iid
    pulled_present, pulled_gone = {}, []
    for ref in distinct[m]:
        iid = by_digest.get(ref)
        if iid:
            pulled_present[ref] = iid
        else:
            pulled_gone.append(ref)
    used = {c["image"] for c in s["containers"].values() if c["alloc"] or c["op"]}
    used |= set(extra_used)
    unused = {ref: iid for ref, iid in pulled_present.items() if iid not in used}
    return {"images_total": len(s["images"]), "daemon_pulled_refs": len(distinct[m]), "daemon_pulled_still_present": len(pulled_present),
            "daemon_pulled_absent": len(pulled_gone), "unused_by_any_container": len(set(unused.values())), "used_image_ids": sorted(x[7:19] for x in used),
            "dangling_images": len(s["dangling"]), "layerdb_overlay2_content": s["layers"], "unused_sample": sorted(x[7:19] for x in set(unused.values()))[:5]}


rep = {lab: {m: image_report(lab, m) for m in MACHINES} for lab in ["S1", "S3", "S4", "S5", "S6"]}
results["image_reports"] = rep
t4 = S["S4"]["m1"]["time"] if S["S4"]["m1"] else None
check("seven_minutes_after_last_update", bool(t4 and last_update and t4 - last_update >= RETENTION_WAIT),
      seconds_between_last_update_and_snapshot=round(t4 - last_update, 1) if t4 and last_update else None)
unused4 = {m: rep["S4"][m]["unused_by_any_container"] if rep["S4"][m] else None for m in MACHINES}
check("no_daemon_pulled_image_unused_after_7_min", all(v == 0 for v in unused4.values()),
      unused_image_ids_per_machine=unused4,
      daemon_pulled_present={m: rep["S4"][m]["daemon_pulled_still_present"] for m in MACHINES if rep["S4"][m]},
      daemon_pulled_absent={m: rep["S4"][m]["daemon_pulled_absent"] for m in MACHINES if rep["S4"][m]},
      images_total_before_after={m: (rep["S1"][m]["images_total"], rep["S4"][m]["images_total"]) for m in MACHINES if rep["S4"][m]},
      dangling_before_after={m: (rep["S1"][m]["dangling_images"], rep["S4"][m]["dangling_images"]) for m in MACHINES if rep["S4"][m]},
      layerdb_overlay2_content_before_after={m: (rep["S1"][m]["layerdb_overlay2_content"], rep["S4"][m]["layerdb_overlay2_content"]) for m in MACHINES if rep["S4"][m]})

# operator image, hand-pulled and daemon-used image
def present(label, m, needle):
    s = S[label][m]
    return s is not None and any(needle in v["ref"] for v in s["images"].values())


op = {m: present("S4", m, "/live/operator") for m in MACHINES}
check("operator_image_remains", all(op.values()), present_at_7_min=op)
r01 = {m: present("S4", m, "/live/rollapp:01") for m in MACHINES}
results["hand_pulled_then_used_by_daemon"] = {"rollapp_01_tag_present_at_7_min": r01}
print("INFO hand-pulled image the daemon later used and dropped (rollapp:01 by tag) present at 7 min:", json.dumps(r01))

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

# stopped app
sp_start = ev["stopapp_started"][0] if ev["stopapp_started"] else {}
sp_stopped = ev["stopapp_stopped"][0] if ev["stopapp_stopped"] else {}
sp_refs = {m: [r for r in distinct[m] if "/live/stopapp@" in r] for m in MACHINES}
sp_pull_after = {m: [round(t - 0, 1) for t, r in pulls(m) if "/live/stopapp@" in r and last_update and t > last_update + RETENTION_WAIT] for m in MACHINES}
sp_present = {m: present("S4", m, "/live/stopapp") for m in MACHINES}
check("stopped_app_image_and_start", bool(sp_start.get("ready")) and not sp_stopped.get("pods"),
      stop_left_pods=sp_stopped.get("pods"), start_ready=sp_start.get("ready"), start_seconds=sp_start.get("seconds"),
      image_present_at_7_min=sp_present, pulled_by_daemon_before=sp_refs, pulled_again_after_7_min=sp_pull_after)

# self-test of the image comparison on machine m3 after a manual removal of its unused images (not the product)
if S["S6"]["m3"] and rep["S6"]["m3"]:
    r6 = rep["S6"]["m3"]
    print("INFO selftest (manual removal on m3 only; the product did not do it): unused ids at S4:", rep["S4"]["m3"]["unused_by_any_container"],
          "at S6:", r6["unused_by_any_container"], "operator image present:", present("S6", "m3", "/live/operator"))
    results["selftest_m3"] = {"unused_before": rep["S4"]["m3"]["unused_by_any_container"], "unused_after": r6["unused_by_any_container"],
                              "operator_present_after": present("S6", "m3", "/live/operator"),
                              "running_ids_unchanged": all(k in S["S6"]["m3"]["containers"] for k in running("S5", "m3"))}
    print("INFO selftest", json.dumps(results["selftest_m3"]))

with open(os.path.join(OUT, "results.json"), "w") as f:
    json.dump(results, f, indent=1, default=str)
print("RESULT", "ALL TRUE" if ok_all else "AT LEAST ONE FALSE")
sys.exit(0 if ok_all else 1)
