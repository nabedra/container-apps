#!/usr/bin/env python3
"""IDM-009: judge the raw data of run.py. Usage: analyse.py OUT_DIR [SYMBOL_BINARY]

The expectations, fixed before the first run (window [T0, T1] of W = 130 s, machine_reconcile_interval 2 s,
four machines m1 (init, ingress), m2 (ingress), m3 (worker), m4):

  X1  interval      /etc/nca/config.json reads back `machine_reconcile_interval` = {secs 2, nanos 0} on every machine,
                    every other key unchanged.
  X2  passes        On every machine at least 20 passes in the window, counted at the daemon's planner
                    (`machine::reconciler::plan`, one call per pass); `reconcile_deadlines` and `hold_for_gates`, the
                    two other steps of a pass, are counted too and must differ from it by at most 1.
  X3  events        Docker's event stream (type container and image) on every machine in the window: 0 events with an
                    action of create, start, stop, kill, destroy (container) or pull (image) -- and 0 events of any other
                    action except exec_* and health_status, which are counted apart.
  X4  engine calls  dockerd's request log in the window, every machine: 0 requests that create, start, stop, kill, restart,
                    pause, unpause, rename, update or delete a container, create (pull), tag, push or delete an image,
                    or build. The requests that did occur are listed.
  X5  proxy         The proxy's configuration read from the admin endpoint of m1 and m2 (the ingress machines; as first written
                    this also judged m3 and m4, which were assumed to run a proxy without routes, and they run none): every
                    reading in the window (about every 5 s, at least 20) is byte-equal to the reading taken just before the
                    window, and to the one taken after it. On m1 and m2 the daemon calls
                    `Proxy::load` at least 20 times in the window, Caddy receives at least 20 `POST /load` and answers every
                    one of them `config is unchanged`.
  X6  connection    One client connection through the route idm9-web.test on m2, open from at least 10 s before T0 to at
                    least 5 s after T1, handshake 101; no error, no EOF, no reset; every line sent in the window before T1-3 s
                    was echoed; the pod's own pushes (1 per second) arrive without a gap of more than 3 s; one pod answers.
  X7  status        In the window, on every machine: 0 calls of `StatusSender::report` (no new instance report was queued);
                    POSTs of the status sender (`send_reports`, counted at `volume_observer::persist`, which it calls once
                    before each POST) at most 3 (floor(130 / 54) + 1, the 60 s resync jittered by 10 percent). The usage
                    sampler's usage-only posts (one per 30 s) are not status reports and only reported.
  X8  restart       (product) After `docker kill` of one container of `web`: a `start` event of the same container id
                    follows its `die` within 2 x 2 + 30 = 34 s, the pod is ready again within 34 s of the kill, and on all
                    machines from the kill to the end of the watch there is no `create`, `destroy`, `stop` or `pull` event.
  extra  kernel     (not judged) the text of every nft table the daemon manages, `ip route`, `ip rule`, `ip addr` and the
                    WireGuard peers of each machine before and after the window are equal; the number of events that
                    `nft monitor` and `ip monitor` saw in the window.

For the control run the same expectations are evaluated: X3 and X4 must fail (and X2 must still hold).

Changes against the text above, made before the counted run on `nca-468cc045` (the first run of this check, on
`99c364ed`, was cut off and none of its numbers count):
  C1  X5 judges the ingress machines only (see X5): m3 and m4 run no proxy container. Reason: the first analysis of
      the earlier run showed it; the record's sentence is about "an ingress machine".
  C2  extra kernel: besides the `add/delete table` lines, every line `nft monitor` printed in the window is counted by
      its head (verb, object, family, table), because 468cc045 adds the guard table `nca_ports` (netdev family), whose
      rules are written per chain; a rewrite would show as `add rule`/`flush chain` lines, not as a table event.
      This is an extra and not judged.
  C3  (added after the counted runs, computed again from the same raw data of the product run, not judged) X5 also
      reports, for each ingress machine, how many passes had no `Proxy::load` call between their planner call and the
      next one, because the record says the routes are posted "on every pass" and the count alone (calls >= 20) does
      not show that. The control run's analysis was made before this addition.
"""
import bisect
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter

OUT = os.path.abspath(sys.argv[1])
TL = json.load(open(os.path.join(OUT, "timeline.json")))
MS = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
T0, T1, W = TL["T0"], TL["T1"], TL["w"]
MODE = TL["mode"]
RESULTS = []
LINES = []


