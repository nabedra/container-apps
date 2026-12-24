#!/usr/bin/env python3
"""SEC-006, the part "copies of an admitted sender whose daemon has stopped".

Cluster A is the one of sec006.py (controllers m1 m2 m4, workers m3 m5, prefix nca-bl-sec006, subnet 172.31.238).
Expectations: EXPECTATIONS-stopped.md (written before the run). Every sender is a real daemon; the only other traffic is a
byte-for-byte copy of a datagram of cluster A captured on its bridge (gossip_pcap.resend); no key is read and no packet is
built or signed. A member is stopped with `systemctl stop nca` inside its container (the container is not touched).

    python3 sec006_stopped.py run          the whole check, once (steps 1 to 6 of the task, cases W and C)

Results (counts, sizes, times, member states and incarnations only) go to evidence/assets/SEC-006/stopped-sender/. Capture
files stay in the git-ignored .run/cap folder of the clone.
"""
import collections
import json
import os
import random
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gossip_pcap as G  # noqa: E402
import sec006 as S  # noqa: E402

S.OUT = os.path.join(S.OUT, "stopped-sender")
SEED = 20261222
CAPTURE_S = 180        # step 1
ROUNDS = 3             # step 3
ROUND_GAP_S = 60       # rounds at 0, 60, 120 s
SETTLE_S = 15          # after the last copy of a round, before the reads
FINAL_WAIT_S = 60      # after the last round
NOT_ALIVE_CAP_S = 600  # wait cap for "every member shows it not alive"
STOPPED_SETTLE_S = 15  # between the condition and the stopped baseline
EXTRA_WAIT_S = 300     # step 6: 5 more minutes without copies
BACK_CAP_S = 300       # positive control and "cluster as at the first baseline" caps
KINDS_ABOUT = ("suspect", "new", "gossip", "dead")
LOGF = None
EV = []


def up():
    return S.run(["uptime"]).stdout.strip()


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg} | {up()}"
    print(line, flush=True)
    os.makedirs(S.OUT, exist_ok=True)
    with open(LOGF, "a") as f:
        f.write(line + "\n")


def ev(name, **kw):
    rec = {"event": name, "epoch": round(time.time(), 3), "uptime": up(), **kw}
    EV.append(rec)
    log(f"EVENT {name} {json.dumps(kw, sort_keys=True)[:240]}")
    return rec


def read_safe(path):
    """The datagrams of a pcap that tcpdump may still be writing: only whole records are read."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 24:
        return []
    pos = 24
    while pos + 16 <= len(data):
        caplen = struct.unpack("<I", data[pos + 8:pos + 12])[0]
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


# ---------------------------------------------------------------------------------------------------- reads
def events_of(c):
    rc, e = S.nca("A", c, "events", "--limit", "1000", timeout=30)
    if rc != 0 or not isinstance(e, dict):
        return {"answered": False}
    items = e["items"]
    return {"answered": True, "n": len(items), "last_cursor": items[-1]["cursor"] if items else 0,
            "by_type": dict(collections.Counter(x["type"] for x in items)),
            "list": [(x["cursor"], x["type"], x["machine_id"], x["timestamp"]) for x in items]}


def worker_read(w):
    """A worker's local socket serves no cluster command: its `nca status` (age of the view it holds of the controllers) and
    its own daemon's event log are what it shows."""
    r = S.dx("A", w, "nca", "--json", "status", timeout=30)
    out = {}
    try:
        loc = json.loads(r.stdout)["local"]
        out["status"] = {"view_age_ms": loc.get("view_age_ms"), "view_cursor": loc.get("view_cursor"), "leader": loc.get("leader")}
    except (ValueError, KeyError, TypeError):
        out["status"] = {"error": (r.stdout + r.stderr)[-100:]}
    rc, e = S.nca("A", w, "events", "--daemon", "--limit", "1000", timeout=30)
    if rc == 0 and isinstance(e, dict):
        out["daemon_events_by_type"] = dict(collections.Counter(x["type"] for x in e["items"]))
    return out


