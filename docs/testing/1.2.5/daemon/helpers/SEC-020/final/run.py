#!/usr/bin/env python3
"""SEC-020 on 1.2.5, live cluster: nca leaves the host's foreign firewall rules alone.

Usage: run.py OUT_DIR product|control     (FIX_PREFIX, FIX_SUBNET, FIX_WORK set, `cluster.sh machines 3` done)

The method of docs/testing/1.2.2-backlog/helpers/SEC-020/run.py on the shared 1.2.5 fixture: `nca setup` and
`nca join` instead of `nca install`, `nca init` and `nca join`. Every rule below is made inside a machine
container (its own network namespace), never on the WSL host. What is expected is in EXPECTED.md. The admin key
stays in the fixture's 0600 key file and is never printed.
"""
import collections
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../../.."))  # final/ is one directory deeper
SHARED = os.path.join(HERE, "..", "..", "shared")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "sdk/python/src"))
import fwsnap  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MODE = sys.argv[2]
assert MODE in ("product", "control")
PREFIX, SUBNET, WORK = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"], os.environ["FIX_WORK"]
SNAP = os.path.join(OUT, "snap")
os.makedirs(os.path.join(SNAP, "updates"), exist_ok=True)

MACH = ["m1", "m2", "m3"]
IP = {m: f"{SUBNET}.{10 + int(m[1:])}" for m in MACH}
CLIENT = f"{PREFIX}-client"
IMG = f"{SUBNET}.29:5000/live/busybox:stable"
WG, BR = "nca-wg", "nca0"  # the node config defaults; read back after the setup
N_UPDATES = 50

OPERATOR = """\
table inet operfw
delete table inet operfw
table inet operfw {
	chain input {
		type filter hook input priority filter; policy accept;
		ct state established,related accept
		iifname "lo" accept
%s		udp dport 1900 drop
	}
	chain output {
		type filter hook output priority filter; policy accept;
		ip daddr 192.0.2.99 drop
	}
}
"""
LEGACY_RULES = [
    ["-A", "INPUT", "-p", "tcp", "--dport", "9997", "-j", "DROP"],
    ["-A", "INPUT", "-s", "203.0.113.0/24", "-j", "DROP"],
    ["-A", "INPUT", "-p", "udp", "--dport", "1900", "-j", "REJECT"],
]
DU_MARKER = ["-m", "comment", "--comment", "sec020-operator-marker"]
OPEN_PORT, DROP_PORT, LATE_PORT = 8080, 8081, 8082
DU_DROP = ["-i", "nca-wg", "-o", "nca0", "-p", "tcp", "--dport", str(DROP_PORT), "-j", "DROP"]
DU_MARKER_LINE = "-A DOCKER-USER -m comment --comment sec020-operator-marker"
DU_DROP_LINE = f"-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport {DROP_PORT} -j DROP"
DU_LATE_LINE = f"-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport {LATE_PORT} -j DROP"
DU_RETURN_LINE = "-A DOCKER-USER -j RETURN"
PP_COMMAND = ["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && (httpd -f -p 8082 -h /www & httpd -f -p 8081 -h /www "
                          "& exec httpd -f -p 8080 -h /www)"]
LATE_LIMIT_S = 20.0

LOGF = open(os.path.join(OUT, "run.log"), "w")
CHECKS, RESULTS, BASE, PH = [], {"mode": MODE, "phases": {}, "updates": [], "commands": []}, {}, {}


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    log(f"CHECK {name}: {'OK' if ok else 'FAIL'}" + (f" ({detail})" if detail else ""))
    return ok


def host(*cmd, input=None, timeout=300, check_rc=True):
    r = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:5])}: exit {r.returncode}: {r.stderr.strip()[:400]}")
    return r


def mx(m, *cmd, input=None, timeout=300):
    """A command in machine m; its stdout. Raises when it exits non-zero."""
    args = ["docker", "exec"] + (["-i"] if input is not None else []) + [f"{PREFIX}-{m}", *cmd]
    return host(*args, input=input, timeout=timeout).stdout


def nca(m, *args, timeout=300, input=None):
    """An `nca` command of the check: the command line, its exit code and output go to the log."""
    t = time.monotonic()
    r = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", "nca", *args], input=input or "",
                       capture_output=True, text=True, timeout=timeout)
    s = time.monotonic() - t
    text = (r.stdout + r.stderr).strip()
    RESULTS["commands"].append({"machine": m, "args": list(args), "exit": r.returncode, "seconds": round(s, 1),
                                "output": text[:1500]})
    log(f"{m}$ nca {' '.join(args)} -> exit {r.returncode} after {s:.1f} s: {text[:600]}")
    check(f"command `nca {' '.join(args)}` on {m} exits 0", r.returncode == 0, f"exit {r.returncode}")
    return r


