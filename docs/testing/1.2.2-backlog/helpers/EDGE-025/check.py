#!/usr/bin/env python3
"""EDGE-025 part A: tokens with zero uses or an expiry that is not in the future, live cluster of 3 controllers
(m1, m2, m4) and a worker (m3). Expectations: EXPECTATIONS.txt (fixed before the first run).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_WORK=... [NCA_SDK_SRC=...] python3 check.py OUT_DIR [--mode product|control]

Exit status 1 when any judged line fails (the control is expected to).
"""

from __future__ import annotations

import argparse
import json
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product")
ARGS = ap.parse_args()

import lib25 as L  # noqa: E402
from lib25 import expect, info, say  # noqa: E402

nca = L.nca
L.configure(["m1", "m2", "m4"], ARGS.out)


def sdk_case(cl: L.Cl, label: str, fn, kind: str, field: str | None):
    """kind 'val': exactly ValidationError naming field; kind 'type': exactly TypeError. 0 requests either way."""
    n0 = cl.n
    t0 = time.time()
    try:
        tok = fn()
        out = {"ok": True, "cls": None, "exact": None, "msg": "", "id": getattr(tok, "id", None),
               "uses_left": getattr(tok, "uses_left", None)}
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "cls": type(e).__name__, "exact": type(e), "msg": str(e)[:200], "path": getattr(e, "path", None)}
    out["requests"] = cl.n - n0
    out["t0"] = round(t0, 3)
    if kind == "val":
        good = out["exact"] is nca.ValidationError and field in out["msg"] and out["requests"] == 0
        expect("E1", good, f"sdk {label}: raises exactly ValidationError naming {field}, 0 requests sent",
               f"ok={out['ok']} cls={out['cls']} requests={out['requests']} path={out.get('path')} msg={out['msg'][:100]}"
               + (f" token id={out['id']} uses_left={out['uses_left']}" if out["ok"] else ""))
    else:
        expect("E1", out["exact"] is TypeError and out["requests"] == 0,
               f"sdk {label}: raises exactly TypeError (no such parameter), 0 requests sent",
               f"ok={out['ok']} cls={out['cls']} requests={out['requests']} msg={out['msg'][:100]}")
    return out


def raw_case(m: str, label: str, path: str, body: dict, field: str):
    res = L.raw(m, "POST", path, body)
    code, message, epath = L.err_of(res)
    named = (epath == field) if epath else (field in message)
    good = res["status"] == 400 and code == "invalid" and named
    s = L.safe(res)
    tid = L.confirm_if_issued(m, res)
    expect("E2", good, f"raw {m} POST {path} {label}: HTTP 400 invalid naming {field}",
           f"got {s['status']} code={s.get('code')} path={s.get('path')} msg={s.get('message', '')[:90]}"
           + (f" ISSUED id={s.get('id')} uses_left={s.get('uses_left')} confirmed" if tid else ""))
    return {"status": res["status"], "code": code, "path": epath, "t0": res["t0"], "t1": res["t1"], "issued": tid}


PREV = {"snap": None}


def EXP(t):
    """Token.expires_at (a datetime) in Unix milliseconds, or None."""
    return None if t.expires_at is None else t.expires_at.timestamp() * 1000


def judge_state(where: str, before: dict, after: dict) -> None:
    d = L.diff_snap(before, after)
    x = L.across(after)
    n = after[L.CTRL[0]]["api"]["list_n"]
    expect("E3", not d, f"{where}: tokens.list() count, stored token rows, event log (API and stored) and token audit lines "
           f"unchanged on m1, m2 and m4", f"differs: {d}" if d else f"list {n} tokens, events {after[L.CTRL[0]]['api']['events']}")
    expect("E3", not x, f"{where}: the three controllers agree after the call", f"differs: {x}" if x else "")