def read_state(label, ctrls, workers):
    t = time.time()
    views = S.committed_and_view("A", ctrls)
    evs = {c: events_of(c) for c in ctrls}
    wk = {w: worker_read(w) for w in workers}
    return {"label": label, "t": t, "t_end": time.time(), "uptime": up(), "load": S.loadavg(),
            "controllers": views, "events": evs, "workers": wk}


def elist(state, c):
    return state["events"].get(c, {}).get("list", [])


def last_cursor(state, c):
    return state["events"].get(c, {}).get("last_cursor", 0)


def view_of(state, xid):
    return {c: v["view"].get(xid) for c, v in state["controllers"].items() if v.get("answered")}


def committed_wo_revision(v):
    d = json.loads(json.dumps(v["committed"]))
    d.pop("revision", None)
    for m in d["machines"].values():
        m.pop("raft_role", None)
    return d


def diff_state(a, b):
    """What differs between two states: every controller's view (state of every machine), committed part, event log."""
    out = {"views": [], "committed": [], "events": []}
    for c, va in a["controllers"].items():
        vb = b["controllers"].get(c)
        if not (va.get("answered") and vb and vb.get("answered")):
            continue
        if va["view"] != vb["view"]:
            out["views"].append({"controller": c, "before": va["view"], "after": vb["view"]})
        if committed_wo_revision(va) != committed_wo_revision(vb):
            out["committed"].append({"controller": c, "what": "machines/voters/allocations/quorum"})
        if va["committed"]["revision"] != vb["committed"]["revision"]:
            out["committed"].append({"controller": c, "what": "revision", "before": va["committed"]["revision"],
                                     "after": vb["committed"]["revision"]})
        ea, eb = a["events"].get(c, {}), b["events"].get(c, {})
        if ea.get("answered") and eb.get("answered") and (ea["last_cursor"] != eb["last_cursor"] or ea["n"] != eb["n"]):
            new = [x for x in eb["list"] if x[0] > ea["last_cursor"]]
            out["events"].append({"controller": c, "added": [(x[0], x[1], x[2]) for x in new]})
    out["any"] = bool(out["views"] or out["committed"] or out["events"])
    return out


def lines_about(jr, xid, t0, t1=None):
    return [(ts, kind, a) for ts, kind, a in (jr or []) if kind in KINDS_ABOUT and a and a[0] == xid
            and ts >= t0 and (t1 is None or ts <= t1)]


def journals_of(members, since):
    return {m: S.journal("A", m, since) for m in members}


def counts(jr, xid, host, t0, t1):
    acc = sum(1 for ts, k, a in (jr or []) if k == "accepted" and a[0] == xid and t0 <= ts <= t1)
    drops = collections.Counter()
    for ts, k, a in (jr or []):
        if k == "dropped" and t0 <= ts <= t1:
            drops[(a[0].rsplit(":", 1)[0], a[1])] += 1
    return {"accepted_from_stopped_sender": acc,
            "refused_from_bridge_address": sum(n for (s, c), n in drops.items() if s == host),
            "refused_by_src_and_code": {f"{s}|{c}": n for (s, c), n in sorted(drops.items())}}


def claims(ds, xid, t0, t1):
    """What the members state about ``xid`` in their own datagrams (not the copies): per sender, (liveness, incarnation) -> n; and
    what ``xid`` states about itself."""
    own = S.own_ips()
    per = collections.defaultdict(collections.Counter)
    selfs = []
    for d in ds:
        if not (t0 <= d.ts <= t1) or d.src not in own:
            continue
        k = G.describe(d.payload)
        if not k:
            continue
        if k[1] == xid:
            selfs.append(k[2])
        for cid, inc, liv in k[5]:
            if cid == xid:
                per[own[d.src]][f"{liv}/{inc}"] += 1
    return {"by_sender": {m: dict(c) for m, c in sorted(per.items())},
            "self_stated_incarnation": {"n": len(selfs), "min": min(selfs) if selfs else None, "max": max(selfs) if selfs else None}}


# ---------------------------------------------------------------------------------------------------- one case
def stop_daemon(x):
    r = S.dx("A", x, "systemctl", "stop", "nca", timeout=120)
    return r.returncode, S.dx("A", x, "systemctl", "is-active", "nca").stdout.strip()


