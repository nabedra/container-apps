#!/usr/bin/env python3
"""CON-001, seeds: concurrent joins never exceed a token's uses, on the live cluster of 3 controllers.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 100 | --seed-list 9001] [--salt X] [--out DIR]

Per seed 4 groups with their own tokens: worker max_uses 2 with 6 joiners (W2), worker 1 with 5 (W1), controller 2 with 6 (C2),
controller 1 with 5 (C1). The expectations are in ``expectations.md`` (written before the counted run); this file carries them
out. The admin key and the join tokens are held in memory and never printed or written. Exit 0 when every row holds.
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import re
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=100)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness smoke test)")
ap.add_argument("--salt", default="", help="other install ids for the same draws (a rerun on a cluster that holds them)")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "CON-001"))
ap.add_argument("--no-capture", action="store_true")
ARGS = ap.parse_args()

import lib  # noqa: E402
from lib import live  # noqa: E402

OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
CONTROLLERS = lib.CONTROLLERS
GROUPS = [("W2", "worker", 2, 6), ("W1", "worker", 1, 5), ("C2", "controller", 2, 6), ("C1", "controller", 1, 5)]
ROLE_ROW = {"worker": "join", "controller": "join-control-plane"}
ROWS: list[dict] = []
SEEDS: list[dict] = []
EARLY = "join token has no uses left"      # the receiving node's own check (cluster/mod.rs)
STATEM = "the join token has no uses left"  # the state machine's check (state/machines.rs)


def say(tag, **fields):
    print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def uptime():
    return open("/proc/loadavg").read().split()[0]


def expect(seed, name, cond, detail=""):
    cond = bool(cond)
    ROWS.append({"seed": seed, "name": name, "ok": cond, "detail": detail})
    print(f"{'PASS' if cond else 'FAIL'} seed={seed} {name} {detail}"[:700], flush=True)
    return cond


def classify(message, error):
    m = message or ""
    if "the join token has no uses left" in m:
        return "state-machine: no uses left"
    if "join token has no uses left" in m:
        return "receiving node: no uses left"
    return (m or error or "")[:60]


# ------------------------------------------------------------------------------------------------ draws
def draws(seed):
    rng = random.Random(seed)
    order = GROUPS[:]
    rng.shuffle(order)
    plan = []
    for gi, (name, role, n, j) in enumerate(order):
        issuer = rng.choice(CONTROLLERS)
        base = CONTROLLERS[:]
        rng.shuffle(base)
        nodes = [base[i % 3] for i in range(j)]
        rng.shuffle(nodes)
        offsets = [rng.randint(0, 2000) for _ in range(j)]
        bits = [rng.getrandbits(128) for _ in range(j)]
        if ARGS.salt:
            r2 = random.Random(f"{seed}/{ARGS.salt}/{name}")
            bits = [r2.getrandbits(128) for _ in range(j)]
        plan.append({"group": name, "role": role, "max_uses": n, "joiners": j, "issuer": issuer, "nodes": nodes,
                     "offsets_us": offsets, "install_ids": [str(uuid.UUID(int=b, version=4)) for b in bits]})
    return plan


def machine_table(st):
    return sorted(st["machines"])


def run_seed(seed):
    plan = draws(seed)
    rec = {"seed": seed, "uptime_start": uptime(), "plan": plan, "errors": []}
    say("SEED", seed=seed, order=[p["group"] for p in plan], issuers=[p["issuer"] for p in plan],
        nodes={p["group"]: p["nodes"] for p in plan}, offsets_us={p["group"]: p["offsets_us"] for p in plan})
    try:
        # tokens
        toks = {}
        for p in plan:
            value, tok = lib.invite(p["issuer"], p["role"], 180_000, p["max_uses"])
            toks[p["group"]] = (lib.bearer_of(value), tok["id"])
            del value
            p["token_id"] = tok["id"]
        ids = [p["token_id"] for p in plan]
        pre = {m: lib.read_state(m, ids) for m in CONTROLLERS}
        n0 = {m: len(pre[m]["machines"]) for m in CONTROLLERS}
        installs_all = {i for p in plan for i in p["install_ids"]}
        rec["n0"] = n0
        for p in plan:
            g, tid = p["group"], p["token_id"]
            okA = (len(set(n0.values())) == 1)
            det = []
            for m in CONTROLLERS:
                t = pre[m]["tokens"].get(tid)
                good = (t is not None and t["uses_left"] == str(p["max_uses"]) and t["state"] == "active"
                        and t["role"] == ROLE_ROW[p["role"]]
                        and not any(r[1] in installs_all for r in pre[m]["machines"]))
                okA = okA and good
                det.append(f"{m}:{t['uses_left'] if t else None}/{t['state'] if t else None}/{t['role'] if t else None}")
            expect(seed, f"{g}.A", okA, f"max_uses={p['max_uses']} n0={n0} " + " ".join(det))
        # the races, one group after the other
        last_end = 0
        for p in plan:
            g = p["group"]
            bearer, tid = toks[g]
            joiners = []
            for i in range(p["joiners"]):
                adv = f"{live.SUBNET}.{100 + (seed * 7 + i * 3 + len(joiners)) % 100}"
                body = lib.join_body(p["install_ids"][i], adv, f"{seed}-{g}-{i}")
                joiners.append(lib.Joiner(p["nodes"][i], p["install_ids"][i], p["offsets_us"][i], body, bearer))
            load0 = uptime()
            lib.release(joiners)
            p["load"] = load0
            last_end = max(last_end, max(j.t_end for j in joiners))
            p["joiners_out"] = [{"node": j.node, "install_id": j.install_id, "offset_us": j.offset_us, "port": j.port,
                                 "t_send_ns": j.t_send, "t_first_ns": j.t_first, "t_end_ns": j.t_end, "status": j.status,
                                 "machine": j.machine, "block": j.block, "message": j.message, "error": j.error,
                                 "bytes": j.length} for j in joiners]
            sends = [j.t_send for j in joiners]
            spread_us = (max(sends) - min(sends)) / 1000.0
            firsts = [j.t_first for j in joiners if j.t_first]
            p["spread_us"] = round(spread_us, 1)
            p["first_answer_after_last_send_us"] = round((min(firsts) - max(sends)) / 1000.0, 1) if firsts else None
            expect(seed, f"{g}.B1", spread_us <= 5000 and set(j.node for j in joiners) == set(CONTROLLERS),
                   f"spread_us={spread_us:.1f} nodes={dict(Counter(j.node for j in joiners))} load={load0}")
            expect(seed, f"{g}.B2", bool(firsts) and min(firsts) > max(sends),
                   f"last_send_to_first_answer_us={p['first_answer_after_last_send_us']} first_answer_after_first_send_us="
                   f"{round((min(firsts) - min(sends)) / 1000.0, 1) if firsts else None}")
            wins = [j for j in joiners if j.status == 200]
            loses = [j for j in joiners if j.status != 200]
            okC = (len(wins) == p["max_uses"] and all(j.machine and j.block for j in wins)
                   and len({j.machine for j in wins}) == len(wins) and len({j.block for j in wins}) == len(wins)
                   and all(j.status is not None and j.status >= 400 and not j.machine and not j.block for j in loses))
            kinds = Counter(f"{j.status}:{classify(j.message, j.error)}" for j in loses)
            p["answers"] = {"ok": len(wins), "rejected": dict(kinds)}
            expect(seed, f"{g}.C", okC, f"200s={len(wins)}/{p['max_uses']} rejected={dict(kinds)} "
                   f"statuses={dict(Counter(j.status for j in joiners))}")
        # settle: at least 1 s after the last answer, then until the 3 controllers agree
        time.sleep(max(0.0, 1.0 - (time.time_ns() - last_end) / 1e9))
        t_settle = time.time()
        post = None
        while True:
            post = {m: lib.read_state(m, ids) for m in CONTROLLERS}
            tables = [machine_table(post[m]) for m in CONTROLLERS]
            if tables[0] == tables[1] == tables[2] or time.time() - t_settle > 15:
                break
            time.sleep(0.5)
        rec["settle_s"] = round(time.time() - t_settle, 2)
        total = sum(p["max_uses"] for p in plan)
        for p in plan:
            g, tid = p["group"], p["token_id"]
            wins = [j for j in p["joiners_out"] if j["status"] == 200]
            win_ids = {j["install_id"]: (j["machine"], j["block"]) for j in wins}
            lose_ids = {j["install_id"] for j in p["joiners_out"] if j["status"] != 200}
            okD, okE, det = True, True, []
            for m in CONTROLLERS:
                rows = [r for r in post[m]["machines"] if r[3] == tid]
                got = {r[1]: (r[0], r[4]) for r in rows}
                norm = {k: (int(v[0], 16), v[1]) for k, v in got.items()}
                exp = {k: (int(v[0], 16), v[1]) for k, v in win_ids.items() if v[0]}
                lose_rows = [r for r in post[m]["machines"] if r[1] in lose_ids]
                lose_blocks = [r for r in post[m]["machines"] if r[4] in {j["block"] for j in p["joiners_out"] if j["block"] and j["status"] != 200}]
                good = len(rows) == p["max_uses"] and norm == exp and not lose_rows and not lose_blocks
                okD = okD and good
                t = post[m]["tokens"].get(tid)
                goodE = t is not None and t["uses_left"] == "0" and t["state"] == "active"
                okE = okE and goodE
                det.append(f"{m}:rows={len(rows)} uses_left={t['uses_left'] if t else None}")
            expect(seed, f"{g}.D", okD, "token_rows/answers match; losers have no row " + " ".join(det))
            expect(seed, f"{g}.E", okE, f"uses_left 0 and state active on 3 controllers; settle_s={rec['settle_s']}")
        okF = (machine_table(post["m1"]) == machine_table(post["m2"]) == machine_table(post["m3"])
               and {k: (v["uses_left"], v["state"], v["role"], v["expires_at"]) for k, v in post["m1"]["tokens"].items()}
               == {k: (v["uses_left"], v["state"], v["role"], v["expires_at"]) for k, v in post["m2"]["tokens"].items()}
               == {k: (v["uses_left"], v["state"], v["role"], v["expires_at"]) for k, v in post["m3"]["tokens"].items()})
        expect(seed, "F", okF, f"rows after: {[len(post[m]['machines']) for m in CONTROLLERS]} before: {list(n0.values())[0]}")
        rows1 = post["m1"]["machines"]
        okS = (len(rows1) == n0["m1"] + total and len({r[4] for r in rows1}) == len(rows1)
               and all(post[m]["identities"] == len(post[m]["machines"]) for m in CONTROLLERS))
        expect(seed, "S", okS, f"growth={len(rows1) - n0['m1']}/{total} distinct_blocks={len({r[4] for r in rows1})}/{len(rows1)} "
               f"identities={[post[m]['identities'] for m in CONTROLLERS]}")
        rec["growth"] = len(rows1) - n0["m1"]
    except Exception as e:  # noqa: BLE001
        rec["errors"].append(f"{type(e).__name__}: {e}")
        expect(seed, "HARNESS", False, f"{type(e).__name__}: {e}")
    rec["uptime_end"] = uptime()
    return rec


def audit_counts(token_ids):
    """`machine.joined` audit lines of the 3 controllers' journals per token id."""
    c = Counter()
    for m in CONTROLLERS:
        txt = live.mx(m, "sh", "-c", "journalctl -u nca --no-pager -o cat | grep 'audit action=\"machine.joined\"' || true", timeout=300)
        for ln in txt.splitlines():
            mm = re.search(r'subject="machine/(\w+)" actor="token/(\w+)"', ln)
            if mm and mm.group(2) in token_ids:
                c[mm.group(2)] += 1
    return c


