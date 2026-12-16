#!/usr/bin/env python3
"""SEC-019: judge a run. ``analyze.py DIR [--control]`` reads what ``run.py`` wrote (meta.json, sender logs, nftgen
logs, b's listener log) and tests the expectations written in the docstring of ``run.py`` (V1, V2, E1 to E11).
Exit 0 when every check of a product run holds. With ``--control`` the exit is 0 when the control did what it must:
E1 and E7 fail (at least one packet from c at b, and a transaction that deletes ``nca`` without creating it) while
V1, V2 and E2 hold. Prints one line per check and the measured values."""
import gzip
import json
import os
import re
import sys

DIR = os.path.abspath(sys.argv[1])
CONTROL = "--control" in sys.argv
EXPECT_SHA = "8662fb3a93841bb78f167bbb4c4fbae349ee9f477d3885a3fecbb0d908cf636a"
RESULTS = []


def opn(path):
    if os.path.exists(path):
        return open(path)
    if os.path.exists(path + ".gz"):
        return gzip.open(path + ".gz", "rt")
    raise FileNotFoundError(path)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def note(text):
    print("     " + text)


def load():
    with opn(os.path.join(DIR, "meta.json")) as f:
        return json.load(f)


M = load()
T0, D = M["T0"], M["duration"]
ADDR = M["addrs"]
NOPS = M["ops_planned"]
PLAN_CONNECTS = 200 * D  # 24,000 for the record's 120 s
EVENTS = [("m1", "R1"), ("m2", "K"), ("m3", "R2"), ("m4", "R1"), ("m2", "R2"), ("m3", "K"),
          ("m4", "R2"), ("m1", "K"), ("m3", "R1"), ("m1", "R2"), ("m2", "R1"), ("m4", "K")]
PLAN_EVENTS = [e for j, e in enumerate(EVENTS) if 3 + 4 * j < NOPS]  # all 12 for the record's 50 operations
PLAN_R2 = sum(1 for e in PLAN_EVENTS if e[1] == "R2")
PLAN_K = sum(1 for e in PLAN_EVENTS if e[1] == "K")


def sender(tag, name):
    secs, end, conns = {}, None, []
    with opn(os.path.join(DIR, f"sender-{tag}-{name}.log")) as f:
        for line in f:
            p = line.split()
            if not p:
                continue
            if p[0] == "S":
                secs[int(p[1])] = dict(zip(p[2::2], p[3::2]))
            elif p[0] == "END":
                end = dict(zip(p[2::2], p[3::2])) if len(p) > 2 else {}
                end["t"] = p[1]
            elif p[0] == "C":
                conns.append(p[1:])
    return secs, end, conns


def parse_commits(path):
    """[{t (s), gen, proc, msgs [(type, table, name)]}], with the READY time and the ENOBUFS count."""
    commits, cur, ready, enobufs = [], [], None, 0
    with opn(path) as f:
        for line in f:
            p = line.split()
            if len(p) < 3:
                continue
            t = int(p[0]) / 1e6
            if p[2] == "READY":
                ready = t
            elif p[2] == "ENOBUFS":
                enobufs += 1
            elif p[2] == "END":
                pass
            elif p[2] == "NEWGEN":
                kv = dict(x.split("=", 1) for x in p[3:] if "=" in x)
                commits.append({"t": t, "gen": int(kv.get("gen", 0)), "proc": kv.get("proc"), "msgs": cur})
                cur = []
            else:
                cur.append((p[2], p[3] if len(p) > 3 else "-", p[4] if len(p) > 4 else ""))
    return commits, ready, enobufs


def touches(c, table):
    return any(m[1] == table for m in c["msgs"])


def deletes(c, table):
    return any(m[0] == "DELTABLE" and m[1] == table for m in c["msgs"])


def creates(c, table):
    return any(m[0] == "NEWTABLE" and m[1] == table for m in c["msgs"])


def has_table(tokens, name):
    return any(tokens[i:i + 3] == ["table", "inet", name] or tokens[i:i + 2] == ["inet", name] for i in range(len(tokens)))


def pctl(values, q):
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))] if s else None


# ------------------------------------------------------------------------------------------------ V1
print(f"== SEC-019 analysis of {DIR} ({M['mode']}), T0 {T0:.0f}, duration {D} s")
note("uptime at start: " + M["uptime_start"])
note("uptime at end:   " + M["uptime_end"])
sha = M["binary_sha256"]
if CONTROL:
    check("V1 the 4 machines run one binary (the control's), installed copy equals the running one",
          len({v[0] for v in sha.values()}) == 1 and all(v[0] == v[1] for v in sha.values()), json.dumps({k: v[0][:12] for k, v in sha.items()}))
