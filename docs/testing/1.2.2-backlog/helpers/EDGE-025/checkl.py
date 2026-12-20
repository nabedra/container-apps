#!/usr/bin/env python3
"""EDGE-025 part L: `nca token create --scope join-as-worker --max-uses 0` and the related command line calls on a live
cluster of 1 VM (m1 ran `nca init`, nothing joined). Expectations: EXPECTATIONS.txt, "PART L" (fixed before the first run).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_WORK=... python3 checkl.py OUT_DIR [--mode product|control]
Exit status 1 when any judged line fails (the control is expected to).

The stdout of a CLI call is never stored (an accepted call prints a token): only its length is judged.
"""

from __future__ import annotations

import argparse
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product")
ARGS = ap.parse_args()

import lib25 as L  # noqa: E402
from lib25 import expect, info, say  # noqa: E402

L.configure(["m1"], ARGS.out)
PREV = {"snap": None}


def usage_refusal(o: dict) -> bool:
    return o["rc"] == 2 and "usage" in o["stderr"].lower()


def case(tag: str, label: str, args: list[str], where: str, *, kind: str, field: str | None = None) -> dict:
    """kind: 'refused' (rc != 0, stdout empty, stderr names field when given), 'parser' (also rc 2 and a usage text)."""
    before = PREV["snap"]
    o = L.run_cli(args, machine="m1" if where == "socket" else None)
    after = L.snap_all()
    d = L.diff_snap(before, after)
    name = f"[{where}] nca {' '.join(args)}"
    expect(tag, o["rc"] not in (0, None), f"{label} {name}: exits non-zero", f"rc={o['rc']} in {o['t1'] - o['t0']:.2f} s")
    expect(tag, o["stdout_len"] == 0, f"{label} {name}: stdout empty", f"stdout length {o['stdout_len']}")
    if kind == "parser":
        expect(tag, usage_refusal(o), f"{label} {name}: parser refusal, exit 2 and a usage text on stderr",
               f"rc={o['rc']} stderr={o['stderr'][:160]!r}")
    if field:
        expect(tag, field in o["stderr"], f"{label} {name}: stderr names {field}", f"stderr={o['stderr'][:160]!r}")
    expect(tag, not d, f"{label} {name}: tokens.list(), stored token rows, event log and token audit lines unchanged on m1",
           f"differs: {d}" if d else f"list {after['m1']['api']['list_n']} tokens, events {after['m1']['api']['events']}")
    L.jl(kind="cli", tag=tag, args=args, where=where, rc=o["rc"], stdout_len=o["stdout_len"], stderr=o["stderr"][:300], diff=d,
         t0=o["t0"], t1=o["t1"], uptime=L.uptime())
    PREV["snap"] = after
    return o


def main() -> int:
    info("start", mode=ARGS.mode, uptime=L.uptime())
    st = L.live.cli("m1", "cluster", "status")
    info("cluster", voters=st.get("voter_ids"), leader=st.get("leader_id"))
    expect("S", len(st.get("voter_ids", [])) == 1, "setup: the cluster has exactly 1 voter", str(st.get("voter_ids")))
    base, waited = L.wait_equal()
    info("baseline", waited=round(waited, 1), tokens_listed=base["m1"]["api"]["list_n"], events=base["m1"]["api"]["events"],
         token_rows=L.token_rows(base, "m1"), audit=base["m1"]["audit"])
    PREV["snap"] = base
    L.add_cli_context("e25l", "m1")

    case("L1", "L1", ["token", "create", "--scope", "join-as-worker", "--max-uses", "0"], "socket", kind="parser")
    case("L1", "L1", ["token", "create", "--scope", "join-as-worker", "--max-uses", "0"], "remote", kind="parser")
    case("L2", "L2", ["machine", "invite", "--max-uses", "0"], "socket", kind="refused", field="max-uses")
    case("L2", "L2", ["machine", "invite", "--max-uses", "0"], "remote", kind="refused", field="max-uses")
    case("L3", "L3", ["machine", "invite", "--max-uses=-1"], "socket", kind="parser")
    case("L3", "L3", ["machine", "invite", "--max-uses", "x"], "socket", kind="parser")
    case("L3", "L3", ["machine", "invite", "--role", "controller", "--max-uses", "0"], "socket", kind="refused", field="max-uses")
    for v in ("0s", "-5m", "15q"):
        case("L4", "L4", ["machine", "invite", f"--expires-in={v}"], "socket", kind="refused")
        case("L4", "L4", ["token", "create", "--scope", "read", f"--expires-in={v}"], "socket", kind="refused")
    end_refused = PREV["snap"]
    expect("L2", not L.diff_snap(base, end_refused), "whole refusal window: state equals the baseline",
           f"differs {L.diff_snap(base, end_refused)}" if L.diff_snap(base, end_refused) else f"list {base['m1']['api']['list_n']} tokens")
    # R5: `15` is read as the record writes it, a duration without a unit. The CLI is expected to accept it (source reading).
    case("L4", "L4 (R5)", ["machine", "invite", "--expires-in=15"], "socket", kind="refused")
    case("L4", "L4 (R5)", ["token", "create", "--scope", "read", "--expires-in=15"], "socket", kind="refused")
    info("waiting for the 15 s tokens of the two accepted calls (if any) to expire")
    time.sleep(17)
    PREV["snap"] = L.snap_all()
    # L5 smallest legal values on the command line
    before = PREV["snap"]
    o = L.run_cli(["machine", "invite", "--max-uses", "1", "--expires-in", "1s"], machine="m1")
    after = L.snap_all()
    expect("L5", o["rc"] == 0, "nca machine invite --max-uses 1 --expires-in 1s exits 0", f"rc={o['rc']} stdout length {o['stdout_len']} stderr={o['stderr'][:100]!r}")
    new_rows = [r for r in L.token_rows(after, "m1") if r not in L.token_rows(before, "m1")]
    expect("L5", len(new_rows) == 1 and "'join-as-worker'" in new_rows[0] and "'active'" in new_rows[0]
           and new_rows[0].rstrip().split(",")[-1] == "1",
           "stored: one new token row, active, join-as-worker, uses_left 1", f"new rows {new_rows}")
    expect("L5", L.total_audit(after, "created") == L.total_audit(before, "created") + 1
           and L.total_audit(after, "confirmed") == L.total_audit(before, "confirmed") + 1,
           "readers see the accepted call: audit token.created +1 and token.confirmed +1",
           f"created {L.total_audit(before, 'created')} -> {L.total_audit(after, 'created')}, confirmed "
           f"{L.total_audit(before, 'confirmed')} -> {L.total_audit(after, 'confirmed')}; events {before['m1']['api']['events']} -> "
           f"{after['m1']['api']['events']}")
    info("end", uptime=L.uptime())
    return 0


if __name__ == "__main__":
    rc = 2
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR\n" + traceback.format_exc())
        rc = 2
    finally:
        text = L.summary_text()
        say("\n" + text)
        (L.OUT / "summary.txt").write_text(text + "\n")
    sys.exit(rc if rc else (1 if L.FAILS else 0))