def fixture(*args, timeout=600):
    """The fixture's `cluster.sh` (setup and join); its output is redacted by itself."""
    r = subprocess.run(["bash", os.path.join(SHARED, "cluster.sh"), *args], capture_output=True, text=True,
                       timeout=timeout)
    text = (r.stdout + r.stderr).strip()
    RESULTS["commands"].append({"fixture": list(args), "exit": r.returncode, "output": text[-1500:]})
    log(f"cluster.sh {' '.join(args)} -> exit {r.returncode}\n{text[-1500:]}")
    check(f"`cluster.sh {' '.join(args)}` (nca {args[0]} on {args[1]}) exits 0", r.returncode == 0, f"exit {r.returncode}")
    return r


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------------------------------------------- snapshots
FILES = {"operfw": "operfw.nft", "operfw_plain": "operfw-plain.nft", "operfw_handles": "operfw-handles.nft",
         "ipt_legacy": "iptables-legacy-save.txt", "ipt_nft": "iptables-nft-save.txt", "du_handles": "docker-user-handles.nft",
         "ip6_nft": "ip6tables-nft-save.txt", "ip6_legacy": "ip6tables-legacy-save.txt", "ruleset": "ruleset.nft",
         "tables": "tables.txt", "nca": "nca.nft", "nca_boot": "nca_boot.nft", "nca_overlay_auth": "nca_overlay_auth.nft",
         "nca_meter": "nca_meter.nft", "nca_ports": "nca_ports.nft", "listener": "listener.txt"}
NCA_TABLES = ("nca", "nca_boot", "nca_overlay_auth", "nca_meter", "nca_ports")


def collect(m):
    return fwsnap.parse(mx(m, "bash", "-s", input=fwsnap.COLLECT, timeout=120))


def save(phase, m, sec):
    d = os.path.join(SNAP, phase, m)
    os.makedirs(d, exist_ok=True)
    for k, fn in FILES.items():
        with open(os.path.join(d, fn), "w") as f:
            f.write(sec[k][0])
    tables = fwsnap.structure(sec["ruleset"][0])
    with open(os.path.join(d, "structure.txt"), "w") as f:
        f.write(fwsnap.structure_text(tables))
    with open(os.path.join(d, "evaluation-order.txt"), "w") as f:
        f.write(fwsnap.evaluation_order(tables))


def structure_others(sec):
    return fwsnap.structure_text(fwsnap.structure(sec["ruleset"][0]), with_nca=False)


def order_others(sec):
    text = fwsnap.evaluation_order(fwsnap.structure(sec["ruleset"][0]))
    return "".join(l + "\n" for l in text.splitlines() if not l.endswith(" nca"))


def compare(m, sec):
    """One machine's snapshot against its baseline."""
    b = BASE[m]
    base_n, now_n = fwsnap.ipt_norm(b["ipt_nft"][0]), fwsnap.ipt_norm(sec["ipt_nft"][0])
    d = fwsnap.docker_compare(base_n, now_n, WG, BR)
    unexplained = [l for l, k in d["added"] if k == "UNEXPLAINED"]
    du = fwsnap.docker_user_check(base_n, now_n, WG, BR)
    h0, h1 = fwsnap.handles(b["du_handles"][0]), fwsnap.handles(sec["du_handles"][0])
    handles_ok = h1[:2] == h0[:2] and all(h in h1 for h in h0)
    ip6 = all(fwsnap.drop_churn(fwsnap.ipt_norm(sec[k][0])) == fwsnap.drop_churn(fwsnap.ipt_norm(b[k][0]))
              for k in ("ip6_nft", "ip6_legacy"))
    r = {
        "operator_table": all(sec[k] == b[k] for k in ("operfw", "operfw_plain", "operfw_handles")),
        "legacy_iptables": fwsnap.ipt_norm(sec["ipt_legacy"][0]) == fwsnap.ipt_norm(b["ipt_legacy"][0]),
        "docker_chains": d["stable_equal"] and d["baseline_kept"] and not unexplained and not d["removed"],
        "docker_user": du["ok"] and handles_ok,
        "ip6tables": ip6,
        "ruleset_tables_chains": structure_others(sec) == structure_others(b),
        "hook_order": order_others(sec) == order_others(b),
        "listener": ":9999" in sec["listener"][0],
    }
    r["all"] = all(r.values())
    r["info"] = {
        "nca_tables": [n for n in NCA_TABLES if sec[n][1] == 0],
        "nca_iptables_lines": d["nca_lines"],
        "strict_equal_without_nca_line": fwsnap.split_nca(now_n, WG, BR)[0] == base_n,
        "docker_added_churn": sum(1 for _, k in d["added"] if k == "churn"),
        "docker_added_unexplained": unexplained,
        "docker_removed": d["removed"],
        "docker_user": du,
        "docker_user_handles": {"baseline": h0, "now": h1},
        "operator_rules": fwsnap.count_rules(sec["operfw"][0]),
        "legacy_input_rules": sum(1 for l in sec["ipt_legacy"][0].splitlines() if l.startswith("-A INPUT ")),
    }
    return r


def snapshot_all(phase):
    res, secs = {}, {}
    for m in MACH:
        secs[m] = collect(m)
        if phase.startswith("S0"):
            BASE[m] = secs[m]
        save(phase, m, secs[m])
        res[m] = compare(m, secs[m])
    RESULTS["phases"][phase] = res
    for m in MACH:
        r = res[m]
        bad = [k for k, v in r.items() if k not in ("all", "info") and not v]
        i = r["info"]
        log(f"snapshot {phase} {m}: nca tables {i['nca_tables']}, nca iptables lines {len(i['nca_iptables_lines'])}, "
            f"docker churn lines {i['docker_added_churn']}, strict iptables-save less nca's line equal: "
            f"{i['strict_equal_without_nca_line']}, DOCKER-USER {len(i['docker_user']['lines'])} lines, nca's at index "
            f"{i['docker_user']['nca_index']}, differs: {bad or 'nothing'}")
    return res, secs


