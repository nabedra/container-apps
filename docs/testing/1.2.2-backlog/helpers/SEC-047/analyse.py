#!/usr/bin/env python3
"""SEC-047 analysis of one run directory (written by run.py): every expectation E0..E10 of run.py's docstring as a CHECK
line, and analysis.json with the numbers. Reads only the files of the run; fixes its bounds below, before any result.

    python3 analyse.py OUTDIR

Times are wall-clock nanoseconds on the host (every container shares the host's clock). A lease deadline is read from the
receiver's own debug line (`deadline_ms`, CLOCK_BOOTTIME milliseconds) and moved to the wall clock with the offset measured
at the start of the run (checked against the offset at the end, E10).
"""
import json
import os
import re
import sys

S = 10 ** 9
BOUND_CONNECTED = 5.0     # s after the commit (record)
EXPIRY_SLACK = 1.0        # s: a receipt later than D + this is a violation (clock skew between the journal and the sender)
RPC_GAP, OVERLAY_GAP, GOSSIP_GAP = 5.0, 5.0, 30.0
LAST_RPC, LAST_GOSSIP, LAST_OVERLAY = 3.0, 30.0, 45.0
MIN_ATTEMPTS = 20
KINDS_OVERLAY = ("tcp-new", "tcp-est", "udp")
RECV = {"c": "m6", "i1": "m7", "i2": "m8", "i3": "m9"}
SERVER_APP = {"c": "s-c", "i1": "s-1", "i2": "s-2", "i3": "s-3"}
RESULTS = []
NUMBERS = {}


def check(ident, ok, text):
    RESULTS.append((ident, ok))
    print(f"CHECK {ident} {'ok' if ok else 'FAILS'}: {text}", flush=True)