def out(*a):
    s = " ".join(str(x) for x in a)
    LINES.append(s)
    print(s)


def judge(xid, text, passed, value):
    RESULTS.append({"id": xid, "text": text, "pass": bool(passed), "value": value})
    out(f"[{xid}] {'PASS' if passed else 'FAIL'}  {text}  ->  {json.dumps(value, default=str)}")


def read(path, mode="r"):
    with open(os.path.join(OUT, path), mode) as f:
        return f.read()


def wall(ns):
    return TL["wall0"] + (ns - TL["mono0"]) / 1e9


# ------------------------------------------------------------------------------------------ X1
x1 = {m: TL["interval"][m] for m in MS}
judge("X1", "machine_reconcile_interval is 2 s on every machine, other keys unchanged",
      all(v["read_back"] == {"secs": 2, "nanos": 0} and v["other_keys_unchanged"] for v in x1.values()),
      {m: {"before": v["before"], "read_back": v["read_back"], "others_unchanged": v["other_keys_unchanged"], "pid": [v["main_pid_before"], v["main_pid_after"]]} for m, v in x1.items()})

# ------------------------------------------------------------------------------------------ bpf data
SYMBIN = sys.argv[2] if len(sys.argv) > 2 else None
addrs, names = [], []
if SYMBIN:
    for l in subprocess.run(["nm", "-n", "-C", SYMBIN], capture_output=True, text=True).stdout.splitlines():
        p = l.split(None, 2)
        if len(p) == 3 and p[1] in "Tt":
            addrs.append(int(p[0], 16))
            names.append(p[2])


def caller(ret, base):
    v = ret - base
    i = bisect.bisect_right(addrs, v) - 1
    return names[i] if i >= 0 else "?"


BPF = {}
for m in MS:
    d = {"plan": [], "reconcile_deadlines": [], "hold_for_gates": [], "report": [], "status_post": [], "load": [], "peer": []}
    base = int(TL["image_base"][m], 16)
    for line in read(f"bpf-{m}.txt").splitlines():
        p = line.split()
        if len(p) < 2 or not p[0].isdigit():
            continue
        t = wall(int(p[0]))
        if p[1] == "peer_client":
            d["peer"].append((t, caller(int(p[2], 16), base) if addrs else p[2]))
        elif p[1] in d:
            d[p[1]].append(t)
    BPF[m] = d


def inwin(ts):
    return [t for t in ts if T0 <= t <= T1]


# ------------------------------------------------------------------------------------------ X2
x2 = {}
for m in MS:
    d = BPF[m]
    plans = inwin(d["plan"])
    gaps = [b - a for a, b in zip(plans, plans[1:])]
    x2[m] = {"plan": len(plans), "reconcile_deadlines": len(inwin(d["reconcile_deadlines"])), "hold_for_gates": len(inwin(d["hold_for_gates"])),
             "gap_s": {"min": round(min(gaps), 3), "median": round(statistics.median(gaps), 3), "max": round(max(gaps), 3)} if gaps else None,
             "gaps_over_2.5s": sum(1 for g in gaps if g > 2.5), "gaps_under_1.5s": sum(1 for g in gaps if g < 1.5),
             "plan_total_observed": len(d["plan"])}
judge("X2", "at least 20 passes in the window on every machine (planner calls), the other two steps within 1",
      all(v["plan"] >= 20 and abs(v["plan"] - v["reconcile_deadlines"]) <= 1 and abs(v["plan"] - v["hold_for_gates"]) <= 1 for v in x2.values()), x2)

# ------------------------------------------------------------------------------------------ X3
NAMED = {("container", "create"), ("container", "start"), ("container", "stop"), ("container", "kill"), ("container", "destroy"), ("image", "pull")}
EXEC = {"exec_create", "exec_start", "exec_die", "exec_detach"}
HEALTH = {"health_status"}


def load_events(m):
    evs = []
    for line in read(f"events-{m}.jsonl").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        e = json.loads(line)
        act = e.get("Action", e.get("status", "")).split(":")[0].strip()
        attrs = e.get("Actor", {}).get("Attributes", {})
        evs.append({"t": e["timeNano"] / 1e9, "type": e.get("Type"), "action": act, "id": e.get("Actor", {}).get("ID") or e.get("id"),
                    "name": attrs.get("name"), "full": e.get("Action", "")[:60], "cmd": e.get("Action", "").partition(": ")[2]})
    return evs


