#!/usr/bin/env python3
"""SEC-006, the part "expired authorization": a worker whose authorization lease runs out while it can still gossip with
the other worker.

Cluster A is the one of sec006.py (controllers m1 m2 m4, workers m3 m5, prefix nca-bl-sec006, subnet 172.31.238).
Expectations: EXPECTATIONS-expired.md (written before the run). Every sender is a real daemon; the only other traffic is a
byte-for-byte copy of a datagram of cluster A captured on its bridge (gossip_pcap.resend); no key is read and no packet is
built or signed. The cut-off is an iptables rule inside the cut-off worker's own container (never on the host).

    python3 sec006_expired.py product              the product binary already on the machines
    python3 sec006_expired.py mutant BINARY        the one-line mutant on the cut-off worker only, same steps

Results (counts, sizes, times, member states only) go to evidence/assets/SEC-006/expired-lease/. Capture files stay in the
git-ignored .run/cap folder of the clone.
"""
import collections
import json
import os
import random
import re
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gossip_pcap as G  # noqa: E402
import sec006 as S  # noqa: E402

S.OUT = os.path.join(S.OUT, "expired-lease")
OBSERVE_S = 240          # observation window after the expiry plus margin
MARGIN_S = 60            # margin after the deadline before the window opens
PHASE_WATCH_S = 30       # watch after each copy phase
REPEAT = 3
CTRL_IPS = {S.ip("A", c): c for c in S.CONTROLLERS}
EV = []
LOGF = None


def up():
    return S.run(["uptime"]).stdout.strip()


def boot():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg} | {up()}"
    print(line, flush=True)
    os.makedirs(S.OUT, exist_ok=True)
    with open(LOGF, "a") as f:
        f.write(line + "\n")


def ev(name, **kw):
    rec = {"event": name, "epoch": round(time.time(), 3), "boottime_s": round(boot(), 3), "uptime": up(), **kw}
    EV.append(rec)
    log(f"EVENT {name} {json.dumps(kw, sort_keys=True)[:200]}")
    return rec


def read_safe(path):
    """The datagrams of a pcap that tcpdump may still be writing: only whole records are read."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 24:
        return []
    end = "<"
    pos = 24
    while pos + 16 <= len(data):
        caplen = struct.unpack(end + "I", data[pos + 8:pos + 12])[0]
        if pos + 16 + caplen > len(data):
            break
        pos += 16 + caplen
    tmp = path + ".whole"
    with open(tmp, "wb") as f:
        f.write(data[:pos])
    try:
        return G.read_pcap(tmp)
    finally:
        os.unlink(tmp)


def mstatus(m):
    r = S.dx("A", m, "nca", "--json", "status", timeout=30)
    try:
        d = json.loads(r.stdout)["local"]
        return {"view_age_ms": d.get("view_age_ms"), "view_cursor": d.get("view_cursor"), "role": d.get("role"),
                "leader": d.get("leader")}
    except (ValueError, KeyError, TypeError):
        return {"error": (r.stdout + r.stderr)[-120:]}


AUTH_RE = re.compile(r"^(\d+\.\d+) .*worker authorization accepted .*started_ms=(\d+) deadline_ms=(\d+)")


def auth_lines(m, since):
    r = S.dx("A", m, "sh", "-c",
             f"journalctl -u nca --no-pager -o short-unix --since @{int(since)} | grep 'worker authorization accepted'",
             timeout=60)
    out = []
    for line in r.stdout.splitlines():
        mt = AUTH_RE.match(line)
        if mt:
            out.append((float(mt.group(1)), int(mt.group(2)), int(mt.group(3))))
    return out


def accepted_from(m, sender_id, since):
    r = S.dx("A", m, "sh", "-c",
             f"journalctl -u nca --no-pager -o short-unix --since @{int(since)} | grep 'accepted sender={sender_id}'",
             timeout=60)
    return [float(x.split(" ", 1)[0]) for x in r.stdout.splitlines() if x]


def firewall(w, action):
    """Rules inside the container of worker ``w``: drop everything to and from the three controllers' addresses."""
    out = []
    for c in S.CONTROLLERS:
        a = S.ip("A", c)
        if action == "add":
            cmds = [["iptables", "-I", "INPUT", "1", "-s", a, "-j", "DROP"],
                    ["iptables", "-I", "OUTPUT", "1", "-d", a, "-j", "DROP"]]
        else:
            cmds = [["iptables", "-D", "INPUT", "-s", a, "-j", "DROP"], ["iptables", "-D", "OUTPUT", "-d", a, "-j", "DROP"]]
        for cmd in cmds:
            r = S.dx("A", w, *cmd, timeout=30)
            out.append(r.returncode)
    return out


