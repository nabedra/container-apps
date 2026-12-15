#!/usr/bin/env python3
"""Judge a COR-077 run: analyze.py DIR [--control]   (DIR holds raw.json from run.py). Exit 1 when a check fails.

A same-app probe counts as passed only when the reply parses and names the target: the nonce it was sent, the
target's own address, the target's slot and container id (hostname), the probed protocol and port, and the
address it saw the request come from is the source pod's address (no translation). Everything else is a failure,
with the error text kept. ``--control`` also prints, per set, whether at least 32 probes failed.
"""
import collections
import json
import os
import sys

DIR = sys.argv[1]
CONTROL = "--control" in sys.argv
RAW = json.load(open(os.path.join(DIR, "raw.json")))
CHECKS = []
EXPECT = {"A": 48, "B": 48, "C": 120}
PORTS = ["tcp/80", "tcp/5432", "tcp/40000", "udp/5353"]


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print(("PASS " if ok else "FAIL ") + name + " " + json.dumps(data, sort_keys=True, default=str))


def judge(row, src, dst):
    """None when the probe passed, else the reason."""
    if row["raw"] is None:
        return row["err"] or "no reply"
    try:
        r = json.loads(row["raw"])
    except ValueError:
        return "reply is not JSON"
    want = {"echo": row["nonce"], "ip": dst["ip"], "slot": str(dst["slot"]), "host": f"main-{dst['slot']}",
            "proto": row["proto"], "port": row["port"], "app": dst["app"]}
    for k, v in want.items():
        if r.get(k) != v:
            return f"reply {k}={r.get(k)!r}, want {v!r}"
    if r.get("peer", [None])[0] != src["ip"]:
        return f"request seen from {r.get('peer')}, want {src['ip']}"
    return None


def short(reason):
    return reason.split(":")[0] if reason and ":" in reason and reason.startswith(("Connection", "Timeout", "OS", "timed", "Block", "Host", "Network", "socket")) else reason


