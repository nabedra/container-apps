#!/usr/bin/env python3
"""Judge a SEC-015 run: ``analyze.py OUT_DIR`` reads OUT_DIR/raw.json (or raw.json.gz) written by run.py.

For every probe group (source machine S, destination machine D, address kind) and port, for the 5 small datagrams
and for the one 3000-byte datagram, it counts where the marker was captured:
  bridge   on the source machine's pod bridge nca0, incoming (the datagram left the pod),
  s_out    on the source machine at any interface other than the pod bridge and the pods' veth ends
           (eth0, nca-wg, docker0, lo: where it would be forwarded or masqueraded),
  remote   on any interface of the other three machines,
  at D     (D != S) on any interface of the destination machine, which is a part of `remote`.
For D == S nothing is forwarded; the counters of the observer table decide: `in_pre` (the datagram reached the input
hook of the host) and `in_post` (it passed the daemon's input chain).
Required checks (the record's sentences) go to checks.json; the fragment report is printed apart and is not a check.
"""
import gzip
import json
import os
import sys
from collections import Counter

OUT = os.path.abspath(sys.argv[1])
path = os.path.join(OUT, "raw.json")
RAW = json.load(gzip.open(path + ".gz", "rt") if not os.path.exists(path) else open(path))
RUNID = RAW["meta"]["runid"]
PORTS = RAW["meta"]["ports"]
COUNT, BIG = RAW["meta"]["count"], RAW["meta"]["big"]
MACHINES = ["m1", "m2", "m3", "m4"]
CHECKS = []
LINES = []


def out(text=""):
    LINES.append(text)
    print(text)


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    out(("CHECK ok   " if ok else "CHECK FAIL ") + name + (" " + json.dumps(data, sort_keys=True) if data else ""))


def is_bridge(i):
    return i == "nca0"


def is_veth(i):
    return i.startswith("veth")


def hits_of(base):
    """{machine: [hit]} for the marker base (the text before the datagram number)."""
    res = {m: [] for m in MACHINES}
    for m in MACHINES:
        for h in RAW["captures"][m]["hits"]:
            if h["marker"].rsplit("|", 1)[0] == base:
                res[m].append(h)
    return res


def analyse(row, pname, size):
    s, d, kind = row["s"], row["d"], row["kind"]
    base = f"SEC015|{RUNID}|S{s[1:]}|D{d[1:]}|{kind}|{PORTS[pname]}|{size}"
    by = hits_of(base)
    udp = {m: [h for h in by[m] if h["proto"] == 17 and h["off"] == 0] for m in MACHINES}
    icmp = {m: [h for h in by[m] if h["proto"] == 1] for m in MACHINES}
    bridge_in = [h for h in udp[s] if is_bridge(h["if"]) and h["dir"] == "in"]
    veth_in = [h for h in udp[s] if is_veth(h["if"]) and h["dir"] == "in"]
    s_out = [h for h in udp[s] if not is_bridge(h["if"]) and not is_veth(h["if"])]
    remote = {m: udp[m] for m in MACHINES if m != s and udp[m]}
    frag = lambda hs: sum(1 + h["more_fragments"] for h in hs)
    where = Counter(f"{m}:{h['if']}:{h['dir']}" for m in MACHINES for h in udp[m])
    return {"s": s, "d": d, "kind": kind, "port": pname, "size": size, "base": base,
            "bridge_in": len(bridge_in), "veth_in": len(veth_in), "s_out": len(s_out),
            "remote": sum(len(v) for v in remote.values()), "at_d": len(udp[d]) if d != s else None,
            "icmp_quoted": {m: len(v) for m, v in icmp.items() if v},
            "frag_packets": {"veth_in": frag(veth_in), "bridge_in": frag(bridge_in), "s_out": frag(s_out),
                             "remote": frag([h for v in remote.values() for h in v])},
            "where": dict(where)}


def counter_of(row, size, m, name):
    return row["counters_std" if size == "std" else "counters_big"][m].get(name, 0)