EV = {m: load_events(m) for m in MS}
x3 = {}
bad = 0
for m in MS:
    win = [e for e in EV[m] if T0 <= e["t"] <= T1]
    c = Counter((e["type"], e["action"]) for e in win)
    named = {f"{t}.{a}": n for (t, a), n in c.items() if (t, a) in NAMED}
    other = {f"{t}.{a}": n for (t, a), n in c.items() if (t, a) not in NAMED and a not in EXEC and a not in HEALTH}
    apart = {f"{t}.{a}": n for (t, a), n in c.items() if a in EXEC or a in HEALTH}
    margins = Counter((e["type"], e["action"]) for e in EV[m] if (T0 - 14 <= e["t"] < T0 or T1 < e["t"] <= T1 + 8) and e["action"] not in EXEC and e["action"] not in HEALTH)
    x3[m] = {"events_in_window": len(win), "named_create_start_stop_kill_destroy_pull": named, "other_actions": other, "exec_and_health_apart": apart,
             "outside_window_not_exec": {f"{t}.{a}": n for (t, a), n in margins.items()},
             "exec_create_by_command": dict(Counter(e["cmd"] for e in win if e["action"] == "exec_create")),
             "containers_with_exec_events": sorted({e["name"] or e["id"][:12] for e in win if e["action"] in EXEC or e["action"] in HEALTH}),
             "containers_with_any_event": sorted({e["name"] or e["id"][:12] for e in win})}
    bad += sum(named.values()) + sum(other.values())
# The exec events of an ingress machine are the harness's own reads of the proxy's admin endpoint (run.py, ConfigWatch,
# `docker exec nca-caddy wget ... :2019/config/`, every 5 s). They are listed against the readings the harness made.
for m in MS:
    n_reads = len([s for s in json.load(open(os.path.join(OUT, f"caddy-config-{m}-samples.json"))) if T0 <= s["t"] <= T1])
    mine = sum(v for c, v in x3[m]["exec_create_by_command"].items() if ":2019/config/" in c)
    x3[m]["exec_create_that_are_the_harness_own_reads"] = mine
    x3[m]["harness_readings_in_window"] = n_reads
    x3[m]["exec_create_not_from_the_harness"] = sum(x3[m]["exec_create_by_command"].values()) - mine
x3["all_machines"] = {"events_total": sum(x3[m]["events_in_window"] for m in MS), "named_or_other": bad}
judge("X3", "0 container or image events in the window except exec and health ones (create, start, stop, kill, destroy, pull in particular)", bad == 0, x3)

# ------------------------------------------------------------------------------------------ X4
CALL = re.compile(r'time="([0-9T:.\-]+)Z" level=debug msg="Calling ([A-Z]+) ([^"]*?)(?: |")')
from datetime import datetime, timezone  # noqa: E402


def epoch(stamp):
    main, _, frac = stamp.partition(".")
    return datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0"))


def shape(path):
    path = path.split("?")[0]
    path = re.sub(r"^/v[0-9.]+", "", path)
    path = re.sub(r"/[0-9a-f]{12,64}(?=/|$)", "/{id}", path)
    path = re.sub(r"^/containers/(?!json|create|prune)[^/]+", "/containers/{name}", path)
    return path


MUT = [
    ("POST", re.compile(r"^/containers/create$")), ("POST", re.compile(r"^/containers/\{[a-z]+\}/(start|stop|kill|restart|pause|unpause|rename|update)$")),
    ("DELETE", re.compile(r"^/containers/")), ("POST", re.compile(r"^/containers/prune$")), ("POST", re.compile(r"^/images/create$")),
    ("POST", re.compile(r"^/images/.*/(tag|push)$")), ("DELETE", re.compile(r"^/images/")), ("POST", re.compile(r"^/build$")), ("POST", re.compile(r"^/commit$")),
]


def mutating(method, sh_):
    return any(method == mm and rx.search(sh_) for mm, rx in MUT)