def fw_rules(w):
    r = S.dx("A", w, "sh", "-c", "iptables -S INPUT; iptables -S OUTPUT", timeout=30)
    return [x for x in r.stdout.splitlines() if "DROP" in x]


def overlay_table_lines(w):
    r = S.dx("A", w, "sh", "-c", "nft list table inet nca_overlay_auth | wc -l", timeout=30)
    return r.stdout.strip()


# ---------------------------------------------------------------------------------------------------- expectations
def expect(d, mode, t_cut, t_rm):
    """What ``Transport::decode`` is expected to do with captured datagram ``d`` addressed to the cut-off worker.
    mode: 'valid' (receiver lease unexpired), 'product' (expired), 'mutant' (no sender check; expired lease still limits
    `permits_hint`). Returns 'accept', 'drop' or 'firewall' (dropped by the rule before the daemon)."""
    if d.src in CTRL_IPS and t_cut <= d.ts < t_rm:
        return "firewall"
    k = G.describe(d.payload)
    if k is None:
        return "drop"
    sender = k[1]
    worker_ids = {S.mid(w) for w in S.WORKERS}
    if mode == "valid":
        return "accept"
    if k[0] == "PingReq" and S.target_id(d.payload) in worker_ids:
        return "drop"
    if mode == "mutant":
        return "accept"
    return "accept" if sender in {S.mid(c) for c in S.CONTROLLERS} else "drop"


def window(ds, jr, w, w0, w1, mode, t_cut, t_rm):
    """One window at the cut-off worker ``w``: the datagrams the capture shows sent to it, by source address and kind,
    what the journal says it did with them (accepted by sender id, dropped by source address), and what ``mode`` expects."""
    me = S.ip("A", w)
    sel = [d for d in ds if d.dst == me and w0 <= d.ts <= w1]
    by_src = collections.defaultdict(collections.Counter)
    exp_acc_by_sender = collections.Counter()
    exp_drop_by_src = collections.Counter()
    exp_firewalled_by_src = collections.Counter()
    exp_acc_by_src = collections.Counter()
    for d in sel:
        k = G.describe(d.payload)
        by_src[d.src][k[0] if k else "?"] += 1
        o = expect(d, mode, t_cut, t_rm)
        if o == "accept":
            exp_acc_by_sender[k[1] if k else "?"] += 1
            exp_acc_by_src[d.src] += 1
        elif o == "drop":
            exp_drop_by_src[d.src] += 1
        else:
            exp_firewalled_by_src[d.src] += 1
    acc, drop, evs = S.tally(jr, w0, w1 + 0.05)
    drop_by_src = collections.Counter()
    for (a, c), n in drop.items():
        drop_by_src[a] += n
    return {"window_s": round(w1 - w0, 1), "captured_to_worker_by_src": {s: dict(c) for s, c in sorted(by_src.items())},
            "captured_to_worker_total": len(sel),
            "journal_accepted_by_sender": dict(acc), "journal_accepted_total": sum(acc.values()),
            "journal_dropped_by_src": dict(drop_by_src), "journal_dropped_codes": sorted({c for (_, c) in drop}),
            "journal_dropped_total": sum(drop.values()),
            f"expected_{mode}": {"accepted_by_sender": dict(exp_acc_by_sender), "accepted_total": sum(exp_acc_by_sender.values()),
                                 "dropped_by_src": dict(exp_drop_by_src), "dropped_total": sum(exp_drop_by_src.values()),
                                 "firewalled_by_src": dict(exp_firewalled_by_src),
                                 "firewalled_total": sum(exp_firewalled_by_src.values())},
            "accepted_minus_expected": sum(acc.values()) - sum(exp_acc_by_sender.values()),
            "dropped_minus_expected": sum(drop.values()) - sum(exp_drop_by_src.values()),
            "membership_lines": evs}


