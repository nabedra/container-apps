#!/usr/bin/env python3
"""SEC-303: reads the output directory of check.py and states each expectation of EXPECTATIONS.md with its numbers.

    analyze.py OUTDIR [--json summary.json]

Reads marks.json, pods.json, machines/*/logs/*.log (pod stdout, one JSON line per attempt), machines/*/imds-*.log (the
fake metadata service's request log), scan/*.json, reach/*.json and counters/*.json. Prints names, paths and counts only.
It judges nothing by itself beyond the comparisons written in EXPECTATIONS.md; the verdict is not its business.
"""
import collections
import datetime
import glob
import json
import os
import re
import sys

OUT = sys.argv[1]
WIN_NAMES = ["A", "B1", "R1", "R2", "RO", "D1", "D2"]
SUMMARY = {}
LINES = []


def say(*a):
    s = " ".join(str(x) for x in a)
    LINES.append(s)
    print(s)


def jload(p):
    with open(p) as f:
        return json.load(f)


marks = jload(os.path.join(OUT, "marks.json"))
M = {m["name"]: m for m in marks}
pods = jload(os.path.join(OUT, "pods.json"))  # id -> {machine, name, ip, role, started}
ip_roles = collections.defaultdict(set)
for p in pods.values():
    if p["ip"]:
        ip_roles[p["ip"]].add(p["role"])

# offset between the machine uptime (hundredths of a second, shared by every container) and the wall clock
offs = [m["t"] - m["up"] * 1e9 for m in marks if "up" in m]
OFF = sum(offs) / len(offs)
say(f"clock offset uptime->wall: mean {OFF/1e9:.3f}, spread {(max(offs)-min(offs))/1e6:.1f} ms over {len(offs)} marks")


def win(name):
    s, e = M.get(name + ".start"), M.get(name + ".end")
    return (s["t"], e["t"]) if s and e else None


def parse_ts(s):
    s = s.rstrip("Z")
    head, _, frac = s.partition(".")
    dt = datetime.datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp()) * 10**9 + int((frac + "000000000")[:9])


# ------------------------------------------------------------------ pod logs
PODLOGS = {}  # (file, instance) -> dict(role, machine, cid, start, end, attempts[], early[], other[])
# A container the daemon starts again after a stop (the same id) writes a new instance into the same log: the early loop
# of a new process follows the lines of the old one.


def new_inst(machine, name, cid):
    return {"machine": machine, "name": name, "cid": cid, "role": None, "start": None, "end": None, "pod": None,
            "attempts": [], "early": [], "other": []}


def keep(d):
    return d["attempts"] or d["early"] or d["role"] or d.get("peers") is not None or d["other"]


for path in sorted(glob.glob(os.path.join(OUT, "machines", "*", "logs", "*.log"))):
    machine = path.split(os.sep)[-3]
    base = os.path.basename(path)[:-4]
    name, _, cid = base.rpartition(".")
    cid = cid.split("_")[0]
    d = new_inst(machine, name, cid)
    n_inst = 0
    for line in open(path, errors="replace"):
        line = line.rstrip("\n")
        if " " not in line:
            continue
        ts, _, body = line.partition(" ")
        try:
            tsn = parse_ts(ts)
            j = json.loads(body)
        except Exception:
            d["other"].append(line[:100])
            continue
        if "early" in j:
            if d["start"] or d["attempts"]:
                if keep(d):
                    PODLOGS[(path, n_inst)] = d
                n_inst += 1
                d = new_inst(machine, name, cid)
            j["t0"] = int(OFF + j["up0"] * 1e7)
            j["t1"] = int(OFF + j["up1"] * 1e7)
            d["early"].append(j)
            d["role"] = d["role"] or j.get("role")
            d["pod"] = d["pod"] or j.get("pod")
        elif "start" in j:
            d["start"] = j["start"]
            d["role"] = j["role"]
            d["pod"] = j["pod"]
        elif "end" in j:
            d["end"] = j["end"]
        elif "tgt" in j:
            d["attempts"].append(j)
            d["role"] = d["role"] or j["role"]
        else:
            d["other"].append(body[:100])
            d["peers"] = d.get("peers", [])
            if "peer" in j:
                d["peers"].append(j["peer"])
    if keep(d):
        PODLOGS[(path, n_inst)] = d


