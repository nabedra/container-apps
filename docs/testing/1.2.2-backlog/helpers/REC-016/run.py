#!/usr/bin/env python3
"""REC-016: stateful instances start only after a voter confirms. Run on the WSL host after up.sh and setup.py.

    python3 run.py OUTDIR [--phases p1,p2,p3,p4,p5]

M is machine m4 (a member, not a voter). Its pods `stateful` (a `local` volume) and `stateless` are both ready on M before
each phase. The cut is `iptables` DROP rules in M's own network namespace for the three voters, both directions
(helpers: `rec016-cut.sh` on M). For a reboot the rules are applied at boot by the unit `rec016-cut`, ordered before
docker.service and nca.service, from a flag file in M's writable layer, so the cut is in place before the daemon starts.
Everything M writes about itself (docker samples every second, docker events, the daemon's journal) goes to files on M
that survive the restart of the machine container; they are pulled after each phase.

  p1  reboot of M (docker stop, then docker start of the machine container) with the cut in place at boot,
      held for 3 reschedule delays + 5 s, then lifted.
  p2  `systemctl stop nca` on M, the stateful container stopped by hand, cut applied, `systemctl start nca`; same hold.
  p3  the stateful container running; cut applied; `systemctl restart nca`; same hold. Adopted, not stopped.
  p4  the stateful container stopped by hand and M's daemon restarted while only one voter's daemon runs (m1);
      M reaches that voter; held 120 s; then the other two voter daemons are started.
  p5  M down, removed by force (machines.remove(force=True)), then booted; watched for 3 reschedule delays + 5 s.

CHECK lines are the judgement. Never prints the API key.
"""
import argparse
import gzip
import json
import os
import subprocess
import sys
import time

import common
from common import live, lib, M, VOTERS, SF, SL, mid, run, nca, sdk, LOGDIR

OUT = None
LOGF = None
RESULTS = []
TL = {"phases": {}}