def docker_calls(m, names_):
    calls = []
    for name in names_:
        p = os.path.join(OUT, name.format(m=m))
        if not os.path.exists(p):
            continue
        for line in open(p, errors="replace"):
            mt = CALL.search(line)
            if mt:
                calls.append((epoch(mt.group(1)), mt.group(2), mt.group(3)))
    return calls


x4 = {}
bad4 = 0
for m in MS:
    calls = [(t, me, pa) for t, me, pa in docker_calls(m, ["dockerd-{m}.log"]) if T0 <= t <= T1]
    kinds = Counter()
    mut = Counter()
    for t, me, pa in calls:
        s = shape(pa)
        kinds[f"{me} {s}"] += 1
        if mutating(me, s):
            mut[f"{me} {s}"] += 1
    x4[m] = {"requests_in_window": len(calls), "mutating_container_image_requests": dict(mut), "by_kind": dict(kinds.most_common())}
    bad4 += sum(mut.values())
judge("X4", "0 requests to create, start, stop, kill, restart, remove a container or pull, tag, push, remove, build an image in dockerd's log", bad4 == 0,
      {m: {"requests": v["requests_in_window"], "mutating": v["mutating_container_image_requests"]} for m, v in x4.items()})
out("    engine requests that did occur, per machine (window):")
for m in MS:
    out(f"    {m}: {json.dumps(x4[m]['by_kind'])}")

# ------------------------------------------------------------------------------------------ X5
x5 = {}
ok5 = True
for m in MS:
    samples = json.load(open(os.path.join(OUT, f"caddy-config-{m}-samples.json")))
    ref = TL["reference_config_sha256"][m]
    aft = TL["after_config_sha256"][m]
    blobs = {}
    for fn in os.listdir(OUT):
        mt = re.match(rf"caddy-config-{m}-([0-9a-f]{{12}})\.json$", fn)
        if mt:
            blobs[mt.group(1)] = open(os.path.join(OUT, fn), "rb").read()
    refblob = next((b for h, b in blobs.items() if ref.startswith(h)), None)
    inw = [s for s in samples if T0 <= s["t"] <= T1]
    equal = sum(1 for s in inw if s["rc"] == 0 and s["sha256"] == ref and blobs.get(s["sha256"][:12]) == refblob)
    entry = {"readings_in_window": len(inw), "byte_equal_to_reference": equal, "unreadable": sum(1 for s in inw if s["rc"] != 0),
             "reference_equals_after": ref == aft, "bytes": len(refblob) if refblob else None, "distinct_blobs_during_observation": len({s["sha256"] for s in samples})}
    if m in INGRESS:
        d = BPF[m]
        entry["Proxy::load_calls_in_window"] = len(inwin(d["load"]))
        entry["passes_in_window"] = x2[m]["plan"]
        # Added after the counted runs, computed from the same raw data (C3, not judged): per pass, the number of
        # `Proxy::load` calls between its planner call and the next one.
        pl = sorted(inwin(d["plan"]))
        ld = sorted(d["load"])
        per = [sum(1 for t in ld if a <= t < b) for a, b in zip(pl, pl[1:])]
        entry["per_pass_load_calls"] = {"passes_measured": len(per), "passes_without_a_load": sum(1 for n in per if n == 0), "max_in_one_pass": max(per) if per else None,
                                        "passes_with_exactly_one": sum(1 for n in per if n == 1)}
        posts = unchanged = 0
        lp = os.path.join(OUT, f"caddy-log-{m}.txt")
        pend = None
        for line in open(lp, errors="replace"):
            if not line.startswith("{"):
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            ts = j.get("ts", 0)
            if not (T0 <= ts <= T1):
                continue
            if j.get("msg") == "received request" and j.get("method") == "POST" and j.get("uri") == "/load":
                posts += 1
            if j.get("msg") == "config is unchanged":
                unchanged += 1
        entry["caddy_POST_load_in_window"] = posts
        entry["caddy_config_is_unchanged_in_window"] = unchanged
        ok5 = ok5 and entry["Proxy::load_calls_in_window"] >= 20 and posts >= 20 and unchanged == posts
    if m in INGRESS:
        ok5 = ok5 and len(inw) >= 20 and equal == len(inw) and ref == aft and refblob is not None
    else:
        # Written first with m3 and m4 judged too (an assumption that they run a proxy without routes). They run no proxy
        # container at all (docker-ps-after.txt): their 25 readings failed in the first analysis, which is the harness's
        # fault, not the product's. Only the ingress machines are judged; these two are listed for the record.
        entry["note"] = "no nca-caddy container on a non-ingress machine; not judged"
    x5[m] = entry