def main():
    t_all = time.time()
    print("load", uptime(), "start", time.strftime("%H:%M:%S", time.gmtime()), "UTC", flush=True)
    st0 = live.cli("m1", "cluster", "status")
    say("PREFLIGHT", leader=st0["leader_id"], voters=st0["voter_ids"], quorum=st0["quorum_available"], machines=st0["machine_count"],
        version=lib.daemon_version())
    seeds = [int(x) for x in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    state0 = lib.read_state("m1", [])
    if not ARGS.no_capture:
        lib.cap_start()
    for seed in seeds:
        SEEDS.append(run_seed(seed))
    conns = lib.cap_stop() if not ARGS.no_capture else None
    # server-side arrival of the requests (packet captures)
    if conns:
        diffs, srv_spreads = [], []
        for rec in SEEDS:
            for p in rec["plan"]:
                if "joiners_out" not in p:
                    continue
                arr = []
                for j in p["joiners_out"]:
                    t, n = lib.arrival(conns, j["node"], j["port"], j["t_send_ns"], j["t_end_ns"])
                    j["arrive_ns"], j["arrive_bytes"] = t, n
                    if t:
                        arr.append(t)
                        diffs.append((t - j["t_send_ns"]) / 1000.0)
                p["server_spread_us"] = round((max(arr) - min(arr)) / 1000.0, 1) if len(arr) == len(p["joiners_out"]) else None
                if p["server_spread_us"] is not None:
                    srv_spreads.append(p["server_spread_us"])
        say("CAPTURE", requests_matched=len(diffs), requests=sum(len(p["joiners_out"]) for r in SEEDS for p in r["plan"] if "joiners_out" in p),
            client_to_server_us_min=min(diffs) if diffs else None, client_to_server_us_max=max(diffs) if diffs else None,
            groups_with_server_spread=len(srv_spreads), server_spread_us_max=max(srv_spreads) if srv_spreads else None)
    # whole run
    if not ARGS.seed_list or True:
        all_tokens = {p["token_id"]: p["max_uses"] for r in SEEDS for p in r["plan"] if "token_id" in p}
        end = {m: lib.read_state(m, list(all_tokens)) for m in CONTROLLERS}
        st1 = live.cli("m1", "cluster", "status")
        start_rows = len(state0["machines"])
        eq = machine_table(end["m1"]) == machine_table(end["m2"]) == machine_table(end["m3"])
        rows = end["m1"]["machines"]
        want = start_rows + 6 * len(seeds)
        uses0 = all(end[m]["tokens"].get(t, {}).get("uses_left") == "0" for m in CONTROLLERS for t in all_tokens)
        expect(0, "G1", eq and len(rows) == want and len({r[4] for r in rows}) == len(rows) and uses0 and len(all_tokens) == 4 * len(seeds),
               f"equal={eq} rows={len(rows)} want={want} (start {start_rows}) distinct_blocks={len({r[4] for r in rows})} "
               f"tokens={len(all_tokens)} all_uses_left_0={uses0}")
        ac = audit_counts(set(all_tokens))
        okG2 = all(ac.get(t, 0) == n for t, n in all_tokens.items()) and sum(ac.values()) == 6 * len(seeds)
        expect(0, "G2", okG2, f"audit machine.joined lines={sum(ac.values())} want={6 * len(seeds)}; tokens with a wrong count="
               f"{sum(1 for t, n in all_tokens.items() if ac.get(t, 0) != n)}")
        expect(0, "G3", len(st0["voter_ids"]) == 3 and st0["quorum_available"] and len(st1["voter_ids"]) == 3 and st1["quorum_available"],
               f"leader_start={st0['leader_id']} leader_end={st1['leader_id']} voters_end={st1['voter_ids']} "
               f"quorum_start={st0['quorum_available']} quorum_end={st1['quorum_available']}")
    fails = [r for r in ROWS if not r["ok"]]
    print(("PASS" if not fails else "FAIL") + f": {len(fails)} failures of {len(ROWS)} rows over {len(seeds)} seeds in "
          f"{(time.time() - t_all) / 60:.1f} min; load end {uptime()}", flush=True)
    with gzip.open(OUT / "seeds.jsonl.gz", "wt") as f:
        for r in SEEDS:
            f.write(json.dumps(r, default=str) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\trow\tok\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{r['name']}\t{int(r['ok'])}\t{r['detail']}\n")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