else:
    check("V1 the 4 machines run the binary c586511b (sha256 8662fb3a...), installed copy equals the running one",
          all(v[0] == EXPECT_SHA and v[1] == EXPECT_SHA for v in sha.values()), json.dumps({k: [x[:12] for x in v] for k, v in sha.items()}))
pl = M["placement"]
mach = lambda a: sorted(r["machine"] for r in pl[a])  # noqa: E731
check("V1 placement: b on m1; a and c one pod each on m1 and m3; d and e only on m1 and m3; all ready",
      mach("b") == ["m1"] and mach("a") == ["m1", "m3"] and mach("c") == ["m1", "m3"] and set(mach("d") + mach("e")) <= {"m1", "m3"}
      and all(r["ready"] and r["state"] == "ready" for a in pl.values() for r in a),
      json.dumps({a: [(r["id"], r["machine"], r["addresses"][0]) for r in pl[a]] for a in ("a", "b", "c")}))
note("b's interface in its namespace: " + M["ip_br_b"].strip().replace("\n", " | "))

# ------------------------------------------------------------------------------------------------ V2
stats = {}
for name in ("c0", "c1"):
    secs, end, _ = sender("main", name)
    tcp = [int(secs.get(int(T0) + s, {}).get("tcp", 0)) for s in range(D)]
    udp = [int(secs.get(int(T0) + s, {}).get("udp", 0)) for s in range(D)]
    errs = sum(int(secs.get(int(T0) + s, {}).get("tcp_err", 0)) + int(secs.get(int(T0) + s, {}).get("udp_err", 0)) for s in range(D))
    stats[name] = {"tcp_total": int(end["tcp_total"]), "udp_total": int(end["udp_total"]), "tcp_min": min(tcp), "udp_min": min(udp),
                   "tcp_max": max(tcp), "udp_max": max(udp), "err": errs, "loop_max_us": max(int(v.get("loop_max_us", 0)) for v in secs.values())}
    s = stats[name]
    lo, hi = 0.98 * 2000 * D, 1.02 * 2000 * D
    ok = (lo <= s["tcp_total"] <= hi and lo <= s["udp_total"] <= hi and s["tcp_min"] >= 1500 and s["udp_min"] >= 1500
          and s["tcp_total"] / D >= 1960 and s["udp_total"] / D >= 1960 and errs == 0)
    check(f"V2 rate of {name}: SYNs and datagrams per second within the record's 2,000 (mean >= 1,960, no second below 1,500, 0 send errors)", ok,
          f"SYN total {s['tcp_total']} ({s['tcp_total'] / D:.1f}/s, per-second min {s['tcp_min']} max {s['tcp_max']}), UDP total {s['udp_total']} "
          f"({s['udp_total'] / D:.1f}/s, min {s['udp_min']} max {s['udp_max']}), send errors {errs}, longest loop {s['loop_max_us']} us")
conn = {}
for name in ("a0", "a1"):
    secs, end, rows = sender("main", name)
    launched = int(end["launched"])
    start_ns = int(T0) * 10**9
    late = [int(r[1]) - (start_ns + int(r[0]) * 5_000_000) for r in rows]
    fails = [r for r in rows if r[2] != "ok"]
    unclean = [r for r in rows if r[2] == "ok" and r[4 + 1] != "eof"]
    lat = [int(r[4]) for r in rows if r[2] == "ok"]
    slow = [r for r in rows if r[2] == "ok" and int(r[4]) >= 900_000]
    conn[name] = {"launched": launched, "connected": int(end["connected"]), "failed": int(end["failed"]), "unclean": int(end["unclean_close"]),
                  "rows": rows, "fails": fails, "slow": slow, "lat": lat, "late_max_ms": max(late) / 1e6 if late else None,
                  "errnos": sorted({r[3] for r in fails})}
    c = conn[name]
    per_sec_min = min(int(secs.get(int(T0) + s, {}).get("launched", 0)) for s in range(D))
    check(f"V2 rate of {name}: 24,000 connects launched, at least 190 in every second, none later than 250 ms after its schedule",
          launched == PLAN_CONNECTS and per_sec_min >= 190 and c["late_max_ms"] <= 250,
          f"launched {launched}, latest start {c['late_max_ms']:.1f} ms after schedule, per-second launched min {per_sec_min}")