judge("X5", "proxy configuration byte-equal at every reading before, during and after; routes posted again each pass and answered 'config is unchanged'", ok5, x5)

# ------------------------------------------------------------------------------------------ X6
st = json.load(open(os.path.join(OUT, "stream.json")))
sent = st["sent"]
got = st["got"]
echoes = {}
pushes = []
pods = set()
for t, line in got:
    if line.startswith("e"):
        n, _, pod = line[1:].partition(" ")
        if n.isdigit():
            echoes[int(n)] = t
            pods.add(pod)
    elif line.startswith("s"):
        _, _, pod = line.partition(" ")
        pushes.append(t)
        pods.add(pod)
sent_win = [(t, n) for t, n in sent if T0 <= t <= T1 - 3]
missing = [n for t, n in sent_win if n not in echoes]
lat = [echoes[n] - t for t, n in sent_win if n in echoes]
push_win = [t for t in pushes if T0 <= t <= T1]
pgaps = [b - a for a, b in zip(push_win, push_win[1:])]
x6 = {"handshake": st["handshake"], "local_endpoint": st["local"], "opened_before_T0_s": round(T0 - st["opened"], 1) if st["opened"] else None,
      "closed_after_T1_s": round(st["closed"] - T1, 1) if st["closed"] else None, "errors": st["errors"],
      "lines_sent_in_window": len(sent_win), "lines_echoed": len(sent_win) - len(missing), "missing_echo": missing[:10],
      "echo_latency_ms": {"median": round(1000 * statistics.median(lat), 1), "max": round(1000 * max(lat), 1)} if lat else None,
      "pushes_in_window": len(push_win), "max_gap_between_pushes_s": round(max(pgaps), 2) if pgaps else None, "pods_that_answered": sorted(pods),
      "bytes_sent": sum(len(f"c{n}\n") for _, n in sent), "bytes_received": sum(len(l) + 1 for _, l in got)}
ok6 = (st["handshake"] and " 101 " in st["handshake"] and st["opened"] and T0 - st["opened"] >= 10 and st["closed"] and st["closed"] - T1 >= 5 and not st["errors"]
       and not missing and len(sent_win) >= W - 5 and len(push_win) >= W - 3 and pgaps and max(pgaps) <= 3 and len(pods) == 1)
judge("X6", "one connection through the route, open all the window, data both ways, no reset", ok6, x6)

# ------------------------------------------------------------------------------------------ X7
x7 = {}
ok7 = True
for m in MS:
    d = BPF[m]
    peers = Counter(c for t, c in d["peer"] if T0 <= t <= T1)
    nice = {re.sub(r"nabedra_container_apps::", "", k): v for k, v in peers.items()}
    n_rep = len(inwin(d["report"]))
    n_post = len(inwin(d["status_post"]))
    stats = sum(1 for t, me, pa in docker_calls(m, ["dockerd-{m}.log"]) if T0 <= t <= T1 and me == "GET" and shape(pa).endswith("/stats"))
    x7[m] = {"StatusSender::report_calls": n_rep, "status_sender_posts": n_post, "usage_sampling_stats_calls_at_dockerd": stats, "all_peer_calls_by_caller_for_information": nice}
    ok7 = ok7 and n_rep == 0 and n_post <= 3
judge("X7", "no status report queued in the window; the status sender posts at most 3 times (the 60 s resync, jittered)", ok7, x7)