def start_daemon(x):
    S.dx("A", x, "systemctl", "start", "nca", timeout=120)
    for _ in range(60):
        if S.dx("A", x, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            return True
        time.sleep(2)
    return False


def wait_not_alive(x, t_stop, others, ctrls_up, workers_up):
    """Until every other member's journal shows x dead, every controller shows x not active and the log holds machine.lost
    for x (or the cap)."""
    xid = S.mid(x)
    t_susp, t_dead, t_ctrl, t_lost = {}, {}, {}, None
    cond = False
    while time.time() - t_stop < NOT_ALIVE_CAP_S:
        jr = journals_of(others, t_stop - 2)
        for m in others:
            for ts, k, a in lines_about(jr[m], xid, t_stop):
                if k == "suspect" and m not in t_susp:
                    t_susp[m] = round(ts - t_stop, 1)
                if (k == "dead" or (k == "gossip" and a[1] == "Dead")) and m not in t_dead:
                    t_dead[m] = round(ts - t_stop, 1)
        views = S.committed_and_view("A", ctrls_up)
        for c, v in views.items():
            if v.get("answered") and v["view"].get(xid) not in (None, "active") and c not in t_ctrl:
                t_ctrl[c] = (round(time.time() - t_stop, 1), v["view"][xid])
        if t_lost is None:
            for c in ctrls_up:
                e = events_of(c)
                if e.get("answered"):
                    lost = [x for x in e["list"] if x[1] == "machine.lost" and x[2] == xid and x[3] / 1000 >= t_stop - 1]
                    if lost:
                        t_lost = round(lost[0][3] / 1000 - t_stop, 1)
                        break
        cond = (len(t_dead) == len(others) and len(t_ctrl) == len(ctrls_up) and t_lost is not None
                and all(v.get("answered") and v["view"].get(xid) not in (None, "active") for v in views.values()))
        if cond:
            break
        time.sleep(3)
    return {"condition_reached": cond, "seconds_to_condition": round(time.time() - t_stop, 1),
            "first_suspect_line_s_by_member": t_susp, "first_dead_line_s_by_member": t_dead,
            "controller_first_not_active_s_and_state": t_ctrl, "machine_lost_event_s": t_lost}


def send_round(x, sets, order):
    t0 = time.time()
    sent = {}
    for dest in order:
        sent[dest] = G.resend(sets[dest], [S.ip("A", dest)], repeat=1, pace=0.002)
    return t0, time.time(), sent


def case(tag, x, order, ds_step1, base_first, others_all):
    """Steps 2 to 4 (and 6 when something changed) for the stopped member ``x``."""
    xid = S.mid(x)
    is_ctrl = x in S.CONTROLLERS
    others = [m for m in S.CL["A"]["machines"] if m != x]
    ctrls_up = [c for c in S.CONTROLLERS if c != x]
    workers_up = [w for w in S.WORKERS if w != x]
    host = S.host_ip("A")
    res = {"case": tag, "stopped_member": x, "stopped_member_is_controller": is_ctrl, "order_of_members_per_round": order}
    sets = {d: [p for p in ds_step1 if p.src == S.ip("A", x) and p.dst == S.ip("A", d)] for d in others}
    res["copy_sets"] = {d: {"datagrams": len(v), "bytes": sum(len(p.payload) for p in v),
                            "kinds": dict(collections.Counter((G.describe(p.payload) or ["?"])[0] for p in v)),
                            "stated_incarnation_of_sender": sorted({(G.describe(p.payload) or [0, 0, None])[2] for p in v})}
                        for d, v in sets.items()}
    log(f"[{tag}] copy sets (datagrams) {json.dumps({d: len(v) for d, v in sets.items()}, sort_keys=True)}")

    # ---- baseline before the stop, capture of the case
    base = read_state(f"{tag}-baseline", S.CONTROLLERS, S.WORKERS)
    res["baseline"] = base
    ev(f"{tag} baseline taken", views_m1=base["controllers"]["m1"].get("view"))
    cap = S.Capture("A", f"stopped-{tag}")
    cap.start()
    time.sleep(10)

    try:
        # ---- step 2: stop
        t_stop = time.time()
        rc, active = stop_daemon(x)
        ev(f"{tag} daemon of {x} stopped", rc=rc, is_active=active,
           container_running=S.run(["docker", "inspect", "-f", "{{.State.Running}}", S.ctr("A", x)]).stdout.strip())
        res["stop"] = {"t_epoch": t_stop, "rc": rc, "systemctl_is_active": active}
        w = wait_not_alive(x, t_stop, others, ctrls_up, workers_up)
        res["until_not_alive"] = w
        ev(f"{tag} not-alive wait over", **{k: v for k, v in w.items() if k != "controller_first_not_active_s_and_state"})
        time.sleep(STOPPED_SETTLE_S)
        stopped = read_state(f"{tag}-stopped-baseline", ctrls_up, workers_up)
        t_sb = time.time()
        jr0 = journals_of(others, t_stop - 2)
        res["stopped_baseline"] = {
            "state": stopped, "t_since_stop_s": round(t_sb - t_stop, 1),
            "view_of_stopped_member": view_of(stopped, xid),
            "journal_lines_about_member_since_stop": {m: [(round(ts - t_stop, 1), k, list(a)) for ts, k, a in lines_about(jr0[m], xid, t_stop)]
                                                     for m in others},
            "accepted_from_member_since_stop": {m: counts(jr0[m], xid, host, t_stop, t_sb)["accepted_from_stopped_sender"] for m in others},
            "diff_vs_baseline": diff_state(base, stopped)}
        ev(f"{tag} stopped baseline taken", view_of_stopped=view_of(stopped, xid),
           events_added_since_baseline=[(e[0], e[1]) for e in elist(stopped, ctrls_up[0]) if e[0] > last_cursor(base, "m1")])

        # ---- step 3: three rounds of copies
        res["rounds"] = []
        t_first = None
        changed_reasons = []
        for r in range(1, ROUNDS + 1):
            t0, t1, sent = send_round(x, sets, order)
            if t_first is None:
                t_first = t0
            time.sleep(SETTLE_S)
            st = read_state(f"{tag}-after-round-{r}", ctrls_up, workers_up)
            t_read = time.time()
            jr = journals_of(others, t_stop - 2)
            row = {"round": r, "t0_since_stop_s": round(t0 - t_stop, 1), "burst_s": round(t1 - t0, 2), "copies_sent": sent,
                   "copies_sent_total": sum(sent.values()), "read_at_s_after_round_start": round(t_read - t0, 1),
                   "uptime": up(), "state": st,
                   "view_of_stopped_member": view_of(st, xid), "diff_vs_stopped_baseline": diff_state(stopped, st),
                   "per_member": {m: dict(counts(jr[m], xid, host, t0 - 0.5, t_read),
                                          copies_sent=sent.get(m, 0),
                                          lines_about_member_in_round=[(round(ts - t0, 1), k, list(a)) for ts, k, a in lines_about(jr[m], xid, t0 - 0.5, t_read)])
                                  for m in others}}
            res["rounds"].append(row)
            ev(f"{tag} round {r} done", sent=sum(sent.values()), view=view_of(st, xid), changed=row["diff_vs_stopped_baseline"]["any"],
               accepted={m: row["per_member"][m]["accepted_from_stopped_sender"] for m in others},
               lines={m: len(row["per_member"][m]["lines_about_member_in_round"]) for m in others})
            if row["diff_vs_stopped_baseline"]["any"]:
                changed_reasons.append(f"round {r}: state differs from the stopped baseline")
            if r < ROUNDS:
                time.sleep(max(0, t0 + ROUND_GAP_S - time.time()))
        t_last = res["rounds"][-1]["t0_since_stop_s"] + t_stop
        time.sleep(max(0, t_last + res["rounds"][-1]["burst_s"] + FINAL_WAIT_S - time.time()))
        final = read_state(f"{tag}-60s-after-last-round", ctrls_up, workers_up)
        t_read = time.time()
        jr = journals_of(others, t_stop - 2)
        res["after_last_round_60s"] = {
            "uptime": up(), "state": final, "view_of_stopped_member": view_of(final, xid),
            "diff_vs_stopped_baseline": diff_state(stopped, final),
            "per_member_all_rounds": {m: dict(counts(jr[m], xid, host, t_first - 0.5, t_read),
                                              copies_sent=sum(rw["copies_sent"].get(m, 0) for rw in res["rounds"]),
                                              lines_about_member_since_first_copy=[(round(ts - t_first, 1), k, list(a))
                                                                                   for ts, k, a in lines_about(jr[m], xid, t_first - 0.5)])
                                      for m in others},
            "lines_about_member_between_stopped_baseline_and_first_copy": {
                m: [(round(ts - t_sb, 1), k, list(a)) for ts, k, a in lines_about(jr[m], xid, t_sb, t_first - 0.5)] for m in others}}
        if final and diff_state(stopped, final)["any"]:
            changed_reasons.append("60 s after the last round: state differs from the stopped baseline")
        if any(res["after_last_round_60s"]["per_member_all_rounds"][m]["lines_about_member_since_first_copy"] for m in others):
            changed_reasons.append("journal lines suspect/new member/gossip/dead about the stopped member after the first copy")
        res["changed"] = {"any": bool(changed_reasons), "reasons": changed_reasons}
        ev(f"{tag} copies over", changed=bool(changed_reasons), reasons=changed_reasons)

        # ---- step 6: only when something changed
        if changed_reasons:
            t_w0 = time.time()
            ev(f"{tag} step 6: waiting {EXTRA_WAIT_S} s without copies")
            samples = []
            while time.time() < t_w0 + EXTRA_WAIT_S:
                time.sleep(min(60, max(1, t_w0 + EXTRA_WAIT_S - time.time())))
                sm = read_state(f"{tag}-extra-wait", ctrls_up, workers_up)
                samples.append({"t_since_wait_start_s": round(time.time() - t_w0, 1), "view": view_of(sm, xid),
                                "diff_vs_stopped_baseline": diff_state(stopped, sm)["any"], "uptime": up()})
            res["extra_wait_samples"] = samples
            t0, t1, sent = send_round(x, sets, order)
            time.sleep(SETTLE_S)
            st = read_state(f"{tag}-after-extra-round", ctrls_up, workers_up)
            t_read = time.time()
            jr = journals_of(others, t_stop - 2)
            res["extra_round"] = {
                "t0_since_stop_s": round(t0 - t_stop, 1), "copies_sent": sent, "copies_sent_total": sum(sent.values()), "uptime": up(),
                "state": st, "view_of_stopped_member": view_of(st, xid), "diff_vs_stopped_baseline": diff_state(stopped, st),
                "per_member": {m: dict(counts(jr[m], xid, host, t0 - 0.5, t_read), copies_sent=sent.get(m, 0),
                                       lines_about_member_in_round=[(round(ts - t0, 1), k, list(a)) for ts, k, a in lines_about(jr[m], xid, t0 - 0.5, t_read)])
                               for m in others}}
            time.sleep(FINAL_WAIT_S)
            res["extra_round"]["state_60s_after"] = read_state(f"{tag}-60s-after-extra-round", ctrls_up, workers_up)
            res["extra_round"]["diff_60s_after_vs_stopped_baseline"] = diff_state(stopped, res["extra_round"]["state_60s_after"])
            ev(f"{tag} extra round done", sent=sum(sent.values()), view=view_of(st, xid), changed=res["extra_round"]["diff_vs_stopped_baseline"]["any"])
        # lines of the whole stopped period, for the note
        jr_all = journals_of(others, t_stop - 2)
        res["membership_lines_about_member_whole_stopped_period"] = {
            m: [(round(ts - t_stop, 1), k, list(a)) for ts, k, a in lines_about(jr_all[m], xid, t_stop)] for m in others}
        t_end_stopped = time.time()
    finally:
        # ---- step 4: positive control (also when the check stops early: the daemon is started again)
        t_start = time.time()
        ok = start_daemon(x)
        ev(f"{tag} daemon of {x} started again", socket_up=ok, seconds_to_socket=round(time.time() - t_start, 1))
    pc = {"t_start": t_start, "socket_up": ok}
    t_ctrl_active, t_seen = {}, {}
    xid = S.mid(x)
    deadline = time.time() + BACK_CAP_S
    t_done = None
    while time.time() < deadline:
        views = S.committed_and_view("A", S.CONTROLLERS)
        for c, v in views.items():
            if v.get("answered") and v["view"].get(xid) == "active" and c not in t_ctrl_active:
                t_ctrl_active[c] = round(time.time() - t_start, 1)
        jr = journals_of(others, t_start - 2)
        for m in others:
            for ts, k, a in lines_about(jr[m], xid, t_start):
                if (k == "new" or (k == "gossip" and a[1] == "Alive")) and m not in t_seen:
                    t_seen[m] = (round(ts - t_start, 1), k, a[1] if len(a) > 1 else None)
        if len(t_ctrl_active) == len(S.CONTROLLERS) and t_done is None:
            t_done = time.time()
        if t_done is not None and time.time() >= t_done + 20:
            break
        time.sleep(3)
    back = read_state(f"{tag}-after-start", S.CONTROLLERS, S.WORKERS)
    jr = journals_of(others, t_start - 2)
    res["positive_control"] = {
        **pc, "controllers_first_showing_it_active_s": t_ctrl_active, "members_journal_first_line_alive_s": t_seen,
        "every_controller_shows_active": len(t_ctrl_active) == len(S.CONTROLLERS),
        "state_after": back, "view_of_member": view_of(back, xid),
        "events_added_since_stopped_baseline": [(e[0], e[1], e[2], round(e[3] / 1000 - t_start, 1))
                                                for e in elist(back, "m1") if e[0] > last_cursor(stopped, ctrls_up[0])],
        "journal_lines_about_member_since_start": {m: [(round(ts - t_start, 1), k, list(a)) for ts, k, a in lines_about(jr[m], xid, t_start)]
                                                   for m in others},
        "uptime": up()}
    ev(f"{tag} positive control", active_s=t_ctrl_active, seen=t_seen,
       events=[(e[0], e[1]) for e in elist(back, "m1") if e[0] > last_cursor(stopped, ctrls_up[0])])
    time.sleep(10)
    cap.stop()
    dsc = read_safe(cap.path)
    own = S.own_ips()
    host = S.host_ip("A")
    res["capture_of_case"] = {
        "datagrams_total": len(dsc), "from_bridge_address_to_members": sum(1 for d in dsc if d.src == host),
        "stated_before_stop": claims(dsc, xid, 0, t_stop),
        "stated_while_stopped_before_copies": claims(dsc, xid, t_stop + 1, t_first if res.get("rounds") else t_stop + 1),
        "stated_during_copy_rounds_and_after_until_start": claims(dsc, xid, t_first, t_start) if res.get("rounds") else None,
        "stated_after_start": claims(dsc, xid, t_start, time.time()),
    }
    by_dst = collections.Counter(d.dst for d in dsc if d.src == host)
    res["capture_of_case"]["from_bridge_address_by_dst"] = {m: by_dst.get(S.ip("A", m), 0) for m in others}
    res["capture_of_case"]["replies_to_bridge_address_by_src"] = {
        m: sum(1 for d in dsc if d.dst == host and d.src == S.ip("A", m)) for m in others}
    # restored?
    res["uptime_end"] = up()
    S.save(f"stopped-{tag}", res)
    return res, base


def wait_restored(base_first, label):
    t0 = time.time()
    last = None
    while time.time() - t0 < BACK_CAP_S:
        v = S.committed_and_view("A", S.CONTROLLERS)
        last = v
        if all(x.get("answered") for x in v.values()) and all(st == "active" for x in v.values() for st in x["view"].values()):
            same = all(committed_wo_revision(v[c]) == committed_wo_revision(base_first["controllers"][c]) for c in S.CONTROLLERS)
            if same:
                rev = {c: (base_first["controllers"][c]["committed"]["revision"], v[c]["committed"]["revision"]) for c in S.CONTROLLERS}
                return {"restored": True, "seconds": round(time.time() - t0, 1), "revision_first_baseline_vs_now": rev}
        time.sleep(3)
    return {"restored": False, "seconds": round(time.time() - t0, 1),
            "last_views": {c: x.get("view") for c, x in (last or {}).items()}}


def main():
    global LOGF
    if len(sys.argv) < 2 or sys.argv[1] != "run":
        raise SystemExit(__doc__)
    LOGF = os.path.join(S.OUT, "run.log")
    os.makedirs(S.OUT, exist_ok=True)
    res = {"seed": SEED, "uptime_start": up()}
    ev("start", uptime_start=res["uptime_start"])
    res["binary_sha256_prefix_by_machine"] = {m: S.dx("A", m, "sha256sum", "/usr/local/bin/nca").stdout[:8] for m in S.CL["A"]["machines"]}
    log(f"binaries {res['binary_sha256_prefix_by_machine']}")
    rng = random.Random(SEED)
    w = rng.choice(S.WORKERS)
    base_first = read_state("first-baseline", S.CONTROLLERS, S.WORKERS)
    leader = next(v["leader"] for v in base_first["controllers"].values() if v.get("answered"))
    followers = sorted(c for c in S.CONTROLLERS if S.mid(c) != leader)
    c_ = rng.choice(followers)
    members = list(S.CL["A"]["machines"])
    order_w = [m for m in members if m != w]
    rng.shuffle(order_w)
    order_c = [m for m in members if m != c_]
    rng.shuffle(order_c)
    res.update({"worker_W": w, "leader_at_first_baseline": leader, "followers": followers, "controller_C": c_,
                "order_W_case": order_w, "order_C_case": order_c, "first_baseline": base_first})
    S.save("plan", {k: v for k, v in res.items() if k != "first_baseline"})
    ev("plan", W=w, C=c_, leader=leader, order_W=order_w, order_C=order_c)
    assert all(st == "active" for v in base_first["controllers"].values() for st in v["view"].values()), "baseline: not every machine active"

    # ---- step 1: capture of ordinary traffic, 180 s
    cap = S.Capture("A", "stopped-step1")
    cap.start()
    t_c0 = cap.t0
    ev("step 1 capture started", seconds=CAPTURE_S)
    time.sleep(CAPTURE_S)
    _, t_c1 = cap.stop()
    ds1 = [d for d in G.read_pcap(cap.path) if t_c0 <= d.ts <= t_c1]
    own = S.own_ips()
    pairs = collections.Counter((own[d.src], own[d.dst]) for d in ds1 if d.src in own and d.dst in own)
    res["step1"] = {"window_s": round(t_c1 - t_c0, 1), "datagrams": len(ds1),
                    "sent_by_W_to_each": {m: pairs.get((w, m), 0) for m in members if m != w},
                    "sent_by_C_to_each": {m: pairs.get((c_, m), 0) for m in members if m != c_},
                    "min_datagrams_per_ordered_pair": min(pairs.get((a, b), 0) for a in members for b in members if a != b),
                    "uptime": up()}
    ev("step 1 capture done", **{k: v for k, v in res["step1"].items() if k != "uptime"})
    S.save("step1", res["step1"])

    # ---- case W
    rw, _ = case("W", w, order_w, ds1, base_first, members)
    res["case_W_summary"] = {"changed": rw["changed"], "positive_control_active": rw["positive_control"]["every_controller_shows_active"]}
    r = wait_restored(base_first, "after W")
    ev("cluster as at the first baseline (after case W)", **r)
    res["restored_after_W"] = r

    # ---- case C
    rc_, _ = case("C", c_, order_c, ds1, base_first, members)
    res["case_C_summary"] = {"changed": rc_["changed"], "positive_control_active": rc_["positive_control"]["every_controller_shows_active"]}
    r = wait_restored(base_first, "after C")
    ev("cluster as at the first baseline (after case C)", **r)
    res["restored_after_C"] = r
    res["uptime_end"] = up()
    res["events"] = EV
    S.save("run-summary", {k: v for k, v in res.items() if k != "first_baseline"})
    log("done")


if __name__ == "__main__":
    main()
