#!/usr/bin/env python3
"""IDM-002: a join retry keeps one identity and one charge, on a live cluster of 3 controllers (Docker machines of
``~/nca123/bin/live``).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 50 | --seed-list 99] [--out DIR]

The expectations are in ``expectations.md`` and were committed before the first counted run; this file only carries them
out. The admin key and the join tokens are held in memory and never printed or written. Exit 0 when every expectation of
every seed holds.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import hashlib
import json
import random
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=50)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness smoke test)")
ap.add_argument("--salt", default="", help="only for a rerun of a seed on a cluster that holds its install id already: another "
                "install id for the same draws")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-002"))
ARGS = ap.parse_args()

import lib  # noqa: E402
from lib import live  # noqa: E402

OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()
ROWS: list[dict] = []
SEEDS: list[dict] = []
CONTROLLERS = lib.CONTROLLERS
GW = live.SUBNET + ".1"
PORTS = {"m1": 17411, "m2": 17412, "m4": 17414}
TTLS = [10, 11, 12, 13, 14]


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def uptime():
    return open("/proc/loadavg").read().split()[0]


def expect(seed, name, cond, detail=""):
    cond = bool(cond)
    with LOCK:
        ROWS.append({"seed": seed, "name": name, "ok": cond, "detail": detail})
        print(f"{'PASS' if cond else 'FAIL'} seed={seed} {name} {detail}"[:600], flush=True)
    return cond


def state_read(machine, install_id, token_id):
    """One read of the stored state of a controller: the machine rows of the install, the token row, the machine count and
    the number of rows that hold the install's block."""
    q = (f"SELECT 'm',id,install_id,state,joined,token,block FROM machine WHERE install_id='{install_id}';"
         f"SELECT 't',id,uses_left,expires_at,state,role FROM token WHERE id='{token_id}';"
         f"SELECT 'n',count(*) FROM machine;"
         f"SELECT 'b',count(*) FROM machine WHERE block=(SELECT block FROM machine WHERE install_id='{install_id}');")
    rows = lib.sql(machine, q)
    out = {"machine": [dict(zip(("id", "install_id", "state", "joined", "token", "block"), r[1:])) for r in rows if r[0] == "m"],
           "token": None, "n": None, "block_rows": None, "t": time.time()}
    for r in rows:
        if r[0] == "t":
            out["token"] = dict(zip(("id", "uses_left", "expires_at", "state", "role"), r[1:]))
        elif r[0] == "n":
            out["n"] = int(r[1])
        elif r[0] == "b":
            out["block_rows"] = int(r[1])
    return out


def state_all(install_id, token_id):
    with cf.ThreadPoolExecutor(3) as ex:
        futs = {m: ex.submit(state_read, m, install_id, token_id) for m in CONTROLLERS}
        return {m: f.result() for m, f in futs.items()}


def api_machines(machine):
    ids, page = [], None
    while True:
        s, b = lib.api(machine, "GET", "/v3/machines" + (f"?page_token={page}" if page else ""))
        if s != 200:
            raise RuntimeError(f"GET /v3/machines on {machine}: {s}")
        ids += [m["id"] for m in b["items"]]
        page = b.get("next_page_token")
        if not page:
            return ids


def api_token(machine, token_id):
    page = None
    while True:
        s, b = lib.api(machine, "GET", "/v3/tokens" + (f"?page_token={page}" if page else ""))
        if s != 200:
            raise RuntimeError(f"GET /v3/tokens on {machine}: {s}")
        for t in b["items"]:
            if t["id"] == token_id:  # only the id, uses_left and expires_at are kept; the value is never read
                return {"id": t["id"], "uses_left": t.get("uses_left"), "expires_at": t.get("expires_at")}
        page = b.get("next_page_token")
        if not page:
            return None


def ident(answer):
    c = lib.cert_identity(answer["cert_pem"])
    return {"machine": answer["machine"], "block": answer["block"], "cluster_id": answer["cluster_id"],
            "subject": c["subject"], "sans": c["sans"], "issuer": c["issuer"], "serial": c["serial"]}


def body_diff(answers):
    """Top-level fields whose value is not the same in all answers (the certificate is compared by its parts above)."""
    keys = set().union(*[set(a) for a in answers])
    return sorted(k for k in keys if len({json.dumps(a.get(k), sort_keys=True) for a in answers}) > 1)