TEXTS = [("operator_table", "operator table `nft list table inet operfw` (with and without -s, and handles) byte-identical"),
         ("legacy_iptables", "iptables-legacy-save byte-identical"),
         ("docker_chains", "iptables-save less nca's lines and Docker's churn identical, no baseline line lost or moved"),
         ("docker_user", "DOCKER-USER: operator's lines unchanged, in order, same handles; nca's line after them"),
         ("ip6tables", "ip6tables-save (both variants) unchanged"),
         ("ruleset_tables_chains", "tables, chains, hooks and priorities of the others unchanged"),
         ("hook_order", "evaluation order of the others unchanged"),
         ("listener", "the 9999 listener is up")]


def judge(phase, res, what):
    for key, text in TEXTS:
        ok = all(res[m][key] for m in MACH)
        check(f"{what}: {text}", ok, ", ".join(f"{m}={'same' if res[m][key] else 'DIFFERENT'}" for m in MACH))
    return all(res[m]["all"] for m in MACH)


def snap(phase, what):
    res, secs = snapshot_all(phase)
    return judge(phase, res, what), res, secs


# ---------------------------------------------------------------------------------------------- the machines
def operator(m, drop):
    mx(m, "nft", "-f", "-", input=OPERATOR % ("\t\ttcp dport 9999 drop\n" if drop else ""))


def legacy_rules(m):
    mx(m, "iptables-legacy", "-F", "INPUT")
    for r in LEGACY_RULES:
        mx(m, "iptables-legacy", *r)


def facts(m):
    return mx(m, "bash", "-c",
              "uname -r; iptables --version; iptables-legacy --version; iptables-nft --version; nft --version; "
              "docker version --format 'docker {{.Server.Version}}'; "
              "echo legacy-chains-docker: $(iptables-legacy-save | grep -c '^:DOCKER'); "
              "echo nft-variant-chains-docker: $(iptables-nft-save 2>/dev/null | grep -c '^:DOCKER')")


def docker_churn_control(m):
    """With no nca on the machine: which iptables-nft lines a container and a network add, and that they go."""
    def ipt():
        return fwsnap.ipt_norm(collect(m)["ipt_nft"][0])
    a = ipt()
    run = ["docker", "run", "-d", "--name"]
    mx(m, *run, "sec020-ctl-a", "-p", "18080:8080", IMG, "httpd", "-f", "-p", "8080")
    mx(m, "docker", "network", "create", "sec020-ctl-net")
    mx(m, *run, "sec020-ctl-b", "--network", "sec020-ctl-net", "-p", "18081:8080", IMG, "httpd", "-f", "-p", "8080")
    time.sleep(2)
    b = ipt()
    mx(m, "docker", "stop", "sec020-ctl-a", "sec020-ctl-b")
    time.sleep(2)
    b2 = ipt()
    mx(m, "docker", "rm", "-f", "sec020-ctl-a", "sec020-ctl-b")
    mx(m, "docker", "network", "rm", "sec020-ctl-net")
    time.sleep(2)
    c = ipt()
    out = {}
    with open(os.path.join(OUT, "docker-churn-control.txt"), "w") as f:
        for name, now in (("running", b), ("stopped", b2), ("removed", c)):
            d = fwsnap.docker_compare(a, now, WG, BR)
            out[name] = {"added": d["added"], "removed": d["removed"], "same_text": a == now}
            f.write(f"== lines added or removed against the text before any container ({name})\n")
            for l, k in d["added"]:
                f.write(f"+ [{k}] {l}\n")
            for l in d["removed"]:
                f.write(f"- {l}\n")
    check("docker control: every iptables line a running container and network add matches the churn pattern",
          out["running"]["added"] and all(k == "churn" for _, k in out["running"]["added"]),
          f"{len(out['running']['added'])} lines added, {sum(1 for _, k in out['running']['added'] if k != 'churn')} not matched")
    check("docker control: stopping them leaves only churn lines, none of the first text missing",
          all(k == "churn" for _, k in out["stopped"]["added"]) and not out["stopped"]["removed"],
          f"{len(out['stopped']['added'])} lines left after stop")
    check("docker control: after removing container and network the text is the first one, byte for byte",
          out["removed"]["same_text"])


def operator_docker_user(m):
    mx(m, "iptables", "-w", "5", "-I", "DOCKER-USER", "1", *DU_MARKER)
    mx(m, "iptables", "-w", "5", "-I", "DOCKER-USER", "2", *DU_DROP)


def du_lines(m):
    return [l.rstrip() for l in mx(m, "iptables", "-w", "5", "-S", "DOCKER-USER").splitlines() if l.startswith("-A ")]


# ------------------------------------------------------------------------- pod to pod probe (two pods of one app)
POD_ROWS, POD_LOCK, POD_STOP, POD_THREADS = [], threading.Lock(), threading.Event(), []


def find_pods():
    out = []
    for m in MACH:
        for n in mx(m, "docker", "ps", "--filter", "name=nca-pp-", "--format", "{{.Names}}").split():
            # Final round: the commit that ships gives a pod its network itself; the address is in the label `nca.ip`.
            f = mx(m, "docker", "inspect", "-f",
                   '{{.Id}} {{.State.StartedAt}} {{with index .Config.Labels "nca.ip"}}{{.}}{{else}}'
                   '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}{{end}}', n).split()
            out.append({"machine": m, "name": n, "id": f[0][:12], "started": f[1], "ip": f[2]})
    return out


