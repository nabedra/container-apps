#!/usr/bin/env python3
"""FT-036 on the cluster of up.sh: m1 m2 m3 voters, m4 m5 members (workers), m6 a standby (unless FT036_STANDBY=0).

    python3 check.py OUTDIR [--phases p1,p2] [--outage 300] [--period 10] [--proofs 25,265] [--timed 55,145,235]
                            [--trace 95] [--text 155]

Expectations, fixed before the run (record FT-036, PASS line):
  E1  every `nca status --json` call exits 0.
  E2  every call takes at most 2.0 s, measured inside the machine around the command itself (`date +%s%N` before and
      after, in the same shell); the time around `docker exec` is recorded too.
  E3  the JSON names the machine's role (voter, standby, member), the last known leader and the view age; the role is
      the machine's real one and the leader is the one the cluster had immediately before the fault.
  E4  on the cut-off member, for every pair of consecutive samples, |(age2 - age1) - (t2 - t1)| <= 2.0 s, t being the
      time inside the machine at which the call started.
  E5  `nca status` (text) shows the same role, leader and view age as the JSON call made right before it
      (age within 2.0 s plus the time between the two calls), once per phase on every running machine.
  E6  the CLI's network syscalls (strace -f) connect to /run/nca/nca.sock and to no IP address (AF_INET, AF_INET6); a Unix
      connect of its child `systemctl is-active` to systemd is listed, not judged.
Phase 1: the machines of the leader and of one more voter are stopped (`docker stop`) for --outage seconds, so the
  quorum is lost and the one remaining voter is not the leader. Sampling on every running machine.
Phase 2: all voters back; one member (m4) is cut off from every voter (iptables DROP in its own network namespace, both
  directions, no protocol or port given). Sampling on every machine.
Never prints a key. Standard library only. Run on the WSL host with LIVE_PREFIX and LIVE_SUBNET_PREFIX set.
"""
import argparse
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
STANDBY = os.environ.get("FT036_STANDBY", "1") == "1"
MACHINES = ["m1", "m2", "m3", "m4", "m5"] + (["m6"] if STANDBY else [])
VOTERS_AT_START = ["m1", "m2", "m3"]
MEMBERS = ["m4", "m5"]
EXPECTED_ROLE = {"m1": "voter", "m2": "voter", "m3": "voter", "m4": "member", "m5": "member", "m6": "standby"}
CUT = "m4"
OUT = None
LOGF = None
TL = {"machines": MACHINES, "phases": []}


def ctr(m):
    return f"{PREFIX}-{m}"


def ip(m):
    return f"{SUBNET}.1{m[1:]}"


def mid(m):
    return "%016d" % int(m[1:])


def loadavg():
    return open("/proc/loadavg").read().split()[0:3]


def say(tag, data=None):
    line = f"{time.strftime('%H:%M:%S')} {tag} " + json.dumps(data, sort_keys=True, default=str) if data is not None else f"{time.strftime('%H:%M:%S')} {tag}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def dx(machine, *cmd, timeout=120, stdin=None):
    t = time.time()
    try:
        r = subprocess.run(["docker", "exec", "-i", ctr(machine), *cmd], capture_output=True, text=True, timeout=timeout, input=stdin or "")
        return {"rc": r.returncode, "out": r.stdout, "err": r.stderr, "secs": round(time.time() - t, 3), "at": t}
    except subprocess.TimeoutExpired:
        return {"rc": None, "out": "", "err": f"timed out after {timeout} s", "secs": round(time.time() - t, 3), "at": t}