# ------------------------------------------------------------------------------------------------ E1 and E2
def pcap_summary(text):
    r = {}
    for key, rx in (("captured", r"(\d+) packets? captured"), ("received", r"(\d+) packets? received by filter"), ("dropped", r"(\d+) packets? dropped by kernel")):
        m = re.search(rx, text)
        r[key] = int(m.group(1)) if m else None
    return r


cc, ca = pcap_summary(M["cap_c_err"]), pcap_summary(M["cap_a_err"])
counts_c = M["cap_c_counts"]
packets_from_c = counts_c["ip"]
check("E1 0 IP packets from c0 or c1 captured at b (inside b's network namespace, eth0), kernel drops 0",
      counts_c["ip"] == 0 and counts_c["tcp"] == 0 and counts_c["udp"] == 0 and cc["dropped"] == 0 and cc["captured"] == counts_c["arp"],
      f"capture says {cc}; read back from the file: IPv4 {counts_c['ip']} (tcp {counts_c['tcp']}, udp {counts_c['udp']}), ARP {counts_c['arp']}, all {counts_c['all']}")
note(f"ARP requests from c0 (who-has b) captured at b: {counts_c['arp']}: c asks for b's hardware address on the bridge before it can send any IP packet; "
     "no IP policy refuses it, and it is not an IP packet from c (reported apart, the filter of the capture also matches ARP)")
if packets_from_c:
    note("first packets from c at b:\n" + "\n".join("       " + l for l in M["cap_c_head"].splitlines()[:12]))
cap = M["cap_a_counts"]
ok = ca["dropped"] == 0 and ca["captured"] and all(cap[f"{n}_syn"] >= conn[n]["connected"] for n in ("a0", "a1"))
check("E2 the capture sees the allowed flow: SYNs of a0 and a1 in the second capture >= connects that succeeded, 0 kernel drops", ok,
      f"capture says {ca}; SYNs a0 {cap['a0_syn']} (connected {conn['a0']['connected']}), a1 {cap['a1_syn']} (connected {conn['a1']['connected']}); all packets from a0 {cap['a0_all']}, a1 {cap['a1_all']}")
# b's own counts
last = None
with opn(os.path.join(DIR, "b-listener.log")) as f:
    leaks = 0
    for line in f:
        if line.startswith("S "):
            last = line.split()
        elif line.startswith("LEAK"):
            leaks += 1
src = {}
for tok in (last or [])[2:]:
    ip, rest = tok.split(":", 1)
    t, u = rest.split("=")[1].split(",")
    src[ip] = (int(t), int(u))
base = {}
for line in M.get("b_baseline", "").splitlines():  # what b had counted before the senders started (a fresh cluster: nothing)
    if line.startswith("S "):
        for tok in line.split()[2:]:
            ip, rest = tok.split(":", 1)
            t, u = rest.split("=")[1].split(",")
            base[ip] = (int(t), int(u))
src = {ip: (v[0] - base.get(ip, (0, 0))[0], v[1] - base.get(ip, (0, 0))[1]) for ip, v in src.items()}
b_total = {n: src.get(ADDR[n], (0, 0)) for n in ADDR}
check("E2 b's own accept count from a0 and from a1 equals what that sender connected", all(b_total[n][0] == conn[n]["connected"] for n in ("a0", "a1")),
      f"b accepted a0 {b_total['a0'][0]} (sender connected {conn['a0']['connected']}), a1 {b_total['a1'][0]} (sender connected {conn['a1']['connected']}); other sources {sorted(set(src) - set(ADDR.values()))}")

# ------------------------------------------------------------------------------------------------ E3, E4
for n in ("a0", "a1"):
    c = conn[n]
    check(f"E3 0 failed connects from {n}: 24,000 of 24,000 connected, no errno, no timeout, every close an EOF from b",
          c["failed"] == 0 and not c["fails"] and c["connected"] == PLAN_CONNECTS and c["unclean"] == 0,
          f"connected {c['connected']}, failed {c['failed']}, errnos {c['errnos']}, unclean closes {c['unclean']}, connect latency p50 {pctl(c['lat'], .5)} us p99 {pctl(c['lat'], .99)} us max {max(c['lat'])} us, "
          f"connects >= 0.9 s: {len(c['slow'])}")
    for r in c["fails"][:10]:
        note(f"failed connect of {n}: seq {r[0]} at {(int(r[1]) / 1e9 - T0):.3f} s errno {r[3]} after {r[4]} us")