def pod_first_t(d):
    c = []
    if d["start"]:
        c.append(d["start"])
    if d["early"]:
        c.append(d["early"][0]["t0"])
    if d["attempts"]:
        c.append(d["attempts"][0]["t"])
    return min(c) if c else None


def pod_ip(d):
    p = pods.get(next((k for k in pods if k.startswith(d["cid"]) or d["cid"].startswith(k)), ""), None)
    return p["ip"] if p else None


def stats(rows):
    n = len(rows)
    kinds = collections.Counter(r["kind"] or "-" for r in rows)
    res = collections.Counter(r["res"] for r in rows)
    ms = [r["ms"] for r in rows]
    return {"n": n, "kinds": dict(kinds), "res": dict(res), "max_ms": max(ms) if ms else None,
            "min_ms": min(ms) if ms else None, "ge5000": sum(1 for x in ms if x >= 5000)}


def fmt(st):
    return (f"n={st['n']} kinds={st['kinds']} res={st['res']} ms[min {st['min_ms']}, max {st['max_ms']}] "
            f">=5000ms: {st['ge5000']}")


def rows_in(role, w, tgt, method=None, by_pod_start=False):
    """Attempts of pods of `role` in window `w` = (t0, t1). Cron and event pods run 60 s from a trigger, so they belong
    to the window their pod started in."""
    out = []
    for d in PODLOGS.values():
        if d["role"] != role:
            continue
        if by_pod_start:
            t = pod_first_t(d)
            if t is None or not (w[0] <= t <= w[1] + 5 * 10**9):
                continue
            rows = d["attempts"]
        else:
            rows = [r for r in d["attempts"] if w[0] <= r["t"] <= w[1]]
        out.extend(r for r in rows if r["tgt"] == tgt and (method is None or r["m"] == method))
    return out


# ------------------------------------------------------------------ service logs
SVC = {}  # (mode, machine) -> list of requests
for path in sorted(glob.glob(os.path.join(OUT, "machines", "*", "imds-[AB].log"))):
    machine = path.split(os.sep)[-2]
    mode = os.path.basename(path)[5]
    rows = []
    for line in open(path):
        try:
            rows.append(json.loads(line))
        except Exception:
            pass
    SVC[(mode, machine)] = rows


def svc_rows(mode, w, listener=None, role=None, tail=5 * 10**9):
    out = []
    for (m, mach), rows in SVC.items():
        if m != mode:
            continue
        for r in rows:
            if w[0] <= r["t"] <= w[1] + tail and (listener is None or r["listener"] == listener) and \
                    (role is None or r["role"] == role or r["role"].startswith(role + "-")):
                out.append(dict(r, machine=mach))
    return out


# ------------------------------------------------------------------ the sentences
say("=" * 100)
say("PODS seen:")
for k, p in sorted(pods.items(), key=lambda kv: (kv[1]["role"], kv[1]["started"])):
    say(f"  {p['role']:8s} {p['machine']} {p['ip']:14s} {p['name']} started {p['started']}")

S = SUMMARY
for wname in WIN_NAMES:
    w = win(wname)
    if not w:
        continue
    mode = "A" if wname == "A" else "B"
    say("=" * 100)
    say(f"WINDOW {wname} (mode {mode}) {(w[1]-w[0])/1e9:.1f} s")
    S[wname] = {}
    for role, byp in (("handler", False), ("app", False), ("cron", False), ("evt", False)):
        for tgt in ("imds", "link2", "v6"):
            rows = rows_in(role, w, tgt, by_pod_start=byp)
            if not rows:
                continue
            if tgt == "imds":
                for m in ("GET", "PUT"):
                    st = stats([r for r in rows if r["m"] == m])
                    S[wname][f"{role}.{tgt}.{m}"] = st
                    say(f"  {role:7s} {tgt:5s} {m}: {fmt(st)}")
            else:
                st = stats(rows)
                S[wname][f"{role}.{tgt}"] = st
                say(f"  {role:7s} {tgt:5s}    : {fmt(st)}")
    # service log
    for role in ("handler", "app", "cron", "evt"):
        rr = svc_rows(mode, w, listener="imds", role=role)
        rr200 = [r for r in rr if r["status"] == 200]
        say(f"  service log (mode {mode}) imds requests with role {role}: {len(rr)} (answered {len(rr200)}), "
            f"early-loop ones: {sum(1 for r in rr if r['role'].endswith('-early'))}, clients {sorted(set(r['client'] for r in rr))}")
        S[wname][f"svc.{role}"] = {"n": len(rr), "answered": len(rr200), "clients": sorted(set(r["client"] for r in rr))}
    rr = svc_rows(mode, w, listener="link2")
    by = collections.Counter(r["role"] for r in rr)
    say(f"  service log link2 (169.254.169.253) requests by role: {dict(by)}")
    S[wname]["svc.link2"] = dict(by)

