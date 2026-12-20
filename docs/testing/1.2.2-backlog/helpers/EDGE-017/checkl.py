#!/usr/bin/env python3
"""EDGE-017 part L: `nca app rollback APP 999` on a live cluster of 1 VM (m1 ran `nca init`, nothing joined).
Expectations: EXPECTATIONS.txt, section "LIVE CLUSTER OF 1 VM" (fixed before the first run).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_WORK=... python3 checkl.py OUT_DIR [--mode product|control]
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
ARGS = ap.parse_args()

import lib17 as L  # noqa: E402
from lib17 import expect, info, say  # noqa: E402

APP = "e17-solo"
L.configure(["m1"], ["m1"], APP, ARGS.out)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def case(label: str, rev: int, with_version: bool, where: str) -> None:
    before = L.snap_all()
    ifv = before["m1"]["api"]["version"] if with_version else None
    args = ["app", "rollback", APP, str(rev)] + (["--if-version", str(ifv)] if ifv is not None else [])
    t0 = time.time()
    o = L.run_cli(args, machine="m1" if where == "socket" else None)
    after = L.snap_all()
    d = L.diff_snap(before, after)
    name = f"{label} [{where}] nca app rollback {APP} {rev}" + (" --if-version <matching>" if with_version else "")
    expect("L1", o["rc"] not in (0, None), f"{name}: exits non-zero", f"rc={o['rc']} in {o['t1'] - o['t0']:.2f} s")
    expect("L1", o["stderr"].startswith("error: not_found: ") and o["stdout"] == "", f"{name}: stderr 'error: not_found: ...', stdout empty",
           f"stderr={o['stderr'][:100]!r} stdout={o['stdout'][:40]!r}")
    expect("L2", not d, f"{name}: history, apps.get, events, pod and stored state unchanged",
           f"differs: {d}" if d else f"history ids {after['m1']['api']['hist_ids']} events {after['m1']['api']['events']}")
    L.jl(kind="case", label=label, rev=rev, if_version=ifv, where=where, t0=round(t0, 3), answer=o, diff=d, uptime=uptime())


def main() -> int:
    info("start", mode=ARGS.mode, uptime=uptime())
    cl = L.Cl("m1")
    st = L.live.cli("m1", "cluster", "status")
    info("cluster", voters=st.get("voter_ids"), leader=st.get("leader_id"))
    expect("S", len(st.get("voter_ids", [])) == 1, "setup: the cluster has exactly 1 voter", str(st.get("voter_ids")))
    revs = []
    for v in ("a", "b", "c"):
        d = cl.c.deploy(L.mk(APP, 1, v))
        w = L.settle(cl, APP)
        revs.append(d.revision)
        info("deploy", v=v, action=d.action, revision=d.revision, settle_seconds=round(w, 1))
    base, w = L.wait_equal()
    hist = base["m1"]["api"]["hist_ids"]
    expect("S", len(hist) == 3 and hist[0] < 998, "setup: apps.history has 3 revisions, newest < 998", f"{hist}")
    L.add_cli_context("e17l", "m1")
    t_w0 = time.time()
    case("L1a", 999, False, "socket")
    case("L1b", 999, False, "remote")
    case("L1c", 999, True, "socket")
    case("L1d", 999, True, "remote")
    case("L3", 0, False, "socket")
    t_w1 = time.time()
    end = L.snap_all()
    expect("L2", not L.diff_snap(base, end), "whole window: snapshot equal to the one before the first call",
           f"differs {L.diff_snap(base, end)}" if L.diff_snap(base, end) else f"history {end['m1']['api']['hist_ids']}")
    ev = L.docker_events(t_w0 - 0.5, t_w1 + 0.5)
    with open(L.OUT / "docker-events.json", "w") as f:
        json.dump(ev, f, indent=1)
    life = [r for r in ev["m1"]["rows"] if r["action"] in L.LIFECYCLE]
    expect("L2", ev["m1"]["rc"] == 0 and not life, f"m1: 0 container lifecycle events in the window ({t_w1 - t_w0:.0f} s)",
           f"{len(ev['m1']['rows'])} container events, {len(life)} lifecycle: {[(r['action'], r['name']) for r in life][:6]}")
    info("window", t0=t_w0, t1=t_w1, uptime_end=uptime())
    cl.close()
    return 0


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
        try:
            c = L.Cl("m1")
            c.c.apps.remove(APP)
            c.close()
        except Exception as e:  # noqa: BLE001
            say(f"cleanup: {type(e).__name__}: {str(e)[:100]}")
        text = L.summary_text()
        say("\n" + text)
        (L.OUT / "summary.txt").write_text(text + "\n")
    sys.exit(rc if rc else (1 if L.FAILS else 0))