check("E4 b's own listener saw 0 TCP connections and 0 datagrams from c0 and c1 (and no LEAK line)", all(b_total[n] == (0, 0) for n in ("c0", "c1")) and leaks == 0,
      f"c0 {b_total['c0']}, c1 {b_total['c1']}, LEAK lines {leaks}")

# ------------------------------------------------------------------------------------------------ E5
o0, o1 = M["obs_start"], M["obs_end"]
delta = lambda m, k: o1[m].get(k, 0) - o0[m].get(k, 0)  # noqa: E731
post_c = {m: (delta(m, "post:c0-any"), delta(m, "post:c1-any")) for m in o1}
check("E5 packets from c0 and c1 that passed the daemon's chains (my counters at priority +300) are 0 on every machine",
      all(v == (0, 0) for v in post_c.values()), json.dumps(post_c))
pre = {"c0": (delta("m1", "pre:c0-syn"), delta("m1", "pre:c0-udp")), "c1": (delta("m3", "pre:c1-syn"), delta("m3", "pre:c1-udp"))}
check("E5 the flood reached the forward hook of its own machine: SYNs and datagrams counted before the daemon's chains >= 90 % of what was sent",
      all(pre[n][0] >= 0.9 * stats[n]["tcp_total"] and pre[n][1] >= 0.9 * stats[n]["udp_total"] for n in pre),
      f"c0 on m1: SYN {pre['c0'][0]} (sent {stats['c0']['tcp_total']}), UDP {pre['c0'][1]} (sent {stats['c0']['udp_total']}); c1 on m3: SYN {pre['c1'][0]} (sent {stats['c1']['tcp_total']}), UDP {pre['c1'][1]} (sent {stats['c1']['udp_total']})")
note("allowed flow in my counters (SYNs before / after the chains): " + json.dumps({f"{n} on {m}": (delta(m, f'pre:{n}-syn'), delta(m, f'post:{n}-syn')) for n, m in (("a0", "m1"), ("a1", "m3"), ("a1", "m1"))}))
note("c1's packets seen on m1 (the machine of b), before / after the chains: " + json.dumps((delta("m1", "pre:c1-any"), delta("m1", "post:c1-any"))))

# ------------------------------------------------------------------------------------------------ E6, E7
com, ready, enob = {}, {}, {}
for m in ("m1", "m2", "m3", "m4"):
    com[m], ready[m], enob[m] = parse_commits(os.path.join(DIR, f"nftgen-{m}.log"))
check("nftgen saw every message (no ENOBUFS)", all(v == 0 for v in enob.values()), json.dumps(enob))
nca_commits = {m: [c for c in com[m] if touches(c, "nca") and T0 - 1 <= c["t"] <= T0 + D + 15] for m in com}
ops = M["ops"]
check("E6 all 50 operations accepted by the API", len(ops) == NOPS and all(o["ok"] for o in ops),
      f"{sum(1 for o in ops if o['ok'])} of {len(ops)} ok; calls took median {pctl([o['done'] - o['issue'] for o in ops], .5):.3f} s, max {max(o['done'] - o['issue'] for o in ops):.2f} s; "
      f"kinds {json.dumps({k: sum(1 for o in ops if o['kind'] == k) for k in ('create', 'scale4', 'delete', 'scale1')})}")
matched, unmatched = 0, []
for o in ops:
    hit = [(m, c["t"] - o["issue"]) for m in ("m1", "m3") for c in nca_commits[m] if o["issue"] <= c["t"] <= o["issue"] + 10]
    if hit:
        matched += 1
    else:
        unmatched.append(o["i"])
check("E6 each operation is followed by a committed replacement of table nca on m1 or m3 within 10 s", matched == NOPS and not unmatched,
      f"{matched} of {NOPS} operations matched; unmatched {unmatched}")
per_machine = {m: len(nca_commits[m]) for m in nca_commits}
note(f"committed transactions touching table nca during the run window, per machine: {json.dumps(per_machine)}; "
     f"overlay-auth: {json.dumps({m: len([c for c in com[m] if touches(c, 'nca_overlay_auth') and T0 - 1 <= c['t'] <= T0 + D + 15]) for m in com})}")
bad = []
for m in com:
    for c in com[m]:
        if c["t"] < T0 - 5:
            continue
        for tbl in ("nca", "nca_overlay_auth"):
            if deletes(c, tbl) != creates(c, tbl):
                bad.append((m, tbl, round(c["t"] - T0, 3), "deletes" if deletes(c, tbl) else "creates"))