def run_seed(seed, relays, issuer):
    rng = random.Random(seed)
    ttl = rng.choice(TTLS)
    issuer_m = rng.choice(CONTROLLERS)
    first = rng.choice(CONTROLLERS)
    seq = CONTROLLERS[:] + [rng.choice(CONTROLLERS) for _ in range(2)]
    rng.shuffle(seq)
    gaps = [rng.uniform(0.05, 0.5) for _ in range(4)]
    late = rng.uniform(1.0, 2.0)
    bits = rng.getrandbits(128)
    if ARGS.salt:
        bits = random.Random(f"{seed}/{ARGS.salt}").getrandbits(128)
    install_id = uuid.UUID(int=bits, version=4)
    adv = f"{live.SUBNET}.{100 + seed % 100}"
    rec = {"seed": seed, "ttl_s": ttl, "issuer": issuer_m, "first": first, "retry_members": seq,
           "gaps": [round(g, 3) for g in gaps], "late_wait": round(late, 3), "install_id": str(install_id), "advertise": adv,
           "uptime_start": uptime(), "errors": []}
    say("SEED", **{k: rec[k] for k in ("seed", "ttl_s", "issuer", "first", "retry_members", "gaps", "late_wait", "install_id")})
    try:
        t_issue = time.time()  # taken before the invite call: the daemon counts the time to live from its arrival
        value, tok = lib.invite(issuer_m, ttl * 1000)
        rec["invite_s"] = round(time.time() - t_issue, 3)
        bearer = lib.bearer_of(value)
        tid = tok["id"]
        rec.update(token_id=tid, issued_at=t_issue, expires_at_issue=tok["expires_at"])
        body = lib.join_body(install_id, lib.new_csr(), adv)
        cctx = issuer.client_context()
        # P0
        mbefore = {m: set(api_machines(m)) for m in CONTROLLERS}
        before = state_all(install_id, tid)
        rec["before"] = before
        ns = {m: before[m]["n"] for m in CONTROLLERS}
        n0 = ns[CONTROLLERS[0]]
        tr = before[CONTROLLERS[0]]["token"]
        exp_ms = int(tr["expires_at"]) if tr else 0
        expect(seed, "P0", all(not before[m]["machine"] for m in CONTROLLERS) and len(set(ns.values())) == 1
               and all(before[m]["token"] == tr for m in CONTROLLERS) and tr["state"] == "active" and tr["role"] == "join"
               and tr["uses_left"] == "1" and abs(exp_ms - (t_issue + ttl) * 1000) < 1500,
               f"n0={n0} token={tr} expires_in_s={ttl} invite_and_confirm_s={rec['invite_s']}")
        # first request through the relay of `first`, answer dropped
        t_first = time.time()
        r1 = lib.post_join(GW, PORTS[first], bearer, body, cctx)
        rec["first_request"] = {k: r1.get(k) for k in ("t_send", "t_end", "received", "status", "error")}
        # commit seen on the 3 controllers
        seen, deadline = {}, time.time() + 10
        reads = {}
        while time.time() < deadline and len(seen) < 3:
            reads = state_all(install_id, tid)
            for m in CONTROLLERS:
                s = reads[m]
                if m not in seen and s["machine"] and s["token"] and s["token"]["uses_left"] == "0":
                    seen[m] = round(s["t"] - t_first, 3)
        rec["after_first"] = reads
        rec["commit_seen_after_first_s"] = seen
        entries = [e for e in relays[first].log if e.get("install_id") == str(install_id)]
        e1 = entries[0] if entries else {}
        a1 = e1.get("answer") if isinstance(e1.get("answer"), dict) else None
        expect(seed, "J1", len(entries) == 1 and e1.get("status") == 200 and a1 and {"machine", "block", "cert_pem"} <= set(a1)
               and e1.get("delivered") is False and r1["received"] == 0 and r1["status"] is None,
               f"relay={first} status={e1.get('status')} answer_bytes={e1.get('answer_bytes')} delivered={e1.get('delivered')} "
               f"client_received={r1['received']} client_end={r1['error']}")
        expect(seed, "J2", len(seen) == 3 and all(len(reads[m]["machine"]) == 1 and reads[m]["machine"][0]["joined"] == "0"
                                                  and reads[m]["machine"][0]["token"] == tid for m in CONTROLLERS),
               f"seen_after_first_request_s={seen}")
        # 5 retries, same body, through 3 different members; the 5th after the token's expiry
        tapi_first = {m: api_token(m, tid) for m in CONTROLLERS}
        tapi_pre5 = None
        retries = []
        for i, m in enumerate(seq):
            if i < 4:
                time.sleep(gaps[i])
            else:
                tapi_pre5 = {m2: api_token(m2, tid) for m2 in CONTROLLERS}  # still before the expiry
                wait = exp_ms / 1000 + late - time.time()
                if wait > 0:
                    time.sleep(wait)
            r = lib.post_join(GW, PORTS[m], bearer, body, cctx)
            retries.append({"i": i + 1, "member": m, **{k: r.get(k) for k in ("t_send", "t_end", "received", "status", "error")},
                            "body": r.get("body")})
        rec["retries"] = [{k: v for k, v in x.items() if k != "body"} for x in retries]
        t_end = time.time()
        time.sleep(1.5)
        final = state_all(install_id, tid)
        rec["final"] = final
        mapi = {m: api_machines(m) for m in CONTROLLERS}
        tapi_end = {m: api_token(m, tid) for m in CONTROLLERS}  # an expired token is not listed: kept as an observation
        rec["api"] = {"machines": {m: len(v) for m, v in mapi.items()}, "token_after_first": tapi_first,
                      "token_before_retry5": tapi_pre5, "token_after_expiry": tapi_end}
        all_entries = [e for m in CONTROLLERS for e in relays[m].log if e.get("install_id") == str(install_id)]
        all_entries.sort(key=lambda e: e["t_request"])
        rec["relay_entries"] = [{k: e.get(k) for k in ("relay", "t_accept", "t_request", "t_forward", "t_answer", "t_closed",
                                                         "t_delivered", "status", "answer_bytes", "request_sha", "delivered",
                                                         "error")} for e in all_entries]
        ok200 = all(x["status"] == 200 and isinstance(x["body"], dict) for x in retries)
        before_exp = [x["t_send"] < exp_ms / 1000 for x in retries[:4]]
        after_exp = retries[4]["t_send"] - exp_ms / 1000
        relay_after = (all_entries[-1].get("t_forward") or 0) - exp_ms / 1000 if all_entries else None
        expect(seed, "J3", ok200 and len(retries) == 5 and set(seq) == set(CONTROLLERS) and all(before_exp) and after_exp >= 1.0
               and relay_after is not None and relay_after > 1.0 and len(all_entries) == 6
               and sum(1 for e in all_entries if e.get("delivered") is False) == 1
               and sum(1 for e in all_entries if e.get("delivered") is True) == 5,
               f"statuses={[x['status'] for x in retries]} members={seq} before_expiry={before_exp} "
               f"retry5_after_expiry_s={after_exp:.2f} relay_forward_after_expiry_s={relay_after if relay_after is None else round(relay_after, 2)} "
               f"relay_entries={len(all_entries)} errors={[x['error'] for x in retries if x['error']]}")
        # J4
        answers = ([a1] if a1 else []) + [x["body"] for x in retries if isinstance(x["body"], dict)]
        ids = [ident(a) for a in answers if "cert_pem" in a] if len(answers) == 6 else []
        stored = final[CONTROLLERS[0]]["machine"][0] if final[CONTROLLERS[0]]["machine"] else {}
        one = lambda k: len({json.dumps(i[k]) for i in ids}) == 1  # noqa: E731
        expect(seed, "J4", len(ids) == 6 and all(one(k) for k in ("machine", "block", "cluster_id", "subject", "sans", "issuer"))
               and ids[0]["subject"] == f"CN={ids[0]['machine']}" and ids[0]["machine"] == stored.get("id")
               and ids[0]["block"] == stored.get("block"),
               f"answers={len(ids)} machine={ids[0]['machine'] if ids else None} block={ids[0]['block'] if ids else None} "
               f"subject={ids[0]['subject'] if ids else None} serials_distinct={len({i['serial'] for i in ids})} "
               f"fields_that_differ={body_diff(answers) if answers else None}")
        rec["answers"] = ids
        # J5
        agg = []
        for m in CONTROLLERS:
            f = final[m]
            agg.append(len(f["machine"]) == 1 and f["machine"][0]["joined"] == "0" and f["machine"][0]["token"] == tid
                       and (not ids or f["machine"][0]["block"] == ids[0]["block"]) and f["block_rows"] == 1 and f["n"] == n0 + 1
                       and len(mapi[m]) == n0 + 1 and len(set(mapi[m])) == n0 + 1)
        new_ids = {m: sorted(set(mapi[m]) - mbefore[m]) for m in CONTROLLERS}
        same_rows = len({json.dumps(final[m]["machine"], sort_keys=True) for m in CONTROLLERS}) == 1
        expect(seed, "J5", all(agg) and same_rows and ids and all(new_ids[m] == [ids[0]["machine"]] for m in CONTROLLERS),
               f"rows_for_install={[len(final[m]['machine']) for m in CONTROLLERS]} rows_with_block={[final[m]['block_rows'] for m in CONTROLLERS]} "
               f"machine_rows={[final[m]['n'] for m in CONTROLLERS]} (n0+1={n0 + 1}) api_machines={[len(mapi[m]) for m in CONTROLLERS]} "
               f"new_in_api={[new_ids[m] for m in CONTROLLERS]}")
        # J6
        tf = [final[m]["token"] for m in CONTROLLERS]
        expect(seed, "J6", tr["uses_left"] == "1" and all(reads[m]["token"]["uses_left"] == "0" for m in CONTROLLERS)
               and all(t["uses_left"] == "0" and t["state"] == "active" and t["expires_at"] == tr["expires_at"] for t in tf)
               and all(t[m] and str(t[m]["uses_left"]) == "0" and str(t[m]["expires_at"]) == tr["expires_at"]
                       for t in (tapi_first, tapi_pre5) for m in CONTROLLERS),
               f"uses_left before={tr['uses_left']} after_first={[reads[m]['token']['uses_left'] for m in CONTROLLERS]} "
               f"after_retries={[t['uses_left'] for t in tf]} api_after_first={[tapi_first[m]['uses_left'] if tapi_first[m] else None for m in CONTROLLERS]} "
               f"api_before_retry5={[tapi_pre5[m]['uses_left'] if tapi_pre5[m] else None for m in CONTROLLERS]} "
               f"api_lists_token_after_expiry={[bool(tapi_end[m]) for m in CONTROLLERS]}")
        rec["t_end"] = t_end
    except Exception as e:  # a fault of the harness or an unexpected answer: every row of the seed that was not made fails
        rec["errors"].append(f"{type(e).__name__}: {e}")
        say("EXC", seed=seed, error=rec["errors"][-1])
        done = {r["name"] for r in ROWS if r["seed"] == seed}
        for n in ("P0", "J1", "J2", "J3", "J4", "J5", "J6"):
            if n not in done:
                expect(seed, n, False, f"not reached: {rec['errors'][-1]}")
    rec["uptime_end"] = uptime()
    with LOCK:
        SEEDS.append(rec)
    return rec