def window_both(ds, jr, w, w0, w1, t_cut, t_rm):
    """Same window with the expectation of the product and of the mutant side by side (expired lease)."""
    p = window(ds, jr, w, w0, w1, "product", t_cut, t_rm)
    m = window(ds, jr, w, w0, w1, "mutant", t_cut, t_rm)
    p["expected_mutant"] = m["expected_mutant"]
    p["accepted_minus_expected_mutant"] = m["accepted_minus_expected"]
    p["dropped_minus_expected_mutant"] = m["dropped_minus_expected"]
    return p


def count_changes(a, b):
    """Views and events: what differs between two snapshots (committed part reported separately)."""
    va, vb = S.views_of(a), S.views_of(b)
    return {"views_equal": va == vb, "views_before": va, "views_after": vb,
            "committed_diffs": [{"controller": x["controller"]} for x in S.committed_equal(a, b)],
            "events_before": {k: a["events"].get(k) for k in ("by_type", "last_cursor", "n")},
            "events_after": {k: b["events"].get(k) for k in ("by_type", "last_cursor", "n")}}


# ---------------------------------------------------------------------------------------------------- the pass
def run_pass(label, binary=None):
    global LOGF
    LOGF = os.path.join(S.OUT, f"run-{label}.log")
    os.makedirs(S.OUT, exist_ok=True)
    rng = random.Random(S.SEED)
    w = rng.choice(S.WORKERS)
    order = rng.choice(["workers-first", "controllers-first"])
    o = [x for x in S.WORKERS if x != w][0]
    res = {"label": label, "seed": S.SEED, "cut_off_worker": w, "other_worker": o, "copy_phase_order": order,
           "controllers": S.CONTROLLERS, "events": EV}
    ev("start", label=label, uptime_start=up())
    if binary:
        S.run(["docker", "cp", binary, f"{S.ctr('A', w)}:/usr/local/bin/nca.next"])
        S.run(["docker", "exec", S.ctr("A", w), "sh", "-ec",
               "mv -f /usr/local/bin/nca.next /usr/local/bin/nca && systemctl restart nca"], timeout=120)
        for _ in range(60):
            if S.dx("A", w, "test", "-S", "/run/nca/nca.sock").returncode == 0:
                break
            time.sleep(2)
        ev("mutant binary installed on the cut-off worker only", worker=w)
        time.sleep(90)
    res["binary_sha256_prefix_on_cutoff_worker"] = S.dx("A", w, "sha256sum", "/usr/local/bin/nca").stdout[:8]
    res["binary_sha256_prefix_on_other_worker"] = S.dx("A", o, "sha256sum", "/usr/local/bin/nca").stdout[:8]
    res["binary_sha256_prefix_on_controllers"] = {c: S.dx("A", c, "sha256sum", "/usr/local/bin/nca").stdout[:8]
                                                  for c in S.CONTROLLERS}
    log(f"binaries {json.dumps({k: v for k, v in res.items() if k.startswith('binary')}, sort_keys=True)}")

    # ---- baseline
    base = S.snapshot("baseline")
    a0 = auth_lines(w, time.time() - 20)
    res["baseline"] = {"views": S.views_of(base), "events": base["events"], "load": base["load"],
                       "status_cutoff_worker": mstatus(w), "overlay_table_lines": overlay_table_lines(w),
                       "authorization_lines_in_20s": len(a0),
                       "authorization_deadline_minus_started_ms": sorted({d - s for _, s, d in a0}),
                       "committed_machines": base["views"]["m1"]["committed"]["machines"].keys() and
                       sorted(base["views"]["m1"]["committed"]["machines"]),
                       "voters": base["views"]["m1"]["committed"]["voter_ids"],
                       "revision": base["views"]["m1"]["committed"]["revision"]}
    ev("baseline taken", views=S.views_of(base)["m1"])
    cap = S.Capture("A", f"x-{label}")
    cap.start()
    time.sleep(65)

    # ---- the cut
    try:
        t_cut = time.time()
        rc = firewall(w, "add")
        ev("cut: rules added inside the cut-off worker", rc=rc, rules=fw_rules(w))
        res["cut"] = {"t_epoch": t_cut, "rules": fw_rules(w), "rc": rc}
        time.sleep(15)
        lines = auth_lines(w, t_cut - 30)
        after_cut = [x for x in lines if x[0] > t_cut + 3]
        last = max(lines, key=lambda x: x[2])
        deadline_s = last[2] / 1000.0
        off = time.time() - boot()                     # epoch minus boottime
        epoch_exp = deadline_s + off
        res["lease"] = {"last_renewal_line_epoch": last[0], "last_renewal_started_ms": last[1],
                        "last_deadline_ms": last[2], "lines_after_cut_plus_3s": len(after_cut),
                        "last_renewal_seconds_before_cut": round(t_cut - last[0], 2),
                        "deadline_epoch": round(epoch_exp, 2),
                        "seconds_from_cut_to_deadline": round(epoch_exp - t_cut, 1),
                        "valid_ms": last[2] - last[1]}
        ev("lease fixed by the last renewal", deadline_boottime_s=round(deadline_s, 3),
           seconds_to_deadline=round(deadline_s - boot(), 1))
        samples = []
        snap_first = S.snapshot("after-cut-first")
        samples.append({"label": "after-cut-first", "t": time.time() - t_cut, "views": S.views_of(snap_first),
                        "status": mstatus(w), "events": snap_first["events"]})
        ref_done = False
        pre_ref = None
        next_sample = time.time() + 150
        while boot() < deadline_s + MARGIN_S:
            time.sleep(5)
            if not ref_done and boot() >= deadline_s - 45:
                pre_ref = S.snapshot("pre-expiry-reference")
                ref_done = True
                ev("pre-expiry reference taken", seconds_before_deadline=round(deadline_s - boot(), 1),
                   status=mstatus(w))
            if time.time() >= next_sample and boot() < deadline_s - 60:
                sn = S.snapshot("cut-sample")
                samples.append({"label": f"cut+{int(time.time() - t_cut)}s", "t": time.time() - t_cut,
                                "views": S.views_of(sn), "status": mstatus(w), "events": sn["events"]})
                log(f"sample cut+{int(time.time() - t_cut)}s status {samples[-1]['status']} views m1 {samples[-1]['views']['m1']}")
                next_sample = time.time() + 150
        if pre_ref is None:
            pre_ref = S.snapshot("pre-expiry-reference-late")
        res["cut_samples"] = samples
        # ---- expiry shown
        lines2 = auth_lines(w, t_cut - 30)
        res["lease"]["last_line_still_the_same"] = max(x[2] for x in lines2) == last[2]
        res["lease"]["boottime_s_now"] = round(boot(), 3)
        res["lease"]["seconds_past_deadline_now"] = round(boot() - deadline_s, 2)
        res["status_at_expiry_check"] = mstatus(w)
        res["overlay_table_lines_after_expiry"] = overlay_table_lines(w)
        ev("expired by the product's own rule (deadline passed, no renewal)", seconds_past_deadline=round(boot() - deadline_s, 1),
           status=res["status_at_expiry_check"])

        # ---- the window after the expiry
        t_obs0 = time.time()
        obs_snaps = [S.snapshot("window+0")]
        while time.time() < t_obs0 + OBSERVE_S:
            time.sleep(min(60, max(1, t_obs0 + OBSERVE_S - time.time())))
            if time.time() - t_obs0 > 100 and len(obs_snaps) == 1:
                obs_snaps.append(S.snapshot("window+mid"))
        t_obs1 = time.time()
        obs_snaps.append(S.snapshot("window+end"))
        res["observation"] = {"t0": t_obs0, "t1": t_obs1, "seconds_after_deadline_at_start": round(t_obs0 - epoch_exp, 1),
                              "status_end": mstatus(w)}
        ev("observation window closed", seconds=round(t_obs1 - t_obs0, 1), status=res["observation"]["status_end"])
        ds = read_safe(cap.path)
        jr = S.journal("A", w, t_cut - 120)
        res["observation"]["window"] = window_both(ds, jr, w, t_obs0, t_obs1, t_cut, float("inf"))
        res["observation"]["views_per_snapshot"] = [S.views_of(x) for x in obs_snaps]
        res["observation"]["changes_vs_pre_expiry_reference"] = count_changes(pre_ref, obs_snaps[-1])
        res["observation"]["changes_vs_baseline"] = count_changes(base, obs_snaps[-1])
        # the same measures in the 120 s before the deadline minus 30 s (lease valid): the contrast
        pre0, pre1 = epoch_exp - 150, epoch_exp - 30
        res["pre_expiry_window"] = window(ds, jr, w, pre0, pre1, "valid", t_cut, float("inf"))
        res["pre_expiry_window"]["seconds_before_deadline"] = [150, 30]
        # first refusal from the other worker against the deadline
        toff = time.time() - boot()
        first_drop = [ts for ts, kind, a in jr if kind == "dropped" and a[0].startswith(S.ip("A", o)) and ts > t_cut]
        acc_o = [ts for ts, kind, a in jr if kind == "accepted" and a[0] == S.mid(o) and ts > t_cut]
        res["transition"] = {
            "first_refusal_from_other_worker_boottime_minus_deadline_s": round(min(first_drop) - toff - deadline_s, 2) if first_drop else None,
            "last_acceptance_from_other_worker_boottime_minus_deadline_s": round(max(acc_o) - toff - deadline_s, 2) if acc_o else None,
            "acceptances_from_other_worker_after_deadline": sum(1 for x in acc_o if x - toff > deadline_s),
            "refusals_from_other_worker_before_deadline": sum(1 for x in first_drop if x - toff < deadline_s)}

        # ---- the copies
        sel1 = [d for d in ds if d.src == S.ip("A", o) and d.dst == S.ip("A", w) and epoch_exp - 120 <= d.ts <= epoch_exp - 30]
        sel2 = [d for d in ds if d.src in CTRL_IPS and d.dst == S.ip("A", w) and t_cut - 62 <= d.ts <= t_cut - 2]
        sets = {"other-worker": sel1, "controllers": sel2}
        res["copy_sets"] = {"other_worker": {"n": len(sel1), "kinds": dict(collections.Counter((G.describe(d.payload) or ['?'])[0] for d in sel1)),
                                             "window": "120 s to 30 s before the deadline", "all_sent_by": o},
                            "controllers": {"n": len(sel2), "kinds": dict(collections.Counter((G.describe(d.payload) or ['?'])[0] for d in sel2)),
                                            "by_controller": dict(collections.Counter(CTRL_IPS[d.src] for d in sel2)),
                                            "pingreq_with_worker_target": sum(1 for d in sel2 if S.target_id(d.payload) in {S.mid(x) for x in S.WORKERS}),
                                            "window": "62 s to 2 s before the cut", }}
        phases = ["other-worker", "controllers"] if order == "workers-first" else ["controllers", "other-worker"]
        res["copy_phases"] = {}
        for ph in phases:
            sn0 = S.snapshot(f"before-copies-{ph}")
            pcap = S.Capture("A", f"x-{label}-copies-{ph}")
            pcap.start()
            t_s0 = time.time()
            sent = G.resend(sets[ph], [S.ip("A", w)], repeat=REPEAT, pace=0.002)
            t_s1 = time.time()
            time.sleep(PHASE_WATCH_S)
            sn1 = S.snapshot(f"after-copies-{ph}")
            pcap.stop()
            pds = pcap.read()
            pjr = S.journal("A", w, t_s0 - 2)
            r = window_both(pds, pjr, w, t_s0, t_s1 + 3, t_cut, float("inf"))
            r.update({"set": ph, "copies_sent": sent, "repeat": REPEAT, "burst_s": round(t_s1 - t_s0, 2),
                      "copies_seen_on_bridge_to_worker_from_bridge_address": sum(
                          1 for d in pds if d.src == S.host_ip("A") and d.dst == S.ip("A", w)),
                      "membership_lines_to_end_of_watch": S.tally(pjr, t_s0, time.time())[2],
                      "changes": count_changes(sn0, sn1), "status": mstatus(w), "uptime": up()})
            res["copy_phases"][ph] = r
            ev(f"copy phase {ph} done", sent=sent)
        time.sleep(30)
        snap_after_copies = S.snapshot("after-copies")
        res["after_copies"] = {"changes_vs_pre_expiry_reference": count_changes(pre_ref, snap_after_copies),
                               "changes_vs_baseline": count_changes(base, snap_after_copies),
                               "overlay_table_lines": overlay_table_lines(w)}
        res["whole_period"] = {"capture_datagrams_to_worker_by_src": {
            s: n for s, n in collections.Counter(d.src for d in ds if d.dst == S.ip("A", w) and d.ts >= t_cut).items()}}
    finally:
        # ---- the rule removed (also when the check stops early)
        t_rm = time.time()
        rc = firewall(w, "del")
        ev("rule removed", rc=rc, remaining_rules=fw_rules(w))
    res["restore"] = {"t_rm": t_rm, "rc": rc, "remaining_rules": fw_rules(w)}
    t_auth = t_acc = t_active = t_equal = None
    sender_o = S.mid(o)
    deadline_wait = time.time() + 300
    last_view = None
    while time.time() < deadline_wait and (t_auth is None or t_acc is None or t_equal is None):
        if t_auth is None:
            al = [x for x in auth_lines(w, t_rm - 1) if x[0] >= t_rm]
            if al:
                t_auth = min(x[0] for x in al)
                ev("first renewal accepted after the rule was removed", seconds_after_removal=round(t_auth - t_rm, 2))
        if t_auth is not None and t_acc is None:
            ac = [x for x in accepted_from(w, sender_o, t_rm - 1) if x >= t_auth]
            if ac:
                t_acc = min(ac)
                ev("first datagram of the other worker accepted again", seconds_after_removal=round(t_acc - t_rm, 2))
        if t_equal is None:
            v = S.committed_and_view("A", S.CONTROLLERS)
            views = {c: x["view"] for c, x in v.items() if x.get("answered")}
            last_view = views
            if views and all(st == "active" for vv in views.values() for st in vv.values()) and len(views) == 3:
                if t_active is None:
                    t_active = time.time()
                    ev("every controller shows every machine active", seconds_after_removal=round(t_active - t_rm, 1))
                if not S.committed_equal(base, {"views": v}):
                    t_equal = time.time()
                    ev("views and committed state equal the baseline", seconds_after_removal=round(t_equal - t_rm, 1))
        if t_equal is None:
            time.sleep(2)
    final = S.snapshot("final")
    res["restore"].update({"first_renewal_after_removal_s": round(t_auth - t_rm, 2) if t_auth else None,
                           "first_datagram_of_other_worker_accepted_s": round(t_acc - t_rm, 2) if t_acc else None,
                           "all_active_s": round(t_active - t_rm, 1) if t_active else None,
                           "views_and_committed_equal_baseline_s": round(t_equal - t_rm, 1) if t_equal else None,
                           "last_views_polled": last_view, "status_cutoff_worker": mstatus(w),
                           "final_changes_vs_baseline": count_changes(base, final),
                           "final_changes_vs_pre_expiry_reference": count_changes(pre_ref, final) if pre_ref else None,
                           "overlay_table_lines": overlay_table_lines(w)})
    time.sleep(20)
    cap.stop()
    ev("end", uptime_end=up())
    res["uptime_end"] = up()
    S.save(f"expired-{label}", res)
    log(f"saved expired-{label}.json")