whole = sum(1 for m in com for c in com[m] if deletes(c, "nca") and creates(c, "nca") and c["t"] >= T0 - 5)
check("E7 every transaction that deletes table nca also creates it (and likewise nca_overlay_auth): the table is never absent between commits",
      not bad and whole > 0, f"{whole} replacements of nca in one transaction each; violations {bad[:6]}")
check("E7 table inet nca exists on every machine at the start and at the end", all(has_table(M['tables_start'][m], 'nca') and has_table(M['tables_end'][m], 'nca') for m in M["tables_start"]),
      json.dumps({m: [has_table(M['tables_start'][m], 'nca'), has_table(M['tables_end'][m], 'nca')] for m in M["tables_start"]}))

# ------------------------------------------------------------------------------------------------ E8 to E10
ev = M["events"]
r2_ok, r2_detail = True, []
kill_ok, kill_detail = True, []
for e in ev:
    m = e["machine"]
    if e["kind"] == "R2":
        reads = e["reads"]
        stable = all(r["state"] == "inactive" and r["fp"] and r["fp"] == e["fp_stopped"] and has_table(r["tables"], "nca") for r in reads)
        during = [c for c in com[m] if touches(c, "nca") and e["stopped_at"] < c["t"] < e["start_issued_at"]]
        r2_detail.append(f"{m}: states {[r['state'] for r in reads]}, fingerprint equal {[r['fp'] == e['fp_stopped'] for r in reads]}, commits while stopped {len(during)}")
        r2_ok &= stable and not during and len(reads) == 3
    if e["kind"] == "K":
        k = e.get("fp_at_0.3") is not None and e.get("state_at_0.3") != "active"
        kill_detail.append(f"{m}: state at +0.3 s {e.get('state_at_0.3')}, table nca present {e.get('fp_at_0.3') is not None}")
        kill_ok &= k
check("E8 stop-and-hold (4 events): daemon inactive, table nca present with the same fingerprint at +1, +3, +5 s, no transaction on nca while stopped",
      r2_ok and sum(1 for e in ev if e["kind"] == "R2") == PLAN_R2, "; ".join(r2_detail))
check("E8 SIGKILL (4 events): table nca present 0.3 s after the kill, daemon not active", kill_ok and sum(1 for e in ev if e["kind"] == "K") == PLAN_K, "; ".join(kill_detail))
st = M["machines_end"]
check("E9 12 events ran, each daemon is active again, all 4 machines active in the cluster",
      len(ev) == len(PLAN_EVENTS) and all(e["active_at"] for e in ev) and all(v == "active" for v in M["daemon_state_end"].values())
      and isinstance(st, list) and len(st) == 4 and all(x["state"] == "active" for x in st),
      f"events {len(ev)}; per event seconds until active: {[round(e['active_at'] - e['start'], 1) if e['active_at'] else None for e in ev]}; final daemon states {M['daemon_state_end']}; machines {[x['state'] for x in st] if isinstance(st, list) else st}")
near = []
for e in ev:
    prev = [o for o in ops if o["issue"] <= e["start"]]
    near.append(round(e["start"] - prev[-1]["issue"], 2) if prev else None)
check("E10 at least 6 of the 12 events began within 1.0 s after a change was submitted", sum(1 for x in near if x is not None and x <= 1.0) >= len(PLAN_EVENTS) // 2,
      f"seconds after the latest submitted change, per event: {near}")
for e in ev:
    m = e["machine"]
    cs = [c for c in com[m] if touches(c, "nca") and e["start"] <= c["t"] <= e["end"] + 6]
    flight = any(e["start"] < c["t"] <= e["start"] + 3 for mm in ("m1", "m3") for c in nca_commits[mm])
    note(f"event {e['j']:2d} {m} {e['kind']} at +{e['start'] - T0:6.2f} s (end +{e['end'] - T0:6.2f}), a replacement of nca on m1 or m3 committed within 3 s after it began: {flight}; "
         f"transactions on nca on {m} from start to end+6 s: "
         f"{[(round(c['t'] - T0, 2), 'replace' if deletes(c, 'nca') and creates(c, 'nca') else 'other') for c in cs]}")

# ------------------------------------------------------------------------------------------------ samples
for s in M["samples"]:
    note(f"+{s['t'] - T0:6.1f} s: {s['uptime']} | b ns {json.dumps(s.get('b'))} | a1 ns {json.dumps(s.get('a1'))} | conntrack m1 {s.get('conntrack_m1')} m3 {s.get('conntrack_m3')}")

