#!/usr/bin/env python3
"""EDGE-017 part A: rollback to a missing revision, live cluster of 3 controllers (m1, m2, m4) and a worker (m3).
Expectations: EXPECTATIONS.txt (fixed before the first run).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_WORK=... python3 check.py OUT_DIR [--mode product|control] [--pilot]

--pilot: only the setup and the reads of the snapshots (no rollback call), to test the harness; nothing is judged.
Exit status 1 when any judged line fails (the control is expected to).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product")
ap.add_argument("--pilot", action="store_true")
ARGS = ap.parse_args()

import lib17 as L  # noqa: E402
from lib17 import expect, info, say  # noqa: E402

APP = "e17-app"
L.configure(["m1", "m2", "m4"], ["m1", "m2", "m3", "m4"], APP, ARGS.out)
nca = L.nca

VALUES = ["V0", "VA", "V999", "VNEG", "VX"]
CONDS = ["N", "M"]
NOTFOUND = {"V0", "VA", "V999"}
RESULTS: list[dict] = []


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def value_of(vname: str, newest: int):
    return {"V0": 0, "VA": newest + 1, "V999": 999, "VNEG": -1, "VX": "x"}[vname]


def sig_of(transport: str, o: dict) -> tuple:
    if transport == "sdk":
        return (o.get("cls"), L.norm(o.get("msg")), o.get("requests"), o.get("ok"))
    if transport == "raw":
        return (o["status"], o["code"], L.norm(o["message"]))
    return (o["rc"], L.norm(o["stderr"]), o["stdout"])


def call_sdk(cl: L.Cl, rev, ifv) -> dict:
    n0 = cl.n
    try:
        d = cl.c.apps.rollback(APP, rev, if_version=ifv)
        out = {"ok": True, "cls": None, "msg": "", "action": getattr(d, "action", None), "revision": getattr(d, "revision", None)}
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "cls": type(e).__name__, "exact": type(e), "msg": str(e)}
    out["requests"] = cl.n - n0
    return out


def call_raw(m: str, rev, ifv) -> dict:
    r = L.raw(m, "POST", f"/v3/apps/{APP}:rollback", {"revision": rev}, if_match=ifv)
    code, message = L.err_of(r)
    return {"status": r["status"], "code": code, "message": message, "text": r["text"][:300], "t0": r["t0"], "t1": r["t1"]}


def call_cli(rev, ifv) -> dict:
    args = ["app", "rollback", APP, str(rev)] + (["--if-version", str(ifv)] if ifv is not None else [])
    return L.run_cli(args)


def judge(transport: str, ctrl: str, vname: str, cond: str, rev, o: dict) -> None:
    where = f"{transport}/{ctrl}/{vname}/{cond}"
    nf = vname in NOTFOUND
    tag = "E1" if nf else "E2"
    if transport == "sdk":
        if nf:
            expect(tag, o.get("exact") is nca.NotFoundError, f"{where}: raises exactly NotFoundError",
                   f"ok={o['ok']} cls={o.get('cls')} requests={o['requests']} msg={o['msg'][:90]}")
        else:
            expect(tag, o.get("exact") is nca.ValidationError and o["requests"] == 0 and "revision" in o["msg"],
                   f"{where}: raises exactly ValidationError naming revision, 0 requests sent",
                   f"ok={o['ok']} cls={o.get('cls')} requests={o['requests']} msg={o['msg'][:90]}")
    elif transport == "raw":
        want = (404, "not_found") if nf else (400, "invalid")
        expect(tag, (o["status"], o["code"]) == want, f"{where}: HTTP {want[0]} code {want[1]}",
               f"got {o['status']} {o['code']}: {o['message'][:90]}")
    else:
        if nf:
            expect(tag, o["rc"] not in (0, None) and o["stderr"].startswith("error: not_found: ") and o["stdout"] == "",
                   f"{where}: exit non-zero, stderr 'error: not_found: ...', stdout empty",
                   f"rc={o['rc']} stderr={o['stderr'][:100]!r} stdout={o['stdout'][:40]!r}")
        else:
            expect(tag, o["rc"] == 2 and "usage" in o["stderr"].lower(),
                   f"{where}: exit 2 and a usage text on stderr", f"rc={o['rc']} stderr={o['stderr'][:100]!r}")


def run_case(transport: str, ctrl: str, vname: str, cond: str, cl: L.Cl | None, leader: str) -> None:
    before = L.snap_all()
    newest = before[leader]["api"]["hist_ids"][0]
    rev = value_of(vname, newest)
    version = before[ctrl]["api"]["version"] if transport != "cli" else before[leader]["api"]["version"]
    ifv = version if cond == "M" else None
    t0 = time.time()
    if transport == "sdk":
        o = call_sdk(cl, rev, ifv)
    elif transport == "raw":
        o = call_raw(ctrl, rev, ifv)
    else:
        o = call_cli(rev, ifv)
    t1 = time.time()
    after = L.snap_all()
    where = f"{transport}/{ctrl}/{vname}/{cond}"
    judge(transport, ctrl, vname, cond, rev, o)
    d = L.diff_snap(before, after)
    expect("E3", not d, f"{where}: snapshot of m1, m2 and m4 unchanged (history length {len(before[leader]['api']['hist_ids'])} -> "
           f"{len(after[leader]['api']['hist_ids'])})",
           f"differs: {d}" if d else f"history ids {after[leader]['api']['hist_ids']} events {after[leader]['api']['events']} "
                                      f"version {after[leader]['api']['version']} revision {after[leader]['api']['revision']}")
    x = L.across(after)
    expect("E3", not x, f"{where}: the three controllers agree after the call", f"differs: {x}" if x else "")
    sig = sig_of(transport, o)
    RESULTS.append({"transport": transport, "ctrl": ctrl, "v": vname, "cond": cond, "sig": sig})
    L.jl(kind="case", transport=transport, ctrl=ctrl, v=vname, cond=cond, rev=rev, if_version=ifv, t0=round(t0, 3), t1=round(t1, 3),
         answer={k: v for k, v in o.items() if k != "exact"}, diff=d, uptime=uptime())


def main() -> int:
    info("start", mode=ARGS.mode, uptime=uptime())
    leader = L.leader_machine()
    followers = [m for m in L.CTRL if m != leader]
    info("leader", leader=leader, followers=followers)
    cl = L.Cl(leader)
    # ── setup: an app with 3 revisions
    revs = []
    for v in ("a", "b", "c"):
        d = cl.c.deploy(L.mk(APP, 2, v))
        w = L.settle(cl, APP)
        revs.append(d.revision)
        info("deploy", v=v, action=d.action, revision=d.revision, settle_seconds=round(w, 1))
    hist = [r.id for r in cl.c.apps.history(APP)]
    base, w = L.wait_equal()
    info("quiet", waited=round(w, 1), history=hist, version=base[leader]["api"]["version"], events=base[leader]["api"]["events"],
         revision=base[leader]["api"]["revision"], pods=[p.get("id") for p in base[leader]["api"]["pods"]])
    with open(L.OUT / "baseline.json", "w") as f:
        json.dump({m: base[m]["api"] for m in L.CTRL}, f, indent=1, default=str)
    with open(L.OUT / "baseline-db.txt", "w") as f:
        for m in L.CTRL:
            f.write(f"## {m}\n{base[m]['db']}\n")
    if ARGS.pilot:
        info("pilot: snapshot readable; nothing judged", across=L.across(base), history_len=len(hist))
        cl.c.apps.remove(APP)
        return 0
    expect("S", len(hist) == 3 and hist == sorted(hist, reverse=True) and hist[0] == revs[2] < 998, "setup: apps.history has 3 revisions, newest first, newest < 998",
           f"{hist} deploy revisions {revs}")
    pods0 = base[leader]["api"]["pods"]
    expect("S", len(pods0) == 2 and not L.across(base), "setup: 2 pods, 3 controllers agree", f"pods {len(pods0)} across {L.across(base)}")

    # ── the counted cases
    t_w0 = time.time()
    uptime_w0 = uptime()
    pairs = [(v, c) for v in VALUES for c in CONDS]
    for v, c in pairs:
        run_case("sdk", leader, v, c, cl, leader)
    for m in [leader] + followers:
        for v, c in pairs:
            run_case("raw", m, v, c, None, leader)
    L.add_cli_context("e17", leader)
    for v, c in pairs:
        run_case("cli", leader, v, c, None, leader)
    end = L.snap_all()
    t_w1 = time.time()
    uptime_w1 = uptime()
    info("window", t0=t_w0, t1=t_w1, uptime_start=uptime_w0, uptime_end=uptime_w1, calls=len(RESULTS))
    expect("C", len(RESULTS) == 50, "50 counted calls were made", str(len(RESULTS)))

    # ── E4: the same answer with and without a matching if_version
    groups: dict = {}
    for r in RESULTS:
        groups.setdefault((r["transport"], r["ctrl"], r["v"]), {})[r["cond"]] = r["sig"]
    for key, g in sorted(groups.items()):
        expect("E4", g.get("N") == g.get("M"), f"{'/'.join(key)}: answer without and with a matching if_version is the same",
               f"N={g.get('N')} M={g.get('M')}" if g.get("N") != g.get("M") else f"{g.get('N')}")

    # ── E5: no container start or stop, pods unchanged
    ev = L.docker_events(t_w0 - 0.5, t_w1 + 0.5)
    with open(L.OUT / "docker-events.json", "w") as f:
        json.dump(ev, f, indent=1)
    for m in L.MACHINES:
        rows = ev[m]["rows"]
        life = [r for r in rows if r["action"] in L.LIFECYCLE]
        expect("E5", ev[m]["rc"] == 0 and not life, f"{m}: 0 container lifecycle events in the window ({t_w1 - t_w0:.0f} s)",
               f"rc {ev[m]['rc']}, {len(rows)} container events of which {len(life)} lifecycle: {[(r['action'], r['name']) for r in life][:6]}")
    expect("E5", end[leader]["api"]["pods"] == pods0, "the 2 pods have the same ids and fields after the window",
           "" if end[leader]["api"]["pods"] == pods0 else f"{pods0} -> {end[leader]['api']['pods']}")
    expect("E3", not L.diff_snap(base, end), "whole window: snapshot of m1, m2 and m4 equal to the one before the first case",
           f"differs: {L.diff_snap(base, end)}" if L.diff_snap(base, end) else f"history {end[leader]['api']['hist_ids']}")

    # ── beside the record: a stale if_version
    ver = end[leader]["api"]["version"]
    b0 = L.snap_all()
    r999 = call_raw(leader, 999, ver - 1)
    rx = call_raw(leader, "x", ver - 1)
    b1 = L.snap_all()
    expect("B1", (r999["status"], r999["code"]) == (409, "conflict"), "beside: stale if_version with 999 answers 409 conflict",
           f"{r999['status']} {r999['code']}: {r999['message'][:90]}")
    expect("B1", (rx["status"], rx["code"]) == (400, "invalid"), "beside: stale if_version with x answers 400 invalid",
           f"{rx['status']} {rx['code']}: {rx['message'][:90]}")
    expect("B1", not L.diff_snap(b0, b1), "beside: both leave the snapshot unchanged", f"differs {L.diff_snap(b0, b1)}")

    # ── beside the record: harness sensitivity, a rollback to an existing revision commits
    s0 = L.snap_all()
    r1 = s0[leader]["api"]["hist_ids"][-1]
    ver = s0[leader]["api"]["version"]
    t_b2 = time.time()
    try:
        d = cl.c.apps.rollback(APP, r1, if_version=ver)
        info("B2 rollback to the oldest revision", action=d.action, revision=d.revision)
        time.sleep(2)
        L.settle(cl, APP)
    except Exception as e:  # noqa: BLE001
        info("B2 rollback failed", error=f"{type(e).__name__}: {e}")
    s1 = L.snap_all()
    diff = L.diff_snap(s0, s1)
    expect("B2", len(s1[leader]["api"]["hist_ids"]) == len(s0[leader]["api"]["hist_ids"]) + 1 and s1[leader]["api"]["hist_ids"][0] > s0[leader]["api"]["hist_ids"][0],
           "beside: a rollback to an existing revision adds one revision to the history (the snapshot sees a commit)",
           f"history {len(s0[leader]['api']['hist_ids'])} -> {len(s1[leader]['api']['hist_ids'])}, differs {diff}")
    ev2 = L.docker_events(t_b2 - 0.5, time.time() + 0.5)
    with open(L.OUT / "docker-events-b2.json", "w") as f:
        json.dump(ev2, f, indent=1)
    life2 = {m: [r["action"] for r in ev2[m]["rows"] if r["action"] in L.LIFECYCLE] for m in L.MACHINES}
    expect("B2", sum(len(v) for v in life2.values()) > 0, "beside: the event reader sees the container lifecycle events of that rollback (pods replaced)",
           json.dumps(life2))
    cl.close()
    return 0


def cleanup() -> None:
    try:
        c = L.Cl(L.CTRL[0])
        c.c.apps.remove(APP)
        c.close()
    except Exception as e:  # noqa: BLE001
        say(f"cleanup: {type(e).__name__}: {str(e)[:100]}")


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR\n" + traceback.format_exc())
        rc = 2
    finally:
        info("end", uptime=uptime(), mode=ARGS.mode)
        if not ARGS.pilot:
            cleanup()
        text = L.summary_text()
        say("\n" + text)
        (L.OUT / "summary.txt").write_text(text + "\n")
    sys.exit(rc if rc else (1 if L.FAILS else 0))
