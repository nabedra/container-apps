#!/usr/bin/env python3
"""Numbers of a REC-015 run for the note: python3 summary.py OUTDIR [OUTDIR ...]  (reads results.json and rounds/*/*)."""
import gzip
import json
import os
import sys


def view_attrs(path, member_id, voters):
    with gzip.open(path, "rt") as f:
        d = json.load(f)
    body = json.loads(d["body"])
    leader = (body.get("extra") or {}).get("leader") or {}
    return {"machine_is_member": body.get("machine") == member_id, "cursor_column_equals_body": d["cursor"] == body.get("cursor"),
            "leader_is_voter": leader.get("addr") in voters or f"{leader.get('addr')}" in voters,
            "voters_listed": sorted((body.get("extra") or {}).get("voters", [])) == sorted(voters), "leader": leader.get("id")}


def main(dirs):
    voters = ["172.31.240.11:7400", "172.31.240.12:7400", "172.31.240.13:7400"]
    rounds = {"a": [], "b": []}
    kinds = {}
    for out in dirs:
        results = json.load(open(os.path.join(out, "results.json")))
        for r in results:
            kinds.setdefault(r["check"].split(":")[0] + (" " + r["check"].split(":")[1].split()[0] if r["check"].startswith(("CACHE", "FOLLOW")) else ""), []).append(r["ok"])
        for seed in sorted({r["seed"] for r in results}):
            rd = json.load(open(os.path.join(out, "rounds", f"seed{seed:03d}", "round.json")))
            mode = rd["plan"]["mode"]
            checks = [r for r in results if r["seed"] == seed]
            rounds[mode].append((out, seed, rd, checks))
    for mode in "ab":
        rs = rounds[mode]
        if not rs:
            continue
        print(f"kind ({mode}): {len(rs)} rounds, seeds {sorted(s for _, s, _, _ in rs)}")
        print("  members:", {m: sum(1 for _, _, rd, _ in rs if rd['plan']['member'] == m) for m in ('m4', 'm5')},
              " reboot by docker restart:", sum(1 for _, _, rd, _ in rs if not rd["split"]), " stop/change/start:", sum(1 for _, _, rd, _ in rs if rd["split"]))
        pods = [sum(a["scale"] for a in rd["plan"]["apps"]) for _, _, rd, _ in rs]
        print("  pods before the reboot: min", min(pods), "max", max(pods))
        kd = {}
        for _, _, rd, _ in rs:
            for a in rd["plan"]["apps"]:
                kd[a["kind"]] = kd.get(a["kind"], 0) + 1
        print("  app kinds in the base apps:", kd, " releases:", {k: sum(1 for _, _, rd, _ in rs if rd["plan"]["release"] == k) for k in (None, "scale_down", "remove_app")},
              " adds:", {k: sum(1 for _, _, rd, _ in rs if rd["plan"]["add"] == k) for k in (None, "scale_up", "new_app")})
        worst = []
        for out, seed, rd, checks in rs:
            c = next(x for x in checks if x["check"].startswith("CACHE"))
            worst.append((c.get("worst_s", c.get("worst_kept_s")), seed))
        print("  worst Ready offset from the daemon's start per round: max", max(worst), " sorted", sorted(w for w, _ in worst))
        for name in ("PRE", "STOPPED", "CUT", "CACHE", "VIEW", "FOLLOW"):
            xs = [x["ok"] for _, _, _, cs in rs for x in cs if x["check"].startswith(name)]
            if xs:
                print(f"  {name}: {sum(xs)} true of {len(xs)}")
        loads = [float(rd["load_start"][0]) for _, _, rd, _ in rs]
        print("  load average (1 min) at the start of a round: min", min(loads), "max", max(loads))
        if mode == "b":
            held = [next(x for x in cs if x["check"].startswith("CUT"))["held_s"] for _, _, _, cs in rs]
            print("  cut held from the daemon's start to the lift (s): min", min(held), "max", max(held))
            pr = [max(next(x for x in cs if x["check"].startswith("CACHE"))["daemon_pending_reports_ready_s"].values() or [0]) for _, _, _, cs in rs]
            print("  the daemon's own Ready report of the last instance (s after its start): sorted", sorted(pr))
            cuts = [next(x for x in cs if x["check"].startswith("CUT")) for _, _, _, cs in rs]
            # The CUT check as written in the expectation, from the values saved in its own line (the first run of run.py
            # required the view age to grow by more than 20 s between two probes 13 s apart, which cannot hold).
            ok2 = [all(rc == 28 for p in c["curl"].values() for rc in p.values()) and min(c["drop_end"].values()) > 0 and c["stamps_order"]
                   and (c["cut_applied_before_daemon_s"] or 0) > 0 and c["view_cursor"]["p20"] == c["view_cursor"]["pend"] == c["stored_cursor"]
                   and c["view_age_ms"]["pend"] > c["view_age_ms"]["p20"] for c in cuts]
            print(f"  CUT as written in the expectation, recomputed from the saved values: {sum(ok2)} true of {len(ok2)}; curl exit 28 in {sum(1 for c in cuts for p in c['curl'].values() for rc in p.values() if rc == 28)} of {sum(1 for c in cuts for p in c['curl'].values() for rc in p.values())} probes; "
                  f"smallest DROP counter {min(min(c['drop_end'].values()) for c in cuts)}; cut applied before the daemon's start by {min(c['cut_applied_before_daemon_s'] for c in cuts)} to {max(c['cut_applied_before_daemon_s'] for c in cuts)} s")
            att = []
            for out, seed, rd, cs in rs:
                att.append(view_attrs(os.path.join(out, "rounds", f"seed{seed:03d}", "view-pre.json.gz"), "%016d" % int(rd["plan"]["member"][1:]), voters))
            print("  stored view read before the reboot:", {k: sum(1 for a in att if a[k]) for k in ("machine_is_member", "cursor_column_equals_body", "leader_is_voter", "voters_listed")}, "of", len(att))
        else:
            ends = [next(x for x in cs if x["check"].startswith("FOLLOW: released instances"))["end_state_reached_s"] for _, _, _, cs in rs]
            print("  end state (API ready, one container each) reached after the daemon's start (s): max", max(ends), " sorted", sorted(ends))
            rel = []
            for _, seed, rd, cs in rs:
                c = next(x for x in cs if x["check"].startswith("CACHE"))
                rel += c.get("released_started_from_cache_after_boot", [])
            print("  released instances started from the cache after the boot (a):", rel)


if __name__ == "__main__":
    main(sys.argv[1:])
