#!/usr/bin/env python3
"""Judge FT-001 rounds from the files check.py wrote to OUT (samples-<m>.log, events-<m>.jsonl, state.json and
rounds/<id>/{round.json,trigger.out,probe.log,watch.log,burst.json}; each may be gzipped).

  analyze.py OUT            judges every round that is not a negative control; exit 1 if a check fails
  analyze.py OUT --control  judges only the control rounds; the check is expected to fail (exit 1)

One CHECK line per round and criterion, then a table. The same script judges the product and the control."""

import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ft  # noqa: E402

OUT = sys.argv[1]
CONTROL = "--control" in sys.argv
HOLD = ft.HOLD
BAD_ACTIONS = {"create", "start", "die", "stop", "kill", "destroy", "restart", "oom", "pause", "unpause", "rename", "update"}
fails = []


def check(rid, name, ok, **data):
    if not ok:
        fails.append((rid, name))
    print("CHECK " + json.dumps({"round": rid, "check": name, "ok": bool(ok), **data}, sort_keys=True, default=str), flush=True)


def read(path):
    with ft.opened(path) as f:
        return f.read()


def load_json(path):
    return json.loads(read(path))


def load_events(m):
    ev = []
    with ft.opened(os.path.join(OUT, f"events-{m}.jsonl")) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ev.append(e)
    return ev