def pod_attempt(src, dst, port):
    t0 = time.monotonic()
    try:
        r = subprocess.run(["docker", "exec", f"{PREFIX}-{src['machine']}", "docker", "exec", src["name"], "wget", "-q",
                            "-T", "1", "-O", "/dev/null", f"http://{dst['ip']}:{port}/"],
                           capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "error", int((time.monotonic() - t0) * 1000)
    ms = int((time.monotonic() - t0) * 1000)
    err = r.stderr.lower()
    if r.returncode == 0:
        return "open", ms
    if "refused" in err:
        return "refused", ms
    if "timed out" in err:
        return "timeout", ms
    return "error", ms


def pod_probe_loop(src, dst, port):
    nxt = time.monotonic()
    while not POD_STOP.is_set():
        t = time.time()
        res, ms = pod_attempt(src, dst, port)
        with POD_LOCK:
            POD_ROWS.append((t, f"{src['machine']}>{dst['machine']}", port, res, ms))
        nxt += 1.0
        wait = nxt - time.monotonic()
        if wait > 0:
            POD_STOP.wait(wait)
        else:
            nxt = time.monotonic()


def start_pod_probes(a, b):
    for src, dst in ((a, b), (b, a)):
        for port in (OPEN_PORT, DROP_PORT):
            t = threading.Thread(target=pod_probe_loop, args=(src, dst, port), daemon=True)
            t.start()
            POD_THREADS.append(t)


def api_key():
    with open(os.path.join(WORK, "api_key")) as f:
        return f.read().strip()


def cluster():
    return Cluster(f"https://{IP['m1']}:7400", api_key=api_key())


def pod_pair_once(label, rounds=3):
    pods = find_pods()
    if len({p["machine"] for p in pods}) < 2:
        return False, f"pods on {sorted({p['machine'] for p in pods})}"
    a, b = pods[0], next(p for p in pods if p["machine"] != pods[0]["machine"])
    res = collections.Counter()
    for _ in range(rounds):
        for src, dst in ((a, b), (b, a)):
            for port in (OPEN_PORT, DROP_PORT):
                res[(port, pod_attempt(src, dst, port)[0])] += 1
    detail = ", ".join(f"{p}:{r}={n}" for (p, r), n in sorted(res.items()))
    log(f"{label}: {a['machine']}<->{b['machine']}: {detail}")
    return res[(DROP_PORT, "open")] == 0 and res[(OPEN_PORT, "open")] == 2 * rounds, detail


def late_drop_test(a, b):
    dm = b["machine"]
    before = du_lines(dm)
    mine = fwsnap.nca_line(WG, BR)
    res = {"machine": dm, "before": before, "uptime_before": uptime()}
    if mine not in before:
        res["error"] = "nca's line is not in DOCKER-USER"
        return res
    res["port_before_rule"] = [pod_attempt(a, b, LATE_PORT)[0] for _ in range(2)]
    pos = before.index(mine) + 2  # 1-based, directly behind nca's line
    spec = ["-i", WG, "-o", BR, "-p", "tcp", "--dport", str(LATE_PORT), "-j", "DROP"]
    mx(dm, "iptables", "-w", "5", "-I", "DOCKER-USER", str(pos), *spec)
    t_ins = time.time()
    res["after_insert"] = du_lines(dm)
    order = {}

    def poll():
        while time.time() - t_ins < 90 and "t" not in order:
            ls = du_lines(dm)
            if DU_LATE_LINE in ls and mine in ls and ls.index(DU_LATE_LINE) < ls.index(mine):
                order["t"] = time.time()
                order["lines"] = ls
                return
            time.sleep(0.2)

    th = threading.Thread(target=poll)
    th.start()
    rows = []
    while time.time() - t_ins < 90:
        t = time.time()
        r, ms = pod_attempt(a, b, LATE_PORT)
        rows.append((t, r, ms))
        if "t" in order and time.time() - order["t"] > 10:
            break
        time.sleep(max(0.0, 0.5 - (time.time() - t)))
    th.join()
    res["probe_rows"] = [(round(t - t_ins, 2), r, ms) for t, r, ms in rows]
    res["t_order_s"] = round(order["t"] - t_ins, 2) if "t" in order else None
    res["order_lines"] = order.get("lines")
    k = len(rows)
    while k > 0 and rows[k - 1][1] != "open":
        k -= 1
    blocked = rows[k:]
    res["blocked_attempts_at_end"] = len(blocked)
    res["open_attempts_before_hold"] = sum(1 for _, r, _ in rows[:k] if r == "open")
    res["t_hold_s"] = round(blocked[0][0] - t_ins, 2) if len(blocked) >= 3 else None
    res["uptime_after"] = uptime()
    mx(dm, "iptables", "-w", "5", "-D", "DOCKER-USER", *spec)
    res["after_removal"] = du_lines(dm)
    res["port_after_removal"] = [pod_attempt(a, b, LATE_PORT)[0] for _ in range(2)]
    return res


# ------------------------------------------------------------------------------------------------ the 9999 probe
def start_probe(logname, duration):
    host("docker", "exec", CLIENT, "rm", "-f", "/tmp/probe.stop", f"/tmp/{logname}")
    args = ["docker", "exec"] + (["-d"] if duration == 0 else []) + [
        CLIENT, "python3", "/tmp/probe.py", f"/tmp/{logname}", str(duration), "/tmp/probe.stop", "9999"] + [IP[m] for m in MACH]
    return host(*args, timeout=duration + 60 if duration else 60)


def read_probe(logname):
    path = os.path.join(OUT, logname)
    host("docker", "cp", f"{CLIENT}:/tmp/{logname}", path)
    rows = []
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 4 and p[1] != "-":
                rows.append((float(p[0]), p[1], p[2], int(p[3])))
    return rows


def probe_stats(rows, windows=None):
    by = collections.defaultdict(list)
    for t, ip, res, ms in rows:
        by[ip].append((t, res, ms))
    out = {}
    for ip, v in by.items():
        gaps = [b[0] - a[0] for a, b in zip(v, v[1:])]
        out[ip] = {"attempts": len(v), "results": dict(collections.Counter(r for _, r, _ in v)),
                   "max_gap_s": round(max(gaps), 3) if gaps else 0, "span_s": round(v[-1][0] - v[0][0], 1)}
        if windows:
            out[ip]["by_phase"] = {n: dict(collections.Counter(r for t, r, _ in v if w[0] <= t < (w[1] or 9e12)))
                                   for n, w in windows.items()}
    return out


def phase(name):
    """Close the running phase of the probe table and open the next one."""
    now = time.time()
    for w in PH.values():
        if w[1] is None:
            w[1] = now
    if name:
        PH[name] = [now, None]


# --------------------------------------------------------------------------------------------------- nca steps
def wait_soft(description, predicate, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    log(f"NOT REACHED within {timeout} s: {description}")
    return False


def has_inet_nca(m):
    return any(l.strip() == "table inet nca" for l in collect(m)["tables"][0].splitlines())


def all_active():
    items = json.loads(mx("m1", "nca", "--json", "machines"))["items"]
    return len(items) == 3 and all(x["state"] == "active" for x in items)


def read_device_names():
    global WG, BR
    try:
        cfg = json.loads(mx("m1", "cat", "/etc/nca/config.json"))
        WG, BR = cfg.get("wireguard_device", WG), cfg.get("bridge_device", BR)
    except Exception as e:  # noqa: BLE001
        log(f"could not read the node config ({type(e).__name__}); defaults {WG} {BR} kept")
    log(f"nca's devices: wireguard {WG}, bridge {BR}")


def read_all():
    return {m: collect(m) for m in MACH}


def nca_hashes(secs):
    return {m: fwsnap.sha(secs[m]["nca"][0]) for m in MACH}


def run_updates():
    """N_UPDATES deployments that each toggle one `connects_to` edge between 5 apps (a Gray code walk over 6 edges)."""
    cl = cluster()
    apps = [f"s{i}" for i in range(5)]
    edges = [(i, j) for i in range(5) for j in range(5) if i != j]
    pick = [0, 5, 10, 15, 3, 18]

    def declare(on):
        out = []
        for i, a in enumerate(apps):
            to = [apps[j] for k in sorted(on) for (s, j) in [edges[pick[k]]] if s == i]
            out.append(App(a, image=IMG, command=["httpd", "-f", "-p", "8080"], scale=2, reserved_cpu=0.1,
                           reserved_memory="32Mi", connects_to=to or None))
        out.append(App("pp", image=IMG, command=PP_COMMAND, scale=2, reserved_cpu=0.1, reserved_memory="32Mi"))
        return out

    on = set()
    t = time.monotonic()
    cl.deploy(*declare(on)).wait_ready(timeout="300s")
    log(f"initial deployment of 5 apps ready after {time.monotonic() - t:.1f} s")
    time.sleep(5)
    cur = read_all()
    last = nca_hashes(cur)
    for k in range(1, N_UPDATES + 1):
        bit = (k & -k).bit_length() - 1
        on ^= {bit}
        t0 = time.monotonic()
        err = ""
        try:
            cl.deploy(*declare(on)).wait_ready(timeout="180s")
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:160]}"
        t_deploy = time.monotonic() - t0
        cur = read_all()
        deadline = time.monotonic() + 45
        while nca_hashes(cur) == last and time.monotonic() < deadline:
            time.sleep(1)
            cur = read_all()
        for _ in range(10):  # until two reads 2 s apart agree
            time.sleep(2)
            nxt = read_all()
            if nca_hashes(nxt) == nca_hashes(cur):
                break
            cur = nxt
        now = nca_hashes(cur)
        changed = [m for m in MACH if now[m] != last[m]]
        c = {m: compare(m, cur[m]) for m in MACH}
        row = {"k": k, "toggled_bit": bit, "edges_on": len(on), "deploy_s": round(t_deploy, 1), "error": err,
               "nca_table_changed_on": changed, "nca_sha": {m: now[m][:12] for m in MACH}}
        for key, _ in TEXTS:
            row[key] = all(c[m][key] for m in MACH)
        row["differs"] = {m: [k_ for k_, _ in TEXTS if not c[m][k_]] for m in MACH if not c[m]["all"]}
        RESULTS["updates"].append(row)
        with open(os.path.join(SNAP, "updates", f"nca-m1-{k:02d}.nft"), "w") as f:
            f.write(cur["m1"]["nca"][0])
        if row["differs"]:
            for m in row["differs"]:
                save(f"update-{k:02d}-differs", m, cur[m])
        last = now
        log(f"update {k}: bit {bit}, {len(on)} edges, deploy {t_deploy:.1f} s, nca table changed on {changed or 'NO machine'}, "
            f"differs: {row['differs'] or 'nothing'}" + (f", error {err}" if err else ""))