def audit_lines():
    """The `machine.joined` audit lines of each controller's journal: (machine, actor token id, subject)."""
    out = []
    for m in CONTROLLERS:
        txt = live.mx(m, "sh", "-c", "journalctl -u nca --no-pager -o cat | grep 'audit action=\"machine.joined\"' || true", timeout=120)
        for ln in txt.splitlines():
            mm = re.search(r'subject="machine/(\w+)" actor="token/(\w+)"', ln)
            if mm:
                out.append((m, mm.group(2), mm.group(1)))
    return out


def main():
    t_all = time.time()
    print("load", uptime(), "start", time.strftime("%H:%M:%S", time.gmtime()), "UTC", flush=True)
    st = live.cli("m1", "cluster", "status")
    leader0 = st["leader_id"]
    say("PREFLIGHT", leader=leader0, voters=st["voter_ids"], quorum=st["quorum_available"], machines=st["machine_count"],
        daemon=lib.daemon_version())
    base = {m: lib.sql(m, "SELECT id,install_id,joined,token,block FROM machine ORDER BY id") for m in CONTROLLERS}
    shared = lib.new_shared()
    issuer = lib.make_issuer()
    relays = {m: lib.Relay(m, PORTS[m], shared, issuer=issuer) for m in CONTROLLERS}
    seeds = [int(x) for x in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    try:
        for s in seeds:
            run_seed(s, relays, issuer)
        time.sleep(2)
        # G1
        aud = audit_lines()
        tokens = {r["token_id"]: r for r in SEEDS if r.get("token_id")}
        per_token = {t: [a for a in aud if a[1] == t] for t in tokens}
        g1 = all(len(per_token[t]) == 1 and per_token[t][0][0] == tokens[t]["first"] for t in tokens)
        expect(0, "G1", g1 and len(tokens) == len(seeds),
               f"tokens={len(tokens)} audit_lines_per_token={sorted({len(v) for v in per_token.values()})} "
               f"in_first_members_journal={sum(1 for t in tokens if per_token[t] and per_token[t][0][0] == tokens[t]['first'])}")
        # G2
        fin = {m: lib.sql(m, "SELECT id,install_id,joined,token,block FROM machine ORDER BY id") for m in CONTROLLERS}
        tkn = {m: lib.sql(m, "SELECT id,uses_left,expires_at,state FROM token WHERE role LIKE 'join%' ORDER BY id") for m in CONTROLLERS}
        n_new = len(seeds)
        blocks = [r[4] for r in fin["m1"]]
        mine = {t for t in tokens}
        g2 = (fin["m1"] == fin["m2"] == fin["m4"] and tkn["m1"] == tkn["m2"] == tkn["m4"]
              and len(fin["m1"]) == len(base["m1"]) + n_new and len(set(blocks)) == len(blocks)
              and len({r[0] for r in fin["m1"]}) == len(fin["m1"])
              and all(r[1] == "0" for r in tkn["m1"] if r[0] in mine) and len([r for r in tkn["m1"] if r[0] in mine]) == len(mine))
        expect(0, "G2", g2, f"machine_rows={[len(fin[m]) for m in CONTROLLERS]} (baseline {len(base['m1'])} + {n_new}) "
                            f"distinct_blocks={len(set(blocks))} equal_tables={fin['m1'] == fin['m2'] == fin['m4']} "
                            f"token_rows_equal={tkn['m1'] == tkn['m2'] == tkn['m4']} "
                            f"uses_left_0={sum(1 for r in tkn['m1'] if r[0] in mine and r[1] == '0')}/{len(mine)}")
        st2 = live.cli("m1", "cluster", "status")
        expect(0, "G3", len(st["voter_ids"]) == 3 and st["quorum_available"] and st2["leader_id"] == leader0,
               f"leader_start={leader0} leader_end={st2['leader_id']} voters={st['voter_ids']} quorum_start={st['quorum_available']} "
               f"quorum_end={st2['quorum_available']} voters_end={st2['voter_ids']}")
    finally:
        for r in relays.values():
            r.close()
    fails = [r for r in ROWS if not r["ok"]]
    # outputs
    with open(OUT / "run.log", "a") as f:
        pass
    with gzip.open(OUT / "seeds.jsonl.gz", "wt") as f:
        for r in SEEDS:
            f.write(json.dumps(r, default=str, sort_keys=True) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\tname\tok\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{r['name']}\t{'PASS' if r['ok'] else 'FAIL'}\t{r['detail']}\n")
    with gzip.open(OUT / "relay-log.jsonl.gz", "wt") as f:
        for m in CONTROLLERS:
            for e in relays[m].log:
                e = dict(e)
                a = e.get("answer")
                if isinstance(a, dict):  # keep the identity fields and drop the certificate and CA bodies
                    e["answer"] = {k: (a[k] if k in ("machine", "block", "cluster_id") else f"<{len(json.dumps(a[k]))} bytes>") for k in a}
                f.write(json.dumps(e, default=str, sort_keys=True) + "\n")
    by = {}
    for r in ROWS:
        by.setdefault(r["name"], [0, 0])[0 if r["ok"] else 1] += 1
    secs = time.time() - t_all
    print("SUMMARY", json.dumps(by, sort_keys=True))
    print(f"{'PASS' if not fails else 'FAIL'}: {len(fails)} failure{'s' if len(fails) != 1 else ''} of {len(ROWS)} expectations over "
          f"{len(seeds)} seeds in {secs / 60:.1f} min; load {uptime()} at the end")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