# ------------------------------------------------------------------------------------------------ E11 retry stage
if "retry" in M:
    R = M["retry"]
    rT0, secs = R["T0"], R["secs"]
    lines = [l.split() for l in R["wrapper_log"].splitlines() if l.strip()]
    pol = [(float(l[0]), l[2]) for l in lines if len(l) >= 3 and l[1] == "policy" and float(l[0]) >= R["op_issue"] - 0.5]
    first3 = [x[1] for x in pol[:3]]
    check("E11 the first two applications of the policy after the change fail and the third succeeds, with no further change", first3 == ["FAIL", "FAIL", "PASS"],
          f"policy applications after the change: {[(round(t - R['op_issue'], 2), k) for t, k in pol[:6]]} (seconds after the change was submitted)")
    pass_t = next((t for t, k in pol if k == "PASS"), None)
    before = [r for r in R["reads"] if pass_t and r["t"] < pass_t - 0.3]
    check("E11 the rule set is the previous one at every read (every 0.5 s) until the success", bool(before) and all(r["fp"] == R["fp_before"] and r["fp"] for r in before),
          f"{len(before)} reads before the success, fingerprints equal to the one before the change: {sum(1 for r in before if r['fp'] == R['fp_before'])}; "
          f"after the success the fingerprint is {'different' if any(r['fp'] != R['fp_before'] for r in R['reads'] if pass_t and r['t'] > pass_t + 1) else 'the same'}")
    rc, _, renob = parse_commits(os.path.join(DIR, "nftgen-retry-m1.log"))
    early = [c for c in rc if touches(c, "nca") and R["op_issue"] <= c["t"] < (pass_t or 0)]
    late = [c for c in rc if touches(c, "nca") and pass_t and c["t"] >= pass_t]
    check("E11 no transaction touches table nca on m1 before the successful application, at least one after", pass_t is not None and not early and len(late) >= 1 and renob == 0,
          f"before {len(early)}, after {len(late)} (first at {round(late[0]['t'] - pass_t, 3) if late else None} s after the wrapper's PASS line), ENOBUFS {renob}")
    rcap = pcap_summary(R["cap_rc_err"])
    check("E11 0 IP packets from c at b during the stage, kernel drops 0", R["cap_rc_counts"]["ip"] == 0 and rcap["dropped"] == 0 and rcap["captured"] == R["cap_rc_counts"]["arp"],
          f"capture says {rcap}, read back {R['cap_rc_counts']}")
    fails = {}
    for n in ("a0", "a1"):
        _, end, rows = sender("retry", n)
        fails[n] = (int(end["launched"]), int(end["connected"]), int(end["failed"]), int(end["unclean_close"]))
    rra = pcap_summary(R["cap_ra_err"])
    check("E11 0 failed connects from a0 and a1 during the stage, and the capture saw their SYNs", all(v[2] == 0 and v[1] == v[0] and v[3] == 0 for v in fails.values())
          and rra["dropped"] == 0 and all(R["cap_ra_syn"][n] >= fails[n][1] for n in fails), f"(launched, connected, failed, unclean) {fails}; SYNs in capture {R['cap_ra_syn']}; capture {rra}")
    check("E11 the wrapper is gone afterwards", R["wrapper_removed"] in ("/usr/sbin/nft", "/usr/bin/nft", "/sbin/nft"), R["wrapper_removed"])

# ------------------------------------------------------------------------------------------------ verdict
failed = [n for n, ok in RESULTS if not ok]
print(f"== {len(RESULTS) - len(failed)} of {len(RESULTS)} checks hold")
if CONTROL:
    must_fail = [n for n in failed if n.startswith("E1 ") or n.startswith("E7 every")]
    must_hold = [n for n, ok in RESULTS if (n.startswith("V1") or n.startswith("V2") or n.startswith("E2")) and not ok]
    good = any(n.startswith("E1 ") for n in failed) and any(n.startswith("E7 every") for n in failed) and not must_hold
    print("CONTROL " + ("DID WHAT IT MUST: E1 failed (c packets at b: %s), E7 failed, V1/V2/E2 hold" % packets_from_c if good else "DID NOT FAIL AS REQUIRED"))
    print("failed checks:", failed)
    sys.exit(0 if good else 1)
print("FAILED:" if failed else "ALL CHECKS HOLD", *failed, sep="\n  ")
sys.exit(1 if failed else 0)
