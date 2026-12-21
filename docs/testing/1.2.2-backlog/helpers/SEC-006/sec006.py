#!/usr/bin/env python3
"""SEC-006 live part: unauthenticated or replayed gossip changes nothing, on two clusters of the local fixture.

Cluster A (5 machines: controllers m1 m2 m4, workers m3 m5) is the cluster under test. Cluster B (3 machines) is a
second enrolled cluster with other keys. Every sender is a real daemon. The only traffic that does not come from a
daemon straight to its peer is a byte-for-byte copy of a datagram captured on one of the two test bridges, sent again
unchanged to a gossip port of cluster A (gossip_pcap.resend). No key is read, no packet is built or signed.

Usage (environment: see ../../../../../.run/env.sh of the clone; this file needs only docker and sudo tcpdump):

    python3 sec006.py plan                 seeds and the choices they make
    python3 sec006.py ordinary             case 1: 5 minutes of ordinary traffic
    python3 sec006.py replay1              case 4: pause a worker < death time, refute, replay copies
    python3 sec006.py bcopies              case 3: copies of cluster B's datagrams to cluster A
    python3 sec006.py retire               case 2: remove a worker, its daemon keeps running
    python3 sec006.py replay2              case 4 again, after the sender was removed
    python3 sec006.py restart              restart one receiver's daemon and look again
    python3 sec006.py replay3              case 4 again, after the receiver restart
    python3 sec006.py mutant BINARY        negative control: the same copies against a daemon without the roster check

Results (counts, sizes, times, states, incarnations only) go to evidence/assets/SEC-006/. Capture files stay in the
git-ignored .run/cap folder of the clone.
"""
import collections
import json
import os
import random
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gossip_pcap as G  # noqa: E402

REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
OUT = os.path.join(REPO, "docs", "testing", "1.2.2-backlog", "evidence", "assets", "SEC-006")
RUN = os.path.join(REPO, ".run")
CAP = os.path.join(RUN, "cap")
STATE = os.path.join(RUN, "sec006-state.json")
SEED = 20261221
CL = {
    "A": dict(prefix="nca-bl-sec006", subnet="172.31.238", machines=["m1", "m2", "m3", "m4", "m5"]),
    "B": dict(prefix="nca-bl-sec006b", subnet="172.31.244", machines=["m1", "m2", "m3"]),
}
CONTROLLERS = ["m1", "m2", "m4"]
WORKERS = ["m3", "m5"]
PAUSE_S = 6          # docker pause of a worker: less than the time to declare dead (3 + 5 periods of 1 s)
BEFORE_S, AFTER_S = 30, 40   # capture before the pause and after the resume
ORDINARY_S = 300
RETIRE_S = 180


# ---------------------------------------------------------------------------------------------------- plumbing
def ctr(cl, m):
    return f"{CL[cl]['prefix']}-{m}"


def ip(cl, m):
    return f"{CL[cl]['subnet']}.1{m[1:]}"


def host_ip(cl):
    return f"{CL[cl]['subnet']}.1"


def mid(m):
    return f"{int(m[1:]):016d}"


def run(cmd, timeout=120, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def dx(cl, m, *cmd, timeout=60):
    return run(["docker", "exec", "-i", ctr(cl, m), *cmd], timeout=timeout)


def nca(cl, m, *args, timeout=60):
    try:
        r = dx(cl, m, "nca", "--json", *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, (r.stdout[-200:] + r.stderr[-200:]).strip()


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def state_load():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def state_save(s):
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)


def say(msg):
    line = f"{time.strftime('%H:%M:%S')} load {loadavg()} {msg}"
    print(line, flush=True)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "run.log"), "a") as f:
        f.write(line + "\n")


def save(name, doc):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name + ".json"), "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)


def bridge(cl):
    nid = run(["docker", "network", "inspect", CL[cl]["prefix"] + "-net", "--format", "{{.Id}}"]).stdout.strip()
    return "br-" + nid[:12]


class Capture:
    """tcpdump of the gossip port on a cluster's bridge (the datagrams of every machine of that cluster)."""

    def __init__(self, cl, name):
        os.makedirs(CAP, exist_ok=True)
        self.path = os.path.join(CAP, f"{name}.pcap")
        self.cl = cl
        self.p = None
        self.t0 = None

    def start(self):
        self.p = subprocess.Popen(["sudo", "tcpdump", "-Z", "root", "-U", "-s", "0", "-n", "-i", bridge(self.cl), "-w",
                                   self.path, "udp", "port", "7400"], stderr=subprocess.PIPE, stdout=subprocess.PIPE,
                                  start_new_session=True)
        time.sleep(2.5)
        self.t0 = time.time()

    def stop(self):
        t1 = time.time()
        time.sleep(0.5)
        subprocess.run(["sudo", "pkill", "-INT", "-f", f"tcpdump.*{self.path}"], capture_output=True)
        try:
            self.p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.p.kill()
        return self.t0, t1

    def read(self):
        return G.read_pcap(self.path)