def jparse(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def nca(machine, *args, timeout=90):
    r = dx(machine, "nca", "--json", *args, timeout=timeout)
    r["json"] = jparse(r["out"])
    return r


def save(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def sleep_until(t):
    d = t - time.time()
    if d > 0:
        time.sleep(d)


def as_int(x):
    try:
        return int(str(x))
    except (TypeError, ValueError):
        return None


# -------------------------------------------------------------------------------------------- the sampled call

SAMPLE = r"""S=$(date +%s%N); nca status --json >/tmp/ft036-s.out 2>/tmp/ft036-s.err; RC=$?; E=$(date +%s%N)
echo "FT036 $S $E $RC"; cat /tmp/ft036-s.out; echo; echo FT036ERR; head -c 400 /tmp/ft036-s.err"""

PAIR = r"""S=$(date +%s%N); nca status --json >/tmp/ft036-p.json 2>/tmp/ft036-p.err; R1=$?; E=$(date +%s%N)
T=$(date +%s%N); nca status >/tmp/ft036-p.txt 2>&1; R2=$?; E2=$(date +%s%N)
echo "FT036PAIR $S $E $R1 $T $E2 $R2"; echo FT036JSON; cat /tmp/ft036-p.json; echo FT036TEXT; cat /tmp/ft036-p.txt"""

TIMED = r"""for k in 1 2 3; do
 for path in /v3/local/status /v3/cluster/status; do
  curl -s --unix-socket /run/nca/nca.sock -o /tmp/ft036-c.out -w "FT036CURL $path %{http_code} %{time_total}\n" "http://localhost$path"
  head -c 160 /tmp/ft036-c.out | tr '\n' ' '; echo
 done
done"""

TRACE = r"""rm -f /tmp/ft036-trace.txt; strace -f -qq -tt -e trace=network -o /tmp/ft036-trace.txt nca status --json >/dev/null 2>&1
echo "FT036TRACERC $?"; cat /tmp/ft036-trace.txt"""


def sample_once(m):
    h0 = time.time()
    r = dx(m, "sh", "-c", SAMPLE, timeout=60)
    h1 = time.time()
    rec = {"machine": m, "host_t0": h0, "host_t1": h1, "docker_exec_s": round(h1 - h0, 3), "docker_rc": r["rc"]}
    out = r["out"]
    head, _, rest = out.partition("\n")
    p = head.split()
    if len(p) == 4 and p[0] == "FT036":
        s, e = int(p[1]), int(p[2])
        rec.update({"in_start": s / 1e9, "in_end": e / 1e9, "in_secs": round((e - s) / 1e9, 3), "cli_rc": int(p[3])})
        body, _, err = rest.partition("FT036ERR")
        rec["json"] = jparse(body.strip())
        rec["stderr"] = err.strip()[:300]
    else:
        rec.update({"in_start": None, "in_secs": None, "cli_rc": None, "json": None, "stderr": (r["err"] or out)[:300]})
    return rec


def sampler(m, t0, rounds, period, phase, store):
    for i in range(rounds):
        sleep_until(t0 + i * period)
        rec = sample_once(m)
        rec["phase"] = phase
        rec["round"] = i
        rec["due"] = t0 + i * period
        store.append(rec)


# -------------------------------------------------------------------------------------------- cluster state

def cluster_truth(machine):
    st = nca(machine, "cluster", "status", timeout=30)
    ms = nca(machine, "machines", timeout=30)
    j = st["json"] or {}
    return {"at": time.time(), "asked": machine, "cluster_status": j, "machines": ms["json"], "load": loadavg()}


def leader_of(truth):
    return as_int((truth["cluster_status"] or {}).get("leader_id"))


def running(machines_down):
    return [m for m in MACHINES if m not in machines_down]


def healthy(via):
    st = nca(via, "cluster", "status", timeout=30)["json"]
    if not st or not st.get("quorum_available") or not st.get("leader_id") or len(st.get("voter_ids", [])) != 3:
        return False
    ms = (nca(via, "machines", timeout=30)["json"] or {}).get("items", [])
    if len(ms) != len(MACHINES) or any(m["state"] != "active" for m in ms):
        return False
    for m in MACHINES:
        s = nca(m, "status", timeout=30)
        if s["rc"] != 0 or (s["json"] or {}).get("local", {}).get("role") != EXPECTED_ROLE[m]:
            return False
    return True


def wait_healthy(via, timeout=600, stable=4, every=5):
    t0 = time.time()
    good = 0
    while time.time() - t0 < timeout:
        try:
            ok = healthy(via)
        except Exception:  # noqa: BLE001 a half-started machine is not healthy yet
            ok = False
        good = good + 1 if ok else 0
        if good >= stable:
            return {"healthy": True, "waited_s": round(time.time() - t0, 1)}
        time.sleep(every)
    return {"healthy": False, "waited_s": round(time.time() - t0, 1)}


# -------------------------------------------------------------------------------------------- phases

def parse_pair(m, r):
    head, _, rest = r["out"].partition("\n")
    p = head.split()
    if len(p) != 7 or p[0] != "FT036PAIR":
        return {"machine": m, "error": (r["err"] or r["out"])[:300]}
    body = rest.partition("FT036JSON")[2]
    js, _, tx = body.partition("FT036TEXT")
    return {"machine": m, "json_start": int(p[1]) / 1e9, "json_end": int(p[2]) / 1e9, "json_rc": int(p[3]),
            "text_start": int(p[4]) / 1e9, "text_end": int(p[5]) / 1e9, "text_rc": int(p[6]),
            "json": jparse(js.strip()), "text": tx.strip("\n")}


def parse_trace(m, r):
    out = r["out"]
    lines = out.splitlines()
    rc = None
    trace = []
    for ln in lines:
        if ln.startswith("FT036TRACERC"):
            rc = ln.split()[1]
        else:
            trace.append(ln)
    return {"machine": m, "strace_rc": rc, "lines": trace, "err": r["err"][:200]}


def parse_timed(m, r):
    rows = []
    for ln in r["out"].splitlines():
        if ln.startswith("FT036CURL"):
            p = ln.split()
            rows.append({"path": p[1], "http": p[2], "secs": float(p[3])})
    return {"machine": m, "rows": rows, "raw": r["out"][:1500]}


def on_all(machines, fn):
    res = {}
    ths = []

    def go(m):
        res[m] = fn(m)

    for m in machines:
        t = threading.Thread(target=go, args=(m,))
        t.start()
        ths.append(t)
    for t in ths:
        t.join()
    return res


def run_phase(name, args):
    ph = {"name": name, "args": {k: v for k, v in vars(args).items()}, "proofs": [], "pairs": {}, "traces": {}, "timed": {}}
    TL["phases"].append(ph)
    before = cluster_truth("m1")
    ph["truth_before"] = before
    leader = leader_of(before)
    ph["leader_before"] = leader
    ph["load_start"] = loadavg()
    say("TRUTH_BEFORE", {"phase": name, "leader": leader, "voters": before["cluster_status"].get("voter_ids"), "machines": [
        {k: m.get(k) for k in ("id", "role", "raft_role", "state")} for m in (before["machines"] or {}).get("items", [])], "load": ph["load_start"]})
    # one call per machine just before the fault: what the machines say when nothing is wrong
    ph["baseline"] = {m: sample_once(m) for m in MACHINES}
    down = []
    cap = None
    if name == "p1":
        voters = [mid_to_m(v) for v in before["cluster_status"]["voter_ids"]]
        leader_m = "m%d" % leader
        other = sorted(v for v in voters if v != leader_m)
        down = [leader_m, other[0]]
        survivor = other[1]
        ph.update({"stopped": down, "survivor": survivor})
        say("FAULT_P1", {"stop": down, "survivor": survivor, "leader": leader_m})
        on_all(down, lambda m: subprocess.run(["docker", "stop", "-t", "30", ctr(m)], capture_output=True, text=True))
        # what the members hear from the survivor, packet by packet (supports the view age judgement)
        cap = dx(CUT, "sh", "-c", f"nohup tcpdump -i any -nn -tt -l -q 'tcp and src host {ip(survivor)} and src port 7400' >/tmp/ft036-cap.txt 2>/dev/null &")
        proof_machine = survivor
    else:
        ph.update({"cut": CUT})
        say("FAULT_P2", {"cut": CUT, "from": [ip(v) for v in VOTERS_AT_START]})
        for v in VOTERS_AT_START:
            dx(CUT, "iptables", "-I", "INPUT", "-s", ip(v), "-j", "DROP")
            dx(CUT, "iptables", "-I", "OUTPUT", "-d", ip(v), "-j", "DROP")
        ph["iptables_rules"] = dx(CUT, "sh", "-c", "iptables -S INPUT; iptables -S OUTPUT")["out"].splitlines()
        proof_machine = None
    alive = running(down)
    rounds = args.outage // args.period
    t_f = time.time()
    ph["t_fault"] = t_f
    store = []
    threads = [threading.Thread(target=sampler, args=(m, t_f, rounds, args.period, name, store)) for m in alive]
    for t in threads:
        t.start()
    # truth of the leader through the phase, from a voter that has a quorum (phase 2 only)
    leader_log = []
    schedule = [(o, "proof") for o in args.proofs] + [(o, "timed") for o in args.timed] + [(o, "trace") for o in args.trace] + [(o, "text") for o in args.text]
    if name == "p2":
        schedule += [(o, "leader") for o in range(20, args.outage, 60)]
    for off, what in sorted(schedule):
        sleep_until(t_f + off)
        if what == "proof":
            ph["proofs"].append(proof(name, off, proof_machine))
        elif what == "timed":
            ph["timed"][str(off)] = on_all(alive, lambda m: parse_timed(m, dx(m, "sh", "-c", TIMED, timeout=60)))
            say("TIMED", {"phase": name, "off": off, "max_s": max((r["secs"] for v in ph["timed"][str(off)].values() for r in v["rows"]), default=None)})
        elif what == "trace":
            ph["traces"][str(off)] = on_all(alive, lambda m: parse_trace(m, dx(m, "sh", "-c", TRACE, timeout=60)))
        elif what == "text":
            ph["pairs"][str(off)] = on_all(alive, lambda m: parse_pair(m, dx(m, "sh", "-c", PAIR, timeout=60)))
        else:
            c = nca("m1", "cluster", "status", timeout=30)
            leader_log.append({"off": off, "leader_id": (c["json"] or {}).get("leader_id"), "quorum": (c["json"] or {}).get("quorum_available")})
        save("timeline.json", TL)
    for t in threads:
        t.join()
    ph["leader_log"] = leader_log
    sleep_until(t_f + args.outage)
    ph["t_heal"] = time.time()
    if name == "p1":
        ph["capture"] = dx(CUT, "sh", "-c", "pkill tcpdump; sleep 1; cat /tmp/ft036-cap.txt", timeout=60)["out"]
        on_all(down, lambda m: subprocess.run(["docker", "start", ctr(m)], capture_output=True, text=True))
        say("HEAL_P1", {"started": down})
    else:
        ph["counters"] = dx(CUT, "sh", "-c", "iptables -L INPUT -n -v; iptables -L OUTPUT -n -v")["out"]
        for v in VOTERS_AT_START:
            dx(CUT, "iptables", "-D", "INPUT", "-s", ip(v), "-j", "DROP")
            dx(CUT, "iptables", "-D", "OUTPUT", "-d", ip(v), "-j", "DROP")
        ph["iptables_after_heal"] = dx(CUT, "iptables", "-S")["out"]
        say("HEAL_P2", {})
    ph["samples"] = sorted(store, key=lambda r: (r["machine"], r["round"]))
    ph["load_end"] = loadavg()
    save("timeline.json", TL)
    ph["wait_healthy"] = wait_healthy("m1" if name == "p2" else "m1", timeout=args.ready_timeout)
    say("WAIT_HEALTHY", {"phase": name, **ph["wait_healthy"]})
    time.sleep(args.settle)
    save("timeline.json", TL)
    return ph


def mid_to_m(v):
    return "m%d" % int(v)


def proof(name, off, survivor):
    if name == "p1":
        res = {"off": off, "machine": survivor}
        res["cluster_status"] = {k: v for k, v in nca(survivor, "cluster", "status", timeout=60).items() if k in ("rc", "secs", "out", "err")}
        w = nca(survivor, "machine", "label", mid(CUT), f"ft036=p1-t{off}", timeout=90)
        res["write"] = {"rc": w["rc"], "secs": w["secs"], "stdout": w["out"][:400], "stderr": w["err"][:500]}
        say("PROOF_P1", {"off": off, "write_rc": w["rc"], "write_secs": w["secs"], "write_err": w["err"][:200] + w["out"][:200], "quorum": (jparse(res["cluster_status"]["out"]) or {}).get("quorum_available")})
        return res
    res = {"off": off, "connect": {}}
    for v in VOTERS_AT_START:
        c = dx(CUT, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip(v)}:7400/", timeout=30)
        res["connect"][v] = {"rc": c["rc"], "out": c["out"], "secs": c["secs"]}
    res["counters"] = dx(CUT, "sh", "-c", "iptables -L INPUT -n -v; iptables -L OUTPUT -n -v")["out"]
    ms = (nca("m1", "machines", timeout=30)["json"] or {}).get("items", [])
    res["voters_see"] = {m["id"]: m.get("state") for m in ms}
    say("PROOF_P2", {"off": off, "curl_rc": {v: x["rc"] for v, x in res["connect"].items()}, "voters_see_cut": res["voters_see"].get(mid(CUT))})
    return res


# -------------------------------------------------------------------------------------------- the judgement

def local_of(rec):
    return ((rec.get("json") or {}).get("local") or {})


def analyse(tl, args):
    result = {"checks": [], "phases": {}}

    def check(name, ok, **kw):
        result["checks"].append({"check": name, "ok": bool(ok), **kw})
        say("CHECK", {"check": name, "ok": bool(ok), **kw})

    for ph in tl["phases"]:
        name = ph["name"]
        leader = ph["leader_before"]
        samples = ph["samples"]
        stats = {}
        for m in sorted({s["machine"] for s in samples}):
            ms = [s for s in samples if s["machine"] == m]
            bad = {"rc": [], "slow": [], "slow_docker": [], "role": [], "leader": [], "age": [], "unparsed": []}
            for s in ms:
                loc = local_of(s)
                if s["cli_rc"] != 0:
                    bad["rc"].append((s["round"], s["cli_rc"], s["stderr"][:80]))
                if s["in_secs"] is None or s["in_secs"] > 2.0:
                    bad["slow"].append((s["round"], s["in_secs"]))
                if s["docker_exec_s"] > 2.0:
                    bad["slow_docker"].append((s["round"], s["docker_exec_s"]))
                if not loc:
                    bad["unparsed"].append(s["round"])
                    continue
                if loc.get("role") != EXPECTED_ROLE[m]:
                    bad["role"].append((s["round"], loc.get("role")))
                if as_int(loc.get("leader")) != leader or not loc.get("leader_addr"):
                    bad["leader"].append((s["round"], loc.get("leader"), loc.get("leader_addr")))
                if not isinstance(loc.get("view_age_ms"), int) or loc["view_age_ms"] < 0:
                    bad["age"].append((s["round"], loc.get("view_age_ms")))
            ages = [local_of(s).get("view_age_ms") for s in ms if isinstance(local_of(s).get("view_age_ms"), int)]
            stats[m] = {"samples": len(ms), "in_secs_max": max((s["in_secs"] for s in ms if s["in_secs"] is not None), default=None),
                        "docker_exec_s_max": max((s["docker_exec_s"] for s in ms), default=None),
                        "age_ms_min": min(ages, default=None), "age_ms_max": max(ages, default=None),
                        "cluster_error_codes": sorted({str((s["json"] or {}).get("error") and (s["json"] or {}).get("error", {}).get("code")) for s in ms if s.get("json")}),
                        "bad": {k: v[:6] for k, v in bad.items() if v}}
            n_ok = not any(bad.values())
            check(f"{name} {m}: {len(ms)} samples, exit 0, <= 2 s inside, role {EXPECTED_ROLE[m]}, leader {leader}, age present", n_ok and len(ms) == args.outage // args.period,
                  in_secs_max=stats[m]["in_secs_max"], docker_exec_s_max=stats[m]["docker_exec_s_max"], bad={k: len(v) for k, v in bad.items() if v})
        result["phases"][name] = {"stats": stats}
        # E4 on the cut-off member
        if name == "p2":
            ms = sorted((s for s in samples if s["machine"] == CUT and s["in_start"] and isinstance(local_of(s).get("view_age_ms"), int)), key=lambda s: s["round"])
            devs = []
            for a, b in zip(ms, ms[1:]):
                d_age = (local_of(b)["view_age_ms"] - local_of(a)["view_age_ms"]) / 1000.0
                d_t = b["in_start"] - a["in_start"]
                devs.append({"pair": (a["round"], b["round"]), "d_age_s": round(d_age, 3), "d_t_s": round(d_t, 3), "dev_s": round(d_age - d_t, 3)})
            worst = max((abs(d["dev_s"]) for d in devs), default=None)
            result["phases"][name]["cut_member_pairs"] = devs
            check(f"p2 {CUT}: age grows by the time between calls +-2 s in all {len(devs)} pairs", devs and worst <= 2.0 and len(devs) == args.outage // args.period - 1,
                  worst_abs_dev_s=worst, first_age_ms=local_of(ms[0])["view_age_ms"], last_age_ms=local_of(ms[-1])["view_age_ms"])
            leaders = {d.get("leader_id") for d in ph.get("leader_log", [])}
            check("p2 leader seen by the voters stayed the one before the cut", leaders <= {str(leader).zfill(16)}, leaders=sorted(map(str, leaders)))
        # E5 text vs JSON
        for off, per in ph["pairs"].items():
            bad = []
            for m, p in per.items():
                if "error" in p:
                    bad.append((m, p["error"]))
                    continue
                loc = (p["json"] or {}).get("local", {})
                txt = p["text"]
                role = re.search(r"^role\s+(\S+)", txt, re.M)
                ldr = re.search(r"^leader\s+(\S+)", txt, re.M)
                age = re.search(r"^view age\s+(\d+) ms", txt, re.M)
                gap = p["text_start"] - p["json_start"]
                okay = (p["json_rc"] == 0 and p["text_rc"] == 0 and role and ldr and age and role.group(1) == loc.get("role")
                        and as_int(ldr.group(1)) == as_int(loc.get("leader")) and as_int(ldr.group(1)) == leader
                        and abs((int(age.group(1)) - loc["view_age_ms"]) / 1000.0 - gap) <= 2.0
                        and (p["text_end"] - p["text_start"]) <= 2.0)
                if not okay:
                    bad.append((m, txt[:200]))
            check(f"{name} text output at +{off}s equals the JSON on {len(per)} machines", not bad, bad=bad)
        # E6 traces
        for off, per in ph["traces"].items():
            summary = {}
            viol = []
            for m, t in per.items():
                conns = [ln for ln in t["lines"] if " connect(" in ln]
                inet = [ln for ln in t["lines"] if re.search(r"AF_INET6?\b", ln)]
                paths = sorted({mm.group(1) for ln in conns for mm in [re.search(r'sun_path="([^"]+)"', ln)] if mm})
                execs = sorted({mm.group(1) for ln in t["lines"] for mm in [re.search(r'execve\("([^"]+)"', ln)] if mm})
                summary[m] = {"connects": len(conns), "unix_paths": paths, "inet_lines": len(inet), "execs": execs, "strace_rc": t["strace_rc"]}
                if inet or "/run/nca/nca.sock" not in paths or t["strace_rc"] != "0":
                    viol.append(m)
            result["phases"][name].setdefault("traces", {})[off] = summary
            check(f"{name} trace at +{off}s: CLI connects only to a Unix socket on {len(per)} machines", not viol, summary=summary, violations=viol)
        # timed
        tm = {}
        for off, per in ph["timed"].items():
            for m, v in per.items():
                for r in v["rows"]:
                    key = f"{m} {r['path']}"
                    tm.setdefault(key, []).append(r["secs"])
        result["phases"][name]["timed_s"] = {k: {"n": len(v), "max": max(v), "min": min(v)} for k, v in tm.items()}
    save("analysis.json", result)
    return result


def main():
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--phases", default="p1,p2")
    ap.add_argument("--outage", type=int, default=300)
    ap.add_argument("--period", type=int, default=10)
    ap.add_argument("--proofs", default="25,265")
    ap.add_argument("--timed", default="55,145,235")
    ap.add_argument("--trace", default="95")
    ap.add_argument("--text", default="155")
    ap.add_argument("--settle", type=int, default=60)
    ap.add_argument("--ready-timeout", type=int, default=600)
    args = ap.parse_args()
    for k in ("proofs", "timed", "trace", "text"):
        setattr(args, k, [int(x) for x in getattr(args, k).split(",") if x])
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    TL["started"] = time.time()
    TL["args"] = vars(args)
    say("START", {"load": loadavg(), "machines": MACHINES, "outage_s": args.outage, "period_s": args.period})
    h = wait_healthy("m1", timeout=300)
    say("HEALTHY_AT_START", h)
    if not h["healthy"]:
        return 3
    for name in args.phases.split(","):
        run_phase(name, args)
    TL["ended"] = time.time()
    save("timeline.json", TL)
    res = analyse(TL, args)
    bad = [c for c in res["checks"] if not c["ok"]]
    say("RESULT", {"checks": len(res["checks"]), "failed": len(bad)})
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