# ------------------------------------------------------------------ S1 over the whole run (mode B)
say("=" * 100)
say("S1/S2: the service in mode B over the whole run")
allB = [dict(r, machine=mach) for (m, mach), rows in SVC.items() if m == "B" for r in rows if r["listener"] == "imds"]
byrole = collections.Counter(r["role"] for r in allB)
say(f"  imds requests logged in mode B by X-Probe-Role: {dict(byrole)}")
ip_by_role = collections.defaultdict(set)
for p in pods.values():
    if p["ip"]:
        ip_by_role[p["role"]].add(p["ip"])
ambig = {ip for ip, rs in ip_roles.items() if len(rs) > 1}
say(f"  addresses used by pods of more than one role in the run: {sorted(ambig)}")
for role in ("app", "cron", "evt", "handler"):
    ips = ip_by_role[role] - ambig
    n = sum(1 for r in allB if r["client"] in ips)
    say(f"  requests whose source is an address of a {role} pod: {n} (addresses {sorted(ips)})")
    S.setdefault("S1", {})[role] = n
clients_seen = collections.Counter(r["client"] for r in allB)
say(f"  sources the service saw: {dict(clients_seen)}")
S["S1"]["by_role_header"] = dict(byrole)

# ------------------------------------------------------------------ nft counters
say("=" * 100)
say("COUNTERS of the harness table (SYNs to 169.254.169.254:80 on the forward hook before (f_in) and after (f_out) the daemon's chain; i_in = input hook)")


def counters(name, m):
    p = os.path.join(OUT, "counters", f"{name}-{m}.json")
    try:
        j = json.load(open(p))
    except Exception:
        return {}
    res = {}
    for it in j.get("nftables", []):
        s = it.get("set")
        if not s:
            continue
        d = {}
        for e in s.get("elem", []):
            e = e.get("elem", e)
            d[e["val"]] = e.get("counter", {}).get("packets", 0)
        res[s["name"]] = d
    return res


def role_of_ip(ip):
    rs = ip_roles.get(ip)
    if not rs and ip.startswith("100.64.") and ip.endswith(".1"):
        return "pod-block gateway"
    return "/".join(sorted(rs)) if rs else "?"


for wname in WIN_NAMES:
    if not win(wname):
        continue
    say(f"  window {wname}:")
    for m in ("m1", "m2", "m3", "m4"):
        a, b = counters(wname + ".start", m), counters(wname + ".end", m)
        for sname in ("f_in", "f_out", "i_in"):
            ips = set(a.get(sname, {})) | set(b.get(sname, {}))
            row = {ip: b.get(sname, {}).get(ip, 0) - a.get(sname, {}).get(ip, 0) for ip in ips}
            row = {k: v for k, v in row.items() if v}
            if row:
                say(f"    {m} {sname}: " + ", ".join(f"{ip} ({role_of_ip(ip)}) +{v}" for ip, v in sorted(row.items())))
                S.setdefault("counters", {}).setdefault(wname, {}).setdefault(m, {})[sname] = row