# ---------------------------------------------------------------------------------------------------- views
def committed_and_view(cl, controllers):
    """For each controller that answers: its committed cluster record and its own membership view (the `state` of
    every machine: active, suspect (its SWIM view), unreachable (committed), draining, left)."""
    out = {}
    for c in controllers:
        rc, st = nca(cl, c, "cluster", "status", timeout=30)
        rc2, ms = nca(cl, c, "machines", timeout=30)
        if rc or rc2 or not isinstance(st, dict) or not isinstance(ms, dict):
            out[c] = {"answered": False}
            continue
        out[c] = {
            "answered": True,
            "committed": {
                "machine_count": st["machine_count"], "voter_ids": st["voter_ids"], "revision": st["revision"],
                "app_count": st["app_count"], "pod_count": st["pod_count"], "quorum": st["quorum_available"],
                "machines": {m["id"]: {"address": m["address"], "role": m["role"], "raft_role": m["raft_role"],
                                       "ingress": m["ingress"], "labels": m["labels"],
                                       "allocated": m["resources"]["allocated"]} for m in ms["items"]},
            },
            "leader": st["leader_id"],
            "view": {m["id"]: m["state"] for m in ms["items"]},
            "last_seen_age_ms": {m["id"]: (int(time.time() * 1000) - m["last_seen"]) if m.get("last_seen") else None
                                 for m in ms["items"]},
        }
    return out


def events_summary(cl, controller="m1"):
    """Committed machine.* events: the count by type and the last cursor."""
    for c in [controller] + [x for x in CONTROLLERS if x != controller]:
        rc, ev = nca(cl, c, "events", "--types", "machine.*", "--limit", "1000", timeout=30)
        if rc == 0 and isinstance(ev, dict):
            items = ev["items"]
            return {"by_type": dict(collections.Counter(e["type"] for e in items)),
                    "suspected": [(e["machine_id"], e["cursor"]) for e in items if e["type"] == "machine.suspected"],
                    "last_cursor": items[-1]["cursor"] if items else 0, "n": len(items)}
    return {"answered": False}


def snapshot(label, up_controllers=None):
    up = up_controllers or CONTROLLERS
    s = {"label": label, "t": time.time(), "load": loadavg(), "views": committed_and_view("A", up),
         "events": events_summary("A", up[0])}
    return s


def committed_equal(a, b):
    """True when the committed part (machines, voters, allocations, revision) of every controller that answered in both
    snapshots is the same. Leader and raft roles may move on their own and are reported, not compared."""
    diffs = []
    for c, va in a["views"].items():
        vb = b["views"].get(c)
        if not (va.get("answered") and vb and vb.get("answered")):
            continue
        ca, cb = json.loads(json.dumps(va["committed"])), json.loads(json.dumps(vb["committed"]))
        for doc in (ca, cb):
            for m in doc["machines"].values():
                m.pop("raft_role", None)
        if ca != cb:
            diffs.append({"controller": c, "before": ca, "after": cb})
    return diffs


def views_of(snap):
    return {c: v["view"] for c, v in snap["views"].items() if v.get("answered")}


# ---------------------------------------------------------------------------------------------------- journal
RE = {
    "accepted": re.compile(r"swim: authenticated packet accepted sender=(\w+)"),
    "dropped": re.compile(r'swim: packet dropped src=(\S+) code="?(\w+)"?'),
    "suspect": re.compile(r"swim: suspect member=(\w+)"),
    "new": re.compile(r"swim: new member member=(\w+)"),
    "gossip": re.compile(r"swim: gossip member=(\w+) liveness=(\w+)"),
    "dead": re.compile(r"swim: suspicion expired, dead member=(\w+)"),
}


