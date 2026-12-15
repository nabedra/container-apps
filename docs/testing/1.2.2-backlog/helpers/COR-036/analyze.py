#!/usr/bin/env python3
"""COR-036: judge the data ``run.py`` collected. Usage: analyze.py OUT_DIR [product|mutant]

Reads raw.json, docker-events-m*.jsonl and requests.jsonl from OUT_DIR; writes checks.json, pods-<phase>.tsv,
timeline-<phase>.tsv, ready-<phase>.tsv and requests.tsv there; prints one line per check. A check is
``required`` when a sentence of the record's pass criteria (or the specification) depends on it; the others are
reported beside them. Exit status 1 when a required check fails.
"""
import glob
import json
import os
import statistics
import sys

OUT = sys.argv[1]
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
RAW = json.load(open(os.path.join(OUT, "raw.json")))
CHECKS = []
LIFE = {"create", "start", "kill", "die", "stop", "destroy", "restart", "oom", "pause", "unpause"}


def check(name, ok, required=True, **data):
    CHECKS.append({"check": name, "ok": bool(ok), "required": required, "data": data})
    flag = "ok  " if ok else "FAIL"
    req = "" if required else " (beside the criteria)"
    print(f"CHECK {flag} {name}{req} {json.dumps(data, default=str)[:900]}", flush=True)


# ---- events ----------------------------------------------------------------------------------------------

EVENTS = []
for path in sorted(glob.glob(os.path.join(OUT, "docker-events-m*.jsonl"))):
    m = os.path.basename(path).split("-")[-1].split(".")[0]
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        act = e.get("Action", "")
        if act not in LIFE or "nca.alloc" not in a:
            continue
        EVENTS.append({"t": e["timeNano"] / 1e9, "machine": m, "action": act, "id": e["id"], "alloc": a["nca.alloc"],
                       "app": a["nca.alloc"].split("/")[0], "slot": int(a["nca.alloc"].split("/")[-1]),
                       "generation": int(a.get("nca.generation", -1)), "signal": a.get("signal"),
                       "exit": a.get("exitCode"), "name": a.get("name")})
EVENTS.sort(key=lambda e: e["t"])
PODEV = RAW.get("pod_events", [])
SAMPLES = RAW.get("samples", {})
SNAPS = RAW["snaps"]


def ev(cid=None, app=None, action=None, lo=None, hi=None):
    return [e for e in EVENTS if (cid is None or e["id"] == cid) and (app is None or e["app"] == app)
            and (action is None or e["action"] == action) and (lo is None or e["t"] >= lo) and (hi is None or e["t"] <= hi)]


def rows_of(snap, app, running_only=False):
    return [r for rs in snap["docker"].values() for r in rs
            if r["alloc"].startswith(app + "/") and (not running_only or r["state"] == "running")]


def all_ids(snap):
    return {r["id"] for rs in snap["docker"].values() for r in rs}


def status_of(snap, app):
    return snap["api"][app]["status"]


def window_samples(app, lo, hi):
    return [s for s in SAMPLES.get(app, []) if lo <= s["t0"] <= hi]


def gaps(samples):
    ts = [s["t0"] for s in samples]
    return [b - a for a, b in zip(ts, ts[1:])]


def down_slots(s, n):
    up = {p[0] for p in s["pods"] if p[3] == "ready" and p[4]}
    return [i for i in range(n) if i not in up]


# ---- tables ----------------------------------------------------------------------------------------------