def lines(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("{"):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


class Run:
    def __init__(self, d):
        self.d = d
        self.tl = json.load(open(os.path.join(d, "timeline.json")))
        self.ips = self.tl["ips"]
        self.rpc = {s: lines(os.path.join(d, f"rpc-{s}.jsonl")) for s in ("w", "h", "m7")}
        self.recv_log = {r: lines(os.path.join(d, f"pod-{a}.log")) for r, a in SERVER_APP.items()}
        self.client_log = {s: lines(os.path.join(d, f"pod-c{s}.log")) for s in ("w", "h")}
        self.journal = {m: lines(os.path.join(d, f"journal-{m}.jsonl")) for m in ("m5", "m6", "m7", "m8", "m9")}
        self.dump = {m: self.read_dump(os.path.join(d, f"gossip-{m}.txt")) for m in ("m5", "m6", "m7", "m8", "m9")}
        self.wg = lines(os.path.join(d, "wg.jsonl"))
        self.stalls = lines(os.path.join(d, "stalls.jsonl"))
        self.voter = {m: lines(os.path.join(d, f"voter-{m}.jsonl")) for m in ("m1", "m2", "m3")}
        self.offset_ms = self.tl["clock_offset_ms_start"]
        self.sender_ip = {"w": self.ips["w"], "h": self.ips["h"]}
        self.sender_id = {"w": "0000000000000004", "h": "0000000000000005", "m7": "0000000000000007"}
        self.host_ip = {"w": "172.31.242.14", "h": "172.31.242.15", "m7": "172.31.242.17"}

    @staticmethod
    def read_dump(path):
        rows = []
        if os.path.exists(path):
            for line in open(path, errors="replace"):
                m = re.match(r"^(\d+\.\d+) IP (\d+\.\d+\.\d+\.\d+)\.\d+ > (\d+\.\d+\.\d+\.\d+)\.7400", line)
                if m:
                    rows.append((int(float(m.group(1)) * S), m.group(2)))
        return rows

    # ---- accepted events, times in ns
    def rpc_accepted(self, sender, recv, mode):
        return sorted(r["t1"] for r in self.rpc[sender] if r["r"] == recv and r["m"] == mode and r.get("st") == 200)

    def rpc_attempts(self, sender, recv, after=None, before=None):
        return [r for r in self.rpc[sender] if r["r"] == recv and (after is None or r["t0"] > after) and (before is None or r["t0"] <= before)]

    def overlay_accepted(self, sender, recv, kind):
        ipaddr = self.sender_ip[sender]
        out = []
        for r in self.recv_log[recv]:
            if r.get("src") != ipaddr:
                continue
            k = "udp" if r["p"] == "udp" else ("tcp-new" if r["i"] == 0 else "tcp-est")
            if k == kind:
                out.append(r["t"])
        return sorted(out)

    def overlay_attempts(self, sender, recv, kind, after=None, before=None):
        target = self.ips["servers"][recv]
        key = {"tcp-new": "n", "tcp-est": "e", "udp": "u"}[kind]
        return [r["t"] for r in self.client_log[sender] if r.get("d") == target and r.get("k") == key
                and (after is None or r["t"] > after) and (before is None or r["t"] <= before)]

    def gossip_accepted(self, sender, recv):
        m = RECV[recv]
        sid = self.sender_id[sender]
        return sorted(r["ts"] for r in self.journal[m] if "swim: authenticated packet accepted" in r["msg"] and f"sender={sid}" in r["msg"])

    def gossip_attempts(self, sender, recv, after=None, before=None):
        m = RECV[recv]
        return [t for t, src in self.dump[m] if src == self.host_ip[sender] and (after is None or t > after) and (before is None or t <= before)]

    def lease_events(self, m):
        out = []
        for r in self.journal[m]:
            if "worker authorization accepted" in r["msg"]:
                v = dict(p.split("=", 1) for p in r["msg"].split() if "=" in p)
                out.append((r["ts"], int(v["issued_at"]), int(v["started_ms"]), int(v["deadline_ms"])))
        return sorted(out)

    def deadline_ns(self, m):
        return int(self.tl["leases"][m]["deadline_wall_ms"] * 10 ** 6)

    def wg_rx(self, m, key):
        rows = [(r["t"], r["peers"][key][0]) for r in self.wg if r["m"] == m and "peers" in r and key in r["peers"]]
        return sorted(rows)


def disturbance(r, lo, hi, receivers=("m6",)):
    """What disturbed the host or the cluster inside [lo, hi]: stalls of the host (a 0.1 s sleep that took 0.5 s more),
    losses of the leader's quorum read from the voters' journals, and the longest gap between two authorizations a
    connected receiver was issued."""
    stalls = [round(x["gap_s"], 2) for x in r.stalls if lo <= x["t"] <= hi]
    quorum = []
    for m, rows in r.voter.items():
        for row in rows:
            mm = re.search(r"a quorum acknowledges this leader again.*without_ms=(\d+)", row["msg"])
            if mm and lo <= row["ts"] <= hi + int(float(mm.group(1)) * 1e6):
                quorum.append((m, int(mm.group(1))))
    gaps = {}
    for m in receivers:
        ts = sorted(e[0] for e in r.lease_events(m))
        pts = [lo] + [t for t in ts if lo <= t <= hi] + [hi]
        gaps[m] = round(max((b - a) / S for a, b in zip(pts, pts[1:])), 2)
    return {"host_stalls_s": stalls, "quorum_losses_ms": quorum, "longest_gap_between_authorizations_s": gaps}


def last(xs, before=None):
    xs = [x for x in xs if before is None or x <= before]
    return xs[-1] if xs else None


def max_gap(xs, start, end):
    """The longest stretch in [start, end] without an event (s)."""
    pts = [start] + [x for x in xs if start <= x <= end] + [end]
    return max((b - a) / S for a, b in zip(pts, pts[1:]))


def rel(t, base):
    return None if t is None else round((t - base) / S, 3)


def main(d):
    r = Run(d)
    tl = r.tl
    t0_before, t0 = tl["T0"]["before_ns"], tl["T0"]["after_ns"]
    c_ns = tl["C_ns"]
    cli_after = tl["W-removed"]["cli_after_ns"]
    heal_before, heal_after = tl["receivers-healed"]["before_ns"], tl["receivers-healed"]["after_ns"]
    end_main = tl["main-end"]["wall_ns"]
    base_start = tl["setup-done"]["wall_ns"]
    NUMBERS["T0_ns"] = t0
    NUMBERS["C_ns"] = c_ns
    NUMBERS["C_source"] = tl["C_source"]
    NUMBERS["C_minus_T0_s"] = rel(c_ns, t0)
    NUMBERS["cli_answer_minus_C_s"] = rel(cli_after, c_ns)
    NUMBERS["heal_minus_T0_s"] = rel(heal_before, t0)
    NUMBERS["load"] = {k: tl[k].get("load") for k in tl if isinstance(tl[k], dict) and "load" in tl[k]}
    print(f"T0 = {t0}; C = {c_ns} ({tl['C_source']}) = T0 + {rel(c_ns, t0)} s; CLI answered C + {rel(cli_after, c_ns)} s; "
          f"heal = T0 + {rel(heal_before, t0)} s")

    # ---- E0 baseline
    bad = []
    win = (t0_before - 30 * S, t0_before)
    for s in ("w", "h"):
        for rv in RECV:
            for mode in ("keep", "new"):
                rows = [x for x in r.rpc[s] if x["r"] == rv and x["m"] == mode and win[0] <= x["t0"] <= win[1]]
                if len(rows) < (40 if mode == "keep" else 20) or any(x.get("st") != 200 for x in rows):
                    bad.append(f"{s}->{rv} rpc-{mode}: {len(rows)} requests, {sum(1 for x in rows if x.get('st') != 200)} not 200")
            for kind in KINDS_OVERLAY:
                n = len([t for t in r.overlay_accepted(s, rv, kind) if win[0] <= t <= win[1]])
                if n < 20:
                    bad.append(f"{s}->{rv} {kind}: {n} receipts")
            n = len([t for t in r.gossip_accepted(s, rv) if t0_before - 120 * S <= t <= t0_before])
            if n < 1:
                bad.append(f"{s}->{rv} gossip: {n} accepted in 120 s")
    check("E0", not bad, "baseline: " + ("all 2 senders x 4 receivers x (2 RPC flows, 3 overlay kinds, gossip) accepted" if not bad else "; ".join(bad[:8])))

    # ---- E1 connected bound, receiver c, sender W
    lim = c_ns + int(BOUND_CONNECTED * S)
    out = {}
    bad = []
    for name, acc, att in (
            [(f"rpc-{m}", r.rpc_accepted("w", "c", m), [x["t0"] for x in r.rpc_attempts("w", "c", lim)]) for m in ("keep", "new")] +
            [(k, r.overlay_accepted("w", "c", k), r.overlay_attempts("w", "c", k, lim)) for k in KINDS_OVERLAY] +
            [("gossip", r.gossip_accepted("w", "c"), r.gossip_attempts("w", "c", lim))]):
        l = last(acc)
        after = [t for t in acc if t > lim]
        out[name] = {"last_accepted_minus_C_s": rel(l, c_ns), "accepted_after_C+5s": len(after), "attempts_after_C+5s": len(att)}
        if l is None or l > lim or after:
            bad.append(f"{name}: last accepted C+{rel(l, c_ns)} s, {len(after)} accepted after C+5 s")
        if len(att) < MIN_ATTEMPTS and name != "gossip":
            bad.append(f"{name}: only {len(att)} attempts after C+5 s")
    # the sessions that were open at the commit: one connection (generation) from a minute before C to C
    gens = {"rpc-keep": sorted({x["g"] for x in r.rpc["w"] if x["r"] == "c" and x["m"] == "keep" and c_ns - 60 * S <= x["t0"] <= c_ns}),
            "tcp-est": sorted({x["g"] for x in r.client_log["w"] if x.get("d") == r.ips["servers"]["c"] and x.get("k") == "e" and c_ns - 60 * S <= x["t"] <= c_ns})}
    out["sessions_open_at_commit(generations seen in the minute before C)"] = gens
    out["last_accepted_minus_CLI_answer_s"] = {k: rel(last(v), cli_after) for k, v in
                                               {"rpc-keep": r.rpc_accepted("w", "c", "keep"), "rpc-new": r.rpc_accepted("w", "c", "new"),
                                                "tcp-new": r.overlay_accepted("w", "c", "tcp-new"), "tcp-est": r.overlay_accepted("w", "c", "tcp-est"),
                                                "udp": r.overlay_accepted("w", "c", "udp"), "gossip": r.gossip_accepted("w", "c")}.items()}
    out["disturbance_C-3s..C+8s"] = disturbance(r, c_ns - 3 * S, c_ns + 8 * S)
    if any(len(v) != 1 for v in gens.values()):
        bad.append(f"the sessions were not one connection each before the commit: {gens}")
    NUMBERS["E1"] = out
    kinds_out = {k: v for k, v in out.items() if isinstance(v, dict) and "last_accepted_minus_C_s" in v}
    check("E1", not bad, "connected receiver m6, W: " + (", ".join(f"{k} C{v['last_accepted_minus_C_s']:+}s" for k, v in kinds_out.items()) + "; 0 accepted after C+5 s; attempts after C+5 s " + str({k: v["attempts_after_C+5s"] for k, v in kinds_out.items()}) + "; sessions " + str(gens) if not bad else "; ".join(bad)))
    print("INFO E1 disturbance:", json.dumps(out["disturbance_C-3s..C+8s"]), "; last accepted minus CLI answer:", json.dumps(out["last_accepted_minus_CLI_answer_s"]))

    # ---- E2 control H at receiver c
    bad = []
    nonok = [x for x in r.rpc["h"] if x["r"] == "c" and x.get("st") != 200]
    nonok = [x for x in nonok if x["t0"] >= base_start]
    if nonok:
        bad.append(f"{len(nonok)} RPCs of H to m6 not 200 (first at T0+{rel(nonok[0]['t0'], t0)} s: {nonok[0].get('st')} {nonok[0].get('e') or nonok[0].get('code')})")
    gaps = {}
    for k in KINDS_OVERLAY:
        g = max_gap(r.overlay_accepted("h", "c", k), base_start, end_main)
        gaps[k] = round(g, 2)
        if g > OVERLAY_GAP:
            bad.append(f"overlay {k}: gap {g:.1f} s")
    g = max_gap(r.gossip_accepted("h", "c"), base_start, end_main)
    gaps["gossip"] = round(g, 2)
    if g > GOSSIP_GAP:
        bad.append(f"gossip gap {g:.1f} s")
    NUMBERS["E2"] = {"rpc_not_200": len(nonok), "max_gaps_s": gaps, "rpc_total": len([x for x in r.rpc["h"] if x["r"] == "c"])}
    check("E2", not bad, "control H at connected m6 through the whole run: " + (f"{NUMBERS['E2']['rpc_total']} RPCs all 200, longest gaps {gaps}" if not bad else "; ".join(bad)))

    # ---- E3 isolated receivers before expiry, W and H
    for rv in ("i1", "i2", "i3"):
        m = RECV[rv]
        d_ns = r.deadline_ns(m)
        out, bad = {}, []
        for s in ("w", "h"):
            for name, acc, gap_limit, last_limit in (
                    [(f"rpc-{k}", r.rpc_accepted(s, rv, k), RPC_GAP, LAST_RPC) for k in ("keep", "new")] +
                    [(k, r.overlay_accepted(s, rv, k), OVERLAY_GAP, LAST_OVERLAY) for k in KINDS_OVERLAY] +
                    [("gossip", r.gossip_accepted(s, rv), GOSSIP_GAP, LAST_GOSSIP)]):
                l = last(acc)
                g = max_gap(acc, t0 + 5 * S, d_ns - int(last_limit * S) - 10 * S)
                out[f"{s}/{name}"] = {"last_minus_D_s": rel(l, d_ns), "max_gap_s": round(g, 2)}
                if l is None or l < d_ns - int(last_limit * S):
                    bad.append(f"{s}/{name}: last accepted D{rel(l, d_ns)} s")
                if g > gap_limit:
                    bad.append(f"{s}/{name}: gap {g:.1f} s")
        NUMBERS[f"E3-{m}"] = out
        check(f"E3-{m}", not bad, f"isolated {m} until its deadline D (T0 + {rel(d_ns, t0)} s): " + ("W and H accepted without gap, last accepted: " + ", ".join(f"{k} D{v['last_minus_D_s']:+}s" for k, v in out.items() if k.startswith('w/')) if not bad else "; ".join(bad)))

    # ---- E4 after expiry: zero accepted
    for rv in ("i1", "i2", "i3"):
        m = RECV[rv]
        d_ns = r.deadline_ns(m)
        lo, hi = d_ns + int(EXPIRY_SLACK * S), heal_before
        out, bad = {}, []
        for s in ("w", "h"):
            for name, acc, att in (
                    [(f"rpc-{k}", r.rpc_accepted(s, rv, k), [x["t0"] for x in r.rpc_attempts(s, rv, lo, hi)]) for k in ("keep", "new")] +
                    [(k, r.overlay_accepted(s, rv, k), r.overlay_attempts(s, rv, k, lo, hi)) for k in KINDS_OVERLAY] +
                    [("gossip", r.gossip_accepted(s, rv), r.gossip_attempts(s, rv, lo, hi))]):
                n_acc = len([t for t in acc if lo < t <= hi])
                out[f"{s}/{name}"] = {"accepted_after_D+1s": n_acc, "attempts": len(att)}
                if s == "w":
                    if n_acc:
                        bad.append(f"W {name}: {n_acc} accepted after D+1 s (last D+{rel(last(acc, hi), d_ns)} s)")
                    if len(att) < MIN_ATTEMPTS and name != "gossip":
                        bad.append(f"W {name}: {len(att)} attempts")
        key = tl["wg_keys"]["m4"]
        rows = r.wg_rx(m, key)
        before_rows = [v for t, v in rows if t <= d_ns]
        after_rows = [v for t, v in rows if d_ns < t <= hi]
        grew = (after_rows[-1] - before_rows[-1]) if before_rows and after_rows else None
        out["wg_rx_bytes_of_W_peer_after_D"] = grew
        if not grew or grew <= 0:
            bad.append(f"WireGuard receive counter of W's peer grew by {grew} after D")
        h_acc = sum(v["accepted_after_D+1s"] for k, v in out.items() if k.startswith("h/"))
        out["H_accepted_after_D_total"] = h_acc
        NUMBERS[f"E4-{m}"] = out
        w_att = {k.split("/", 1)[1]: v["attempts"] for k, v in out.items() if k.startswith("w/")}
        check(f"E4-{m}", not bad, f"after D (T0 + {rel(d_ns, t0)} s) until the cut ends (T0 + {rel(hi, t0)} s) at {m}: " + (f"W accepted 0 of every kind; attempts {w_att}; W's tunnel packets kept arriving ({grew} bytes); H accepted {h_acc} (its authorization at {m} lapsed with the receiver's own)" if not bad else "; ".join(bad)))

    # ---- E5 restart of Ri2
    t = tl["Ri2-restarted"]
    d2_boot = tl["leases"]["m8"]["deadline_boot_ms"]
    saved_deadline = t["saved_before"]["deadline_ms"]
    first = [x for x in r.rpc_accepted("w", "i2", "keep") if x > t["after_ns"]]
    lag = rel(first[0], t["after_ns"]) if first else None
    bad = []
    if saved_deadline > d2_boot:
        bad.append(f"saved deadline {saved_deadline} later than the live deadline {d2_boot}")
    if t["saved_after"] != t["saved_before"] or not t["boot_same"]:
        bad.append("the saved authorization or the boot id changed over the restart")
    if lag is None or lag > 30:
        bad.append(f"first accepted RPC of W after the restart: {lag}")
    NUMBERS["E5"] = {"saved_deadline_minus_live_deadline_ms": saved_deadline - d2_boot, "first_accepted_after_restart_s": lag}
    check("E5", not bad, "restart of m8 (T0 + %s s): saved deadline %d ms before the live one; W accepted again %s s after the restart; expiry judged by E3/E4-m8"
          % (rel(t["before_ns"], t0), d2_boot - saved_deadline, lag) if not bad else "; ".join(bad))

    # ---- E6 clock step of Ri3
    t = tl["Ri3-stepped"]
    shim = t["shim_lines"]
    shifted = []
    unshifted = []
    for row in r.journal["m9"]:
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)Z", row["msg"])
        if not m:
            continue
        import datetime
        inner = datetime.datetime.fromisoformat(m.group(1) + "+00:00").timestamp()
        diff = row["ts"] / S - inner
        if row["ts"] > t["before_ns"] + 6 * S and abs(diff - 3600) < 5:
            shifted.append(diff)
        elif row["ts"] < t["before_ns"] and abs(diff) < 5:
            unshifted.append(diff)
    bad = []
    if not shim:
        bad.append("no line of the shim in the journal")
    if len(shifted) < 10:
        bad.append(f"only {len(shifted)} log lines carry the stepped clock")
    NUMBERS["E6"] = {"shim_lines": len(shim), "lines_with_clock_3600s_behind": len(shifted), "lines_before_step_with_normal_clock": len(unshifted)}
    check("E6", not bad, f"clock step of m9 (T0 + {rel(t['before_ns'], t0)} s): the daemon's own timestamps are 3600 s behind the journal's in {len(shifted)} lines after it (normal in {len(unshifted)} before); expiry judged by E3/E4-m9" if not bad else "; ".join(bad))

    # ---- E7 isolation
    bad = []
    for m in ("m7", "m8", "m9"):
        ev = [e for e in r.lease_events(m) if t0 + 4 * S < e[0] < heal_before]
        if ev:
            bad.append(f"{m}: {len(ev)} new authorizations while cut off")
    for phase in ("isolation_proof_early", "isolation_proof_late"):
        p = tl.get(phase) or tl.get("receivers-healed", {})
        curl = p.get("curl(exit, http)", {})
        if any(v[0] == 0 for v in curl.values()) or len(curl) != 9:
            bad.append(f"{phase}: a voter answered ({curl})")
        for m, (a, b) in p.get("dropped(in,out)", {}).items():
            if a <= 0 or b <= 0:
                bad.append(f"{phase}: {m} cut table dropped {a} in, {b} out")
    NUMBERS["E7"] = {"early": tl.get("isolation_proof_early"), "late": tl.get("receivers-healed", {}).get("dropped(in,out)")}
    check("E7", not bad, "Ri1..Ri3 cut off: no new authorization between T0+4 s and the end of the cut; no voter answered (9 of 9 curl failed, early and late); cut tables dropped packets both ways" if not bad else "; ".join(bad))

    # ---- E8 recovery
    bad = []
    out = {}
    for rv in ("i1", "i2", "i3"):
        m = RECV[rv]
        new = [e for e in r.lease_events(m) if e[0] >= heal_before]
        first_new = new[0] if new else None
        lag = rel(first_new[0], heal_after) if first_new else None
        issued_ok = bool(first_new) and first_new[1] * 10 ** 6 >= heal_before
        if lag is None or lag > 30 or not issued_ok:
            bad.append(f"{m}: new authorization after {lag} s, issued after the cut ended: {issued_ok}")
        out[m] = {"new_authorization_s_after_heal": lag}
        for k, label, bound in (("rpc-keep", "rpc", 60), ("rpc-new", "rpc", 60), *[(x, "overlay", 60) for x in KINDS_OVERLAY], ("gossip", "gossip", 120)):
            if k.startswith("rpc"):
                acc = r.rpc_accepted("h", rv, k.split("-")[1])
            elif k == "gossip":
                acc = r.gossip_accepted("h", rv)
            else:
                acc = r.overlay_accepted("h", rv, k)
            f = [t for t in acc if t > heal_after]
            lag_h = rel(f[0], heal_after) if f else None
            out[m][f"H/{k}"] = lag_h
            if lag_h is None or lag_h > bound:
                bad.append(f"{m} H {k}: accepted again after {lag_h} s")
        # W still refused: nothing accepted after D + 1 s to the end of the main run, with attempts
        d_ns = r.deadline_ns(m)
        w_acc = 0
        for k in ("keep", "new"):
            w_acc += len([t for t in r.rpc_accepted("w", rv, k) if t > d_ns + int(EXPIRY_SLACK * S)])
        for k in KINDS_OVERLAY:
            w_acc += len([t for t in r.overlay_accepted("w", rv, k) if t > d_ns + int(EXPIRY_SLACK * S)])
        w_acc += len([t for t in r.gossip_accepted("w", rv) if t > d_ns + int(EXPIRY_SLACK * S)])
        att = len(r.rpc_attempts("w", rv, heal_after, end_main))
        out[m]["W_accepted_after_D_to_end"] = w_acc
        out[m]["W_rpc_attempts_after_heal"] = att
        if w_acc or att < MIN_ATTEMPTS:
            bad.append(f"{m}: W accepted {w_acc} times after D, {att} RPC attempts after the heal")
    NUMBERS["E8"] = out
    check("E8", not bad, "recovery: " + ("each Ri holds a new authorization (issued after the cut ended) " + str({m: v["new_authorization_s_after_heal"] for m, v in out.items()}) + " s after the heal; H accepted again on every kind; W accepted 0 times from D to the end" if not bad else "; ".join(bad)))

    # ---- E10 clocks
    drift = abs(tl["clock_offset_ms_end"] - tl["clock_offset_ms_start"])
    check("E10", drift < 250, f"host wall clock minus CLOCK_BOOTTIME changed by {drift:.1f} ms over the run (limit 250)")

    # ---- E9 part C
    if "C_part_c" in tl:
        pc = tl["C_part_c"]
        if "commit_ns" not in pc:
            print(f"OBS E9: the removal without --force of the cut-off m7 did not commit within 90 s (machine state {pc['state_end']})")
            NUMBERS["E9"] = {"committed": False, "state": pc["state_end"]}
        else:
            lim = pc["commit_ns"] + int(BOUND_CONNECTED * S)
            out, bad = {}, []
            for rv in ("c", "h"):
                recv_m = "m6" if rv == "c" else "m5"
                for mode in ("keep", "new"):
                    acc = sorted(x["t1"] for x in r.rpc["m7"] if x["r"] == rv and x["m"] == mode and x.get("st") == 200)
                    att = [x for x in r.rpc["m7"] if x["r"] == rv and x["t0"] > lim]
                    l = last(acc)
                    out[f"{recv_m}/rpc-{mode}"] = {"last_minus_commit_s": rel(l, pc["commit_ns"]), "accepted_after_5s": len([t for t in acc if t > lim]), "attempts_after_5s": len(att)}
                    if l is None or l > lim or len(att) < MIN_ATTEMPTS:
                        bad.append(f"{recv_m} rpc-{mode}: last C+{rel(l, pc['commit_ns'])}, attempts {len(att)}")
                gos = sorted(row["ts"] for row in r.journal[recv_m] if "swim: authenticated packet accepted" in row["msg"] and "sender=0000000000000007" in row["msg"])
                att = [t for t, src in r.dump[recv_m] if src == "172.31.242.17" and t > lim]
                l = last(gos)
                out[f"{recv_m}/gossip"] = {"last_minus_commit_s": rel(l, pc["commit_ns"]), "accepted_after_5s": len([t for t in gos if t > lim]), "attempts_after_5s": len(att)}
                if l is not None and l > lim:
                    bad.append(f"{recv_m} gossip: last C+{rel(l, pc['commit_ns'])}")
            out["disturbance_C-3s..C+8s"] = disturbance(r, pc["commit_ns"] - 3 * S, pc["commit_ns"] + 8 * S, ("m6", "m5"))
            out["cli_answer_minus_commit_s"] = rel(pc["cli_after_ns"], pc["commit_ns"])
            NUMBERS["E9"] = {"committed": True, "force": pc.get("force"), "numbers": out}
            print("INFO E9 disturbance:", json.dumps(out["disturbance_C-3s..C+8s"]), "CLI answered C +", out["cli_answer_minus_commit_s"], "s")
            check("E9", not bad, f"removal without --force (entry force={pc.get('force')}), cut-off m7: " + (str({k: v['last_minus_commit_s'] for k, v in out.items() if isinstance(v, dict) and 'last_minus_commit_s' in v}) + " s after the commit for the last accepted; none later than 5 s" if not bad else "; ".join(bad)))

    NUMBERS["results"] = {i: ok for i, ok in RESULTS}
    json.dump(NUMBERS, open(os.path.join(d, "analysis.json"), "w"), indent=1, sort_keys=True, default=str)
    failed = [i for i, ok in RESULTS if not ok]
    print(f"SUMMARY {len(RESULTS) - len(failed)} of {len(RESULTS)} checks hold; failing: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