def journal(cl, m, since):
    """The swim lines of a machine's daemon journal since ``since`` (epoch s): list of (ts, kind, args)."""
    try:
        r = dx(cl, m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-unix", "--since", f"@{int(since)}", timeout=120)
    except subprocess.TimeoutExpired:
        return None
    out = []
    for line in r.stdout.splitlines():
        if "nabedra_container_apps::swim" not in line:
            continue
        ts = float(line.split(" ", 1)[0])
        for kind, rx in RE.items():
            mt = rx.search(line)
            if mt:
                out.append((ts, kind, mt.groups()))
                break
    return out


def tally(lines, t0, t1):
    acc, drop, ev = collections.Counter(), collections.Counter(), []
    for ts, kind, a in lines:
        if not (t0 <= ts <= t1):
            continue
        if kind == "accepted":
            acc[a[0]] += 1
        elif kind == "dropped":
            drop[(a[0].rsplit(":", 1)[0], a[1])] += 1
        else:
            ev.append({"t": round(ts - t0, 2), "kind": kind, "args": list(a)})
    return acc, drop, ev


def journals(since, machines=None):
    return {m: journal("A", m, since) for m in (machines or CL["A"]["machines"])}


# ---------------------------------------------------------------------------------------------------- capture analysis
def own_ips():
    return {ip("A", m): m for m in CL["A"]["machines"]}


def analyse_capture(ds, t0, t1):
    """Own traffic of cluster A in the window: pair table, and the incarnation each sender states about itself."""
    ips = own_ips()
    pairs = collections.Counter()
    inc = collections.defaultdict(list)
    copies = collections.Counter()
    for d in ds:
        if not (t0 <= d.ts <= t1):
            continue
        k = G.describe(d.payload)
        if d.src in ips and d.dst in ips:
            pairs[(ips[d.src], ips[d.dst], k[0] if k else "?")] += 1
            if k and k[1] == mid(ips[d.src]):
                inc[ips[d.src]].append((round(d.ts - t0, 2), k[2]))
        else:
            copies[(d.src, d.dst, k[0] if k else "?")] += 1
    series = {}
    for m, lst in inc.items():
        vals = [v for _, v in lst]
        series[m] = {"n": len(vals), "min": min(vals), "max": max(vals), "distinct": len(set(vals)),
                     "nondecreasing": all(b >= a for a, b in zip(vals, vals[1:])),
                     "steps": [(t, v) for (t, v), (_, pv) in zip(lst[1:], lst) if v != pv]}
    return {"pairs": {f"{a}>{b}:{k}": n for (a, b, k), n in sorted(pairs.items())}, "incarnations": series,
            "non_member_datagrams": sum(copies.values())}


def to_machine_counts(ds, t0, t1):
    """Datagrams from cluster A's machines to each A machine, by sender, in the window (own traffic only)."""
    ips = own_ips()
    out = collections.defaultdict(collections.Counter)
    for d in ds:
        if t0 <= d.ts <= t1 and d.src in ips and d.dst in ips:
            out[ips[d.dst]][mid(ips[d.src])] += 1
    return out


def target_id(payload):
    """The id a PingReq asks the receiver to probe, else None."""
    m = G.message(payload)
    if isinstance(m, dict) and "PingReq" in m:
        try:
            return m["PingReq"]["target"]["id"]
        except (KeyError, TypeError):
            return None
    return None


def outcome(d, admitted_ips, removed_ids):
    """What Transport::decode is expected to do with datagram ``d`` (read from daemon/src/swim/mod.rs): refuse it when
    its sender is not in the committed roster (the original source address stands for the sender), or when it is a
    PingReq whose target is no longer in the roster; else accept it."""
    k = G.describe(d.payload)
    if k is None or d.src not in admitted_ips or k[1] in removed_ids:
        return "drop"
    if k[0] == "PingReq" and target_id(d.payload) in removed_ids:
        return "drop"
    return "accept"


def evaluate(ds, jr, machines, w0, w1, sel, repeat, admitted_ips, removed_ids):
    """Per machine, in the window [w0, w1]: what the capture shows A's machines sent it (own) and what was sent as
    copies (``sel`` x ``repeat``), the accept/drop each is expected to get, and what the journal says."""
    ips = own_ips()
    c_acc = sum(1 for d in sel if outcome(d, admitted_ips, removed_ids) == "accept") * repeat
    c_drop = len(sel) * repeat - c_acc
    rows = {}
    for m in machines:
        if jr.get(m) is None:
            rows[m] = {"journal": None}
            continue
        o_acc = o_drop = 0
        for d in ds:
            if w0 <= d.ts <= w1 and d.src in ips and d.dst == ip("A", m):
                if outcome(d, admitted_ips, removed_ids) == "accept":
                    o_acc += 1
                else:
                    o_drop += 1
        copies_seen = sum(1 for d in ds if w0 <= d.ts <= w1 and d.src == host_ip("A") and d.dst == ip("A", m))
        acc, drop, ev = tally(jr[m], w0, w1 + 0.05)
        rows[m] = {"own_datagrams_to_it": o_acc + o_drop, "copies_sent_to_it": len(sel) * repeat,
                   "copies_seen_on_bridge_to_it": copies_seen,
                   "expected_accepted": o_acc + c_acc, "accepted": sum(acc.values()),
                   "accepted_minus_expected": sum(acc.values()) - (o_acc + c_acc),
                   "expected_dropped": o_drop + c_drop, "dropped": sum(drop.values()),
                   "dropped_minus_expected": sum(drop.values()) - (o_drop + c_drop),
                   "of_which_expected_dropped_copies": c_drop,
                   "dropped_by_src_and_code": {f"{a}|{c}": n for (a, c), n in drop.items()},
                   "accepted_by_sender": dict(acc), "membership_lines": ev}
    return rows


# ---------------------------------------------------------------------------------------------------- cases
def plan():
    rng = random.Random(SEED)
    retired = rng.choice(WORKERS)
    kept = [w for w in WORKERS if w != retired][0]
    remaining = [m for m in CL["A"]["machines"] if m != retired]
    receiver = rng.choice(remaining)
    first = rng.choice(["bcopies", "retire"])
    p = {"seed": SEED, "retired_worker": retired, "kept_worker": kept, "restarted_receiver": receiver,
         "order_after_replay1": [first, "retire" if first == "bcopies" else "bcopies"]}
    s = state_load()
    s.update(p)
    state_save(s)
    save("plan", p)
    say(f"plan {json.dumps(p)}")
    return p


def case_ordinary():
    s = state_load()
    base = snapshot("ordinary-before")
    cap = Capture("A", "c0-ordinary")
    cap.start()
    t0 = cap.t0
    say(f"ordinary traffic: capture on A for {ORDINARY_S} s")
    samples = []
    end = t0 + ORDINARY_S
    while time.time() < end:
        time.sleep(min(30, max(0, end - time.time())))
        samples.append(snapshot(f"ordinary+{int(time.time() - t0)}s"))
    t0, t1 = cap.t0, cap.stop()[1]
    ds = cap.read()
    an = analyse_capture(ds, t0, t1)
    jr = journals(t0 - 5)
    adm = evaluate(ds, jr, CL["A"]["machines"], t0, t1, [], 0, set(own_ips()), set())
    after = samples[-1]
    ords = [(a, b) for a in CL["A"]["machines"] for b in CL["A"]["machines"] if a != b]
    ping = {f"{a}>{b}": an["pairs"].get(f"{a}>{b}:Ping", 0) for a, b in ords}
    ack = {f"{a}>{b}": an["pairs"].get(f"{a}>{b}:Ack", 0) for a, b in ords}
    all_views = [views_of(x) for x in [base] + samples]
    non_active = [(i, c, m, st) for i, v in enumerate(all_views) for c, vv in v.items() for m, st in vv.items()
                  if st != "active"]
    res = {"window": [t0, t1], "window_s": round(t1 - t0, 1), "datagrams": len(ds), "pairs_ping": ping, "pairs_ack": ack,
           "min_ping_per_ordered_pair": min(ping.values()), "min_ack_per_ordered_pair": min(ack.values()),
           "ordered_pairs": len(ords), "incarnation": an["incarnations"], "admission": adm,
           "view_samples": len(all_views), "non_active_observations": non_active,
           "committed_diffs": committed_equal(base, after), "events_before": base["events"], "events_after": after["events"],
           "load_start": base["load"], "load_end": after["load"], "uptime": run(["uptime"]).stdout.strip()}
    save("case1-ordinary", res)
    s["ordinary_end"] = t1
    state_save(s)
    say(f"ordinary done: datagrams {len(ds)} min ping/pair {res['min_ping_per_ordered_pair']} "
        f"min ack/pair {res['min_ack_per_ordered_pair']} non-active observations {len(non_active)}")


def running_machines():
    return [m for m in CL["A"]["machines"]
            if run(["docker", "inspect", "-f", "{{.State.Running}}", ctr("A", m)]).stdout.strip() == "true"]


def do_burst(name, sel, dests, repeat, admitted_srcs, watch_s, up_ctrls, removed_ids=frozenset(), pace=0.002):
    """Send the captured datagrams ``sel`` unchanged to every address in ``dests`` ``repeat`` times, with a capture of
    A's bridge running, and compare each machine's journal with what the capture shows it was sent. ``admitted_srcs``:
    the source addresses (of the original datagrams) whose senders the product is expected to admit."""
    machines = [m for m in CL["A"]["machines"] if ip("A", m) in dests]
    before = snapshot(name + "-before", up_controllers=up_ctrls)
    cap = Capture("A", name + "-burst")
    cap.start()
    t_r0 = time.time()
    sent = G.resend(sel, dests, repeat=repeat, pace=pace)
    t_r1 = time.time()
    time.sleep(watch_s)
    after = snapshot(name + "-after", up_controllers=up_ctrls)
    _, t_end = cap.stop()
    ds = cap.read()
    jr = {m: journal("A", m, t_r0 - 2) for m in machines}
    w0, w1 = t_r0, t_r1 + 3
    rows = evaluate(ds, jr, machines, w0, w1, sel, repeat, admitted_srcs, removed_ids)
    for m in machines:
        if jr[m] is not None:
            rows[m]["membership_lines_to_end_of_watch"] = tally(jr[m], w0, t_end)[2]
    kinds = collections.Counter((G.describe(d.payload) or ["?"])[0] for d in sel)
    return {"window": [w0, w1], "copies_selected": len(sel), "copies_by_kind": dict(kinds), "copies_sent": sent,
            "repeat": repeat, "burst_s": round(t_r1 - t_r0, 1), "watch_s": watch_s, "targets": machines,
            "views_before": views_of(before), "views_after": views_of(after),
            "events_before": before["events"], "events_after": after["events"],
            "committed_diffs": committed_equal(before, after), "per_machine": rows,
            "incarnation_after": analyse_capture(ds, w0, t_end)["incarnations"],
            "load_end": loadavg(), "uptime": run(["uptime"]).stdout.strip()}, ds


def expected_roster_srcs(removed=None):
    return {ip("A", m) for m in CL["A"]["machines"] if m != removed}


def pause_and_capture(name, s, replay_tag):
    """Pause the kept worker for PAUSE_S s with a capture running, then resume; returns capture info."""
    w = s["kept_worker"]
    base = snapshot(name + "-before")
    cap = Capture("A", name)
    cap.start()
    t0 = cap.t0
    say(f"{name}: capture {BEFORE_S} s, then docker pause {w} for {PAUSE_S} s")
    time.sleep(BEFORE_S)
    t_pause = time.time()
    run(["docker", "pause", ctr("A", w)])
    time.sleep(PAUSE_S)
    run(["docker", "unpause", ctr("A", w)])
    t_resume = time.time()
    say(f"{name}: resumed {w}; watching {AFTER_S} s")
    time.sleep(AFTER_S)
    mid_snap = snapshot(name + "-after-refutation")
    _, t1 = cap.stop()
    ds = cap.read()
    jr = journals(t0 - 5)
    return dict(base=base, mid=mid_snap, t0=t0, t1=t1, t_pause=t_pause, t_resume=t_resume, ds=ds, jr=jr, worker=w)


def case_replay1():
    s = state_load()
    c = pause_and_capture("c1-pause", s, "replay1")
    w, ds = c["worker"], c["ds"]
    wid = mid(w)
    an = analyse_capture(ds, c["t0"], c["t1"])
    jw = {m: [x for x in (c["jr"][m] or []) if x[0] >= c["t_pause"] - 1] for m in c["jr"]}
    susp = {m: [x for x in jw[m] if x[1] in ("suspect", "dead", "gossip") and wid in x[2]] for m in jw}
    # copies: every datagram of A's own machines captured before the resume (before and during the pause)
    ips = own_ips()
    sel = [d for d in ds if d.src in ips and d.dst in ips and d.ts < c["t_resume"]]
    s["replay_set"] = {"pcap": os.path.relpath(os.path.join(CAP, "c1-pause.pcap"), REPO), "t_resume": c["t_resume"],
                       "n": len(sel)}
    state_save(s)
    mid_views = views_of(c["mid"])
    pre_inc = an["incarnations"].get(w, {})
    # the replay burst
    dests = [ip("A", m) for m in CL["A"]["machines"]]
    say(f"replay1: {len(sel)} captured datagrams x {len(dests)} machines x 3")
    burst, _ = do_burst("replay1", sel, dests, 3, set(ips), 60, CONTROLLERS)
    res = {"paused_worker": w, "pause_s": PAUSE_S, "t_pause_to_resume": round(c["t_resume"] - c["t_pause"], 1),
           "capture_window_s": round(c["t1"] - c["t0"], 1), "datagrams_captured": len(ds),
           "suspicion_lines_about_paused_worker_after_pause": {m: [(round(x[0] - c["t_pause"], 1), x[1]) for x in v] for m, v in susp.items()},
           "views_after_refutation": mid_views, "paused_worker_incarnation_series": pre_inc,
           "all_senders_incarnation_during_pause_capture": an["incarnations"],
           "events_before_pause": c["base"]["events"], "events_after_refutation": c["mid"]["events"],
           "committed_diffs_over_pause": committed_equal(c["base"], c["mid"]), "burst": burst,
           "uptime": run(["uptime"]).stdout.strip()}
    save("case4-replay1", res)
    say(f"replay1 done: suspicion lines {sum(len(v) for v in susp.values())}; sent {burst['copies_sent']}")


def replay_again(tag, removed=None, restarted=None):
    """Replay the stored copy set of replay1 again to every machine that runs, and compare."""
    s = state_load()
    ds = G.read_pcap(os.path.join(REPO, s["replay_set"]["pcap"]))
    ips = own_ips()
    sel = [d for d in ds if d.src in ips and d.dst in ips and d.ts < s["replay_set"]["t_resume"]]
    running = [m for m in running_machines() if m != removed]  # a removed machine runs no SWIM any more
    dests = [ip("A", m) for m in running]
    burst, _ = do_burst(tag, sel, dests, 3, expected_roster_srcs(removed), 60, [c for c in CONTROLLERS if c in running],
                        removed_ids={mid(removed)} if removed else set())
    burst.update({"removed_sender": removed, "restarted_receiver": restarted})
    save(tag, burst)
    say(f"{tag} done: sent {burst['copies_sent']}")


def bcopies():
    s = state_load()
    cap = Capture("B", "cB-gossip")
    if not os.path.exists(cap.path):  # the second round (after the receiver restart) sends the same copies again
        cap.start()
        say("cluster B capture 60 s")
        time.sleep(60)
        cap.stop()
    ds = [d for d in cap.read()]
    bips = {ip("B", m) for m in CL["B"]["machines"]}
    sel = [d for d in ds if d.src in bips and d.dst in bips]
    running = [m for m in running_machines() if m != s.get("removed_worker")]
    dests = [ip("A", m) for m in running]
    removed = s.get("removed_worker")
    burst, _ = do_burst("bcopies", sel, dests, 3, expected_roster_srcs(removed), 90,
                        [c for c in CONTROLLERS if c in running], removed_ids={mid(removed)} if removed else set())
    burst.update({"cluster_B_datagrams_captured": len(ds),
                  "B_sender_ids": sorted({(G.describe(d.payload) or [0, "?"])[1] for d in sel}),
                  "removed_worker_at_the_time": s.get("removed_worker")})
    save("case3-bcopies" + ("-after-restart" if s.get("restarted_done") else ""), burst)
    say(f"bcopies done: sent {burst['copies_sent']}")


def retire():
    s = state_load()
    w = s["retired_worker"]
    before_removal = snapshot("retire-before-removal")
    t_rm = time.time()
    rc, out = nca("A", "m1", "machine", "remove", "--force", mid(w), timeout=120)
    say(f"machine remove --force {w}: rc {rc}")
    time.sleep(15)
    base = snapshot("retire-baseline")
    cap = Capture("A", "c2-retire")
    cap.start()
    t0 = cap.t0
    running_w = run(["docker", "exec", ctr("A", w), "systemctl", "is-active", "nca"]).stdout.strip()
    say(f"retire: {w} daemon is {running_w}; capture {RETIRE_S} s")
    samples = []
    while time.time() < t0 + RETIRE_S:
        time.sleep(30)
        samples.append(snapshot("retire+%ds" % int(time.time() - t0)))
    _, t1 = cap.stop()
    ds = cap.read()
    jr = journals(t0 - 5, [m for m in CL["A"]["machines"]])
    ips = own_ips()
    from_w = collections.Counter(d.dst for d in ds if d.src == ip("A", w) and t0 <= d.ts <= t1)
    to_w = collections.Counter(d.src for d in ds if d.dst == ip("A", w) and t0 <= d.ts <= t1)
    others = [m for m in CL["A"]["machines"] if m != w]
    rows = evaluate(ds, jr, others, t0, t1, [], 0, expected_roster_srcs(w), {mid(w)})
    for m in others:
        rows[m]["datagrams_from_retired_to_it"] = from_w.get(ip("A", m), 0)
        rows[m]["accepted_from_retired_sender"] = rows[m]["accepted_by_sender"].get(mid(w), 0)
        rows[m]["pingreq_about_retired_target_sent_to_it"] = sum(
            1 for d in ds if t0 <= d.ts <= t1 and d.dst == ip("A", m) and d.src in ips and target_id(d.payload) == mid(w))
    sw = tally(jr[w], t0, t1) if jr[w] else None
    res = {"window": [t0, t1], "removal_rc": rc, "removed": w, "removed_daemon_active_after_removal": running_w,
           "datagrams_from_retired_daemon": sum(from_w.values()), "datagrams_to_retired_daemon": sum(to_w.values()),
           "per_receiver": rows, "views_baseline": views_of(base), "views_samples": [views_of(x) for x in samples],
           "committed_before_removal": before_removal["views"].get("m1", {}).get("committed"),
           "committed_baseline": base["views"].get("m1", {}).get("committed"),
           "committed_diffs_over_window": committed_equal(base, samples[-1]) if samples else None,
           "events_before_removal": before_removal["events"], "events_baseline": base["events"],
           "events_after": samples[-1]["events"] if samples else None,
           "incarnation": analyse_capture(ds, t0, t1)["incarnations"],
           "retired_daemon_own_journal": {"accepted": sum(sw[0].values()) if sw else None, "dropped": sum(sw[1].values()) if sw else None,
                                           "dropped_by_code": {f"{a}|{c}": n for (a, c), n in sw[1].items()} if sw else None},
           "load_end": loadavg(), "uptime": run(["uptime"]).stdout.strip()}
    save("case2-retire", res)
    s["removed_worker"] = w
    state_save(s)
    say(f"retire done: datagrams from retired daemon {sum(from_w.values())}")


def restart():
    s = state_load()
    r = s["restarted_receiver"]
    w = s["removed_worker"]
    running = [m for m in CL["A"]["machines"]]
    ctrls = [c for c in CONTROLLERS if c != r] or CONTROLLERS
    before = snapshot("restart-before", up_controllers=ctrls)
    t_r = time.time()
    run(["docker", "exec", ctr("A", r), "systemctl", "restart", "nca"], timeout=120)
    say(f"restarted nca on {r}")
    for _ in range(60):
        if dx("A", r, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            break
        time.sleep(2)
    time.sleep(40)
    cap = Capture("A", "c2b-after-restart")
    cap.start()
    t0 = cap.t0
    time.sleep(120)
    _, t1 = cap.stop()
    after = snapshot("restart-after", up_controllers=CONTROLLERS)
    ds = cap.read()
    jr = journals(t_r - 5)
    from_w = collections.Counter(d.dst for d in ds if d.src == ip("A", w) and t0 <= d.ts <= t1)
    others = [m for m in CL["A"]["machines"] if m != w]
    ips = own_ips()
    rows = evaluate(ds, jr, others, t0, t1, [], 0, expected_roster_srcs(w), {mid(w)})
    for m in others:
        rows[m]["datagrams_from_retired_to_it"] = from_w.get(ip("A", m), 0)
        rows[m]["accepted_from_retired_sender"] = rows[m]["accepted_by_sender"].get(mid(w), 0)
        rows[m]["membership_lines_since_restart"] = [(round(x[0] - t_r, 1), x[1], x[2]) for x in (jr[m] or [])
                                                      if x[0] >= t_r and x[1] not in ("accepted", "dropped")]
    res = {"window": [t0, t1], "restarted": r, "window_s": round(t1 - t0, 1), "per_receiver": rows,
           "views_before": views_of(before), "views_after": views_of(after),
           "removed_in_any_view_after": [(c, m) for c, v in views_of(after).items() for m in v if m == mid(w)],
           "committed_diffs": committed_equal(before, after), "events_before": before["events"], "events_after": after["events"],
           "incarnation": analyse_capture(ds, t0, t1)["incarnations"], "load_end": loadavg(),
           "uptime": run(["uptime"]).stdout.strip()}
    save("case2b-restart", res)
    s["restarted_done"] = True
    state_save(s)
    say("restart done")


def mutant(binary):
    """Negative control: the daemon of every machine of A is replaced by a build that does not check the sender
    against the committed roster and key, then the copies of B's datagrams and of the retired worker's are sent."""
    s = state_load()
    w = s["removed_worker"]
    machines = [m for m in CL["A"]["machines"] if m != w]
    for m in machines:
        run(["docker", "cp", binary, f"{ctr('A', m)}:/usr/local/bin/nca.next"])
        run(["docker", "exec", ctr("A", m), "sh", "-ec", "mv -f /usr/local/bin/nca.next /usr/local/bin/nca && systemctl restart nca"], timeout=120)
        for _ in range(60):
            if dx("A", m, "test", "-S", "/run/nca/nca.sock").returncode == 0:
                break
            time.sleep(2)
        say(f"mutant daemon on {m}")
    time.sleep(60)
    # A's daemons were just restarted, so each states an incarnation of the present time. B's daemons are restarted
    # now too (later than A's), so that what they send states a higher incarnation than A holds for the same ids; a
    # copy of such a datagram is the strongest one cluster B can provide (a lower incarnation changes nothing in any
    # build). B's gossip is captured afresh.
    for m in CL["B"]["machines"]:
        run(["docker", "exec", ctr("B", m), "systemctl", "restart", "nca"], timeout=120)
    time.sleep(45)
    capb = Capture("B", "cB-gossip-mut")
    capb.start()
    time.sleep(45)
    capb.stop()
    bds = capb.read()
    bips = {ip("B", m) for m in CL["B"]["machines"]}
    bsel = [d for d in bds if d.src in bips and d.dst in bips]
    ds1 = G.read_pcap(os.path.join(REPO, s["replay_set"]["pcap"]))
    ips = own_ips()
    rsel = [d for d in ds1 if d.src in ips and d.dst in ips and d.ts < s["replay_set"]["t_resume"]]
    wsel = [d for d in rsel if d.src == ip("A", w)]
    dests = [ip("A", m) for m in machines]
    say(f"mutant: {len(bsel)} copies of B x {len(dests)} x 3, then {len(wsel)} copies of retired {w}")
    # the product is expected to refuse both sets: the expected-admitted set is empty
    burst_b, _ = do_burst("mutant-bcopies", bsel, dests, 3, expected_roster_srcs(w), 90, CONTROLLERS, removed_ids={mid(w)})
    burst_w, _ = do_burst("mutant-retired-copies", wsel, dests, 3, expected_roster_srcs(w), 60, CONTROLLERS,
                          removed_ids={mid(w)})
    res = {"binary_sha256_prefix": run(["sha256sum", binary]).stdout[:8], "targets": machines,
           "copies_of_B": burst_b, "copies_of_retired_worker": burst_w, "uptime": run(["uptime"]).stdout.strip()}
    save("control-mutant", res)
    say("mutant done")


def reanalyse():
    """The first three cases were run with a journal pattern that did not match the quoted ``code="forbidden"`` of a
    ``packet dropped`` line (every ``dropped`` count was 0). The captures and the journals are still there: tally them
    again with the corrected pattern over the same windows (ordinary and retire: the capture's first to last datagram;
    the replay burst: its first copy to its last copy plus 3 s) and replace the tally fields of the three results."""
    s = state_load()
    ips = own_ips()
    machines = CL["A"]["machines"]
    ds = G.read_pcap(os.path.join(CAP, "c0-ordinary.pcap"))
    w0, w1 = ds[0].ts, ds[-1].ts
    doc = json.load(open(os.path.join(OUT, "case1-ordinary.json")))
    doc["admission"] = evaluate(ds, journals(w0 - 5), machines, w0, w1, [], 0, set(ips), set())
    doc["window"] = [w0, w1]
    doc["tally_note"] = "tallied again from the journals and the capture with the corrected pattern"
    save("case1-ordinary", doc)
    ds = G.read_pcap(os.path.join(CAP, "replay1-burst.pcap"))
    host = [d for d in ds if d.src == host_ip("A")]
    b0, b1 = host[0].ts - 0.01, host[-1].ts + 3
    c1 = G.read_pcap(os.path.join(REPO, s["replay_set"]["pcap"]))
    sel = [d for d in c1 if d.src in ips and d.dst in ips and d.ts < s["replay_set"]["t_resume"]]
    doc = json.load(open(os.path.join(OUT, "case4-replay1.json")))
    jr = {m: journal("A", m, b0 - 2) for m in machines}
    doc["burst"]["per_machine"] = evaluate(ds, jr, machines, b0, b1, sel, 3, set(ips), set())
    for m in machines:
        doc["burst"]["per_machine"][m]["membership_lines_to_end_of_watch"] = tally(jr[m], b0, ds[-1].ts)[2]
    doc["burst"]["window"] = [b0, b1]
    doc["burst"]["tally_note"] = "tallied again from the journals and the capture with the corrected pattern"
    save("case4-replay1", doc)
    ds = G.read_pcap(os.path.join(CAP, "c2-retire.pcap"))
    w0, w1 = ds[0].ts, ds[-1].ts
    w = s["removed_worker"]
    doc = json.load(open(os.path.join(OUT, "case2-retire.json")))
    others = [m for m in machines if m != w]
    jr = journals(w0 - 5)
    rows = evaluate(ds, jr, others, w0, w1, [], 0, expected_roster_srcs(w), {mid(w)})
    for m in others:
        rows[m]["datagrams_from_retired_to_it"] = sum(1 for d in ds if d.src == ip("A", w) and d.dst == ip("A", m))
        rows[m]["accepted_from_retired_sender"] = rows[m]["accepted_by_sender"].get(mid(w), 0)
        rows[m]["pingreq_about_retired_target_sent_to_it"] = sum(
            1 for d in ds if d.dst == ip("A", m) and d.src in ips and target_id(d.payload) == mid(w))
    doc["per_receiver"] = rows
    sw = tally(jr[w], w0, w1)
    doc["retired_daemon_own_journal"] = {"accepted": sum(sw[0].values()), "dropped": sum(sw[1].values()),
                                         "dropped_by_src_and_code": {f"{a}|{c}": n for (a, c), n in sw[1].items()}}
    doc["window"] = [w0, w1]
    doc["tally_note"] = "tallied again from the journals and the capture with the corrected pattern"
    save("case2-retire", doc)
    say("reanalysed cases 1, 4 (first replay) and 2")


def main():
    cmd = sys.argv[1]
    if cmd == "reanalyse":
        reanalyse()
    elif cmd == "plan":
        plan()
    elif cmd == "ordinary":
        case_ordinary()
    elif cmd == "replay1":
        case_replay1()
    elif cmd == "bcopies":
        bcopies()
    elif cmd == "retire":
        retire()
    elif cmd == "replay2":
        replay_again("case4-replay2-after-removal", removed=state_load()["removed_worker"])
    elif cmd == "restart":
        restart()
    elif cmd == "replay3":
        s = state_load()
        replay_again("case4-replay3-after-restart", removed=s["removed_worker"], restarted=s["restarted_receiver"])
    elif cmd == "mutant":
        mutant(sys.argv[2])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