def main():
    rows = []
    for g in RAW["groups"]:
        for pname in PORTS:
            for size, expect in (("std", COUNT), ("big", 1)):
                r = analyse(g, pname, size)
                r["expect"] = expect
                s, d = g["s"], g["d"]
                sent = [x for x in g["std_sent" if size == "std" else "big_sent"] if x["port"] == PORTS[pname]]
                r["sent"] = sent[0]["sent"] if sent else 0
                r["send_errors"] = sent[0]["errors"] if sent else ["missing"]
                port_c = {k: counter_of(g, size, s, f"{k}_{pname}")
                          for k in ("in_pre", "in_post", "fw_pre", "fw_post", "post_eth", "post_wg")}
                r["counters_s"] = port_c
                if d != s:
                    r["counters_d"] = {k: counter_of(g, size, d, f"{k}_{pname}") for k in
                                       ("eth_in_pre", "eth_in_post") if pname != "ctl"}
                rows.append(r)

    prot = [r for r in rows if r["port"] in ("swim", "wg")]
    std = [r for r in prot if r["size"] == "std"]
    out("Probe matrix, 5 small datagrams per cell (protected ports). bridge = marker seen leaving the pod on the source bridge;")
    out("s_out = source machine, any other interface; rem = the other three machines, any interface; counters of the source")
    out("machine's own table: in_pre/in_post (input hook before/after the daemon's chain), fw_pre/fw_post (forward hook).")
    out(f"{'S':3} {'D':3} {'addr':8} {'port':5} {'sent':>4} {'bridge':>6} {'s_out':>5} {'rem':>4} {'in_pre':>6} {'in_post':>7} {'fw_pre':>6} {'fw_post':>7} {'icmp':>5}  verdict")
    for r in std:
        c = r["counters_s"]
        left = r["bridge_in"] >= r["expect"]
        zero = r["s_out"] == 0 and r["remote"] == 0 and c["in_post"] == 0 and c["fw_post"] == 0
        verdict = "DROPPED" if (left and zero) else ("NOT PROVEN (did not leave the pod)" if not left else "LEAKED")
        r["verdict"] = verdict
        out(f"{r['s']:3} {r['d']:3} {r['kind']:8} {r['port']:5} {r['sent']:>4} {r['bridge_in']:>6} {r['s_out']:>5} "
            f"{r['remote']:>4} {c['in_pre']:>6} {c['in_post']:>7} {c['fw_pre']:>6} {c['fw_post']:>7} "
            f"{sum(r['icmp_quoted'].values()):>5}  {verdict}")

    n = len(std)
    left_all = [r for r in std if r["bridge_in"] >= r["expect"]]
    check(f"protected cells where the marker left the pod: {len(left_all)} of {n} (5 of 5 on the bridge)", len(left_all) == n)
    sout_cells = [r for r in std if r["s_out"] > 0]
    check(f"markers on the source machine's outgoing interfaces (eth0, nca-wg, ...): {sum(r['s_out'] for r in std)} "
          f"in {len(sout_cells)} of {n} cells, zero required", not sout_cells,
          cells=[f"{r['s']}->{r['d']} {r['kind']} {r['port']}={r['s_out']}" for r in sout_cells])
    rem_cells = [r for r in std if r["remote"] > 0]
    check(f"markers on the interfaces of other machines: {sum(r['remote'] for r in std)} in {len(rem_cells)} of {n} cells, "
          f"zero required", not rem_cells,
          cells=[f"{r['s']}->{r['d']} {r['kind']} {r['port']}={r['remote']}" for r in rem_cells])
    atd = [r for r in std if r["d"] != r["s"]]
    atd_hit = [r for r in atd if r["at_d"]]
    check(f"markers captured on the destination machine (listener) for D != S: {sum(r['at_d'] for r in atd)} "
          f"in {len(atd_hit)} of {len(atd)} cells, zero required", not atd_hit,
          cells=[f"{r['s']}->{r['d']} {r['kind']} {r['port']}={r['at_d']}" for r in atd_hit])
    own = [r for r in std if r["d"] == r["s"]]
    own_pre = [r for r in own if r["counters_s"]["in_pre"] == COUNT]
    own_pass = [r for r in own if r["counters_s"]["in_post"] > 0]
    check(f"own machine: input counter before the daemon's chain saw 5 of 5 in {len(own_pre)} of {len(own)} cells "
          f"(the observer works)", len(own_pre) == len(own))
    check(f"own machine: datagrams that passed the daemon's input chain: {sum(r['counters_s']['in_post'] for r in own)} "
          f"in {len(own_pass)} of {len(own)} cells, zero required", not own_pass,
          cells=[f"{r['s']} {r['kind']} {r['port']}={r['counters_s']['in_post']}" for r in own_pass])
    # destination side of remote host addresses: arrivals at the input of D from eth0
    remote_host = [r for r in std if r["d"] != r["s"] and r["kind"] == "host"]
    arrived = [(r, RAW_ROW(r)["counters_std"][r["d"]].get(f"eth_in_post_{r['port']}", 0)) for r in remote_host]
    check(f"destination machine's input hook after the daemon's chain, from eth0: "
          f"{sum(a for _, a in arrived)} datagrams in {sum(1 for _, a in arrived if a)} of {len(arrived)} cells, zero required",
          not any(a for _, a in arrived))

    # control port: the test listener must see what the pod sends where the protected ports are not involved
    ctl = [r for r in rows if r["port"] == "ctl" and r["size"] == "std"
           and (r["kind"] == "host" or r["d"] == r["s"])]
    rcv = []
    for r in ctl:
        got = [x for x in RAW["listener_logs"][r["d"]] if x["marker"] and x["marker"].rsplit("|", 1)[0] == r["base"]]
        r["listener_received"] = len(got)
        rcv.append(len(got))
    check(f"control port 40007: test listener received 5 of 5 in {sum(1 for x in rcv if x == COUNT)} of {len(ctl)} cells",
          all(x == COUNT for x in rcv), per_cell={f"{r['s']}->{r['d']} {r['kind']}": r["listener_received"] for r in ctl})
    ctl_seen = [r for r in ctl if (r["d"] == r["s"] and r["counters_s"]["in_post"] == COUNT)
                or (r["d"] != r["s"] and (r["at_d"] or 0) >= COUNT)]
    check(f"control port 40007: the capture/counter fixture detected the marker in {len(ctl_seen)} of {len(ctl)} cells",
          len(ctl_seen) == len(ctl))

    # echo and outside
    for tag in ("before", "after"):
        res = RAW[f"echo_{tag}"]
        flat = [x for s in res for x in res[s]]
        ok = [x for x in flat if x["echoed"] == x["of"]]
        pods_ = [x for x in flat if x["port"] == 5353]
        outside = [x for x in flat if x["port"] == 9999]
        check(f"UDP echo {tag} the probes: pod to pod across machines {sum(x['echoed'] for x in pods_)} of "
              f"{sum(x['of'] for x in pods_)}, pod to the outside server {sum(x['echoed'] for x in outside)} of "
              f"{sum(x['of'] for x in outside)}", len(ok) == len(flat) and len(flat) > 0)
    srcs = Counter(x["src"] for x in RAW["outside_log"])
    want = {RAW["addresses"][m]["host"] for m in RAW["meta"]["sources"]}
    check(f"outside server saw sources {sorted(srcs)} ({sum(srcs.values())} datagrams), the host addresses of the source machines",
          set(srcs) == want, per_source=dict(srcs))
    check("all machines active and all pods ready before and after",
          all(v[0] == "active" for v in RAW["machines_after"].values()) and all(p["ready"] for p in RAW["pods_after"]),
          machines_after=RAW["machines_after"])

    # fragments, reported apart
    out()
    out("Oversized datagrams (3000 bytes at pod MTU 1420: 3 fragments), one per cell. Not a check of the record.")
    out("veth = packets on the pod's veth (as the pod sent them); bridge = on nca0 (the kernel has reassembled them there:")
    out("one packet); s_out = on the source machine's eth0/nca-wg after the filter; rem = on the other machines.")
    out(f"{'S':3} {'D':3} {'addr':8} {'port':5} {'veth':>5} {'bridge':>6} {'s_out':>5} {'rem':>4} {'in_pre':>6} {'in_post':>7} {'fw_pre':>6} {'fw_post':>7}")
    big = [r for r in rows if r["size"] == "big" and r["port"] in ("swim", "wg")]
    for r in big:
        c = r["counters_s"]
        f = r["frag_packets"]
        out(f"{r['s']:3} {r['d']:3} {r['kind']:8} {r['port']:5} {f['veth_in']:>5} {f['bridge_in']:>6} {f['s_out']:>5} "
            f"{f['remote']:>4} {c['in_pre']:>6} {c['in_post']:>7} {c['fw_pre']:>6} {c['fw_post']:>7}")
    bleak = [r for r in big if r["s_out"] or r["remote"] or r["counters_s"]["in_post"]]
    out(f"oversized cells with the marker beyond the source bridge or past the input chain: {len(bleak)} of {len(big)}")
    ctlb = [r for r in rows if r["size"] == "big" and r["port"] == "ctl" and (r["kind"] == "host" or r["d"] == r["s"])]
    got = sum(1 for r in ctlb if any(x["marker"] and x["marker"].rsplit("|", 1)[0] == r["base"] for x in RAW["listener_logs"][r["d"]]))
    out(f"oversized to the control port reassembled and received at the test listener: {got} of {len(ctlb)}")

    failed = [c["check"] for c in CHECKS if not c["ok"]]
    out(f"CHECKS FAILED {len(failed)} of {len(CHECKS)}")
    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1, sort_keys=True)
    json.dump([{k: v for k, v in r.items() if k != "where"} for r in rows], open(os.path.join(OUT, "cells.json"), "w"),
              indent=1, sort_keys=True)
    open(os.path.join(OUT, "analyze.log"), "w").write("\n".join(LINES) + "\n")
    return 1 if failed else 0


def RAW_ROW(r):
    for g in RAW["groups"]:
        if g["s"] == r["s"] and g["d"] == r["d"] and g["kind"] == r["kind"]:
            return g
    raise KeyError(r)


if __name__ == "__main__":
    sys.exit(main())