def pods_table(phase, snaps_):
    lines = ["when\tapp\tslot\tmachine\tcontainer\tdocker_generation\tdocker_state\tdocker_started_at\tdocker_allocated_at\t"
             "api_pod_id\tapi_generation\tapi_machine\tapi_state\tapi_ready\tapi_created_at"]
    for when, snap in snaps_:
        pods = {(a, p["slot"], p["id"].rsplit(":", 1)[-1]): p for a, v in snap["api"].items() for p in v["pods"]}
        for m, rs in sorted(snap["docker"].items()):
            for r in sorted(rs, key=lambda r: r["alloc"]):
                app, slot = r["alloc"].split("/")[0], int(r["alloc"].split("/")[-1])
                p = pods.get((app, slot, r.get("allocated_at")))
                lines.append("\t".join(str(x) for x in [
                    when, app, slot, m, r["id"][:12], r["generation"], r["state"], r.get("started_at"), r.get("allocated_at"),
                    p["id"] if p else "-", p["generation"] if p else "-", ("m" + str(int(p["machine_id"]))) if p else "-",
                    p["state"] if p else "-", p["ready"] if p else "-", p["created_at"] if p else "-"]))
    open(os.path.join(OUT, f"pods-{phase}.tsv"), "w").write("\n".join(lines) + "\n")


def containers_timeline(ph, name, apps_):
    """Per slot of each app: the old and the new container, with their events relative to the first call."""
    t_call = min(c["t_call"] for c in ph["calls"].values())
    out = {}
    lines = ["app\tslot\tcontainer\trole\tmachine\tgeneration\tcreate\tstart\tkill(signal)\tdie(exit)\tdestroy\tfirst_ready_seen(t1)"]
    for app in apps_:
        g = ph["gen_before"][app]
        for slot in sorted({e["slot"] for e in EVENTS if e["app"] == app}):
            cids = []
            for e in EVENTS:
                if e["app"] == app and e["slot"] == slot and e["id"] not in cids and e["t"] <= ph["t_end"]:
                    cids.append(e["id"])
            for cid in cids:
                es = [e for e in EVENTS if e["id"] == cid and e["t"] <= ph["t_end"]]
                gen = es[0]["generation"]
                if gen not in (g, g + 1):
                    continue
                def first(a):
                    x = [e for e in es if e["action"] == a]
                    return x[0] if x else None
                def rel(e):
                    return "-" if e is None else f"{e['t'] - t_call:+.3f}"
                role = "old" if gen == g else "new"
                seen = "-"
                if role == "new":
                    for s in SAMPLES.get(app, []):
                        if any(p[0] == slot and p[1] == gen and p[3] == "ready" and p[4] for p in s["pods"]) and s["t0"] >= t_call:
                            seen = f"{s['t1'] - t_call:+.3f}"
                            break
                k, d = first("kill"), first("die")
                lines.append("\t".join([app, str(slot), cid[:12], role, es[0]["machine"], str(gen), rel(first("create")), rel(first("start")),
                                        rel(k) + (f"({k['signal']})" if k else ""), rel(d) + (f"({d['exit']})" if d else ""),
                                        rel(first("destroy")), seen]))
                out[(app, slot, cid)] = {"role": role, "gen": gen, "events": es}
    open(os.path.join(OUT, f"timeline-{name}.tsv"), "w").write("\n".join(lines) + "\n")
    return out


# ---- one restart phase -----------------------------------------------------------------------------------