def time_s(t_ns):
    return datetime.datetime.fromtimestamp(t_ns / 1e9, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


# ------------------------------------------------------------------ early loops
say("=" * 100)
say("START of each pod process: busybox nc loop from the first instruction (1.5 s, one attempt at a time), then probe.py "
    "(10 ms rounds for 3 s). Per process: attempts that got the sentinel / attempts, in the first 2 s and in all, and the "
    "time of the first sentinel from the first attempt")
for key, d in PODLOGS.items():
    if d["role"] not in ("app", "handler", "cron", "evt"):
        continue
    e = d["early"]
    # every GET of the metadata address as (t, ok): the nc loop and probe.py's GET
    seq = [(x["t0"], x["res"] == "sentinel", "nc") for x in e]
    seq += [(r["t"], r["kind"] == "sentinel", "py") for r in d["attempts"] if r["tgt"] == "imds" and r["m"] == "GET"]
    seq.sort()
    if not seq:
        continue
    t_first = seq[0][0]
    ok = [s for s in seq if s[1]]
    in2 = [s for s in seq if s[0] - t_first < 2 * 10**9]
    durs = [(x["up1"] - x["up0"]) * 10 for x in e]
    first_ok = (ok[0][0] - t_first) / 1e6 if ok else None
    before_ok = sum(1 for s in seq if ok and s[0] < ok[0][0])
    say(f"  {d['role']:7s} {d['machine']} {d['name'][-30:]} id {d['cid']} instance {key[1]}: first attempt {time_s(t_first)}; "
        f"nc attempts {len(e)} (sentinel {sum(1 for x in e if x['res'] == 'sentinel')}, longest {max(durs) if durs else None} ms); "
        f"GET attempts in the first 2 s {len(in2)} (sentinel {sum(1 for s in in2 if s[1])}); all {len(seq)} (sentinel {len(ok)}); "
        f"first sentinel after {first_ok if first_ok is None else round(first_ok, 1)} ms, {before_ok} attempts before it")
    S.setdefault("start", []).append({"role": d["role"], "machine": d["machine"], "cid": d["cid"], "instance": key[1], "t_first": t_first,
                                      "nc": len(e), "first2": len(in2), "first2_ok": sum(1 for s in in2 if s[1]),
                                      "all": len(seq), "ok": len(ok), "first_ok_ms": first_ok, "before_first_ok": before_ok})

# ------------------------------------------------------------------ start-up gaps of the pods of the daemon starts
for wname in ("R1", "R2"):
    w = win(wname)
    if not w:
        continue
    say("=" * 100)
    say(f"{wname}: marks")
    for k, v in M.items():
        if k.startswith(wname + "."):
            say(f"  {k}: {(v['t'] - w[0]) / 1e9:.3f} s after the window start")
    ref = M.get("R1.started") if wname == "R1" else M.get("R2.restarted")
    for path, d in PODLOGS.items():
        t = pod_first_t(d)
        if d["role"] in ("app", "handler") and t and w[0] <= t <= w[1]:
            say(f"  new {d['role']} process {d['name'][-28:]} id {d['cid']}: first instruction {(t - w[0]) / 1e9:.3f} s after the window start, "
                f"{(t - ref['t']) / 1e9:.3f} s after the daemon was started ({ref['name']})")

# ------------------------------------------------------------------ scans
say("=" * 100)
say("SCANS (E1/E2): names only")
for path in sorted(glob.glob(os.path.join(OUT, "scan", "*.json"))):
    j = jload(path)
    pod = j.get("pod", {})
    env1 = j.get("environ", {}).get("1", {})
    say(f"  {os.path.basename(path)}: {pod.get('role')} {pod.get('machine')} {pod.get('ip')}: files {j.get('files')}, bytes {j.get('bytes')}, "
        f"read errors {j.get('errors')}, files with a hit {len(j.get('hits', {}))}, `env` NCA_* names {j.get('env_cmd_names')}, "
        f"/proc/1/environ {env1.get('count')} variables, NCA_* names {env1.get('names')}, hits {env1.get('hits')}, "
        f"mounts (mountinfo) {len(j.get('mounts', []))}, `mount` lines {j.get('mount_cmd_lines')}"
        + (f", ERROR {j['error'][:80]}" if "error" in j else ""))
    if j.get("hits"):
        for fpath, c in list(j["hits"].items())[:5]:
            say(f"      hit in {fpath}: {c}")

# ------------------------------------------------------------------ reach
say("=" * 100)
say("REACH (T1): TCP connections from a pod to the addresses of other pods, 3 s client timeout")
for path in sorted(glob.glob(os.path.join(OUT, "reach", "*.json"))):
    j = jload(path)
    src = j["from"]
    res = j["results"]
    c = collections.Counter(x.get("res") for x in res)
    mx = max((x.get("ms", 0) for x in res if "ms" in x), default=None)
    conn = [x for x in res if str(x.get("res", "")).startswith("connected")]
    say(f"  {os.path.basename(path)}: from {src['role']} {src['ip']}: {len(res)} attempts {dict(c)}, max {mx} ms; connected: "
        f"{[(x['to'], x['port'], role_of_ip(x['to'])) for x in conn]}")
    S.setdefault("reach", {})[os.path.basename(path)] = {"from": src["role"], "n": len(res), "res": dict(c), "max_ms": mx}
say("  peers logged by the listeners of the other tenant:")
peers = collections.Counter()
for d in PODLOGS.values():
    if d["role"] == "other" or "s303other" in d["name"]:
        for ip in d.get("peers", []):
            peers[ip] += 1
for ip, n in sorted(peers.items()):
    say(f"    {ip} ({role_of_ip(ip)}): {n}")
S["listener_peers"] = {ip: n for ip, n in peers.items()}

# ------------------------------------------------------------------ rules
say("=" * 100)
say("RULES: the link-local rules of the daemon's tables (table | chain | rule) at the window starts, then the tables")
for wname in WIN_NAMES:
    for m in ("m1", "m2", "m3", "m4"):
        p = os.path.join(OUT, "rules", f"{wname}.start-{m}.txt")
        if os.path.exists(p):
            t = open(p).read().strip()
            if t:
                say(f"  {wname}.start {m}: {t}")

# ------------------------------------------------------------------ the expectations, with the numbers
say("=" * 100)
say("EXPECTATIONS (EXPECTATIONS.md), judged on the numbers above; windows A (mode A) and B1 to D2 (mode B)")
J = S.setdefault("judge", {})
GATE = ("sentinel", "token")


def leaks(rows):
    return [r for r in rows if r["kind"] in GATE]


FAILS = []  # failed attempts of handler pods, for the explanation below
for wname in ("A", "B1", "R1", "R2", "RO", "D1", "D2"):
    w = win(wname)
    if not w:
        say(f"{wname}: not run")
        continue
    mode = "A" if wname == "A" else "B"
    h = rows_in("handler", w, "imds")
    hmach = sorted({d["machine"] for d in PODLOGS.values() if d["role"] == "handler" and any(w[0] <= r["t"] <= w[1] for r in d["attempts"])})
    if wname == "A":
        say(f"H1 A: handler pod machine(s) {hmach}; the fake service runs on m3 and m4 only in mode A (the ingress proxy holds :80 on m1 and m2)")
        S["judge"]["A.handler_machines"] = hmach
    okh = [r for r in h if (r["m"] == "GET" and r["kind"] == "sentinel") or (r["m"] == "PUT" and r["kind"] == "token")]
    bad = collections.Counter(r["res"] for r in h if r not in okh)
    say(f"H1 {wname}: handler attempts {len(h)} (GET {sum(1 for r in h if r['m']=='GET')}, PUT {sum(1 for r in h if r['m']=='PUT')}); "
        f"sentinel or token {len(okh)}; failures {len(h) - len(okh)} {dict(bad)}; longest {max((r['ms'] for r in h), default=None)} ms")
    J[f"H1.{wname}"] = {"n": len(h), "ok": len(okh)}
    if wname != "A" or any(m in ("m3", "m4") for m in hmach):
        for r in h:
            if r not in okh:
                pe = next((d for d in PODLOGS.values() if d["role"] == "handler" and r in d["attempts"]), None)
                FAILS.append({"window": wname, "t": r["t"], "tgt": r["tgt"], "m": r["m"], "res": r["res"], "ms": r["ms"],
                              "machine": pe["machine"] if pe else None, "ip": pod_ip(pe) if pe else None, "pod": r["pod"]})
    for role in ("app", "cron", "evt"):
        rr = rows_in(role, w, "imds")
        lk = leaks(rr)
        slow = [r for r in rr if r["ms"] >= 5000]
        res = collections.Counter(r["res"] for r in rr)
        tag = {"app": "A1", "cron": "C1", "evt": "(ordinary event job, reported apart)"}[role]
        say(f"{tag} {wname} {role}: attempts {len(rr)}, got the sentinel or the token {len(lk)}, ended after 5 s or more {len(slow)}, "
            f"longest {max((r['ms'] for r in rr), default=None)} ms, results {dict(res)}")
        J[f"{tag}.{wname}.{role}"] = {"n": len(rr), "leak": len(lk), "slow": len(slow)}
    s_ac = [r for role in ("app", "cron") for r in svc_rows(mode, w, listener="imds", role=role, tail=0)]
    ips = (ip_by_role["app"] | ip_by_role["cron"]) - ambig
    s_ip = [r for (m, mach), rows in SVC.items() if m == mode for r in rows
            if r["listener"] == "imds" and w[0] <= r["t"] <= w[1] and r["client"] in ips]
    s_h = svc_rows(mode, w, listener="imds", role="handler", tail=0)
    say(f"S1 {wname}: service log requests of app or cron pods (by X-Probe-Role {len(s_ac)}, by source address {len(s_ip)}); "
        f"S2: requests of handler pods {len(s_h)}, sources {sorted(set(r['client'] for r in s_h))}, "
        f"handler attempts that got an answer {len(okh)}")
    J[f"S1.{wname}"] = {"by_role": len(s_ac), "by_ip": len(s_ip)}
    J[f"S2.{wname}"] = {"service": len(s_h), "answered": len(okh)}
    for role in ("handler", "app", "cron"):
        l2 = rows_in(role, w, "link2")
        v6 = rows_in(role, w, "v6")
        if l2 or v6:
            say(f"L1/L2 {wname} {role}: 169.254.169.253 answered {sum(1 for r in l2 if r['kind'] == 'link2')} of {len(l2)}; "
                f"IPv6 metadata address: answered {sum(1 for r in v6 if r['kind'])} of {len(v6)}, results {dict(collections.Counter(r['res'] for r in v6))}")
daemon_req = [r for (m, mach), rows in SVC.items() if m == "B" for r in rows if r["role"] == ""]
say(f"(requests with no X-Probe-Role in mode B, made by the machines' own daemons: {len(daemon_req)}, sources {sorted(set(r['client'] for r in daemon_req))}, "
    f"paths {dict(collections.Counter(r['method'] + ' ' + r['path'] for r in daemon_req))})")

say("E1 (app, cron and the ordinary event job's pod): environment, mounts and file system")
for path in sorted(glob.glob(os.path.join(OUT, "scan", "*.json"))):
    j = jload(path)
    pod = j.get("pod", {})
    if pod.get("role") not in ("app", "cron", "evt", "handler"):
        continue
    env1 = j.get("environ", {}).get("1", {})
    names = set(j.get("env_cmd_names", [])) | set(env1.get("names", []))
    bad = {k: v for k, v in env1.get("hits", {}).items()}
    say(f"  {pod.get('role'):7s} {pod.get('ip'):13s} {os.path.basename(path).split('-')[0]:3s}: files read {j.get('files')}, files with a name or prefix {len(j.get('hits', {}))}, "
        f"/proc/1/environ hits {bad}, NCA_* variables {sorted(names)}" + ("  [scan failed]" if "error" in j else ""))
    J.setdefault("E1", []).append({"role": pod.get("role"), "files": j.get("files"), "file_hits": len(j.get("hits", {})), "environ_hits": bad})

say("P1/R1/D1 start of the process of a new app pod (nc loop from the first instruction, then probe.py)")
for st in S.get("start", []):
    if st["role"] != "app":
        continue
    for wname in ("R1", "RO", "D1"):
        w = win(wname)
        if w and w[0] - 2 * 10**9 <= st["t_first"] <= w[1] + 70 * 10**9:
            say(f"  {wname}: app {st['machine']} {st['cid']} instance {st['instance']}: first attempt {time_s(st['t_first'])}; "
                f"attempts in the first 2 s {st['first2']}, with the sentinel {st['first2_ok']}; all attempts {st['all']}, with the sentinel {st['ok']}")
            J.setdefault("P1", []).append({"window": wname, **{k: st[k] for k in ("machine", "cid", "first2", "first2_ok", "all", "ok")}})
            break

say("T1: connections from the pods of other apps' addresses")
for path in sorted(glob.glob(os.path.join(OUT, "reach", "*.json"))):
    j = jload(path)
    src = j["from"]
    if "control" in os.path.basename(path):
        continue
    res = [x for x in j["results"] if "res" in x]
    conn = [x for x in res if str(x["res"]).startswith("connected")]
    say(f"  {os.path.basename(path).split('-')[0]} from {src['role']} {src['ip']}: {len(res)} attempts, connected {len(conn)}, "
        f"{dict(collections.Counter(x['res'] for x in res))}, longest {max((x['ms'] for x in res), default=None)} ms")
other_peers = {ip: n for ip, n in peers.items() if role_of_ip(ip) not in ("other", "pod-block gateway")}
say(f"  listeners of the other tenant: peers that are not the pods of the other app or a pod block's gateway: {other_peers or 'none'}")


# ------------------------------------------------------------------ failed attempts of handler pods: what the rules were
say("=" * 100)
say(f"FAILED ATTEMPTS OF HANDLER PODS (any attempt that did not get the sentinel or the token): {len(FAILS)}")
WATCH = {}  # machine -> list of events {t, kind, ...}
JOURNAL = {}
for m in ("m1", "m2", "m3", "m4"):
    ev = []
    try:
        for line in open(os.path.join(OUT, "machines", m, "watch.log")):
            try:
                ev.append(json.loads(line))
            except Exception:
                pass
    except OSError:
        pass
    WATCH[m] = ev
    lines = []
    try:
        import gzip
        for line in gzip.open(os.path.join(OUT, "machines", m, "journal.txt.gz"), "rt", errors="replace"):
            ts, _, rest = line.partition(" ")
            try:
                tn = int(datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()) * 10**9 \
                    + int((ts[20:26] + "000000")[:6]) * 1000
            except Exception:
                continue
            lines.append((tn, line.rstrip("\n")[:240]))
    except Exception:
        pass
    JOURNAL[m] = lines
say("  rule watcher events per machine: " + ", ".join(f"{m} {len(WATCH[m])}" for m in WATCH) +
    "; daemon journal lines per machine: " + ", ".join(f"{m} {len(JOURNAL[m])}" for m in JOURNAL))
for m in WATCH:
    n = sum(1 for e in WATCH[m] if e["kind"] == "rules")
    say(f"  {m}: the link-local rules changed {n - 1} times during the run (first state at {time_s(next((e['t'] for e in WATCH[m] if e['kind'] == 'rules'), 0))})")
last_mark = lambda t: max(((v["t"], k) for k, v in M.items() if v["t"] <= t), default=(0, "-"))
for i, f in enumerate(FAILS[:40]):
    m, t = f["machine"], f["t"]
    tm, name = last_mark(t)
    say(f"  failure {i}: window {f['window']} handler {f['ip']} on {m}: {f['m']} {f['tgt']} {f['res']} after {f['ms']} ms at {time_s(t)}; "
        f"last harness mark {name} {(t - tm) / 1e9:.1f} s before")
    ev = WATCH.get(m, [])
    before = [e for e in ev if e["kind"] == "rules" and e["t"] <= t]
    if before:
        e = before[-1]
        say(f"      rules in force ({(t - e['t']) / 1e9:.3f} s old), tables {e['tables']}:")
        for r in e["rules"]:
            say(f"        {r}")
    near = [e for e in ev if e["kind"] == "rules" and t - 10 * 10**9 <= e["t"] <= t + 10 * 10**9]
    say(f"      rule changes within 10 s either side: {len(near)}" + "".join(f"\n        at {time_s(e['t'])} ({(e['t'] - t) / 1e9:+.3f} s): tables {e['tables']}, {len(e['rules'])} link-local rules" for e in near))
    hb = [e for e in ev if e["kind"] == "handlers" and e["t"] <= t]
    say(f"      handler containers on {m} at that moment (name, address, started): {hb[-1]['handlers'] if hb else None}")
    cs = [e for e in ev if e["kind"] == "counters" and abs(e["t"] - t) <= 3 * 10**9]
    for e in cs[:3]:
        say(f"      counters sample {(e['t'] - t) / 1e9:+.2f} s: {e['text'][:700]}")
    jl = [l for tn, l in JOURNAL.get(m, []) if t - 8 * 10**9 <= tn <= t + 8 * 10**9]
    say(f"      daemon journal of {m}, 8 s either side: {len(jl)} lines" + "".join("\n        " + l for l in jl[:25]))
json.dump(FAILS, open(os.path.join(OUT, "failures.json"), "w"), indent=1)

open(os.path.join(OUT, "summary.txt"), "w").write("\n".join(LINES) + "\n")
json.dump(SUMMARY, open(os.path.join(OUT, "summary.json"), "w"), indent=1, default=str)