def parse_probe(path, t0, t1):
    """Pod probes in [t0, t1): {tick: {url: code}}."""
    ticks = collections.OrderedDict()
    with ft.opened(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 5 and p[0] == "T":
                if t0 <= float(p[1]) < t1:
                    ticks.setdefault(p[1], {})[p[2]] = p[3]
    return ticks


def parse_proxy(path, t0, t1):
    out = {}
    with ft.opened(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 5 and p[0] == "P":
                ts = float(p[1])
                if t0 <= ts < t1:
                    out[p[1]] = p[3]
    return out


def parse_watch(path):
    rows = []
    with ft.opened(path) as f:
        for line in f:
            p = line.split()
            if p and p[0] == "D":
                d = dict(x.split("=", 1) for x in p[2:] if "=" in x)
                d["ts"] = float(p[1])
                rows.append(d)
    return rows


def main():
    state = load_json(os.path.join(OUT, "state.json"))
    rounds = []
    rdir = os.path.join(OUT, "rounds")
    for rid in sorted(os.listdir(rdir)):
        p = os.path.join(rdir, rid)
        if not os.path.exists(os.path.join(p, "round.json")) and not os.path.exists(os.path.join(p, "round.json.gz")):
            continue
        rec = load_json(os.path.join(p, "round.json"))
        if bool(rec.get("control")) != CONTROL or rec.get("dry"):
            continue
        rec["dir"] = p
        rounds.append(rec)
    machines = sorted({r["machine"] for r in rounds})
    samples, footers, events = {}, {}, {}
    for m in machines:
        samples[m], footers[m] = ft.load_samples(os.path.join(OUT, f"samples-{m}.log"))
        events[m] = load_events(m)
    stamps = {m: sorted(samples[m], key=float) for m in machines}
    table = []
    for rec in sorted(rounds, key=lambda r: r.get("t_kill", 0)):
        rid, m = rec["id"], rec["machine"]
        if not rec.get("t_kill") or not rec.get("pre"):
            check(rid, "the round ran to the kill", False, error=rec.get("error"))
            continue
        tk = rec["t_kill"]
        t_end = tk + HOLD
        pre = rec["pre"]
        # ---- immediately before the kill
        pods = [c for c in pre["containers"] if c["alloc"].startswith(ft.WATCHED_APPS)]
        proxies = [c for c in pre["containers"] if c["op"] in ft.PROXY_OPS]
        pr_before = {}
        if rec.get("has_proxy"):
            pr_before = parse_proxy(os.path.join(rec["dir"], "probe.log"), tk - 6, tk)
        last3 = [pr_before[k] for k in sorted(pr_before, key=float)[-3:]]
        check(rid, "at least 3 ready watched pods on the machine and a route answering through it immediately before the kill",
              len(pods) >= 3 and pre["api_ready_here"]["total"] >= 3 and (not rec.get("has_proxy") or (rec["route_precheck"] == ["200"] * 3 and last3 == ["200"] * 3 and len(last3) == 3)),
              watched_pods_docker=len(pods), api_ready=pre["api_ready_here"], proxy_containers=len(proxies), has_ingress_proxy=rec.get("has_proxy"),
              route_precheck=rec.get("route_precheck"), proxy_probe_last3_before_kill=last3,
              precondition_seconds_before_kill=round(tk - pre["at"], 1))
        # ---- how the daemon was held and whether it was gone for the whole window
        watch = parse_watch(os.path.join(rec["dir"], "watch.log"))
        inwin = [w for w in watch if tk + 1.2 <= w["ts"] <= t_end]
        gaps = [b["ts"] - a["ts"] for a, b in zip(inwin, inwin[1:])]
        bad = [w for w in inwin if w["nca_procs"] != "0" or w["daemon_cmd"] != "0" or w["listen7400"] != "0" or w["sock"] != "0" or w["MainPID"] != "0" or w["ActiveState"] == "active"]
        first_down = next((w["ts"] - tk for w in watch if w["ts"] >= tk and w["MainPID"] == "0"), None)
        check(rid, "the daemon process is gone for the whole window (no process, listener or socket; systemd did not restart it)",
              len(inwin) >= 110 and not bad and max(gaps, default=99) <= 3.0 and "Restart=no" in rec["dropin_show"] and "MainPID=0" in rec["unit_at_end"] and not rec["procs_at_end"].strip()
              and "NRestarts=0" in rec["unit_at_end"],
              watch_lines=len(inwin), lines_with_a_daemon=len(bad), max_gap_s=round(max(gaps, default=0), 2), first_line_without_daemon_s_after_kill=round(first_down, 2) if first_down is not None else None,
              restart_policy_during_hold=rec["dropin_show"].split("\n")[0], unit_at_end=rec["unit_at_end"].replace("\n", " "),
              cli_refused=('"code":"unavailable"' in rec["cli_after_kill"] and '"code":"unavailable"' in rec["cli_before_end"]),
              cli_after_kill=rec["cli_after_kill"].strip()[:110],
              kill=rec["trigger"]["kill"])
        # ---- containers: ids, start times, restart counts, states and addresses in every sample of the window
        ref = {c["id"]: c for c in pre["containers"]}
        sts = [s for s in stamps[m] if tk <= float(s) <= t_end]
        viol = []
        for s in sts:
            byid = {r["id"]: r for r in samples[m][s]}
            for cid, c in ref.items():
                r = byid.get(cid)
                nm = c["alloc"] if c["alloc"] != "-" else c["op"]
                if r is None:
                    viol.append((s, nm, "missing"))
                elif r["state"] != "running":
                    viol.append((s, nm, f"state {r['state']}"))
                elif r["started_at"] != c["started_at"]:
                    viol.append((s, nm, "started_at changed"))
                elif str(r["restart_count"]) != str(c["restart_count"]):
                    viol.append((s, nm, "restart_count changed"))
                elif r["ip"] != c["ip"]:
                    viol.append((s, nm, "address changed"))
            extra = [r for r in samples[m][s] if ft.is_watched(r) and r["id"] not in ref]
            for r in extra:
                viol.append((s, r["alloc"] if r["alloc"] != "-" else r["op"], "extra watched container"))
        sgaps = [float(b) - float(a) for a, b in zip(sts, sts[1:])]
        check(rid, "every watched container: same id, StartedAt, RestartCount, state running and address in every 1 s sample of the window",
              len(sts) >= 110 and not viol and max(sgaps, default=99) <= 4.0,
              samples_in_window=len(sts), max_sample_gap_s=round(max(sgaps, default=0), 2), watched_containers=len(ref), pods=len(pods), proxy=len(proxies),
              violating_rows=len(viol), distinct_containers_violating=len({v[1] for v in viol}), first_violations=viol[:4],
              observations=len(sts) * len(ref))
        # ---- Docker events for watched ids
        ids = set(ref)
        w_ev = [e for e in events[m] if e.get("Action") in BAD_ACTIONS and (e.get("id") or e.get("Actor", {}).get("ID")) in ids and tk - 1 <= e.get("timeNano", 0) / 1e9 <= t_end]
        all_ev = [e for e in events[m] if tk <= e.get("timeNano", 0) / 1e9 <= t_end]
        check(rid, "Docker events: zero die, stop, kill, start, create (or any other change) events for watched containers in the window",
              not w_ev, watched_events=len(w_ev), by_action=dict(collections.Counter(e["Action"] for e in w_ev)),
              events_of_the_machine_in_window=len(all_ev), by_action_all=dict(collections.Counter(e["Action"] for e in all_ev)))
        # ---- probes
        ticks = parse_probe(os.path.join(rec["dir"], "probe.log"), tk, t_end)
        proxy = parse_proxy(os.path.join(rec["dir"], "probe.log"), tk, t_end)
        per_target = collections.defaultdict(lambda: [0, 0])
        for tk_, row in ticks.items():
            for tg, code in row.items():
                per_target[tg][0] += 1
                per_target[tg][1] += code == "200"
        ntarget = len(rec["targets"])
        full = sum(1 for row in ticks.values() if len(row) == ntarget)
        all_ok = all(n == ok for n, ok in per_target.values()) and full == len(ticks)
        px = collections.Counter(proxy.values())
        probes_ok = len(ticks) >= 115 and all_ok and len(per_target) == ntarget
        if rec.get("has_proxy"):
            probes_ok = probes_ok and len(proxy) >= 115 and px.get("200", 0) == len(proxy)
        check(rid, "HTTP probe into each watched container every 1 s (from the machine, by pod address) answers 100 %, and a request through the ingress proxy every second gets an answer",
              probes_ok, ticks=len(ticks), expected_ticks=int(HOLD), targets=ntarget, probes=sum(n for n, _ in per_target.values()),
              answered_200=sum(o for _, o in per_target.values()), ticks_with_every_target=full,
              proxy_requests=len(proxy), proxy_codes=dict(px), has_ingress_proxy=rec.get("has_proxy"))
        # ---- did the kill land in its activity
        trig = ft.parse_trigger(read(os.path.join(rec["dir"], "trigger.out")))
        burst = None
        try:
            burst = {k: v for k, v in load_json(os.path.join(rec["dir"], "burst.json")).items() if k != "rows"}
        except FileNotFoundError:
            pass
        ev_before = None
        if rec["kind"] == "idle":
            ev_before = sum(1 for e in events[m] if tk - 10 <= e.get("timeNano", 0) / 1e9 <= tk)
        rec2 = dict(rec)
        landed, facts = ft.landed(rec["kind"], rec2, trig, burst=burst, events_before=ev_before)
        end_facts = {}
        if rec["kind"] == "pull":
            end_facts = {"pulled_image_still_absent_at_end_of_hold": not any(i == rec["pull_ref"] for i in rec["end_images"])}
        if rec["kind"] in ("start", "roll"):
            end_facts = {"activity_containers_at_end_of_hold": rec["end_activity_containers"].split("\n")[:8]}
        check(rid, f"the kill landed inside the activity ({rec['kind']}) on this machine", landed, **facts, **end_facts)
        table.append((rid, m, rec["kind"], rec["try"], rec["method"], landed, round(tk, 2)))
    # ---- outside the windows (informational): what happens to the watched containers after the daemon is started again
    glob = {}
    if not CONTROL:
        cut = state.get("product_end_at", 1e18)       # the control round runs after this and restarts the engine on purpose
        for m in machines:
            wins = [(r["t_kill"], r["t_kill"] + HOLD, r) for r in rounds if r["machine"] == m and r.get("t_kill")]
            refs = {cid for _, _, r in wins for cid in (c["id"] for c in r["pre"]["containers"])}
            wev = [e for e in events[m] if e.get("Action") in BAD_ACTIONS and (e.get("id") or e.get("Actor", {}).get("ID")) in refs and e.get("timeNano", 0) / 1e9 < cut]
            inw = [e for e in wev if any(a <= e["timeNano"] / 1e9 <= b for a, b, _ in wins)]
            after = collections.defaultdict(list)
            for e in wev:
                if e in inw:
                    continue
                last = max((r["t_kill"] for _, _, r in wins if r["t_kill"] <= e["timeNano"] / 1e9), default=None)
                after[e["Actor"]["Attributes"].get("name", "").split("-main-")[0]].append((round(e["timeNano"] / 1e9 - last, 1) if last else None, e["Action"]))
            glob[m] = {"rounds": len(wins), "watched_ids_of_all_rounds": len(refs), "events_for_them_inside_the_windows": len(inw), "events_for_them_outside_the_windows": len(wev) - len(inw),
                       "outside_by_app_with_seconds_after_the_kill": {k: sorted(v)[:3] for k, v in after.items()}}
        print("INFO " + json.dumps(glob, sort_keys=True, default=str))
    print("TABLE round machine kind try method landed t_kill")
    for row in table:
        print("TABLE", *row)
    json.dump({"fails": fails, "table": table, "global": glob}, open(os.path.join(OUT, "result-control.json" if CONTROL else "result.json"), "w"), indent=1, default=str)
    print("FAILED " + json.dumps(fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