def judge_restart(name, app, via_label, stateful=False, ready_floor=None):
    """The checks every restarted app gets. Returns the facts the next checks use."""
    ph = RAW["phases"][name]
    before, after = SNAPS[f"{name}-before"], SNAPS[f"{name}-after"]
    call = ph["calls"][app]
    g = ph["gen_before"][app]
    n = ph["desired"][app]
    t_call = call["t_call"]
    t_end = ph["t_end"]
    pre = f"{name}.{app}"
    main_case = name == "A"      # the record's own restart: web, phase A
    check(f"{pre}.deployment_action_restarted", call["action"] == "restarted" and call["kind"] == "app" and call["resource_id"] == app
          and call["app_id"] == app and call["changes"] == 0,
          action=call["action"], kind=call["kind"], resource_id=call["resource_id"], via=call["via"], changes=call["changes"],
          deployment_revision=call["revision"], deployment_state_after=call.get("deployment_state"))
    ids_b = {r["id"] for r in rows_of(before, app)}
    run_a = rows_of(after, app)
    ids_a_all = {r["id"] for r in run_a}
    allctr_after = all_ids(after)
    st_b, st_a = status_of(before, app), status_of(after, app)
    # one new generation: g -> g+1 in the status, in every sample of the window, in the labels of all containers
    gens_seen = sorted({s["generation"] for s in SAMPLES[app] if t_call - 10 <= s["t0"] <= t_end})
    pod_gens = sorted({p[1] for s in SAMPLES[app] if t_call - 10 <= s["t0"] <= t_end for p in s["pods"]})
    created = [e for e in ev(app=app, action="create", lo=t_call - 1, hi=t_end)]
    check(f"{pre}.exactly_one_new_generation",
          st_b["generation"] == g and st_a["generation"] == g + 1 and gens_seen == [g, g + 1] and pod_gens == [g, g + 1]
          and {e["generation"] for e in created} == {g + 1} and {p["generation"] for p in after["api"][app]["pods"]} == {g + 1},
          generation_before=st_b["generation"], generation_after=st_a["generation"], status_generations_in_window=gens_seen,
          pod_generations_in_window=pod_gens, created_container_generations=sorted({e["generation"] for e in created}))
    # the spec revision does not move
    revs = sorted({s["revision"] for s in SAMPLES[app] if t_call - 10 <= s["t0"] <= t_end})
    hist_b = [h["id"] for h in before["api"][app]["history"]]
    hist_a = [h["id"] for h in after["api"][app]["history"]]
    decl_same = before["api"][app]["declaration"] == after["api"][app]["declaration"]
    check(f"{pre}.spec_revision_unchanged",
          st_b["revision"] == st_a["revision"] and revs == [st_b["revision"]] and hist_b == hist_a and decl_same,
          field="AppStatus.revision (GET /v3/apps/{id}/status, key revision)", revision_before=st_b["revision"],
          revision_after=st_a["revision"], revisions_in_window=revs, history_ids_before=hist_b, history_ids_after=hist_a,
          stored_declaration_equal=decl_same, cluster_revision_before=before["cluster_revision"],
          cluster_revision_after=after["cluster_revision"], deployment_revision=call["revision"])
    # every pod got a new container, and no old container is left anywhere
    new_rows = [r for r in run_a if r["generation"] == g + 1]
    check(f"{pre}.new_containers_no_old_left",
          len(run_a) == n and len(new_rows) == n and len({r["id"] for r in new_rows}) == n and not (ids_b & allctr_after)
          and all(r["state"] == "running" for r in run_a),
          containers_before=sorted(i[:12] for i in ids_b), containers_after=sorted(i[:12] for i in ids_a_all),
          old_ids_still_listed_by_docker_ps_a=sorted(i[:12] for i in ids_b & allctr_after),
          machines_after={r["id"][:12]: r["machine"] for r in run_a})
    api_after = after["api"][app]["pods"]
    check(f"{pre}.api_pods_new",
          len(api_after) == n and all(p["generation"] == g + 1 and p["state"] == "ready" and p["ready"] for p in api_after)
          and not ({p["id"] for p in api_after} & {p["id"] for p in before["api"][app]["pods"]}),
          pods_before=[(p["id"], p["generation"]) for p in before["api"][app]["pods"]],
          pods_after=[(p["id"], p["generation"], p["state"]) for p in api_after])
    # time to complete
    done = ph["completed"]
    secs = ph["seconds_to_complete"]
    limit = 300 if stateful else 180
    check(f"{pre}.completes_within_{limit}s", done and secs is not None and secs <= limit, required=main_case,
          seconds=secs, last_failing_probe_at=(ph["t_prev_fail"] - t_call) if done else None, call_to_ack=call["t_ack"] - call["t_call"])
    # exactly one create (and one start, one destroy of the old) per slot; nothing after
    cr, st_ev, ds = {}, {}, {}
    for e in EVENTS:
        if e["app"] != app or not (t_call - 1 <= e["t"] <= t_end):
            continue
        if e["action"] == "create":
            cr.setdefault(e["slot"], []).append(e["id"][:12])
        elif e["action"] == "start":
            st_ev.setdefault(e["slot"], []).append(e["id"][:12])
        elif e["action"] == "destroy":
            ds.setdefault(e["slot"], []).append(e["id"][:12])
    extra = [e for e in ev(app=app, lo=t_call - 1, hi=t_end) if e["action"] in ("restart", "oom")]
    new_dies = [e for e in ev(app=app, action="die", lo=t_call - 1, hi=t_end) if e["generation"] == g + 1]
    check(f"{pre}.one_create_per_slot",
          sorted(cr) == list(range(n)) and all(len(v) == 1 for v in cr.values()) and sorted(st_ev) == list(range(n))
          and all(len(v) == 1 for v in st_ev.values()) and not extra and not new_dies,
          creates=cr, starts=st_ev, destroys=ds, restart_or_oom_events=len(extra), new_container_deaths=len(new_dies),
          window_seconds=round(t_end - t_call + 1, 1), tail_after_completion_seconds=round(t_end - (ph["t_complete"] or t_end), 1))
    # the old containers: SIGTERM, then the process exits within 2 s
    old_stops = []
    for cid in ids_b:
        k = [e for e in ev(cid=cid, action="kill", lo=t_call - 1, hi=t_end)]
        d = [e for e in ev(cid=cid, action="die", lo=t_call - 1, hi=t_end)]
        old_stops.append({"container": cid[:12], "signals": [e["signal"] for e in k],
                          "kill_to_die": (d[0]["t"] - k[0]["t"]) if k and d else None, "exit": d[0]["exit"] if d else None})
    check(f"{pre}.sigterm_exit_within_2s",
          len(old_stops) == n and all(o["kill_to_die"] is not None and o["kill_to_die"] <= 2.0 and o["signals"] == ["15"] for o in old_stops),
          required=main_case, old_containers=old_stops)
    # surge, then retire (stateless): a new container starts before its predecessor of the slot dies
    surge = {}
    for slot in range(n):
        olds = [e for e in ev(app=app, action="die", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g]
        news = [e for e in ev(app=app, action="start", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g + 1]
        if olds and news:
            surge[slot] = round(olds[0]["t"] - news[0]["t"], 3)  # positive: the old one died after the new one started
    if not stateful:
        check(f"{pre}.surge_then_retire", len(surge) == n and all(v > 0 for v in surge.values()), required=main_case,
              old_die_minus_new_start_seconds=surge)
    # running containers of the app over the window, from the events
    running = {}
    for e in EVENTS:
        if e["app"] != app:
            continue
        if e["action"] == "start":
            running[e["id"]] = [e["t"], None]
        elif e["action"] == "die" and e["id"] in running:
            running[e["id"]][1] = e["t"]
    pts = sorted([(v[0], 1) for v in running.values() if t_call - 1 <= v[0] <= t_end] + [(v[1], -1) for v in running.values() if v[1] and t_call - 1 <= v[1] <= t_end])
    cur = sum(1 for v in running.values() if v[0] < t_call - 1 and (v[1] is None or v[1] >= t_call - 1))
    peak, low = cur, cur
    for _, d in pts:
        cur += d
        peak, low = max(peak, cur), min(low, cur)
    check(f"{pre}.running_containers_from_docker_events", True, required=False, at_start=sum(1 for v in running.values() if v[0] < t_call - 1 and (v[1] is None or v[1] >= t_call - 1)),
          peak=peak, lowest=low)
    # ready count sampled every ~0.2 s from 10 s before the call until 10 s after the end
    t_complete = ph["t_complete"] or t_end
    lo, hi = t_call - 10, t_complete + 10
    ws = window_samples(app, lo, hi)
    gp = gaps(ws)
    pods_ready = [sum(1 for p in s["pods"] if p[3] == "ready" and p[4]) for s in ws]
    status_ready = [s["ready"] for s in ws]
    floor = ready_floor if ready_floor is not None else n
    errs = [e for e in RAW["sample_errors"].get(app, []) if lo <= e[0] <= hi]
    open(os.path.join(OUT, f"ready-{name}-{app}.tsv"), "w").write("t_rel_call\tt1_rel\tstatus.ready_pods\tpods_ready\tgeneration\tpods(slot:gen:state)\n" + "\n".join(
        f"{s['t0'] - t_call:+.3f}\t{s['t1'] - t_call:+.3f}\t{s['ready']}\t{pr}\t{s['generation']}\t" + " ".join(f"{p[0]}:{p[1]}:{p[3]}{'' if p[4] else '!'}" for p in sorted(s["pods"]))
        for s, pr in zip(ws, pods_ready)) + "\n")
    before_n = sum(1 for s in ws if s["t0"] < t_call)
    check(f"{pre}.sampling_interval", len(ws) > 10 and before_n > 0 and max(gp) <= 1.0, required=main_case,
          samples=len(ws), samples_before_the_call=before_n, window_start_rel_call=-10, window_end_rel_call=round(hi - t_call, 1),
          max_gap_s=round(max(gp), 3), median_gap_s=round(statistics.median(gp), 3), gaps_over_1s=sum(1 for x in gp if x > 1.0), read_errors=len(errs))
    if app == "web" and "web@m1" in SAMPLES:
        # the same reads through m1 and m4 as well: the union of the three endpoints' samples
        un = sorted((x for k in ("web", "web@m1", "web@m4") for x in window_samples(k, lo, hi)), key=lambda x: x["t0"])
        ug = gaps(un)
        per_ep = {k: (round(max(gaps(window_samples(k, lo, hi))), 3), len(window_samples(k, lo, hi))) for k in ("web", "web@m1", "web@m4")}
        check(f"{pre}.sampling_interval_three_endpoints", len(un) > 10 and max(ug) <= 1.0 and min(x["ready"] for x in un) >= floor, required=False,
              samples=len(un), max_gap_s=round(max(ug), 3), gaps_over_1s=sum(1 for x in ug if x > 1.0), min_status_ready_pods=min(x["ready"] for x in un),
              max_gap_and_samples_per_endpoint=per_ep)
    if not stateful:
        check(f"{pre}.ready_count_never_below_{floor}", bool(ws) and min(status_ready) >= floor and min(pods_ready) >= floor, required=(app == "web"),
              min_status_ready_pods=min(status_ready), min_api_ready_pods=min(pods_ready), max_status_ready_pods=max(status_ready),
              samples=len(ws), samples_below=sum(1 for x in status_ready if x < floor),
              first_below_rel_call=next((round(s["t0"] - t_call, 3) for s in ws if s["ready"] < floor), None))
    else:
        down = [len(down_slots(s, n)) for s in ws]
        check(f"{pre}.ready_count_report", True, required=False, min_status_ready_pods=min(status_ready), min_api_ready_pods=min(pods_ready),
              max_slots_down_at_once=max(down))
    return {"g": g, "n": n, "ids_before": ids_b, "ids_after": ids_a_all, "t_call": t_call, "t_end": t_end, "ph": ph}


def requests_report(name, lo, hi, label):
    rows = []
    for line in open(os.path.join(OUT, "requests.jsonl")):
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    sel = [r for r in rows if lo <= r["t"] <= hi]
    bad = [r for r in sel if not r["ok"]]
    first = [r for r in sel if not r["first_ok"]]
    out = {"window": label, "requests": len(sel), "failed": len(bad), "first_attempt_failed": len(first),
           "max_seconds": round(max((r.get("dt", 0) for r in sel), default=0), 3),
           "errors": sorted({(r["err"] or "")[:60] for r in bad})[:5]}
    check(f"{name}.requests_{label}", True, required=False, **out)
    return out


# ---- the run ---------------------------------------------------------------------------------------------

def main():
    env = RAW["env"]
    print(f"MODE {MODE}; uptime at start: {env['uptime_start']}; at end: {env.get('uptime_end')}")
    if RAW.get("notes"):
        print("NOTES", json.dumps(RAW["notes"]))
    phases = RAW["phases"]
    for need in ("A", "B", "C"):
        if need not in phases or f"{need}-after" not in SNAPS:
            check(f"phase {need} ran", False, notes=RAW["notes"])
    if "A" in phases and "A-after" in SNAPS:
        s0 = SNAPS["A-before"]
        web_rows = rows_of(s0, "web", True)
        web_pods = s0["api"]["web"]["pods"]
        decl = s0["api"]["web"]["declaration"]
        db_pods = s0["api"]["db"]["pods"]
        check("baseline.web_three_pods_on_three_machines",
              len(web_pods) == 3 and len({p["machine_id"] for p in web_pods}) == 3 and len(web_rows) == 3
              and all(p["state"] == "ready" and p["ready"] for p in web_pods),
              machines={p["slot"]: "m" + str(int(p["machine_id"])) for p in web_pods}, generation=status_of(s0, "web")["generation"],
              declaration_scale=decl.get("scale"), declaration_health=decl.get("health"), declaration_image=decl.get("image"),
              pod_images=sorted({p["image"] for p in web_pods}), container_images=sorted({r["image"] for r in web_rows}))
        check("baseline.db_one_pod_ready", len(db_pods) == 1 and db_pods[0]["state"] == "ready" and db_pods[0]["ready"]
              and status_of(s0, "db")["desired_pods"] == 1, db_machine="m" + str(int(db_pods[0]["machine_id"])), generation=status_of(s0, "db")["generation"])
        img = RAW["env"]["image"]
        check("baseline.image_by_digest", "@sha256:" in decl.get("image", "") and decl.get("image") == img
              and all(p["image"] == img for p in web_pods), required=True, image=decl.get("image"))
        check("baseline.health_path", decl.get("health") == "/health", required=True, health=decl.get("health"))
        pods_table("A", [("before", s0), ("after", SNAPS["A-after"])])
        tl_a = containers_timeline(phases["A"], "A", ["web"])
        fa = judge_restart("A", "web", "sdk")
        # other apps untouched
        t_call, t_end = fa["t_call"], fa["ph"]["t_end"]
        untouched = {}
        for app in ("db", "cli", "kv"):
            b = {r["id"]: r for r in rows_of(SNAPS["A-before"], app)}
            a = {r["id"]: r for r in rows_of(SNAPS["A-after"], app)}
            evs = ev(app=app, lo=t_call - 1, hi=t_end)
            untouched[app] = {"same_ids": sorted(b) == sorted(a), "events_in_window": len(evs),
                              "started_at_same": all(a[i].get("started_at") == b[i].get("started_at") for i in b if i in a),
                              "generation": [status_of(SNAPS["A-before"], app)["generation"], status_of(SNAPS["A-after"], app)["generation"]],
                              "ids": sorted(i[:12] for i in b)}
        check("A.other_apps_untouched", all(v["same_ids"] and v["events_in_window"] == 0 and v["started_at_same"] and v["generation"][0] == v["generation"][1]
                                           for v in untouched.values()), **untouched)
        t_complete = phases["A"]["t_complete"] or t_end
        requests_report("A", t_call - 10, t_call, "before_the_call_10s")
        requests_report("A", t_call, t_complete + 10, "during_restart_plus_10s")
        requests_report("A", t_call - 10, t_complete + 10, "whole_sampling_window")
    if "B" in phases and "B-after" in SNAPS:
        pods_table("B", [("before", SNAPS["B-before"]), ("after", SNAPS["B-after"])])
        containers_timeline(phases["B"], "B", ["web", "db"])
        fw = judge_restart("B", "web", "sdk")
        fd = judge_restart("B", "db", "cli", ready_floor=1)
        t_call, t_end = min(fw["t_call"], fd["t_call"]), phases["B"]["t_end"]
        check("B.both_moved_one_generation_and_every_id_changed",
              status_of(SNAPS["B-after"], "web")["generation"] == fw["g"] + 1 and status_of(SNAPS["B-after"], "db")["generation"] == fd["g"] + 1
              and not (fw["ids_before"] & all_ids(SNAPS["B-after"])) and not (fd["ids_before"] & all_ids(SNAPS["B-after"]))
              and len(fw["ids_after"]) == 3 and len(fd["ids_after"]) == 1
              and not (fw["ids_before"] & fw["ids_after"]) and not (fd["ids_before"] & fd["ids_after"]),
              web_generation=[fw["g"], fw["g"] + 1], db_generation=[fd["g"], fd["g"] + 1],
              web_ids_before=sorted(i[:12] for i in fw["ids_before"]), web_ids_after=sorted(i[:12] for i in fw["ids_after"]),
              db_id_before=sorted(i[:12] for i in fd["ids_before"]), db_id_after=sorted(i[:12] for i in fd["ids_after"]),
              db_call_via=phases["B"]["calls"]["db"]["via"], db_action=phases["B"]["calls"]["db"]["action"])
        untouched = {}
        for app in ("cli", "kv"):
            b = {r["id"]: r for r in rows_of(SNAPS["B-before"], app)}
            a = {r["id"]: r for r in rows_of(SNAPS["B-after"], app)}
            untouched[app] = {"same_ids": sorted(b) == sorted(a), "events_in_window": len(ev(app=app, lo=t_call - 1, hi=t_end))}
        check("B.other_apps_untouched", all(v["same_ids"] and v["events_in_window"] == 0 for v in untouched.values()), **untouched)
        requests_report("B", t_call - 10, (phases["B"]["t_complete"] or t_end) + 10, "whole_sampling_window")
    if "C" in phases and "C-after" in SNAPS:
        judge_c()
    # the whole run: web and db over all three phases
    if "final" in SNAPS and "A-before" in SNAPS:
        f, a0 = SNAPS["final"], SNAPS["A-before"]
        check("whole_run.generations", [status_of(a0, x)["generation"] for x in ("web", "db", "kv")] == [1, 1, 1] and
              [status_of(f, x)["generation"] for x in ("web", "db", "kv")] == [3, 2, 2] if all(f"{p}-after" in SNAPS for p in "ABC") else False,
              required=False, start=[status_of(a0, x)["generation"] for x in ("web", "db", "kv")], end=[status_of(f, x)["generation"] for x in ("web", "db", "kv")])
        if "requests.jsonl" in os.listdir(OUT):
            ts = [phases[p]["t_end"] for p in phases]
            requests_report("whole_run", RAW["t_idle"], max(ts), "from_idle_to_end")
    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1, default=str)
    bad = [c for c in CHECKS if c["required"] and not c["ok"]]
    print(f"SUMMARY mode={MODE}: {len(CHECKS)} checks, {sum(1 for c in CHECKS if c['required'])} required, {len(bad)} required failing: "
          + ", ".join(c["check"] for c in bad))
    return 1 if bad else 0


def judge_c():
    name, app = "C", "kv"
    ph = RAW["phases"][name]
    f = judge_restart(name, app, "sdk", stateful=True)
    g, n, t_call, t_end = f["g"], f["n"], f["t_call"], f["ph"]["t_end"]
    pods_table("C", [("before", SNAPS["C-before"]), ("after", SNAPS["C-after"])])
    containers_timeline(ph, "C", ["kv"])
    # stop then start, per slot: the old container is dead before the new one is created and started
    per = {}
    for slot in range(n):
        old_die = [e for e in ev(app=app, action="die", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g]
        old_kill = [e for e in ev(app=app, action="kill", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g]
        new_create = [e for e in ev(app=app, action="create", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g + 1]
        new_start = [e for e in ev(app=app, action="start", lo=t_call - 1, hi=t_end) if e["slot"] == slot and e["generation"] == g + 1]
        per[slot] = {"old_kill": old_kill[0]["t"] if old_kill else None, "old_die": old_die[0]["t"] if old_die else None,
                     "new_create": new_create[0]["t"] if new_create else None, "new_start": new_start[0]["t"] if new_start else None,
                     "machine_old": old_die[0]["machine"] if old_die else None, "machine_new": new_start[0]["machine"] if new_start else None}
    complete = all(v["old_die"] and v["new_start"] and v["old_kill"] for v in per.values())
    check("C.kv.stop_then_start_per_slot", complete and all(v["old_die"] < v["new_create"] and v["old_die"] < v["new_start"] for v in per.values()),
          die_to_create_seconds={s: round(v["new_create"] - v["old_die"], 3) for s, v in per.items() if v["old_die"] and v["new_create"]},
          machines={s: (v["machine_old"], v["machine_new"]) for s, v in per.items()})
    order = sorted(per, key=lambda s: per[s]["old_kill"] or 0)
    first, second = order[0], order[1]
    # slot n+1 is stopped only after slot n is ready again: pod.ready event (leader clock) of the first slot's new pod,
    # the API samples, and the number of slots down at once
    pod_ids = {p["slot"]: p["id"] for p in SNAPS["C-after"]["api"][app]["pods"]}
    ready_ev = [e for e in PODEV if e["type"] == "pod.ready" and e["app_id"] == app and (e["data"] or {}).get("pod_id") == pod_ids.get(first)
                and (e["data"] or {}).get("generation") == g + 1]
    stopped_ev = [e for e in PODEV if e["type"] in ("pod.draining", "pod.stopped") and e["app_id"] == app]
    seen = next((s for s in SAMPLES[app] if s["t0"] >= t_call and any(p[0] == first and p[1] == g + 1 and p[3] == "ready" and p[4] for p in s["pods"])), None)
    ws = window_samples(app, t_call - 1, t_end)
    down = [down_slots(s, n) for s in ws]
    both = sum(1 for d in down if len(d) >= 2)
    second_down_first = next((s["t0"] for s, d in zip(ws, down) if second in d), None)
    first_down_last = None
    for s, d in zip(ws, down):
        if first in d:
            first_down_last = s["t1"]
    k2 = per[second]["old_kill"]
    check("C.kv.next_slot_stopped_only_after_previous_ready",
          k2 is not None and seen is not None and both == 0 and (k2 > ready_ev[0]["ts"] if ready_ev else k2 > seen["t0"]),
          required=True, order=[first, second], ready_evidence="pod.ready event" if ready_ev else "API sample only", first_slot_pod_ready_event_to_second_kill_seconds=(round(k2 - ready_ev[0]["ts"], 3) if ready_ev and k2 else None),
          first_slot_first_seen_ready_sample_t1_to_second_kill=(round(k2 - seen["t1"], 3) if seen and k2 else None),
          samples_with_both_slots_down=both, samples=len(ws),
          first_slot_back_up_seen_rel_call=round(seen["t1"] - t_call, 3) if seen else None,
          second_slot_first_down_sample_rel_call=round(second_down_first - t_call, 3) if second_down_first else None,
          second_kill_rel_call=round(k2 - t_call, 3) if k2 else None, first_slot_last_down_sample_t1_rel_call=round(first_down_last - t_call, 3) if first_down_last else None,
          pod_ready_event_ts_rel_call=round(ready_ev[0]["ts"] - t_call, 3) if ready_ev else None)
    # the data stays
    b, a = SNAPS["C-before"]["kv_data"], SNAPS["C-after"]["kv_data"]
    data = {}
    okd = sorted(b) == sorted(a) == [f"kv/main/{i}" for i in range(n)]
    for k in b:
        tb, ta = b[k]["text"].split("\n"), a.get(k, {"text": ""})["text"].split("\n")
        # lines: marker, blob sha256, boot count, boot lines...
        data[k] = {"marker_same": tb[0] == ta[0], "blob_same": tb[1] == ta[1], "boots_before": tb[2], "boots_after": ta[2] if len(ta) > 2 else None,
                   "first_boot_line_kept": len(ta) > 3 and tb[3] == ta[3], "container_changed": b[k]["container"] != a.get(k, {}).get("container")}
        okd = okd and data[k]["marker_same"] and data[k]["blob_same"] and data[k]["boots_before"] == "1" and data[k]["boots_after"] == "2" \
            and data[k]["first_boot_line_kept"] and data[k]["container_changed"]
    check("C.kv.data_stays", okd, **data)
    check("C.kv.same_machines", all(v["machine_old"] == v["machine_new"] for v in per.values()), required=False,
          machines={s: (v["machine_old"], v["machine_new"]) for s, v in per.items()})


if __name__ == "__main__":
    sys.exit(main())