def main() -> int:
    info("start", mode=ARGS.mode, uptime=L.uptime(), sdk=str(__import__("os").environ.get("NCA_SDK_SRC", "tree")))
    leader = L.leader_machine()
    followers = [m for m in L.CTRL if m != leader]
    info("leader", leader=leader, followers=followers)
    st = L.live.cli(leader, "cluster", "status")
    expect("S", len(st.get("voter_ids", [])) == 3, "setup: the cluster has 3 voters", str(st.get("voter_ids")))
    cl = L.Cl(leader)
    base, waited = L.wait_equal()
    expect("S", not L.across(base), "setup: quiet, the 3 controllers agree", f"waited {waited:.1f} s")
    n0 = base[leader]["api"]["list_n"]
    info("baseline", tokens_listed=n0, events=base[leader]["api"]["events"], revision=base[leader]["api"]["revision"],
         token_rows=L.token_rows(base, leader), audit={m: base[m]["audit"] for m in L.CTRL})
    prev = base

    def step(where: str):
        nonlocal prev
        after = L.snap_all()
        judge_state(where, prev, after)
        prev = after

    # ── SDK through the leader
    c = cl.c
    sdk = [
        ("machines.invite(max_uses=0)", lambda: c.machines.invite(max_uses=0), "val", "max_uses"),
        ("machines.invite(max_uses=-1)", lambda: c.machines.invite(max_uses=-1), "val", "max_uses"),
        ('machines.invite(max_uses="x")', lambda: c.machines.invite(max_uses="x"), "val", "max_uses"),
    ]
    for dur in ("0s", "-5m", "15", "15q"):
        sdk.append((f'machines.invite(expires_in="{dur}")', lambda dur=dur: c.machines.invite(expires_in=dur), "val", "expires_in"))
    for dur in ("0s", "-5m", "15", "15q"):
        sdk.append((f'tokens.create(scope="join-as-worker", expires_in="{dur}")',
                    lambda dur=dur: c.tokens.create(scope="join-as-worker", expires_in=dur), "val", "scope"))
    for dur in ("0s", "-5m", "15", "15q"):
        sdk.append((f'tokens.create(scope="read", expires_in="{dur}")',
                    lambda dur=dur: c.tokens.create(scope="read", expires_in=dur), "val", "expires_in"))
    for v in (0, -1, "x"):
        sdk.append((f'tokens.create(scope="join-as-worker", max_uses={v!r})',
                    lambda v=v: c.tokens.create(scope="join-as-worker", max_uses=v), "type", None))
    sdk.append(('machines.invite(role="controller", max_uses=0)', lambda: c.machines.invite(role="controller", max_uses=0), "val", "max_uses"))
    for label, fn, kind, field in sdk:
        out = sdk_case(cl, label, fn, kind, field)
        step(f"sdk {label}")
        L.jl(kind="sdk", label=label, t0=out["t0"], cls=out["cls"], requests=out["requests"], msg=out["msg"][:120])

    # ── raw, through each of the 3 controllers
    raws = []
    for v in (0, -1, "x"):
        raws.append((f"role=worker max_uses={v!r}", "/v3/machines:invite", {"role": "worker", "max_uses": v}, "max_uses"))
    for v in (0, -300000, "15", "15q", "0s", "-5m"):
        raws.append((f"role=worker expires_in={v!r}", "/v3/machines:invite", {"role": "worker", "expires_in": v}, "expires_in"))
    raws.append(("role=controller max_uses=0", "/v3/machines:invite", {"role": "controller", "max_uses": 0}, "max_uses"))
    raws.append(("role=controller expires_in=0", "/v3/machines:invite", {"role": "controller", "expires_in": 0}, "expires_in"))
    for v in (0, -1, "x"):
        raws.append((f"scope=read max_uses={v!r}", "/v3/tokens", {"scope": "read", "max_uses": v}, "max_uses"))
    for v in (0, -300000, "15", "15q"):
        raws.append((f"scope=read expires_in={v!r}", "/v3/tokens", {"scope": "read", "expires_in": v}, "expires_in"))
    for v in (0, -1, "x"):
        raws.append((f"scope=join-as-worker max_uses={v!r}", "/v3/tokens", {"scope": "join-as-worker", "max_uses": v},
                     "scope" if v == 0 else "max_uses"))
    raws.append(("scope=join-as-worker expires_in=0", "/v3/tokens", {"scope": "join-as-worker", "expires_in": 0}, "scope"))
    order = [leader] + followers
    for m in order:
        role = "leader" if m == leader else "follower"
        for label, path, body, field in raws:
            out = raw_case(m, f"{label} ({role})", path, body, field)
            step(f"raw {m} {label}")
            L.jl(kind="raw", ctrl=m, role=role, label=label, **{k: v for k, v in out.items()})
    last_refused = prev
    expect("E3", not L.diff_snap(base, last_refused), "whole refusal window: state after the last refused call equals the baseline",
           f"differs {L.diff_snap(base, last_refused)}" if L.diff_snap(base, last_refused)
           else f"list {n0} tokens, events {base[leader]['api']['events']}")

    # ── smallest legal values, then the beside-the-record accepted calls.
    # A call that raises is a judged failure with its timeline (the issue request and the confirm request of the SDK), not a
    # harness stop: the 1 s lifetime of the token runs from the issue request.
    def timed(fn):
        cl.times.clear()
        t_req = time.time()
        try:
            return fn(), None, t_req, time.time()
        except Exception as e:  # noqa: BLE001
            return None, e, t_req, time.time()

    def timeline(t_req):
        return [f"{meth} {p} +{(a - t_req) * 1000:.0f}..{(b - t_req) * 1000:.0f} ms {cls or 'ok'}" for meth, p, a, b, cls in cl.times]

    before = L.snap_all()
    tok, err, t_req, t_ans = timed(lambda: c.machines.invite(max_uses=1, expires_in="1s"))
    if tok is None:
        info("smallest raised", cls=type(err).__name__, msg=str(err)[:160], timeline=timeline(t_req), total_ms=round((t_ans - t_req) * 1000))
        after = L.snap_all()
        new = [r for r in L.token_rows(after, leader) if r not in L.token_rows(before, leader)]
        expect("E4", False, 'machines.invite(max_uses=1, expires_in="1s") returns a join-as-worker Token with uses_left 1 and expires_at 1 s ahead',
               f"RAISED {type(err).__name__}: {str(err)[:100]}; call took {(t_ans - t_req) * 1000:.0f} ms; {'; '.join(timeline(t_req))}; "
               f"new stored rows on {leader}: {new}")
        expect("E4", False, "tokens.list() read before the token expired lists it with uses_left 1 (NOT OBSERVED: no token was returned)", "")
    else:
        lst = c.tokens.list()
        t_list = time.time()
        tid = tok.id
        info("smallest", id=tid, scope=tok.scope, uses_left=tok.uses_left, expires_at=EXP(tok), t_req=round(t_req, 3),
             t_ans=round(t_ans, 3), t_list=round(t_list, 3), value_present=tok.value is not None, timeline=timeline(t_req))
        after = L.snap_all()
        expect("E4", tok.scope == "join-as-worker" and tok.uses_left == 1 and EXP(tok) is not None
               and t_req * 1000 <= EXP(tok) <= t_ans * 1000 + 1500,
               'machines.invite(max_uses=1, expires_in="1s") returns a join-as-worker Token with uses_left 1 and expires_at 1 s ahead',
               f"scope={tok.scope} uses_left={tok.uses_left} expires_at-t_req={EXP(tok) - t_req * 1000:.0f} ms; call took {(t_ans - t_req) * 1000:.0f} ms")
        listed = [t for t in lst if t.id == tid]
        if t_list * 1000 < EXP(tok):
            expect("E4", len(listed) == 1 and listed[0].uses_left == 1 and listed[0].scope == "join-as-worker",
                   "tokens.list() read before the token expired lists it with uses_left 1",
                   f"listed {len(listed)}, uses_left={listed[0].uses_left if listed else None}, list read {EXP(tok) - t_list * 1000:.0f} ms "
                   f"before expiry, list length {len(lst)} against baseline {n0}")
            expect("E4", len(lst) == n0 + 1, "tokens.list() count is the baseline + 1", f"{len(lst)} against {n0} + 1")
        else:
            info("not observed: list read after expiry", late_ms=round(t_list * 1000 - EXP(tok)))
            expect("E4", False, "tokens.list() read before the token expired lists it with uses_left 1 (NOT OBSERVED: list read after expiry)",
                   f"late by {t_list * 1000 - EXP(tok):.0f} ms")
        for m in L.CTRL:
            rows = [r for r in L.token_rows(after, m) if tid in r]
            want = len(L.token_rows(before, m)) + 1
            ok = len(rows) == 1 and "'join-as-worker'" in rows[0] and "'active'" in rows[0] and rows[0].rstrip().split(",")[-1] == "1"
            expect("E4", ok and len(L.token_rows(after, m)) == want, f"{m}: stored token rows +1 and the row is active, join-as-worker, uses_left 1",
                   f"row={rows[0] if rows else None} rows {len(L.token_rows(before, m))} -> {len(L.token_rows(after, m))}")
        expect("E4", L.total_audit(after, "created") == L.total_audit(before, "created") + 1
               and L.total_audit(after, "confirmed") == L.total_audit(before, "confirmed") + 1,
               "readers see the accepted call: audit token.created +1 and token.confirmed +1 over the 3 controllers",
               f"created {L.total_audit(before, 'created')} -> {L.total_audit(after, 'created')}, confirmed "
               f"{L.total_audit(before, 'confirmed')} -> {L.total_audit(after, 'confirmed')}; events {before[leader]['api']['events']} -> "
               f"{after[leader]['api']['events']}; stored events {before[leader]['db'].splitlines()[-1]} -> {after[leader]['db'].splitlines()[-1]}")

    before = after
    t2, err, t_req, t_ans = timed(lambda: c.tokens.create(scope="read", expires_in="1s"))
    after = L.snap_all()
    if t2 is None:
        expect("B1", False, 'beside: tokens.create(scope="read", expires_in="1s") is accepted, expires_at 1 s ahead',
               f"RAISED {type(err).__name__}: {str(err)[:100]}; call took {(t_ans - t_req) * 1000:.0f} ms; {'; '.join(timeline(t_req))}")
    else:
        expect("B1", t2.scope == "read" and EXP(t2) is not None and t_req * 1000 <= EXP(t2) <= t_ans * 1000 + 1500,
               'beside: tokens.create(scope="read", expires_in="1s") is accepted, expires_at 1 s ahead',
               f"scope={t2.scope} expires_at-t_req={(EXP(t2) or 0) - t_req * 1000:.0f} ms; call took {(t_ans - t_req) * 1000:.0f} ms")
        expect("B1", all(len(L.token_rows(after, m)) == len(L.token_rows(before, m)) + 1 for m in L.CTRL),
               "beside: stored token rows +1 on each controller", f"{len(L.token_rows(before, leader))} -> {len(L.token_rows(after, leader))}")

    before = after
    t3, err, t_req, t_ans = timed(lambda: c.machines.invite(expires_in=15))
    after = L.snap_all()
    if t3 is None:
        expect("B2", False, "beside: machines.invite(expires_in=15) (integer seconds, README row PYEDGE-004) is accepted, expires_at 15 s ahead",
               f"RAISED {type(err).__name__}: {str(err)[:100]}; {'; '.join(timeline(t_req))}")
    else:
        expect("B2", t3.scope == "join-as-worker" and EXP(t3) is not None
               and t_req * 1000 + 14000 <= EXP(t3) <= t_ans * 1000 + 16500,
               "beside: machines.invite(expires_in=15) (integer seconds, README row PYEDGE-004) is accepted, expires_at 15 s ahead",
               f"expires_at-t_req={(EXP(t3) or 0) - t_req * 1000:.0f} ms")
        # B3 sensitivity of the readers, on a call that cannot expire before the snapshot is read
        expect("B3", all(len(L.token_rows(after, m)) == len(L.token_rows(before, m)) + 1 for m in L.CTRL)
               and L.total_audit(after, "created") == L.total_audit(before, "created") + 1
               and L.total_audit(after, "confirmed") == L.total_audit(before, "confirmed") + 1,
               "readers see an accepted call (15 s token): stored token rows +1 on each controller, audit token.created +1 and token.confirmed +1",
               f"rows {len(L.token_rows(before, leader))} -> {len(L.token_rows(after, leader))}; created {L.total_audit(before, 'created')} -> "
               f"{L.total_audit(after, 'created')}; confirmed {L.total_audit(before, 'confirmed')} -> {L.total_audit(after, 'confirmed')}; "
               f"events {before[leader]['api']['events']} -> {after[leader]['api']['events']}")
    cl.close()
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