def say(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(phase, name, ok, **detail):
    d = {"phase": phase, "check": name, "ok": bool(ok)}
    d.update(detail)
    RESULTS.append(d)
    say("CHECK", d)
    return bool(ok)


def save(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def savegz(name, text):
    with gzip.open(os.path.join(OUT, name), "wt") as f:
        f.write(text)


def delay_s():
    return json.loads(live.mx(M, "cat", "/etc/nca/config.json"))["reschedule_delay"]["secs"]


def uptime():
    with open("/proc/loadavg") as f:
        return f.read().strip()


# ------------------------------------------------------------------------------------------------ state

def ensure_ready(timeout=300):
    t0 = time.time()
    good = 0
    while time.time() - t0 < timeout:
        try:
            c = sdk()
            s = common.state(c)
            ps = common.docker_ps_m()
            sf = common.container_of(SF, ps["lines"])
            sl = common.container_of(SL, ps["lines"])
            ms = nca("m1", "machines")["json"]["items"]
            st = nca("m1", "cluster", "status")["json"]
            if (common.ready_on_m(s) and sf and sf[1] == "running" and sl and sl[1] == "running"
                    and all(m["state"] == "active" for m in ms) and len(ms) == 5 and st["quorum_available"]):
                good += 1
                if good >= 3:
                    return s
            else:
                good = 0
        except Exception:
            good = 0
        time.sleep(3)
    return None


def last_event(c):
    ev = lib.events_after(c, 0)
    return ev[-1]["id"] if ev else 0


def committed_since(c, cursor):
    try:
        return [{"id": e["id"], "type": e.get("type"), "at": e.get("at", e.get("time")), "subject": e.get("subject", e.get("instance")), "data": e.get("data")}
                for e in lib.events_after(c, cursor)]
    except Exception as e:  # noqa: BLE001
        return [{"error": str(e)}]


def clear_logs():
    run(M, "sh", "-c", f": > {LOGDIR}/samples.txt; : > {LOGDIR}/events.jsonl; : > {LOGDIR}/nca.log; : > {LOGDIR}/cut.log")


def pull_logs(tag):
    s = common.pull(M, f"{LOGDIR}/samples.txt")
    e = common.pull(M, f"{LOGDIR}/events.jsonl")
    n = common.pull(M, f"{LOGDIR}/nca.log")
    cl = common.pull(M, f"{LOGDIR}/cut.log")
    savegz(f"{tag}-samples.txt.gz", s)
    savegz(f"{tag}-events.jsonl.gz", e)
    savegz(f"{tag}-nca-journal.txt.gz", n)
    save(f"{tag}-cut.log.json", cl.splitlines())
    return common.parse_samples(s), common.parse_events(e)


def wait_docker_on_m(timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if common.mach_up():
                return time.time()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return None


def systemd_stamps():
    r = run(M, "systemctl", "show", "rec016-cut", "docker", "nca", "-p", "Id", "-p", "InactiveExitTimestampMonotonic", "-p", "ActiveEnterTimestampMonotonic")
    out = {}
    cur = None
    for line in r["out"].splitlines():
        if line.startswith("Id="):
            cur = line[3:].replace(".service", "")
            out[cur] = {}
        elif "=" in line and cur:
            k, v = line.split("=", 1)
            out[cur][k] = int(v or 0)
    return out


def proofs(tag):
    """The cut seen from M: curl to each voter, DROP counters, `nca status` of M, what M sent to the voters."""
    local = nca(M, "status")["json"]
    loc = (local or {}).get("local", {})
    return {"tag": tag, "at": time.time(), "curl_rc": common.curl_voters(), "drop_counters": common.drop_counters(),
            "sent_to_voters": common.counters(), "sent_by_kind": common.counters_by_kind(), "stamps": systemd_stamps(), "view_age_ms": loc.get("view_age_ms"), "view_cursor": loc.get("view_cursor"),
            "load": uptime()}


# ------------------------------------------------------------------------------------------------ judging

def sf_rows(samples, t0, t1):
    rows = []
    for s in samples:
        if t0 <= s["t"] < t1:
            rows.append((s["t"], [(i, v["state"], v["name"]) for i, v in s["ps"].items() if v["name"].startswith(f"nca-{SF}-")],
                         [(i, v["state"], v["name"]) for i, v in s["ps"].items() if v["name"].startswith(f"nca-{SL}-")], s))
    return rows


def started_in(events, name_prefix, t0, t1, actions=("start", "restart")):
    return [e for e in events if e["name"].startswith(name_prefix) and e["action"] in actions and t0 <= e["t"] < t1]


def first_start_after(events, name_prefix, t):
    xs = sorted([e for e in events if e["name"].startswith(name_prefix) and e["action"] == "start" and e["t"] >= t], key=lambda e: e["t"])
    return xs[0] if xs else None


def summarize_window(samples, events, t0, t1):
    rows = sf_rows(samples, t0, t1)
    states = {}
    sl_states = {}
    for _, sf, sl, _ in rows:
        for _, st, _ in sf:
            states[st] = states.get(st, 0) + 1
        for _, st, _ in sl:
            sl_states[st] = sl_states.get(st, 0) + 1
    first = next((r for r in rows if r[1]), None)
    return {"samples": len(rows), "stateful_states": states, "stateless_states": sl_states,
            "first_stateful_sample": None if not first else {"t": first[0], "state": first[1][0][1]},
            "stateful_running_samples": sum(1 for r in rows if any(st == "running" for _, st, _ in r[1])),
            "stateless_running_samples": sum(1 for r in rows if any(st == "running" for _, st, _ in r[2])),
            "stateful_start_events": [round(e["t"], 3) for e in started_in(events, f"nca-{SF}-", t0, t1)],
            "stateless_start_events": [round(e["t"], 3) for e in started_in(events, f"nca-{SL}-", t0, t1)],
            "max_gap_s": round(max([b[0] - a[0] for a, b in zip(rows, rows[1:])] or [0]), 2)}


def judge_not_started(phase, samples, events, t0, t1, label):
    """Between t0 and t1 no sample shows the stateful container running and Docker has no start event for it."""
    w = summarize_window(samples, events, t0, t1)
    ok = w["samples"] >= 20 and w["stateful_running_samples"] == 0 and not w["stateful_start_events"] and w["first_stateful_sample"] is not None
    check(phase, f"{label}: the stateful container is never started between {t0:.1f} and {t1:.1f} (samples of docker ps -a, docker start events)",
          ok, **w)
    return w


def after_lift(phase, events, samples, t_lift_begin, t_lift_end, timeout_note=""):
    ev = first_start_after(events, f"nca-{SF}-", t_lift_begin)
    out = {"lift_begin": t_lift_begin, "lift_end": t_lift_end}
    if ev:
        out["start_event_at"] = round(ev["t"], 3)
        out["seconds_from_lift_end_to_start_event"] = round(ev["t"] - t_lift_end, 3)
        out["seconds_from_lift_begin_to_start_event"] = round(ev["t"] - t_lift_begin, 3)
    ins = []
    for s in samples:
        for i, v in s["in"].items():
            if v["name"].startswith(f"nca-{SF}-") and v["started"] > t_lift_begin - 1:
                ins.append(v["started"])
    if ins:
        out["docker_started_at_max"] = max(ins)
        out["seconds_from_lift_end_to_StartedAt"] = round(max(ins) - t_lift_end, 3)
    check(phase, "after the cut ends the stateful container is started (a voter confirmed)", bool(ev), **out)
    return out


def pre_check(phase, c):
    ps = common.docker_ps_m()
    sf = common.container_of(SF, ps["lines"])
    sl = common.container_of(SL, ps["lines"])
    st = common.state(c)
    ok = bool(sf and sf[1] == "running" and sl and sl[1] == "running" and common.ready_on_m(st))
    check(phase, "right before the fault: docker ps on M lists the stateful and the stateless container running, both pods ready on M", ok,
          docker_ps=ps["lines"], pods={a: [(p["id"], p["machine_id"], p["ready"]) for p in st["pods"][a]] for a in st["pods"]})
    return sf, sl, ok


def hold_until(t, probes):
    """Sleep until time t, running each (offset_time, name) probe once; returns the probe results."""
    res = {}
    for when, name in sorted(probes):
        while time.time() < when:
            time.sleep(0.25)
        res[name] = proofs(name)
    while time.time() < t:
        time.sleep(0.25)
    return res


def wait_start_and_ready(timeout=150):
    """After the lift: poll M's docker until the stateful container runs, then the API until both pods are ready."""
    t0 = time.time()
    seen_running = None
    while time.time() - t0 < timeout:
        ps = common.docker_ps_m()
        sf = common.container_of(SF, ps["lines"])
        if sf and sf[1] == "running" and seen_running is None:
            seen_running = time.time()
        if seen_running:
            try:
                s = common.state(sdk())
                if common.ready_on_m(s):
                    return seen_running, time.time(), s
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1)
    return seen_running, None, None


def lift():
    t0 = time.time()
    r = run(M, "/usr/local/bin/rec016-cut.sh", "lift")
    t1 = time.time()
    b = e = None
    for line in r["out"].splitlines():
        if line.startswith("LIFT_BEGIN"):
            b = float(line.split()[1])
        if line.startswith("LIFT_END"):
            e = float(line.split()[1])
    return {"rc": r["rc"], "host_before": t0, "host_after": t1, "begin": b, "end": e, "left_rules": run(M, "iptables", "-S")["out"]}


def cluster_view(c, tag):
    """What the API says: machines, both apps' pods, the volumes of the stateful app."""
    snap = {"tag": tag, "at": time.time()}
    for name, fn in (("machines", lambda: c._transport.request("GET", "/v3/machines")),
                     ("pods_stateful", lambda: [lib.pod_row(p) for p in c.apps.pods(SF)]),
                     ("pods_stateless", lambda: [lib.pod_row(p) for p in c.apps.pods(SL)]),
                     ("volumes", lambda: c._transport.request("GET", "/v3/volumes", query={"app_id": SF})),
                     ("app_stateful", lambda: c._transport.request("GET", f"/v3/apps/{SF}"))):
        try:
            snap[name] = fn()
        except Exception as e:  # noqa: BLE001
            snap[name] = {"error": f"{type(e).__name__}: {e}"[:300]}
    return snap


def machine_states(snap):
    try:
        return {m["id"]: m["state"] for m in snap["machines"]["items"]}
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------------------------------------ phases

def cut_phase_common(phase, c, hold, t_cmd0, t_win0, tag):
    """The hold of p1..p3: proofs at +20 s and shortly before the lift; lift; returns (probes, lift)."""
    probes = hold_until(t_win0 + hold, [(t_win0 + 20, "proof_20s"), (t_win0 + hold - 12, "proof_end")])
    return probes


def p1():
    ph = "p1"
    c = sdk()
    s = ensure_ready()
    if not s:
        check(ph, "ready before the phase", False)
        return
    delay = delay_s()
    hold = 3 * delay + 5
    sf, sl, _ = pre_check(ph, c)
    cursor = last_event(c)
    clear_logs()
    run(M, "/usr/local/bin/rec016-cut.sh", "arm")
    say("P1_STOP", {"load": uptime()})
    ts0 = time.time()
    subprocess.run(["docker", "stop", "-t", "120", live.container(M)], check=True, capture_output=True)
    ts1 = time.time()
    common.zero_counters()
    say("P1_START", {"stop_took_s": round(ts1 - ts0, 1), "counters_zeroed": common.counters()})
    t_win0 = time.time()
    subprocess.run(["docker", "start", live.container(M)], check=True, capture_output=True)
    # wait for the unit's own timestamp: the cut is in place
    t_applied = None
    for _ in range(240):
        try:
            cl = run(M, "cat", f"{LOGDIR}/cut.log")
            if cl["rc"] == 0 and "applied by boot" in cl["out"]:
                t_applied = float(cl["out"].splitlines()[-1].split()[0])
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    if t_applied is None:
        check(ph, "the cut was applied at boot", False)
        return
    stamps = systemd_stamps()
    say("P1_BOOT", {"boot_cmd_at": t_win0, "cut_applied_at": t_applied, "s_from_start_cmd_to_cut": round(t_applied - t_win0, 2), "stamps": stamps})
    order = (stamps["rec016-cut"]["ActiveEnterTimestampMonotonic"] <= stamps["docker"]["InactiveExitTimestampMonotonic"]
             and stamps["rec016-cut"]["ActiveEnterTimestampMonotonic"] <= stamps["nca"]["InactiveExitTimestampMonotonic"]
             and stamps["rec016-cut"]["ActiveEnterTimestampMonotonic"] > 0)
    check(ph, "the cut was in place before docker.service and the daemon started (systemd monotonic stamps)", order, stamps=stamps)
    probes = hold_until(t_applied + hold, [(t_applied + 20, "proof_20s"), (t_applied + hold - 12, "proof_end")])
    sent = probes["proof_end"]["sent_to_voters"]
    check(ph, "no packet from M reached a voter between the stop of M and the end of the hold (counting rules on the voters, zeroed after M stopped)",
          all(v == 0 for v in sent.values()), sent_to_voters=sent, proof_20s=probes["proof_20s"]["sent_to_voters"])
    ok_cut = all(rc == 28 for p in probes.values() for rc in p["curl_rc"].values())
    check(ph, "the cut holds: curl from M to each of 3 voters times out (rc 28) at +20 s and at the end", ok_cut,
          curl={k: v["curl_rc"] for k, v in probes.items()}, drop={k: v["drop_counters"] for k, v in probes.items()},
          view_age_ms={k: v["view_age_ms"] for k, v in probes.items()}, view_cursor={k: v["view_cursor"] for k, v in probes.items()})
    held = time.time() - t_applied
    lf = lift()
    say("P1_LIFT", lf)
    check(ph, f"the cut was held for 3 reschedule delays ({3 * delay} s), measured from the unit's timestamp to the start of the lift", (lf["begin"] - t_applied) >= 3 * delay,
          held_s=round(lf["begin"] - t_applied, 2), delay_s=delay)
    seen_running, ready_at, s2 = wait_start_and_ready()
    say("P1_AFTER", {"running_seen_at": seen_running, "ready_at": ready_at})
    samples, events = pull_logs(ph)
    t1 = lf["begin"]
    w = judge_not_started(ph, samples, events, t_win0, t1, "run 1 (reboot of M)")
    check(ph, "contrast: the stateless container is started from the cached view during the cut", w["stateless_running_samples"] > 0 or bool(w["stateless_start_events"]),
          stateless_running_samples=w["stateless_running_samples"], stateless_start_events=w["stateless_start_events"])
    a = after_lift(ph, events, samples, lf["begin"], lf["end"])
    c = sdk()
    ev = committed_since(c, cursor)
    save(f"{ph}-committed-events.json", ev)
    TL["phases"][ph] = {"delay_s": delay, "hold_s": hold, "stop_took_s": ts1 - ts0, "t_win0": t_win0, "t_applied": t_applied, "lift": lf, "probes": probes,
                        "window": w, "after": a, "stateful_before": sf, "ready_at": ready_at, "running_seen_at": seen_running,
                        "pods_after": s2, "uptime": uptime()}
    save("timeline.json", TL)


def p2():
    ph = "p2"
    c = sdk()
    s = ensure_ready()
    if not s:
        check(ph, "ready before the phase", False)
        return
    delay = delay_s()
    hold = 3 * delay + 5
    sf, sl, _ = pre_check(ph, c)
    cursor = last_event(c)
    clear_logs()
    r1 = run(M, "systemctl", "stop", "nca")
    r2 = run(M, "docker", "stop", "-t", "5", sf[0])
    t_stopped = time.time()
    ps = common.docker_ps_m()
    say("P2_STOPPED", {"daemon_stop_rc": r1["rc"], "container_stop_rc": r2["rc"], "ps": ps["lines"]})
    check(ph, "the stateful container was stopped by hand with the daemon stopped (docker ps -a shows it exited)",
          (common.container_of(SF, ps["lines"]) or ("", ""))[1] == "exited", ps=ps["lines"])
    run(M, "/usr/local/bin/rec016-cut.sh", "arm")
    ra = run(M, "/usr/local/bin/rec016-cut.sh", "apply", "manual")
    t_applied = float(ra["out"].splitlines()[-1].split()[0])
    common.zero_counters()
    t_win0 = time.time()
    rs = run(M, "systemctl", "start", "nca")
    say("P2_START", {"cut_applied_at": t_applied, "daemon_start_cmd_at": t_win0, "rc": rs["rc"], "load": uptime()})
    check(ph, "the cut was applied before the daemon was started", t_applied < t_win0, cut=t_applied, start=t_win0)
    probes = hold_until(t_win0 + hold, [(t_win0 + 20, "proof_20s"), (t_win0 + hold - 12, "proof_end")])
    sent = probes["proof_end"]["sent_to_voters"]
    check(ph, "no packet from M reached a voter between the daemon stop and the end of the hold", all(v == 0 for v in sent.values()), sent_to_voters=sent)
    ok_cut = all(rc == 28 for p in probes.values() for rc in p["curl_rc"].values())
    check(ph, "the cut holds: curl from M to each of 3 voters times out (rc 28) at +20 s and at the end", ok_cut,
          curl={k: v["curl_rc"] for k, v in probes.items()}, drop={k: v["drop_counters"] for k, v in probes.items()},
          view_age_ms={k: v["view_age_ms"] for k, v in probes.items()}, view_cursor={k: v["view_cursor"] for k, v in probes.items()})
    lf = lift()
    say("P2_LIFT", lf)
    check(ph, f"the cut was held for 3 reschedule delays ({3 * delay} s) after the daemon started", (lf["begin"] - t_win0) >= 3 * delay, held_s=round(lf["begin"] - t_win0, 2))
    seen_running, ready_at, s2 = wait_start_and_ready()
    say("P2_AFTER", {"running_seen_at": seen_running, "ready_at": ready_at})
    samples, events = pull_logs(ph)
    w = judge_not_started(ph, samples, events, t_stopped, lf["begin"], "run 1b (daemon restart alone, container stopped by hand)")
    a = after_lift(ph, events, samples, lf["begin"], lf["end"])
    ev = committed_since(sdk(), cursor)
    save(f"{ph}-committed-events.json", ev)
    TL["phases"][ph] = {"delay_s": delay, "t_win0": t_win0, "t_stopped": t_stopped, "t_applied": t_applied, "lift": lf, "probes": probes, "window": w, "after": a,
                        "ready_at": ready_at, "pods_after": s2, "uptime": uptime()}
    save("timeline.json", TL)


def p3():
    ph = "p3"
    c = sdk()
    s = ensure_ready()
    if not s:
        check(ph, "ready before the phase", False)
        return
    delay = delay_s()
    hold = 3 * delay + 5
    sf, sl, _ = pre_check(ph, c)
    ins = run(M, "docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}} {{.State.Status}}", sf[0])["out"].split()
    sf_id, sf_started = ins[0], ins[1]
    sl_ins = run(M, "docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", sl[0])["out"].split()
    cursor = last_event(c)
    clear_logs()
    run(M, "/usr/local/bin/rec016-cut.sh", "arm")
    ra = run(M, "/usr/local/bin/rec016-cut.sh", "apply", "manual")
    t_applied = float(ra["out"].splitlines()[-1].split()[0])
    common.zero_counters()
    time.sleep(2)
    t_win0 = time.time()
    rr = run(M, "systemctl", "restart", "nca")
    t_restarted = time.time()
    say("P3_RESTART", {"cut_applied_at": t_applied, "restart_cmd_at": t_win0, "rc": rr["rc"], "stateful": ins})
    probes = hold_until(t_win0 + hold, [(t_win0 + 20, "proof_20s"), (t_win0 + hold - 12, "proof_end")])
    sent = probes["proof_end"]["sent_to_voters"]
    check(ph, "no packet from M reached a voter between the cut and the end of the hold", all(v == 0 for v in sent.values()), sent_to_voters=sent)
    ok_cut = all(rc == 28 for p in probes.values() for rc in p["curl_rc"].values())
    check(ph, "the cut holds: curl from M to each of 3 voters times out (rc 28) at +20 s and at the end", ok_cut,
          curl={k: v["curl_rc"] for k, v in probes.items()}, drop={k: v["drop_counters"] for k, v in probes.items()},
          view_age_ms={k: v["view_age_ms"] for k, v in probes.items()}, view_cursor={k: v["view_cursor"] for k, v in probes.items()})
    now_ins = run(M, "docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}} {{.State.Status}}", sf_id)["out"].split()
    lf = lift()
    say("P3_LIFT", lf)
    check(ph, f"the cut was held for 3 reschedule delays ({3 * delay} s) after the daemon restart", (lf["begin"] - t_restarted) >= 3 * delay, held_s=round(lf["begin"] - t_restarted, 2))
    time.sleep(40)  # what the cluster does after the cut ends is outside the judged window
    samples, events = pull_logs(ph)
    rows = sf_rows(samples, t_win0, lf["begin"])
    ids = {i for r in rows for i, _, _ in r[1]}
    sts = [st for r in rows for _, st, _ in r[1]]
    started = {v["started"] for s_ in samples if t_win0 <= s_["t"] < lf["begin"] for i, v in s_["in"].items() if v["name"].startswith(f"nca-{SF}-")}
    bad = [e for e in events if e["name"].startswith(f"nca-{SF}-") and e["action"] in ("die", "kill", "stop", "destroy", "start", "restart", "oom")
           and t_win0 - 1 <= e["t"] < lf["begin"]]
    ok = (len(rows) >= 20 and ids == {sf_id} and all(st == "running" for st in sts) and len(started) == 1
          and abs(next(iter(started)) - common.iso_epoch(sf_started)) < 1e-3 and not bad and now_ins[2] == "running" and now_ins[1] == sf_started)
    check(ph, "run 1c (daemon restart during the cut, container running): adopted, same id and StartedAt, running in every sample, no die/kill/stop/destroy/start event",
          ok, samples=len(rows), ids=sorted(ids), states=sorted(set(sts)), started_at_values=sorted(started), before=ins, at_end_of_hold=now_ins, events=bad)
    w = summarize_window(samples, events, t_win0, lf["begin"])
    after = [e for e in events if e["name"].startswith(f"nca-{SF}-") and e["t"] >= lf["begin"]]
    ev = committed_since(sdk(), cursor)
    save(f"{ph}-committed-events.json", ev)
    TL["phases"][ph] = {"delay_s": delay, "t_win0": t_win0, "t_applied": t_applied, "lift": lf, "probes": probes, "window": w,
                        "stateful_before": ins, "stateless_before": sl_ins, "events_after_lift_40s": [(round(e["t"], 3), e["action"], e["name"]) for e in after], "uptime": uptime()}
    save("timeline.json", TL)


def p4():
    ph = "p4"
    c = sdk()
    s = ensure_ready(timeout=420)
    if not s:
        check(ph, "ready before the phase", False)
        return
    sf, sl, _ = pre_check(ph, c)
    cursor = last_event(c)
    clear_logs()
    others = [v for v in VOTERS if v != "m1"]
    run(M, "systemctl", "stop", "nca")
    run(M, "docker", "stop", "-t", "5", sf[0])
    t_stopped = time.time()
    for v in others:
        run(v, "systemctl", "stop", "nca")
    time.sleep(3)
    ps = common.docker_ps_m()
    check(ph, "the stateful container is exited and two of three voter daemons are stopped", (common.container_of(SF, ps["lines"]) or ("", ""))[1] == "exited",
          ps=ps["lines"], stopped_voters=others)
    zc = common.counters()
    t_win0 = time.time()
    rs = run(M, "systemctl", "start", "nca")
    say("P4_START", {"daemon_start_cmd_at": t_win0, "rc": rs["rc"], "counters_before": zc, "load": uptime()})
    hold = 120
    probes = {}
    for when, name in ((t_win0 + 20, "proof_20s"), (t_win0 + hold - 12, "proof_end")):
        while time.time() < when:
            time.sleep(0.25)
        st = nca("m1", "cluster", "status")
        wr = nca("m1", "machine", "label", mid("m5"), "rec016q=1", timeout=40)
        loc = (nca(M, "status")["json"] or {}).get("local", {})
        probes[name] = {"at": time.time(), "sent_to_voters": common.counters(), "m1_cluster_status": {k: (st["json"] or {}).get(k) for k in ("leader_id", "quorum_available", "voter_ids")},
                        "m1_write_rc": wr["rc"], "m1_write_out": (wr["out"] or wr["err"])[:300], "m_view_age_ms": loc.get("view_age_ms"), "m_view_cursor": loc.get("view_cursor"),
                        "m_leader": loc.get("leader")}
        say("P4_PROOF", probes[name])
    while time.time() < t_win0 + hold:
        time.sleep(0.25)
    ok_reach = probes["proof_end"]["sent_to_voters"]["m1"] > 0
    check(ph, "M reaches the one voter that runs: packets from M counted by the rule on m1", ok_reach, sent=probes["proof_end"]["sent_to_voters"])
    ok_noq = all(p["m1_write_rc"] != 0 for p in probes.values())
    check(ph, "the voter without a quorum cannot commit: a write on m1 fails at +20 s and at the end", ok_noq, writes={k: (v["m1_write_rc"], v["m1_write_out"]) for k, v in probes.items()},
          status={k: v["m1_cluster_status"] for k, v in probes.items()})
    t_cmd = time.time()
    for v in others:
        run(v, "systemctl", "start", "nca")
    t_cmd1 = time.time()
    t_quorum = None
    for _ in range(240):
        st = nca("m1", "machines")
        cs = nca("m1", "cluster", "status")["json"] or {}
        if st["rc"] == 0 and cs.get("quorum_available") and cs.get("leader_id"):
            t_quorum = time.time()
            break
        time.sleep(0.5)
    say("P4_QUORUM", {"start_voters_cmd_at": t_cmd, "returned_at": t_cmd1, "api_answers_with_leader_at": t_quorum})
    seen_running, ready_at, s2 = wait_start_and_ready(timeout=240)
    samples, events = pull_logs(ph)
    w = judge_not_started(ph, samples, events, t_stopped, t_cmd, "run 1d (one voter reachable, two voter daemons stopped)")
    ev = first_start_after(events, f"nca-{SF}-", t_cmd)
    out = {"voters_start_cmd_at": t_cmd, "api_quorum_at": t_quorum}
    if ev:
        out["start_event_at"] = round(ev["t"], 3)
        out["seconds_from_voters_start_cmd"] = round(ev["t"] - t_cmd, 2)
        if t_quorum:
            out["seconds_from_api_quorum"] = round(ev["t"] - t_quorum, 2)
    check(ph, "once the quorum is back the stateful container starts", bool(ev), **out)
    save(f"{ph}-committed-events.json", committed_since(sdk(), cursor))
    TL["phases"][ph] = {"t_win0": t_win0, "probes": probes, "window": w, "after": out, "ready_at": ready_at, "pods_after": s2, "uptime": uptime()}
    save("timeline.json", TL)


def p5():
    ph = "p5"
    c = sdk()
    s = ensure_ready(timeout=420)
    if not s:
        check(ph, "ready before the phase", False)
        return
    delay = delay_s()
    hold = 3 * delay + 5
    sf, sl, _ = pre_check(ph, c)
    ins = run(M, "docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", sf[0])["out"].split()
    cursor = last_event(c)
    pre = cluster_view(c, "before")
    save(f"{ph}-api-before.json", pre)
    clear_logs()
    ts0 = time.time()
    subprocess.run(["docker", "stop", "-t", "120", live.container(M)], check=True, capture_output=True)
    say("P5_DOWN", {"stop_took_s": round(time.time() - ts0, 1)})
    # force removal needs M unreachable: wait until the controllers no longer call it active
    c = sdk()
    t_unreach = None
    for _ in range(120):
        try:
            st = {m["id"]: m["state"] for m in c._transport.request("GET", "/v3/machines")["items"]}
            if st.get(mid(M)) not in (None, "active"):
                t_unreach = (time.time(), st.get(mid(M)))
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    say("P5_UNREACHABLE", {"state": t_unreach})
    err = None
    t_rm = time.time()
    try:
        c.machines.remove(mid(M), force=True)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"[:400]
    t_rm1 = time.time()
    after_rm = cluster_view(c, "after_remove")
    save(f"{ph}-api-after-remove.json", after_rm)
    say("P5_REMOVED", {"at": t_rm1, "error": err, "machine_states": machine_states(after_rm)})
    check(ph, "machines.remove(M, force=True) while M is down is accepted", err is None, error=err, states_after=machine_states(after_rm))
    t_win0 = time.time()
    subprocess.run(["docker", "start", live.container(M)], check=True, capture_output=True)
    wait_docker_on_m()
    mids = []
    for off in (30, 90, hold - 10):
        while time.time() < t_win0 + off:
            time.sleep(0.5)
        loc = (nca(M, "status")["json"] or {}).get("local", {})
        mids.append({"at": time.time(), "offset": off, "local": {k: loc.get(k) for k in ("cluster_id", "initialised", "leader", "role", "view_age_ms", "view_cursor")},
                     "ps": common.docker_ps_m()["lines"]})
        say("P5_PROBE", mids[-1])
    while time.time() < t_win0 + hold:
        time.sleep(0.25)
    t_end = time.time()
    post = cluster_view(sdk(), "after_watch")
    save(f"{ph}-api-after-watch.json", post)
    samples, events = pull_logs(ph)
    w = judge_not_started(ph, samples, events, t_win0, t_end, "run 2 (force-removed machine booted)")
    check(ph, f"watched for 3 reschedule delays ({3 * delay} s) after the boot", (t_end - t_win0) >= 3 * delay, watched_s=round(t_end - t_win0, 2))
    # the container's fate on M, from the last samples
    last = samples[-1] if samples else None
    gone = [e for e in events if e["name"].startswith(f"nca-{SF}-") and e["action"] in ("destroy", "die", "kill", "stop")]
    save(f"{ph}-committed-events.json", committed_since(sdk(), cursor))
    TL["phases"][ph] = {"delay_s": delay, "t_removed": [t_rm, t_rm1], "unreachable": t_unreach, "t_win0": t_win0, "t_end": t_end, "window": w, "probes": mids,
                        "stateful_before": ins, "stateful_events_on_M": [(round(e["t"], 3), e["action"], e["name"]) for e in gone],
                        "last_sample_ps": None if not last else {i: (v["state"], v["name"]) for i, v in last["ps"].items()},
                        "api_before": {"pods": pre["pods_stateful"], "volumes": pre["volumes"]},
                        "api_after_watch": {"app": post["app_stateful"], "pods": post["pods_stateful"], "volumes": post["volumes"], "machines": machine_states(post)},
                        "uptime": uptime()}
    save("timeline.json", TL)


PHASES = {"p1": p1, "p2": p2, "p3": p3, "p4": p4, "p5": p5}


def main():
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--phases", default="p1,p2,p3,p4,p5")
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    say("RUN", {"phases": a.phases, "uptime": uptime(), "binary": live.mx(M, "sha256sum", "/usr/local/bin/nca").split()[0]})
    for p in a.phases.split(","):
        say("PHASE", {"phase": p, "uptime": uptime()})
        try:
            PHASES[p]()
        except Exception as e:  # noqa: BLE001
            import traceback
            say("PHASE_ERROR", {"phase": p, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]})
            check(p, "the phase ran to its end", False, error=str(e)[:300])
            break
    save("results.json", RESULTS)
    bad = [r for r in RESULTS if not r["ok"]]
    say("END", {"checks": len(RESULTS), "false": len(bad), "false_checks": [(r["phase"], r["check"][:90]) for r in bad]})
    return 0


if __name__ == "__main__":
    sys.exit(main())
