#!/usr/bin/env python3
"""REC-025 judgement of one run directory written by run.py.   check.py OUTDIR   exits 0 when every required check holds.

The truth is the daemon's own event list (`nca events --daemon`, read before the kill and after the restart),
never an expectation. For each repetition, the required checks are:

  P1  the webhook had no backlog when the repetition began
  P2  the daemon event list before the kill holds at least 20 subscribed events since `base`
  P3  the receiver was refused from machine 2 before the kill and accepted nothing between its stop and T
  P4  the kill landed: `kill -9` returned 0, the unit had no main process and no `nca` process was left, then
      `nca start` returned 0
  P5  the list before the kill is a prefix of the list after the restart (same id, type, timestamp), and the
      events added by the restart are daemon.started and daemon.ready only
  P6  the cursor on disk (local.db) equals `base` before the kill and while the daemon was dead, and after the
      window it is at least the newest subscribed event
  C1  every subscribed event of the after list was accepted (answer 200, valid signature, same type and data)
      at least once: no gap
  C2  the first acceptances are in event id order
  C3  every first acceptance is at or after T and at most 30 s after T
  C4  no accepted event is missing from the daemon's list
  C5  (in-flight repetitions) a request was held before the kill, for the oldest unacknowledged event, the
      sender closed the connection within 10 s of the request and at the kill, and the same event was accepted later

Reported but not judged: failed attempts and the next attempt time before the kill, duplicates, latencies.
"""

import base64
import json
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
meta = json.loads((OUT / "meta.json").read_text())
SUB = set(meta["subscription"])
READ_AFTER_T_S = 35  # run.py WAIT_AFTER_T_S: the daemon's list is read again this long after T
rows = [json.loads(x) for x in (OUT / "receiver.jsonl").read_text().splitlines() if x.strip()]


def decode(row):
    return json.loads(base64.b64decode(row["body_b64"]))


def sub(events):
    return [e for e in events if e["type"] in SUB]