# ------------------------------------------------------------------------------------------ X8
if MODE == "product" and "kill" in TL:
    k = TL["kill"]
    cid = k["container_ids"][0]
    tk = k["t_kill"]
    mm = k["machine"]
    allev = {m: EV[m] for m in MS}
    after = [e for e in allev[mm] if e["t"] >= tk - 0.5 and e["id"] == cid and e["action"] in ("kill", "die", "start", "restart", "stop", "destroy", "create")]
    die = next((e for e in after if e["action"] == "die"), None)
    start = next((e for e in after if e["action"] == "start" and die and e["t"] >= die["t"]), None)
    t_end = k["t_end_watch"]
    others = Counter()
    for m in MS:
        for e in allev[m]:
            if tk - 0.5 <= e["t"] <= t_end and e["type"] in ("container", "image") and e["action"] in ("create", "destroy", "stop", "pull"):
                others[f"{m} {e['type']}.{e['action']}"] += 1
    starts_other = [f"{m} {e['name']}" for m in MS for e in allev[m] if tk - 0.5 <= e["t"] <= t_end and e["action"] == "start" and not (m == mm and e["id"] == cid)]
    x8 = {"pod": k["pod"], "machine": mm, "container": cid[:12], "events_of_the_container": [(round(e["t"] - tk, 2), e["action"]) for e in after],
          "die_to_start_s": round(start["t"] - die["t"], 2) if die and start else None, "kill_to_start_s": round(start["t"] - tk, 2) if start else None,
          "kill_to_ready_s": round(k["ready_at"] - tk, 2) if k.get("ready_at") else None, "create_destroy_stop_pull_events_all_machines": dict(others),
          "start_events_of_other_containers": starts_other}
    api = [(round(t - tk, 2), me, shape(pa)) for t, me, pa in docker_calls(mm, ["dockerd-{m}.log", "dockerd2-{m}.log"]) if t >= tk - 0.5 and me in ("POST", "DELETE") and shape(pa).count("{") and any(w in pa for w in ("/start", "/create", "/stop", "/kill", "/restart")) and cid[:12] in pa]
    x8["engine_calls_for_this_container_after_the_kill"] = api[:10]
    ok8 = die and start and start["t"] - die["t"] <= 34 and k.get("ready_at") and k["ready_at"] - tk <= 34 and not others
    judge("X8", "the exited container is started again (same id) within 34 s, nothing is created, removed or stopped", ok8, x8)
else:
    out("[X8] not run in this mode")

# ------------------------------------------------------------------------------------------ extra: kernel tables
def normal(text):
    text = re.sub(r"counter packets \d+ bytes \d+", "counter", text)
    return re.sub(r"(timeout|expires) \S+", "", text)


extra = {}
for m in MS:
    diffs = {}
    names_ = sorted({re.match(rf"kernel-{m}-(.*)-before\.txt$", fn).group(1) for fn in os.listdir(OUT) if re.match(rf"kernel-{m}-(.*)-before\.txt$", fn)})
    for n in names_:
        a = read(f"kernel-{m}-{n}-before.txt")
        b = read(f"kernel-{m}-{n}-after.txt")
        diffs[n] = {"equal_as_written": a == b, "equal_without_counters_and_timeouts": normal(a) == normal(b)}
    mon = {}
    rewrites = {}
    for kind in ("nft", "ip"):
        rows = []
        for l in read(f"{kind}-monitor-{m}.txt").splitlines():
            p = l.split(None, 1)
            if len(p) == 2 and re.match(r"^\d+\.\d+$", p[0]):
                rows.append((float(p[0]), p[1]))
        win = [(t, x) for t, x in rows if T0 <= t <= T1]
        mon[kind] = {"lines_in_window": len(win), "lines_total": len(rows)}
        if kind == "nft":
            tabs = Counter()
            times = {}
            for t, x in win:
                mt = re.match(r"(delete|add) table (\S+) (\S+)", x)
                if mt:
                    tabs[f"{mt.group(1)} table {mt.group(2)} {mt.group(3)}"] += 1
                    times.setdefault(mt.group(3), []).append(round(t - T0, 2))
            mon[kind]["table_events"] = dict(tabs)
            heads = Counter(" ".join(x.split()[:4]) for t, x in win)
            mon[kind]["all_lines_in_window_by_head"] = dict(heads.most_common(12))
            plans = BPF[m]["plan"]
            for tab, ts in times.items():
                rewrites[tab] = {"times_after_T0": sorted(set(ts)), "seconds_after_the_latest_pass": [round(t + T0 - max([p for p in plans if p <= t + T0] or [0]), 3) for t in sorted(set(ts))]}
    extra[m] = {"tables_and_addresses_before_vs_after": diffs, "monitor": mon, "table_rewrites_in_window": rewrites}
out("[extra kernel] " + json.dumps(extra))

json.dump(RESULTS, open(os.path.join(OUT, "result.json"), "w"), indent=1)
open(os.path.join(OUT, "summary.txt"), "w").write("\n".join(LINES) + "\n")