def main():
    decl_ok = True
    for tag, d in sorted(RAW["declarations"].items()):
        s, o = d["same"], d["other"]
        fields = {k: s.get(k) for k in ("id", "image", "scale", "port", "connects_to", "labels", "requires", "routes", "metrics_port", "health")}
        fields["other_connects_to"] = o.get("connects_to")
        fields["sources_same"] = d["sources_same"]
        empty = lambda v: v in (None, [], {})
        ok = empty(s.get("connects_to")) and s.get("port") is None and empty(o.get("connects_to")) and empty(s.get("routes"))
        decl_ok &= ok
        check(f"declaration {tag}: no connection, no port", ok, **fields)
    check("declarations recorded before each probe set", set(RAW["declarations"]) >= {"A", "B", "C"} and decl_ok)

    results = {}
    for name in ("A", "B", "C"):
        s = RAW["sets"].get(name)
        if not s:
            check(f"set {name}", False, reason="not run")
            continue
        by_slot = {p["slot"]: p for p in s["placement"]}
        cross_pairs = s["cross_pairs"]
        placement = {str(p["slot"]): f"{p['machine']} {p['ip']} {p['id']}" for p in s["placement"]}
        same_rows = [r for r in s["rows"] if r["set"] == name]
        deny_rows = [r for r in s["rows"] if r["set"] == "d" + name]
        res = {"pass": 0, "fail": 0, "cross": 0, "cross_pass": 0, "local": 0, "local_pass": 0, "reasons": collections.Counter(),
               "by_port": collections.Counter(), "by_port_fail": collections.Counter(), "failed": []}
        seen = set()
        for r in same_rows:
            src, dst = by_slot[r["src_slot"]], by_slot[r["dst_slot"]]
            seen.add((r["src_slot"], r["dst_slot"], r["proto"], r["port"]))
            why = judge(r, src, dst)
            cross = src["machine"] != dst["machine"]
            key = f"{r['proto']}/{r['port']}"
            res["cross" if cross else "local"] += 1
            res["by_port"][key] += 1
            if why is None:
                res["pass"] += 1
                res["cross_pass" if cross else "local_pass"] += 1
            else:
                res["fail"] += 1
                res["by_port_fail"][key] += 1
                res["reasons"][why.split(":")[0] if why.startswith("reply") else why[:70]] += 1
                res["failed"].append([src["slot"], dst["slot"], key, cross, why[:90]])
        n = len(s["placement"])
        every = {(a["slot"], b["slot"], p.split("/")[0], int(p.split("/")[1])) for a in s["placement"] for b in s["placement"] if a is not b for p in PORTS}
        check(f"{name}: one probe per ordered pair and port", seen == every and len(same_rows) == len(every) == n * (n - 1) * 4,
              probes=len(same_rows), expected=len(every))
        check(f"{name}: the pods span at least 2 machines", len(s["machines"]) >= 2, machines=s["machines"], placement=placement)
        if name in ("A", "B"):
            check(f"{name}: at least 24 of 48 probes cross machines", res["cross"] >= 24, cross=res["cross"], local=res["local"], cross_pairs=cross_pairs)
        else:
            check(f"{name}: crossing probes", res["cross"] > 0, cross=res["cross"], local=res["local"], cross_pairs=cross_pairs)
        # receiver side: every passed probe was seen by its receiver once, with the source's address
        got = collections.Counter()
        for slot, rows in s["served"].items():
            for e in rows:
                if e["echo"].startswith(f"S:{name}:"):
                    got[e["echo"]] += 1
        passed_nonces = set()
        for r in same_rows:
            src, dst = by_slot[r["src_slot"]], by_slot[r["dst_slot"]]
            if judge(r, src, dst) is None:
                passed_nonces.add(r["nonce"])
        seen_by_receiver = {n_ for n_ in got}
        check(f"{name}: the receiver logged every passed probe once", passed_nonces <= seen_by_receiver and all(got[x] == 1 for x in passed_nonces),
              passed=len(passed_nonces), logged_nonces=len(seen_by_receiver), logged_total=sum(got.values()))
        want = EXPECT[name]
        check(f"{name}: {want} of {want} probes succeed", res["pass"] == want and len(same_rows) == want,
              passed=res["pass"], failed=res["fail"], probes=len(same_rows), cross_passed=f"{res['cross_pass']}/{res['cross']}",
              local_passed=f"{res['local_pass']}/{res['local']}", per_port={k: f"{res['by_port'][k] - res['by_port_fail'][k]}/{res['by_port'][k]}" for k in PORTS},
              reasons=dict(res["reasons"]), sec_max=max(r["sec"] for r in same_rows), sec_median=sorted(r["sec"] for r in same_rows)[len(same_rows) // 2])
        if res["failed"]:
            print("  failed probes (src slot, dst slot, port, crosses machines, reason):")
            for f in res["failed"][:60]:
                print("   ", f)
        # denial
        d_pass = collections.Counter()
        d_reason = collections.Counter()
        o = s["other"][0]
        for r in deny_rows:
            dst = by_slot[r["dst_slot"]]
            why = judge(r, {"ip": o["ip"]}, dst)
            if why is None:
                d_pass["through"] += 1
            else:
                d_pass["refused"] += 1
                d_reason[r["proto"] + ": " + (r["err"] or "bad reply")[:60]] += 1
        d_cross = sum(1 for r in deny_rows if by_slot[r["dst_slot"]]["machine"] != o["machine"])
        check(f"d{name}: probes from the pod of the other app all fail", len(deny_rows) == 4 * n and d_pass["through"] == 0,
              probes=len(deny_rows), refused=d_pass["refused"], through=d_pass["through"], reasons=dict(d_reason),
              other_pod=f"{o['machine']} {o['ip']}", to_other_machine=len(deny_rows) - d_cross, to_a_different_machine=d_cross)
        results[name] = res

    roll = RAW.get("roll")
    if roll:
        check("B: the deploy rolled to a new image and new pod ids", roll["ids_changed"] and roll["images_changed"],
              before=roll["before"], after=roll["after"])

    # the moment from which a new pod's probes succeed (observation, not a criterion of the record)
    polls = RAW["polls"]
    sigs = RAW["sigs"]
    by_addr = {}
    for e in RAW["eager"].values():
        by_addr.setdefault(e["pod"]["addresses"][0], []).append(e)

    def left_ready(addr, after_t):
        """First poll start after ``after_t`` that no longer lists ``addr`` as a ready pod, once it was listed ready."""
        seen = False
        for t0, t1, i in polls:
            row = next((x for x in sigs[i] if x["addresses"] and x["addresses"][0] == addr), None)
            is_ready = bool(row and row["ready"] and row["state"] == "ready")
            seen = seen or is_ready
            if seen and not is_ready and t0 >= after_t:
                return t0
        return None

    print("\nEAGER (a new pod probes the peers its resolver lists, from its first moment; 1 attempt per peer and port, timeout 1 s)")
    for key, e in sorted(RAW["eager"].items()):
        lines = e["lines"]
        tries = [l for l in lines if l["k"] == "try"]
        cycles = [l for l in lines if l["k"] == "cycle"]
        base = e["t0_wall"]
        print(f"  {key} on {e['pod']['machine']} {e['pod']['addresses'][0]}: process start {1000 * (e['t0_wall'] - e['started_at']):.0f} ms after the container start; "
              f"{len(cycles)} cycles, {len(tries)} attempts, {sum(t['ok'] for t in tries)} ok, {sum(1 for c in cycles if c['resolve_error'])} resolve errors; "
              f"first cycle that listed a peer at {next((c['dt'] for c in cycles if c['peers']), None)} s")
        for peer in sorted({t["peer"] for t in tries}):
            mine = [t for t in tries if t["peer"] == peer]
            first_try = mine[0]["dt"]
            oks = [t for t in mine if t["ok"]]
            first_ok = oks[0]["dt"] if oks else None
            fails = [t for t in mine if not t["ok"]]
            tgt = next((x for x in by_addr.get(peer, []) if x["t0_wall"] <= base + first_try + 120), None)
            line = f"     peer {peer}: first attempt {first_try} s, first cycle with all four ports ok "
            full = next((d for d in sorted({t["dt"] for t in mine}) if sum(1 for t in mine if t["dt"] == d and t["ok"]) == 4), None)
            line += f"{full} s; attempts {len(mine)}, failed {len(fails)}"
            print(line)
            groups = collections.defaultdict(list)
            for t in fails:
                groups[t["dt"]].append(t)
            for dt, ts in sorted(groups.items()):
                T = base + dt
                age = f"{T - tgt['t0_wall']:.2f} s after the target's process start" if tgt else "target not in the logs"
                gone = left_ready(peer, T - 5)
                rel = f"; target left ready in the polls {gone - T:+.2f} s from it" if gone is not None and abs(gone - T) < 5 else ""
                kinds = collections.Counter((t["proto"] + "/" + str(t["port"]), (t["err"] or "bad")[:24]) for t in ts)
                print(f"        failed at {dt} s ({age}{rel}): {dict(kinds)}")
    print()
    if CONTROL:
        for name, res in results.items():
            check(f"control {name}: at least 32 probes failed", res["fail"] >= 32, failed=res["fail"], probes=EXPECT[name],
                  cross_failed=res["cross"] - res["cross_pass"], local_failed=res["local"] - res["local_pass"])
    bad = [c for c in CHECKS if not c["ok"] and not c["check"].startswith("control")]
    json.dump(CHECKS, open(os.path.join(DIR, "checks.json"), "w"), indent=1, default=str)
    print(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks hold; failing: {[c['check'] for c in bad]}")
    return 1 if bad else 0


sys.exit(main())