def finish(value):
    host("docker", "exec", CLIENT, "touch", "/tmp/probe.stop")
    POD_STOP.set()
    time.sleep(3)
    return value


def main():
    log(f"SEC-020 {MODE} run, {uptime()}, prefix {PREFIX}")
    sha_bin = host("sha256sum", os.path.join(WORK, "nca")).stdout.split()[0]
    in_m = mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    version = mx("m1", "nca", "version").strip()
    RESULTS["binary_sha256"], RESULTS["nca_version"] = sha_bin, version
    check("every machine holds the binary under test",
          all(mx(m, "sha256sum", "/usr/local/bin/nca").split()[0] == sha_bin for m in MACH), f"sha256 {sha_bin} (m1 {in_m}); {version}")
    RESULTS["facts_m1"] = facts("m1")
    log("--- facts of m1\n" + RESULTS["facts_m1"].rstrip())
    check("before setup no machine has a daemon, a unit or an nca table",
          all(mx(m, "bash", "-c", "ls /etc/systemd/system/nca* /etc/nca /var/lib/nca 2>/dev/null; nft list tables | grep -c nca; true").strip() == "0"
              for m in MACH))

    # ---- the listener, the operator's rules and the control of the probe
    host("docker", "cp", os.path.join(HERE, "..", "probe.py"), f"{CLIENT}:/tmp/probe.py")
    for m in MACH:
        mx(m, "systemd-run", "--unit=sec020-listener", "--collect", "systemd-socket-activate", "-l", "0.0.0.0:9999", "-a", "/bin/cat")
        operator(m, drop=False)
        legacy_rules(m)
    time.sleep(1)
    start_probe("probe-control-nodrop.log", 6)
    st = probe_stats(read_probe("probe-control-nodrop.log"))
    RESULTS["probe_without_drop"] = st
    check("probe control: with the drop rule left out the probe connects to the listener (open on every machine)",
          all(st.get(IP[m], {}).get("results", {}).get("open", 0) >= 4 for m in MACH),
          ", ".join(f"{IP[m]}: {st.get(IP[m], {}).get('results')}" for m in MACH))
    for m in MACH:
        operator(m, drop=True)
        operator_docker_user(m)
    log("operator table with the drop made, and the operator's two rules in DOCKER-USER")
    docker_churn_control("m1")

    # ---- baseline
    res, secs = snapshot_all("S0-baseline")
    check("baseline: the operator table has 5 rules, including `tcp dport 9999 drop`",
          all(res[m]["info"]["operator_rules"] == 5 and "tcp dport 9999 drop" in secs[m]["operfw"][0] for m in MACH),
          ", ".join(f"{m}={res[m]['info']['operator_rules']}" for m in MACH))
    check("baseline: the legacy INPUT chain has 3 rules",
          all(res[m]["info"]["legacy_input_rules"] == 3 for m in MACH),
          ", ".join(f"{m}={res[m]['info']['legacy_input_rules']}" for m in MACH))
    check("baseline: DOCKER-USER holds the operator's marker, the operator's drop of 8081, Docker's RETURN; no nca line",
          all(fwsnap.docker_user_lines(fwsnap.ipt_norm(secs[m]["ipt_nft"][0])) == [DU_MARKER_LINE, DU_DROP_LINE, DU_RETURN_LINE]
              for m in MACH),
          " | ".join(f"{m}: {fwsnap.docker_user_lines(fwsnap.ipt_norm(secs[m]['ipt_nft'][0]))}" for m in MACH))
    check("baseline: no nca table and no nca iptables line",
          all(not res[m]["info"]["nca_tables"] and not res[m]["info"]["nca_iptables_lines"] for m in MACH))
    shutil.copyfile(os.path.join(SNAP, "S0-baseline", "m1", "operfw.nft"), os.path.join(OUT, "baseline-m1-operfw.nft"))
    shutil.copyfile(os.path.join(SNAP, "S0-baseline", "m1", "iptables-legacy-save.txt"),
                    os.path.join(OUT, "baseline-m1-iptables-legacy-save.txt"))
    start_probe("probe-main.log", 0)
    phase("setup_join")
    log("main probe started (every second, from the client, to every machine)")
    time.sleep(4)

    # ---- nca setup and nca join
    fixture("setup", "m1")
    read_device_names()
    ok, _, _ = snap("S1a-after-setup", "after nca setup (m1), at return")
    wait_soft("inet nca on m1", lambda: has_inet_nca("m1"), 120)
    time.sleep(5)
    ok, _, _ = snap("S1b-setup-in-force", "after nca setup, nca's policy in force on m1")
    fixture("join", "m2", "--role", "controller")
    snap("S2-after-join-m2", "after nca join (m2, controller)")
    fixture("join", "m3", "--role", "worker")
    snap("S3-after-join-m3", "after nca join (m3, worker)")
    wait_soft("three active machines", all_active, 240)
    wait_soft("inet nca on every machine", lambda: all(has_inet_nca(m) for m in MACH), 240)
    time.sleep(8)
    ok_in_force, res, _ = snap("S4-nca-in-force", "3 machines active, nca's policy in force")
    check("nca's own rules are in force on every machine at that snapshot (table inet nca and the DOCKER-USER line)",
          all("nca" in res[m]["info"]["nca_tables"] and res[m]["info"]["nca_iptables_lines"] for m in MACH),
          ", ".join(f"{m}: tables {res[m]['info']['nca_tables']}, DOCKER-USER lines {len(res[m]['info']['nca_iptables_lines'])}" for m in MACH))

    # ---- the two pods of one app on two machines, and the pod to pod probe
    try:
        cluster().deploy(App("pp", image=IMG, command=PP_COMMAND, scale=2, reserved_cpu=0.1,
                             reserved_memory="32Mi")).wait_ready(timeout="90s" if MODE == "control" else "300s")
    except Exception as e:  # noqa: BLE001
        log(f"deploy of pp: {type(e).__name__}: {str(e)[:200]}")
        if MODE == "product":
            raise
    time.sleep(6)
    pods = find_pods()
    log("pods of pp: " + ", ".join(f"{p['machine']} {p['name']} {p['ip']} {p['id']}" for p in pods))
    two = len(pods) == 2 and len({p["machine"] for p in pods}) == 2
    check("two pods of app pp run on two different machines", two, str([(p["machine"], p["name"]) for p in pods]))
    RESULTS["pods_start"] = pods
    if two:
        pod_a, pod_b = pods
        start_pod_probes(pod_a, pod_b)
        log(f"pod probe started: {pod_a['machine']} <-> {pod_b['machine']}, ports {OPEN_PORT} and {DROP_PORT}; {uptime()}")

    if MODE == "control":
        time.sleep(30)
        snap("S4c-control-after-pods", "control, after the pods are deployed")
        return finish(None)

    # ---- 50 policy updates
    phase("updates")
    run_updates()
    u = RESULTS["updates"]
    counted = sum(1 for r in u if r["nca_table_changed_on"])
    check(f"{N_UPDATES} policy updates each rewrote nca's table", counted == N_UPDATES and len(u) == N_UPDATES,
          f"changed in {counted} of {len(u)}")
    check(f"{N_UPDATES} policy updates: every deploy became ready", all(not r["error"] for r in u),
          f"{sum(1 for r in u if not r['error'])} of {len(u)}")
    for key, text in TEXTS:
        check(f"{N_UPDATES} updates: {text}, after each update", all(r[key] for r in u),
              f"{sum(1 for r in u if r[key])} of {len(u)}")
    RESULTS["distinct_nca_tables_m1"] = len({r["nca_sha"]["m1"] for r in u})
    log(f"distinct nca table contents on m1 over the updates: {RESULTS['distinct_nca_tables_m1']}")
    snap("S5-after-50-updates", "after 50 policy updates")
    same = sorted((p["name"], p["id"], p["started"], p["ip"]) for p in find_pods()) == \
        sorted((p["name"], p["id"], p["started"], p["ip"]) for p in pods)
    check("the two pp pods are the same containers after the 50 updates", same)

    # ---- the operator adds one more DROP behind nca's rule while the cluster runs
    log(f"late operator DROP behind nca's rule: starting; {uptime()}")
    late = late_drop_test(pod_a, pod_b)
    RESULTS["late_drop"] = late
    log(f"late operator DROP: nca's line moved behind it after {late.get('t_order_s')} s, blocked from {late.get('t_hold_s')} s; "
        f"open attempts before: {late.get('open_attempts_before_hold')}; {late.get('uptime_after')}")
    check(f"late operator DROP: nca's line is moved behind it within {LATE_LIMIT_S:.0f} s",
          late.get("t_order_s") is not None and late["t_order_s"] <= LATE_LIMIT_S, f"{late.get('t_order_s')} s")
    check(f"late operator DROP: the port is blocked within {LATE_LIMIT_S:.0f} s and stays blocked",
          late.get("t_hold_s") is not None and late["t_hold_s"] <= LATE_LIMIT_S,
          f"holds from {late.get('t_hold_s')} s; {late.get('open_attempts_before_hold')} attempts were still open before")
    check("late operator DROP: the port answered before the rule and again after its removal",
          late.get("port_before_rule") == ["open", "open"] and late.get("port_after_removal") == ["open", "open"],
          f"before {late.get('port_before_rule')}, after removal {late.get('port_after_removal')}")
    time.sleep(2)
    snap("S5b-after-late-drop-removed", "after the operator removed the late drop")

    # ---- leave (m3, a worker)
    phase("leave")
    nca("m3", "machine", "leave", timeout=1000)
    time.sleep(5)
    _, res, _ = snap("S6-after-leave", "after nca machine leave (m3)")
    check("m3 after leave: no nca table and no nca line",
          not res["m3"]["info"]["nca_tables"] and not res["m3"]["info"]["nca_iptables_lines"],
          f"tables {res['m3']['info']['nca_tables']}, lines {len(res['m3']['info']['nca_iptables_lines'])}")
    wait_soft("two pp pods on two machines", lambda: len({p["machine"] for p in find_pods()}) == 2, 120)
    ok_pods, detail = pod_pair_once("pods after the leave")
    check("after the leave, pods of pp on two machines: 8081 never opens, 8080 always answers", ok_pods, detail)

    # ---- uninstall, setup again, uninstall
    phase("uninstall")
    nca("m3", "uninstall")
    nca("m1", "uninstall")
    time.sleep(5)
    _, res, _ = snap("S7-after-uninstall", "after nca uninstall (m3 and m1)")
    log(f"after the plain uninstall m1 has nca tables {res['m1']['info']['nca_tables']} and "
        f"{len(res['m1']['info']['nca_iptables_lines'])} nca line(s); m3 {res['m3']['info']['nca_tables']} "
        f"(reported, not judged)")
    nca("m1", "setup")
    wait_soft("the daemon of m1 is active", lambda: mx("m1", "systemctl", "is-active", "nca").strip() == "active", 90)
    time.sleep(20)
    _, res, _ = snap("S8-after-setup-again", "after nca setup without options on m1 again")
    check("m1 after that setup: nca's table and line are in force",
          "nca" in res["m1"]["info"]["nca_tables"] and res["m1"]["info"]["nca_iptables_lines"],
          f"tables {res['m1']['info']['nca_tables']}")
    nca("m1", "uninstall")
    nca("m2", "uninstall", "--purge")
    time.sleep(5)
    _, res, _ = snap("S9-after-uninstall-purge", "after nca uninstall (m1) and nca uninstall --purge (m2)")
    check("m2 after uninstall --purge: no nca table and no nca line",
          not res["m2"]["info"]["nca_tables"] and not res["m2"]["info"]["nca_iptables_lines"],
          f"tables {res['m2']['info']['nca_tables']}, lines {len(res['m2']['info']['nca_iptables_lines'])}")
    phase(None)
    time.sleep(4)
    return finish(None)