def lines(label):
    """After a pass: the membership lines (suspect, dead, gossip, new member) of every machine's journal from the cut to 30 s
    after the rule was removed, and the committed machine.* events, with times in seconds relative to the lease deadline."""
    d = json.load(open(os.path.join(S.OUT, f"expired-{label}.json")))
    t_cut, dl, t_rm = d["cut"]["t_epoch"], d["lease"]["deadline_epoch"], d["restore"]["t_rm"]
    out = {"seconds_relative_to": "lease deadline", "membership_lines": {}, "events": []}
    for m in S.CL["A"]["machines"]:
        jr = S.journal("A", m, t_cut - 5) or []
        out["membership_lines"][m] = [{"t": round(ts - dl, 1), "kind": k, "member": a[0], **({"liveness": a[1]} if len(a) > 1 else {})}
                                      for ts, k, a in jr if k not in ("accepted", "dropped") and ts <= t_rm + 30]
    rc, ev = S.nca("A", "m1", "events", "--types", "machine.*", "--limit", "1000")
    out["events"] = [{"cursor": e["cursor"], "type": e["type"], "machine": e["machine_id"],
                      "t": round(e["timestamp"] / 1000 - dl, 1)} for e in ev["items"]]
    S.save(f"expired-{label}-lines", out)


def main():
    cmd = sys.argv[1]
    if cmd == "product":
        run_pass("product")
    elif cmd == "lines":
        lines(sys.argv[2])
    elif cmd == "mutant":
        run_pass("mutant", binary=sys.argv[2])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