def judge(rep: dict) -> dict:
    n = rep["rep"]
    base = rep["base"]
    T = rep["T_ns"]
    down = rep["receiver_down_ns"]
    before, after = rep["events_before_kill"], rep["events_after"]
    want = {e["id"]: e for e in sub(after)}
    checks: dict[str, dict] = {}

    def put(name, ok, **facts):
        checks[name] = {"ok": bool(ok), **facts}

    put("P1", not rep["backlog_missing_at_start"], missing=rep["backlog_missing_at_start"])
    n_before = len(sub(before))
    put("P2", n_before >= 20, subscribed_events_before_kill=n_before, ids=[e["id"] for e in sub(before)][:1] + [e["id"] for e in sub(before)][-1:])
    # the repetition's rows: from the receiver's stop to the moment the daemon's list was read again (T + 35 s);
    # the file is cumulative, later rows belong to the next repetition
    end = T + READ_AFTER_T_S * 1_000_000_000
    window = [r for r in rows if down <= r["received_at_ns"] <= end]
    accepted_while_down = [r for r in window if r["kind"] == "post" and r["answered"] == 200 and r["received_at_ns"] < T]
    put("P3", not rep["receiver_reachable_from_m2_after_kill"] and not rep["receiver_reachable_from_m2_before_kill"]
        and not accepted_while_down, reachable_after_stop=rep["receiver_reachable_from_m2_after_kill"],
        reachable_before_kill=rep["receiver_reachable_from_m2_before_kill"], accepted_before_T=len(accepted_while_down))
    ua = rep["unit_after_kill"]
    put("P4", rep["kill"]["rc"] == 0 and "MainPID=0" in ua and not rep["procs_after_kill"] and "Result=signal" in ua
        and rep["start_rc"] == 0, unit_after_kill=ua, procs_after_kill=rep["procs_after_kill"], start_rc=rep["start_rc"])
    bkey = [(e["id"], e["type"], e["timestamp"]) for e in before]
    akey = [(e["id"], e["type"], e["timestamp"]) for e in after]
    added = after[len(before):]
    put("P5", akey[:len(bkey)] == bkey and all(e["type"] in ("daemon.started", "daemon.ready") for e in added),
        before=len(before), after=len(after), added=[(e["id"], e["type"]) for e in added])
    cb, cd, ca = rep["stored_cursor_before_kill"]["cursor"], rep["stored_cursor_while_dead"]["cursor"], rep["stored_cursor_after"]["cursor"]
    newest_sub = max(want) if want else None
    put("P6", cb == base and cd == base and ca is not None and newest_sub is not None and ca >= newest_sub,
        base=base, before_kill=cb, while_dead=cd, after=ca, newest_subscribed=newest_sub)

    # acceptances in this repetition's window
    first: dict[int, int] = {}
    count: dict[int, int] = {}
    bad: list[str] = []
    accepted_ids = set()
    for r in window:
        if r["kind"] != "post" or r["answered"] != 200:
            continue
        for ev in decode(r):
            i = ev["id"]
            accepted_ids.add(i)
            if i in want:
                same = ev["type"] == want[i]["type"] and ev["data"] == want[i]["data"]
                if not r["signature"]["ok"] or not same:
                    bad.append(f"{i}: signature_ok={r['signature']['ok']} same={same}")
                    continue
            count[i] = count.get(i, 0) + 1
            first.setdefault(i, r["received_at_ns"])
    missing = sorted(set(want) - set(first))
    put("C1", not missing and not bad, subscribed=len(want), accepted=len(first), missing=missing, bad=bad)
    order = sorted(first, key=lambda i: (first[i], i))
    put("C2", order == sorted(first), first_acceptance_order=order[:40])
    lat = {i: (first[i] - T) / 1e9 for i in first}
    put("C3", bool(lat) and min(lat.values()) >= 0 and max(lat.values()) <= meta["window_s"],
        min_s=round(min(lat.values()), 3) if lat else None, max_s=round(max(lat.values()), 3) if lat else None)
    extra = sorted(i for i in accepted_ids if i > base and i not in want)
    put("C4", not extra, accepted_not_in_list=extra)

    held_report = None
    if rep["config"]["inflight"]:
        held = [r for r in window if r["kind"] == "held_start" and r["received_at_ns"] < rep["kill"]["before_ns"]]
        ok = bool(held) and rep.get("held_seen", False)
        facts: dict = {"held_requests_before_kill": len(held)}
        if held:
            h = held[-1]
            hid = [ev["id"] for ev in decode(h)]
            ends = [r for r in window if r["kind"] == "held_end" and r["client"] == h["client"]]
            oldest = min(want) if want else None
            facts.update(held_event_ids=hid, oldest_subscribed_event=oldest,
                         held_to_kill_ms=round((rep["kill"]["before_ns"] - h["received_at_ns"]) / 1e6))
            ok = ok and hid == [oldest] and bool(ends)
            if ends:
                e = ends[0]
                held_for = (e["received_at_ns"] - h["received_at_ns"]) / 1e9
                facts.update(connection_closed=e["reason"], held_for_s=round(held_for, 3),
                             close_after_kill_start_ms=round((e["received_at_ns"] - rep["kill"]["before_ns"]) / 1e6))
                ok = ok and e["reason"] == "peer_closed" and held_for < 10 and rep["kill"]["before_ns"] <= e["received_at_ns"] <= rep["kill"]["after_ns"] + 2_000_000_000
            ok = ok and hid[0] in first and first[hid[0]] >= T
        put("C5", ok, **facts)

    # reported, not judged
    first_id = min(want) if want else None
    started = [e["timestamp"] for e in before if e["type"] == "daemon.started"]
    life0 = started[-1] if started else 0
    att = [a for a in rep["attempts_before_kill"] if a["event"] == first_id and a["at"] >= life0]
    fails = [a for a in att if not (a.get("status") and 200 <= a["status"] < 300)]
    report = {
        "failed_attempts_of_oldest_event_in_the_last_daemon_life_before_kill": len(fails),
        "attempt_numbers": sorted(a["attempt"] for a in fails),
        "last_failed_attempt_to_kill_s": round((rep["kill"]["before_ns"] / 1e6 - max(a["at"] for a in fails)) / 1e3, 2) if fails else None,
        "next_attempt_due_after_last_s_unjittered": (2 ** (len(fails) - 1)) if fails else None,
        "receiver_down_to_kill_s": round((rep["kill"]["before_ns"] - down) / 1e9, 1),
        "receiver_down_to_up_s": round((rep["receiver_up_ns"] - down) / 1e9, 1),
        "kill_to_T_s": round((T - rep["kill"]["after_ns"]) / 1e9, 1),
        "socket_up_after_T_s": rep["socket_up_after_T_s"],
        "events_before_kill": [e["id"] for e in before][:1] + ["..."] + [e["id"] for e in before][-1:],
        "accepted_events": len(first),
        "duplicate_acceptances": {str(i): c for i, c in sorted(count.items()) if c > 1},
        "latency_after_T_s": {"min": round(min(lat.values()), 3) if lat else None, "max": round(max(lat.values()), 3) if lat else None},
        "uptime_start": rep["uptime_start"], "uptime_end": rep["uptime_end"],
    }
    return {"rep": n, "config": rep["config"], "ok": all(c["ok"] for c in checks.values()), "checks": checks, "report": report}


def main() -> int:
    results = []
    for k in meta["reps"]:
        p = OUT / f"rep-{k}.json"
        if not p.exists():
            results.append({"rep": int(k), "ok": False, "checks": {"missing": {"ok": False}}})
            continue
        results.append(judge(json.loads(p.read_text())))
    (OUT / "results.json").write_text(json.dumps(results, indent=1))
    bad = 0
    for r in results:
        line = " ".join(f"{k}={'ok' if v['ok'] else 'FAIL'}" for k, v in r["checks"].items())
        print(f"rep {r['rep']}: {'PASS' if r['ok'] else 'FAIL'}  {line}")
        for k, v in r["checks"].items():
            if not v["ok"]:
                print(f"    {k}: {json.dumps(v)[:600]}")
        bad += 0 if r["ok"] else 1
    print(f"{len(results) - bad} of {len(results)} repetitions hold every required check")
    return 1 if bad else 0


sys.exit(main())