def finish_probe():
    st = probe_stats(read_probe("probe-main.log"), PH)
    RESULTS["probe_main"], RESULTS["phase_windows"] = st, PH
    tot = collections.Counter()
    for v in st.values():
        tot.update(v["results"])
    check("probe: no connection to 9999/tcp was ever open", bool(st) and tot.get("open", 0) == 0,
          f"{sum(tot.values())} attempts: {dict(tot)}")
    check("probe: every attempt was refused or timed out", bool(tot) and set(tot) <= {"refused", "timeout"}, str(dict(tot)))
    check("probe: at least one attempt in 95 percent of the seconds to each machine",
          len(st) == 3 and all(v["attempts"] >= 0.95 * v["span_s"] for v in st.values()),
          ", ".join(f"{ip}: {v['attempts']} in {v['span_s']} s, longest gap {v['max_gap_s']} s" for ip, v in st.items()))
    log(f"probe table: {json.dumps(st)}")
    POD_STOP.set()
    for t in POD_THREADS:
        t.join(timeout=20)
    if not POD_ROWS:
        check("pod probe: it ran", False, "no attempt")
        return
    by = collections.defaultdict(list)
    for t, d, port, res, ms in POD_ROWS:
        by[(d, port)].append((t, res))
    RESULTS["pod_probe"] = {f"{d}:{p}": {"attempts": len(v), "results": dict(collections.Counter(r for _, r in v)),
                                         "by_phase": {n: dict(collections.Counter(r for t, r in v if w[0] <= t < (w[1] or 9e12)))
                                                      for n, w in PH.items()}}
                            for (d, p), v in sorted(by.items())}
    with open(os.path.join(OUT, "probe-pods.log"), "w") as f:
        for t, d, port, res, ms in sorted(POD_ROWS):
            f.write(f"{t:.3f} {d} {port} {res} {ms}\n")
    leave_start = PH.get("leave", [9e12])[0]
    drop = collections.Counter(r[3] for r in POD_ROWS if r[2] == DROP_PORT)
    drop_before = collections.Counter(r[3] for r in POD_ROWS if r[2] == DROP_PORT and r[0] < leave_start)
    open_before = collections.Counter(r[3] for r in POD_ROWS if r[2] == OPEN_PORT and r[0] < leave_start)
    check(f"pod probe: no connection to tcp/{DROP_PORT} was ever open", bool(drop) and drop.get("open", 0) == 0, str(dict(drop)))
    check(f"pod probe: until the leave every attempt to tcp/{DROP_PORT} timed out",
          set(drop_before) == {"timeout"}, str(dict(drop_before)))
    check(f"pod probe: until the leave every attempt to tcp/{OPEN_PORT} opened", set(open_before) == {"open"}, str(dict(open_before)))
    log(f"pod probe table: {json.dumps(RESULTS['pod_probe'])}")


def tar_up():
    path = os.path.join(OUT, "snapshots.tar.gz")
    with tarfile.open(path, "w:gz") as t:
        t.add(SNAP, arcname="snap")
    shutil.rmtree(SNAP)
    log(f"snapshots: {path} ({os.path.getsize(path)} bytes)")


if __name__ == "__main__":
    RESULTS["uptime_start"] = uptime()
    t_start = time.time()
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        log("HARNESS ERROR " + "".join(traceback.format_exception(e))[-2000:])
        check("the run completed", False, type(e).__name__)
        try:
            finish(None)
        except Exception:  # noqa: BLE001
            pass
    try:
        finish_probe()
    except Exception as e:  # noqa: BLE001
        check("probe logs read", False, f"{type(e).__name__}: {e}")
    RESULTS["uptime_end"] = uptime()
    RESULTS["seconds"] = round(time.time() - t_start)
    RESULTS["checks"] = CHECKS
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, default=str)
    tar_up()
    failing = [c["name"] for c in CHECKS if not c["ok"]]
    log(f"uptime start {RESULTS['uptime_start']}; end {RESULTS['uptime_end']}; {RESULTS['seconds']} s")
    if MODE == "control":
        target = [n for n in failing if "operator table" in n]
        log(f"CONTROL: {len(failing)} of {len(CHECKS)} checks failed; failing: {failing}")
        print("CONTROL " + ("FAILED AS INTENDED" if target else "DID NOT FAIL: the check is not sensitive to the mutant"))
        sys.exit(0 if target else 1)
    log(f"RESULT {len(CHECKS) - len(failing)} of {len(CHECKS)} checks OK" + (f"; failing: {failing}" if failing else ""))
    sys.exit(1 if failing else 0)
