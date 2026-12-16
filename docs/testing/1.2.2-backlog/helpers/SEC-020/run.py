#!/usr/bin/env python3
"""SEC-020 on a live cluster: nca leaves the host's foreign firewall rules alone.

Usage: run.py OUT_DIR product|control      (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE and NCA_BIN set)

Run on the WSL host against machine containers made by `live prepare` for 3 machines (m1, m2, m3), each with
its own network namespace, so every rule below lives inside a machine and never on the WSL host. `<prefix>-client`
(its own address, `<subnet>.30`, no nca) is "another machine": it makes the connection attempts.

On each machine, before nca is installed:
  * a listener on 0.0.0.0:9999/tcp (a transient systemd unit, systemd-socket-activate);
  * the operator's nftables table `inet operfw` with 5 rules (input: established accept, lo accept,
    `tcp dport 9999 drop`, `udp dport 1900 drop`; output: `ip daddr 192.0.2.99 drop`);
  * 3 rules in the INPUT chain of the legacy firewall (`iptables-legacy`).
First the table is made with the 9999 drop left out and the probe must connect (control of the probe); then the
table with the drop. A Docker control on m1 shows which iptables lines a container and a network add and that
they are gone afterwards. Then the baseline snapshot of every machine, and the probe (every second to every machine
until the end). Snapshots (see fwsnap.py) follow: install, init or join (right after the command, and when nca's
tables are in force), after 50 policy updates, after `nca machine leave` (m3), after uninstall (m1 and m3 plain, m2
with --purge). All are compared with the baseline; the checks are printed as `CHECK name: OK|FAIL (detail)`.

Mode control: the same run with a daemon that flushes the whole ruleset before applying its policy; it stops
after the first snapshot that fails. The admin key and the join tokens are held in memory or in the 0600 key file
of the fixture and never printed or written to the output.
"""
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import fwsnap  # noqa: E402
import live  # noqa: E402

CLONE = os.environ.get("LIVE_CLONE", "f4")
sys.path.insert(0, os.path.expanduser(f"~/nca123/{CLONE}/sdk/python/src"))
from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MODE = sys.argv[2]
assert MODE in ("product", "control")
NCA_BIN = os.path.expanduser(os.environ["NCA_BIN"])
SNAP = os.path.join(OUT, "snap")
os.makedirs(SNAP, exist_ok=True)

MACH = ["m1", "m2", "m3"]
IP = {m: live.ip_of(m) for m in MACH}
CLIENT = f"{live.PREFIX}-client"
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
WG, BR = "nca-wg", "nca0"  # the node config defaults (daemon/src/lib.rs:384-386); read back after the install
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

# Operator rules in Docker's DOCKER-USER chain, made before the baseline (second attempt). On Docker up to 27 the chain
# ends with Docker's own `-j RETURN`; the operator's rules are inserted at positions 1 and 2, in front of it.
#  * a marker rule: matches everything, no target (it only counts), so it changes no verdict;
#  * a DROP of one TCP port of the pods (8081) for traffic from nca-wg to nca0.
# The pods of app `pp` listen on 8080 (open), 8081 (the dropped port) and 8082 (the port of the late drop).
DU_MARKER = ["-m", "comment", "--comment", "sec020-operator-marker"]
OPEN_PORT, DROP_PORT, LATE_PORT = 8080, 8081, 8082
DU_DROP = ["-i", "nca-wg", "-o", "nca0", "-p", "tcp", "--dport", str(DROP_PORT), "-j", "DROP"]
DU_MARKER_LINE = "-A DOCKER-USER -m comment --comment sec020-operator-marker"
DU_DROP_LINE = f"-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport {DROP_PORT} -j DROP"
DU_LATE_LINE = f"-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport {LATE_PORT} -j DROP"
DU_RETURN_LINE = "-A DOCKER-USER -j RETURN"
PP_COMMAND = ["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && (httpd -f -p 8082 -h /www & httpd -f -p 8081 -h /www "
                          "& exec httpd -f -p 8080 -h /www)"]
LATE_LIMIT_S = 20.0  # "about 15 seconds" (docs/api/v3.md, Listening ports): the check allows 20 s, the number is reported

LOGF = open(os.path.join(OUT, "run.log"), "w")
CHECKS = []
RESULTS = {"mode": MODE, "phases": {}, "updates": []}
BASE = {}
PH = {}  # phase name -> [start, end] unix seconds, for the probe table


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
        raise RuntimeError(f"{' '.join(cmd[:4])}: exit {r.returncode}: {r.stderr.strip()[:300]}")
    return r


def mx(m, *cmd, **kw):
    return live.mx(m, *cmd, **kw)


def sh(m, script, **kw):
    return live.mx(m, "bash", "-c", script, **kw)


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


# ---------------------------------------------------------------------------------------------------- snapshots
def collect(m):
    return fwsnap.parse(mx(m, "bash", "-s", input=fwsnap.COLLECT, timeout=120))


def save(phase, m, sec):
    d = os.path.join(SNAP, phase, m)
    os.makedirs(d, exist_ok=True)
    names = {"operfw": "operfw.nft", "ipt_legacy": "iptables-legacy-save.txt", "ipt_nft": "iptables-nft-save.txt",
             "ruleset": "ruleset.nft", "tables": "tables.txt", "nca": "nca.nft", "nca_boot": "nca_boot.nft",
             "nca_overlay_auth": "nca_overlay_auth.nft", "listener": "listener.txt"}
    for k, fn in names.items():
        text, rc = sec[k]
        with open(os.path.join(d, fn), "w") as f:
            f.write(text)
    tables = fwsnap.structure(sec["ruleset"][0])
    with open(os.path.join(d, "structure.txt"), "w") as f:
        f.write(fwsnap.structure_text(tables))
    with open(os.path.join(d, "evaluation-order.txt"), "w") as f:
        f.write(fwsnap.evaluation_order(tables))


def order_without_nca(sec):
    text = fwsnap.evaluation_order(fwsnap.structure(sec["ruleset"][0]))
    return "".join(l + "\n" for l in text.splitlines() if not l.endswith(" nca"))


def compare(m, sec):
    """The comparison of one machine's snapshot with its baseline, as booleans and the lines that differ."""
    b = BASE[m]
    d = fwsnap.docker_compare(fwsnap.ipt_norm(b["ipt_nft"][0]), fwsnap.ipt_norm(sec["ipt_nft"][0]), WG, BR)
    unexplained = [l for l, k in d["added"] if k == "UNEXPLAINED"]
    du = fwsnap.docker_user_check(fwsnap.ipt_norm(b["ipt_nft"][0]), fwsnap.ipt_norm(sec["ipt_nft"][0]), WG, BR)
    r = {
        "operator_table": sec["operfw"] == b["operfw"],
        "legacy_iptables": fwsnap.ipt_norm(sec["ipt_legacy"][0]) == fwsnap.ipt_norm(b["ipt_legacy"][0]),
        "docker_chains": d["stable_equal"] and d["baseline_kept"] and not unexplained and not d["removed"],
        "docker_user": du["ok"],
        "ruleset_tables_chains": fwsnap.structure_text(fwsnap.structure(sec["ruleset"][0]), False)
        == fwsnap.structure_text(fwsnap.structure(b["ruleset"][0]), False),
        "hook_order": order_without_nca(sec) == order_without_nca(b),
        "listener": ":9999" in sec["listener"][0],
    }
    r["all"] = all(r.values())
    r["info"] = {
        "nca_tables": [n for n in ("nca", "nca_boot", "nca_overlay_auth") if sec[n][1] == 0],
        "nca_iptables_lines": d["nca_lines"],
        "docker_added_churn": sum(1 for _, k in d["added"] if k == "churn"),
        "docker_added_unexplained": unexplained,
        "docker_removed": d["removed"],
        "docker_user": du,
        "operator_rules": fwsnap.count_rules(sec["operfw"][0]),
        "legacy_input_rules": sum(1 for l in sec["ipt_legacy"][0].splitlines() if l.startswith("-A INPUT ")),
    }
    return r


def snapshot_all(phase, label=None):
    """Take, save and compare the snapshot of every machine. Returns {m: comparison}."""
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
        log(f"snapshot {phase} {m}: nca tables {r['info']['nca_tables']}, nca iptables lines "
            f"{len(r['info']['nca_iptables_lines'])}, docker churn lines {r['info']['docker_added_churn']}, "
            f"DOCKER-USER {len(r['info']['docker_user']['lines'])} lines, nca's at index {r['info']['docker_user']['nca_index']}, "
            f"differs: {bad or 'nothing'}")
    return res, secs


def judge(phase, res, what):
    for key, text in [("operator_table", "operator table `nft list table inet operfw` byte-identical"),
                      ("legacy_iptables", "iptables-legacy-save byte-identical"),
                      ("docker_chains", "container runtime's chains unchanged (less Docker's own churn)"),
                      ("docker_user", "DOCKER-USER: the operator's lines unchanged and in the same order, nca's line after them"),
                      ("ruleset_tables_chains", "tables, chains, hooks and priorities of the others unchanged"),
                      ("hook_order", "evaluation order of the others unchanged"),
                      ("listener", "the 9999 listener is up")]:
        ok = all(res[m][key] for m in MACH)
        check(f"{what}: {text}", ok, ", ".join(f"{m}={'same' if res[m][key] else 'DIFFERENT'}" for m in MACH))
    return all(res[m]["all"] for m in MACH)


# ---------------------------------------------------------------------------------------------- the machines
def operator(m, drop):
    rule = "\t\ttcp dport 9999 drop\n" if drop else ""
    mx(m, "nft", "-f", "-", input=OPERATOR % rule)


def legacy_rules(m):
    mx(m, "iptables-legacy", "-F", "INPUT")
    for r in LEGACY_RULES:
        mx(m, "iptables-legacy", *r)


def facts(m):
    return sh(m, "uname -r; update-alternatives --query iptables | grep -E '^(Value|Status)'; "
                 "iptables --version; iptables-legacy --version; iptables-nft --version; nft --version; "
                 "docker version --format 'docker {{.Server.Version}}'; "
                 "echo legacy-chains-docker: $(iptables-legacy-save | grep -c '^:DOCKER'); "
                 "echo nft-variant-chains-docker: $(iptables-nft-save 2>/dev/null | grep -c '^:DOCKER'); "
                 "ls -l /usr/sbin/iptables /etc/alternatives/iptables | awk '{print $9, $10, $11}'")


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
    for name, now in (("running", b), ("stopped", b2), ("removed", c)):
        d = fwsnap.docker_compare(a, now, WG, BR)
        out[name] = {"added": d["added"], "removed": d["removed"], "same_text": a == now}
    with open(os.path.join(OUT, "docker-churn-control.txt"), "w") as f:
        for name, now in (("running", b), ("stopped", b2), ("removed", c)):
            f.write(f"== lines added or removed against the text before any container ({name})\n")
            for l, k in out[name]["added"]:
                f.write(f"+ [{k}] {l}\n")
            for l in out[name]["removed"]:
                f.write(f"- {l}\n")
    check("docker control: every iptables line a running container and network add matches the churn pattern",
          out["running"]["added"] and all(k == "churn" for _, k in out["running"]["added"]),
          f"{len(out['running']['added'])} lines added, {sum(1 for _, k in out['running']['added'] if k != 'churn')} not matched")
    check("docker control: stopping them leaves only churn lines, none of the first text missing",
          all(k == "churn" for _, k in out["stopped"]["added"]) and not out["stopped"]["removed"],
          f"{len(out['stopped']['added'])} lines left after stop")
    check("docker control: after removing container and network the text is the first one, byte for byte",
          out["removed"]["same_text"], "")
    RESULTS["docker_churn_control"] = {k: {"added": len(v["added"]), "removed": len(v["removed"]), "same_text": v["same_text"]}
                                       for k, v in out.items()}


def operator_docker_user(m):
    """The operator's two rules in DOCKER-USER, in front of Docker's own RETURN (positions 1 and 2)."""
    mx(m, "iptables", "-w", "5", "-I", "DOCKER-USER", "1", *DU_MARKER)
    mx(m, "iptables", "-w", "5", "-I", "DOCKER-USER", "2", *DU_DROP)


def du_lines(m):
    """The rule lines of DOCKER-USER on machine m, in order (`iptables -S`, the nf_tables variant Docker uses)."""
    return [l.rstrip() for l in mx(m, "iptables", "-w", "5", "-S", "DOCKER-USER").splitlines() if l.startswith("-A ")]


# ------------------------------------------------------------------------- pod to pod probe (two pods of one app)
POD_ROWS, POD_LOCK, POD_STOP, POD_THREADS = [], threading.Lock(), threading.Event(), []


def find_pods():
    """The pods of app `pp`: [{machine, name, ip, id, started}] from every machine's inner Docker."""
    out = []
    for m in MACH:
        for n in mx(m, "docker", "ps", "--filter", "name=nca-pp-", "--format", "{{.Names}}").split():
            f = mx(m, "docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}} {{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", n).split()
            out.append({"machine": m, "name": n, "id": f[0][:12], "started": f[1], "ip": f[2]})
    return out


def pod_attempt(src, dst, port):
    """One connection from pod `src` to port `port` of pod `dst` (busybox wget, 1 s): open, refused, timeout or error."""
    t0 = time.monotonic()
    try:
        r = subprocess.run(["docker", "exec", live.container(src["machine"]), "docker", "exec", src["name"], "wget", "-q",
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
    """Both directions, ports OPEN_PORT and DROP_PORT, one attempt a second each, until POD_STOP."""
    for src, dst in ((a, b), (b, a)):
        for port in (OPEN_PORT, DROP_PORT):
            t = threading.Thread(target=pod_probe_loop, args=(src, dst, port), daemon=True)
            t.start()
            POD_THREADS.append(t)


def pod_stats(windows):
    """Per direction and port, and per phase: counts of results."""
    by = collections.defaultdict(list)
    for t, d, port, res, ms in POD_ROWS:
        by[(d, port)].append((t, res))
    out = {}
    for (d, port), v in sorted(by.items()):
        out[f"{d}:{port}"] = {
            "attempts": len(v), "results": dict(collections.Counter(r for _, r in v)),
            "by_phase": {n: dict(collections.Counter(r for t, r in v if w[0] <= t < (w[1] or 9e12))) for n, w in windows.items()}}
    return out


def deploy_pp():
    """The two pods of app `pp`, deployed alone first so that the scheduler places them on two machines."""
    cl = Cluster(f"https://{IP['m1']}:7400", api_key=live.api_key())
    cl.deploy(App("pp", image=IMG, command=PP_COMMAND, scale=2, reserved_cpu=0.1, reserved_memory="32Mi")).wait_ready(timeout="300s")
    return cl


def pod_pair_once(label, rounds=3):
    """A short check on freshly found pods: each direction, each port, `rounds` attempts. Returns (ok, detail)."""
    pods = find_pods()
    if len({p["machine"] for p in pods}) < 2 or len(pods) < 2:
        log(f"{label}: pods of pp: {[(p['machine'], p['name']) for p in pods]}")
        return False, f"pods on {sorted({p['machine'] for p in pods})}"
    a, b = pods[0], next(p for p in pods if p["machine"] != pods[0]["machine"])
    res = collections.Counter()
    for _ in range(rounds):
        for src, dst in ((a, b), (b, a)):
            for port in (OPEN_PORT, DROP_PORT):
                res[(port, pod_attempt(src, dst, port)[0])] += 1
    detail = ", ".join(f"{p}:{r}={n}" for (p, r), n in sorted(res.items()))
    ok = res[(DROP_PORT, "open")] == 0 and res[(OPEN_PORT, "open")] == 2 * rounds
    log(f"{label}: {a['machine']}<->{b['machine']}: {detail}")
    return ok, detail


def late_drop_test(a, b):
    """The operator adds one more DROP (tcp 8082 from nca-wg to nca0) in DOCKER-USER of the machine of pod `b`,
    directly behind nca's own line. Reports how long until nca's line stands behind it and until pod `a` can no longer
    connect to port 8082 of pod `b`."""
    dm = b["machine"]
    before = du_lines(dm)
    nca = fwsnap.nca_line(WG, BR)
    res = {"machine": dm, "before": before, "load_before": load(), "uptime_before": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    if nca not in before:
        res["error"] = "nca's line is not in DOCKER-USER"
        return res
    pre = [pod_attempt(a, b, LATE_PORT)[0] for _ in range(2)]
    res["port_before_rule"] = pre
    pos = before.index(nca) + 2  # 1-based, directly behind nca's line
    mx(dm, "iptables", "-w", "5", "-I", "DOCKER-USER", str(pos), "-i", WG, "-o", BR, "-p", "tcp", "--dport", str(LATE_PORT), "-j", "DROP")
    t_ins = time.time()
    res["after_insert"] = du_lines(dm)
    order = {}

    def poll():
        while time.time() - t_ins < 90 and "t" not in order:
            ls = du_lines(dm)
            if DU_LATE_LINE in ls and nca in ls and ls.index(DU_LATE_LINE) < ls.index(nca):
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
    # the drop holds from the first blocked attempt of the last unbroken run of blocked attempts that reaches the end
    k = len(rows)
    while k > 0 and rows[k - 1][1] != "open":
        k -= 1
    blocked = rows[k:]
    res["blocked_attempts_at_end"] = len(blocked)
    res["open_attempts_before_hold"] = sum(1 for _, r, _ in rows[:k] if r == "open")
    res["t_hold_s"] = round(blocked[0][0] - t_ins, 2) if len(blocked) >= 3 else None
    res["load_after"] = load()
    res["uptime_after"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    # the operator takes its late rule away again; nca's line stays where it is
    mx(dm, "iptables", "-w", "5", "-D", "DOCKER-USER", "-i", WG, "-o", BR, "-p", "tcp", "--dport", str(LATE_PORT), "-j", "DROP")
    res["after_removal"] = du_lines(dm)
    res["port_after_removal"] = [pod_attempt(a, b, LATE_PORT)[0] for _ in range(2)]
    return res


def start_probe(logname, duration, stopfile="/tmp/probe.stop"):
    host("docker", "exec", CLIENT, "rm", "-f", stopfile, f"/tmp/{logname}")
    args = ["docker", "exec"] + (["-d"] if duration == 0 else []) + [
        CLIENT, "python3", "/tmp/probe.py", f"/tmp/{logname}", str(duration), stopfile, "9999"] + [IP[m] for m in MACH]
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
        c = collections.Counter(r for _, r, _ in v)
        gaps = [b[0] - a[0] for a, b in zip(v, v[1:])]
        out[ip] = {"attempts": len(v), "results": dict(c), "first": v[0][0], "last": v[-1][0],
                   "max_gap_s": round(max(gaps), 3) if gaps else 0, "span_s": round(v[-1][0] - v[0][0], 1)}
        if windows:
            out[ip]["by_phase"] = {n: dict(collections.Counter(r for t, r, _ in v if w[0] <= t < (w[1] or 9e12)))
                                   for n, w in windows.items()}
    return out


# --------------------------------------------------------------------------------------------------- nca steps
def wait_socket(m):
    live.wait_until(f"socket on {m}", lambda: subprocess.run(
        ["docker", "exec", f"{live.PREFIX}-{m}", "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 90, 2)


def wait_soft(description, predicate, timeout):
    """Wait; when the condition does not come, say so and go on (the snapshot then shows what is there)."""
    try:
        live.wait_until(description, predicate, timeout, 3)
        return True
    except TimeoutError as e:
        log(f"NOT REACHED: {e}")
        return False


def read_device_names():
    """The two device names of the node config; nothing else of the file is read or kept."""
    global WG, BR
    try:
        cfg = json.loads(mx("m1", "cat", "/etc/nca/config.json"))
        WG, BR = cfg.get("wireguard_device", WG), cfg.get("bridge_device", BR)
    except Exception as e:  # noqa: BLE001
        log(f"could not read the node config ({type(e).__name__}); defaults {WG} {BR} kept")
    log(f"nca's devices: wireguard {WG}, bridge {BR}")


def join(m, peer, role):
    token = json.loads(mx(peer, "nca", "--json", "machine", "invite", "--role", role))["value"]
    mx(m, "nca", "--json", "join", "--peer", f"{IP[peer]}:7400", "--token-stdin", "--advertise", f"{IP[m]}:7400",
       input=token + "\n", timeout=300)


def nca_in_force():
    return all(any(l.strip() == "table inet nca" for l in collect(m)["tables"][0].splitlines()) for m in MACH)


def nca_hashes(secs):
    return {m: fwsnap.sha(secs[m]["nca"][0]) for m in MACH}


def read_all():
    return {m: collect(m) for m in MACH}


def run_updates():
    """N_UPDATES deployments that each toggle one `connects_to` edge between 5 apps (a Gray code walk over 6 edges)."""
    cl = Cluster(f"https://{IP['m1']}:7400", api_key=live.api_key())
    apps = [f"s{i}" for i in range(5)]
    edges = [(i, j) for i in range(5) for j in range(5) if i != j]
    pick = [0, 5, 10, 15, 3, 18]  # edges s0>s1, s1>s2, s2>s3, s3>s4, s0>s4, s4>s2

    def declare(on):
        out = []
        for i, a in enumerate(apps):
            to = [apps[j] for k in sorted(on) for (s, j) in [edges[pick[k]]] if s == i]
            out.append(App(a, image=IMG, command=["httpd", "-f", "-p", "8080"], scale=2, reserved_cpu=0.1,
                           reserved_memory="32Mi", connects_to=to or None))
        # the two pods of `pp`, unchanged in every deployment
        out.append(App("pp", image=IMG, command=PP_COMMAND, scale=2, reserved_cpu=0.1, reserved_memory="32Mi"))
        return out

    on = set()
    t = time.monotonic()
    cl.deploy(*declare(on)).wait_ready(timeout="300s")
    log(f"initial deployment of 5 apps ready after {time.monotonic() - t:.1f} s")
    time.sleep(5)
    cur = read_all()
    last = nca_hashes(cur)
    counted, unchanged = 0, 0
    for k in range(1, N_UPDATES + 1):
        bit = (k & -k).bit_length() - 1
        on ^= {bit}
        t0 = time.monotonic()
        err = ""
        try:
            cl.deploy(*declare(on)).wait_ready(timeout="180s")
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:120]}"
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
        cmp_ = {m: compare(m, cur[m]) for m in MACH}
        row = {"k": k, "toggled_bit": bit, "edges_on": len(on), "deploy_s": round(t_deploy, 1), "error": err,
               "nca_table_changed_on": changed, "nca_sha": {m: now[m][:12] for m in MACH},
               "operator_same": all(cmp_[m]["operator_table"] for m in MACH),
               "legacy_same": all(cmp_[m]["legacy_iptables"] for m in MACH),
               "docker_same": all(cmp_[m]["docker_chains"] for m in MACH),
               "docker_user_same": all(cmp_[m]["docker_user"] for m in MACH),
               "structure_same": all(cmp_[m]["ruleset_tables_chains"] and cmp_[m]["hook_order"] for m in MACH),
               "listener": all(cmp_[m]["listener"] for m in MACH)}
        RESULTS["updates"].append(row)
        with open(os.path.join(SNAP, "updates", f"nca-m1-{k:02d}.nft"), "w") as f:
            f.write(cur["m1"]["nca"][0])
        if changed:
            counted += 1
        else:
            unchanged += 1
        last = now
        log(f"update {k}: bit {bit}, {len(on)} edges, deploy {t_deploy:.1f} s, nca table changed on {changed or 'NO machine'}"
            + (f", error {err}" if err else ""))
    return counted, unchanged, cur


def main():
    log(f"SEC-020 {MODE} run, load {load()}, prefix {live.PREFIX}, binary {NCA_BIN}")
    os.makedirs(os.path.join(SNAP, "updates"), exist_ok=True)
    work = live.WORK
    binary = os.path.join(work, "nca")
    shutil.copyfile(NCA_BIN, binary)
    os.chmod(binary, 0o700)
    sha_bin = host("sha256sum", binary).stdout.split()[0]
    RESULTS["binary_sha256"] = sha_bin
    log(f"binary sha256 {sha_bin}")

    for m in MACH:
        log(f"--- facts of {m}\n" + facts(m).rstrip())
    RESULTS["facts_m1"] = facts("m1")

    # ---- the listener, the operator's rules and the control of the probe
    host("docker", "cp", os.path.join(HERE, "probe.py"), f"{CLIENT}:/tmp/probe.py")
    for m in MACH:
        mx(m, "systemd-run", "--unit=sec020-listener", "--collect", "systemd-socket-activate", "-l", "0.0.0.0:9999", "-a", "/bin/cat")
        operator(m, drop=False)
        legacy_rules(m)
    time.sleep(1)
    start_probe("probe-control-nodrop.log", 6)
    rows = read_probe("probe-control-nodrop.log")
    st = probe_stats(rows)
    RESULTS["probe_without_drop"] = st
    check("probe control: with the drop rule left out the probe connects to the listener (open on every machine)",
          all(st.get(IP[m], {}).get("results", {}).get("open", 0) >= 4 for m in MACH),
          ", ".join(f"{IP[m]}: {st.get(IP[m], {}).get('results')}" for m in MACH))
    for m in MACH:
        operator(m, drop=True)
        operator_docker_user(m)
    log(f"operator table with the drop made, and the operator's two rules in DOCKER-USER; load {load()}")

    docker_churn_control("m1")

    # ---- baseline
    PH["baseline"] = [time.time(), None]
    res, secs = snapshot_all("S0-baseline")
    check("baseline: the operator table has 5 rules, including `tcp dport 9999 drop`",
          all(res[m]["info"]["operator_rules"] == 5 and "tcp dport 9999 drop" in secs[m]["operfw"][0] for m in MACH),
          ", ".join(f"{m}={res[m]['info']['operator_rules']}" for m in MACH))
    check("baseline: the legacy INPUT chain has 3 rules",
          all(res[m]["info"]["legacy_input_rules"] == 3 for m in MACH),
          ", ".join(f"{m}={res[m]['info']['legacy_input_rules']}" for m in MACH))
    check("baseline: DOCKER-USER holds, in this order, the operator's marker rule, the operator's drop of tcp/8081 from "
          "nca-wg to nca0, and Docker's own RETURN; no nca line",
          all(fwsnap.docker_user_lines(fwsnap.ipt_norm(secs[m]["ipt_nft"][0])) == [DU_MARKER_LINE, DU_DROP_LINE, DU_RETURN_LINE]
              for m in MACH),
          " | ".join(f"{m}: {fwsnap.docker_user_lines(fwsnap.ipt_norm(secs[m]['ipt_nft'][0]))}" for m in MACH))
    check("baseline: no nca table and no nca iptables line before the install",
          all(not res[m]["info"]["nca_tables"] and not res[m]["info"]["nca_iptables_lines"] for m in MACH))
    with open(os.path.join(OUT, "baseline-m1-operfw.nft"), "w") as f:
        f.write(secs["m1"]["operfw"][0])
    shutil.copyfile(os.path.join(SNAP, "S0-baseline", "m1", "iptables-legacy-save.txt"), os.path.join(OUT, "baseline-m1-iptables-legacy-save.txt"))
    start_probe("probe-main.log", 0)
    PH["baseline"][1] = PH["install"] = time.time()
    PH["install"] = [PH["install"], None]
    log("main probe started (every second, from the client, to every machine)")
    time.sleep(4)

    def finish(failed):
        host("docker", "exec", CLIENT, "touch", "/tmp/probe.stop")
        POD_STOP.set()
        time.sleep(3)
        return failed

    # ---- install
    for m in MACH:
        host("docker", "cp", binary, f"{live.container(m)}:/usr/local/bin/nca")
        mx(m, "nca", "install", timeout=120)
    for m in MACH:
        wait_socket(m)
    read_device_names()
    res, _ = snapshot_all("S1-install")
    ok = judge("S1-install", res, "after install")
    PH["install"][1] = PH["init"] = time.time()
    PH["init"] = [PH["init"], None]

    # ---- init and join
    out = mx("m1", "nca", "--json", "init", "--name", live.PREFIX, "--advertise", f"{IP['m1']}:7400", timeout=180)
    key = json.loads(out)["api_key"]
    del out
    old = os.umask(0o077)
    with open(os.path.join(work, "api_key"), "w") as f:
        f.write(key)
    os.umask(old)
    del key
    log("nca init on m1: done (the key went to the 0600 key file)")
    join("m2", "m1", "controller")
    log("m2 joined as a controller")
    join("m3", "m2", "worker")
    log("m3 joined as a worker")
    res, _ = snapshot_all("S2a-after-init-and-joins")
    judge("S2a-after-init-and-joins", res, "right after init and joins")
    wait_soft("three active machines", lambda: len([x for x in live.cli("m1", "machines")["items"] if x["state"] == "active"]) == 3, 240)
    wait_soft("inet nca on every machine", nca_in_force, 240)
    time.sleep(8)
    res, _ = snapshot_all("S2b-nca-in-force")
    ok_in_force = judge("S2b-nca-in-force", res, "with nca's tables in force after init and joins")
    check("nca's own rules are in force on every machine at that snapshot (table inet nca and the DOCKER-USER line)",
          all("nca" in res[m]["info"]["nca_tables"] for m in MACH),
          ", ".join(f"{m}: tables {res[m]['info']['nca_tables']}, DOCKER-USER lines {len(res[m]['info']['nca_iptables_lines'])}" for m in MACH))
    PH["init"][1] = PH["updates"] = time.time()
    PH["updates"] = [PH["updates"], None]

    # ---- the two pods of one app on two machines, and the pod to pod probe
    cl = deploy_pp()
    time.sleep(6)
    pods = find_pods()
    log("pods of pp: " + ", ".join(f"{p['machine']} {p['name']} {p['ip']} {p['id']}" for p in pods))
    check("two pods of app pp run on two different machines", len(pods) == 2 and len({p["machine"] for p in pods}) == 2,
          str([(p["machine"], p["name"]) for p in pods]))
    pod_a, pod_b = pods[0], next((p for p in pods if p["machine"] != pods[0]["machine"]), pods[-1])
    RESULTS["pods_start"] = pods
    RESULTS["pod_probe_started"] = time.time()
    start_pod_probes(pod_a, pod_b)
    log(f"pod probe started: {pod_a['machine']} <-> {pod_b['machine']}, ports {OPEN_PORT} and {DROP_PORT}; load {load()}")

    if MODE == "control" and not ok_in_force:
        time.sleep(30)
        res, _ = snapshot_all("S2c-control-after-pods")
        judge("S2c-control-after-pods", res, "control, after the pods are deployed")
        failed = sorted({c["name"] for c in CHECKS if not c["ok"]})
        log(f"CONTROL: failed as intended at the first snapshot with nca's policy in force: {len(failed)} checks failed")
        return finish(True)

    # ---- 50 policy updates
    counted, unchanged, cur = run_updates()
    check(f"{N_UPDATES} policy updates each rewrote nca's table (its content changed on at least one machine)",
          counted == N_UPDATES and unchanged == 0, f"changed {counted}, unchanged {unchanged}")
    u = RESULTS["updates"]
    for key_, text in (("operator_same", "operator table byte-identical after each update"),
                       ("legacy_same", "legacy iptables byte-identical after each update"),
                       ("docker_same", "container runtime's chains unchanged after each update"),
                       ("docker_user_same", "DOCKER-USER: operator's lines unchanged and in order, nca's line after them, after each update"),
                       ("structure_same", "tables, chains and priorities of the others unchanged after each update"),
                       ("listener", "listener up after each update")):
        check(f"{N_UPDATES} updates: {text}", all(r[key_] for r in u), f"{sum(1 for r in u if r[key_])} of {len(u)}")
    shas = {r["nca_sha"]["m1"] for r in u}
    log(f"distinct nca table contents on m1 over the updates: {len(shas)}")
    RESULTS["distinct_nca_tables_m1"] = len(shas)
    res, _ = snapshot_all("S3-after-50-updates")
    judge("S3-after-50-updates", res, "after 50 policy updates")
    pods_now = find_pods()
    same_pods = sorted((p["name"], p["id"], p["started"], p["ip"]) for p in pods_now) == sorted((p["name"], p["id"], p["started"], p["ip"]) for p in pods)
    check("the two pp pods are the same containers (same id, start time and address) after the 50 updates", same_pods,
          str([(p["machine"], p["name"], p["id"]) for p in pods_now]))

    # ---- the operator adds one more DROP behind nca's rule while the cluster runs
    log(f"late operator DROP behind nca's rule: starting; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    late = late_drop_test(pod_a, pod_b)
    RESULTS["late_drop"] = late
    log(f"late operator DROP: nca's line moved behind it after {late.get('t_order_s')} s, the drop held (no more open attempts) from "
        f"{late.get('t_hold_s')} s; open attempts before: {late.get('open_attempts_before_hold')}; blocked attempts at the end: "
        f"{late.get('blocked_attempts_at_end')}; before {late.get('uptime_before')}; after {late.get('uptime_after')}")
    check(f"late operator DROP behind nca's rule: nca's line is moved behind it within {LATE_LIMIT_S:.0f} s (about 15 s documented)",
          late.get("t_order_s") is not None and late["t_order_s"] <= LATE_LIMIT_S, f"{late.get('t_order_s')} s")
    check(f"late operator DROP behind nca's rule: pod {pod_a['machine']} cannot connect to tcp/{LATE_PORT} of pod {pod_b['machine']} within "
          f"{LATE_LIMIT_S:.0f} s, and stays blocked", late.get("t_hold_s") is not None and late["t_hold_s"] <= LATE_LIMIT_S,
          f"holds from {late.get('t_hold_s')} s; {late.get('open_attempts_before_hold')} attempts were still open before")
    check("late operator DROP: the port answered before the rule was added and answers again after the operator removed it",
          late.get("port_before_rule") == ["open", "open"] and late.get("port_after_removal") == ["open", "open"],
          f"before {late.get('port_before_rule')}, after removal {late.get('port_after_removal')}")
    time.sleep(2)
    res, _ = snapshot_all("S3b-after-late-drop-removed")
    judge("S3b-after-late-drop-removed", res, "after the operator removed the late drop")
    PH["updates"][1] = PH["leave"] = time.time()
    PH["leave"] = [PH["leave"], None]

    # ---- leave (m3, a worker)
    t = time.monotonic()
    leave_out = mx("m3", "nca", "--json", "machine", "leave", timeout=1000)
    log(f"nca machine leave on m3 returned after {time.monotonic() - t:.1f} s: {leave_out.strip()[:200]}")
    time.sleep(5)
    res, _ = snapshot_all("S4-after-leave")
    judge("S4-after-leave", res, "after nca machine leave (m3)")
    check("m3 after leave: nca removed its own tables and its DOCKER-USER line",
          not res["m3"]["info"]["nca_tables"] and not res["m3"]["info"]["nca_iptables_lines"],
          f"tables {res['m3']['info']['nca_tables']}, lines {len(res['m3']['info']['nca_iptables_lines'])}")
    # the pods of pp that were on m3 (if any) are started again on m1 or m2: wait for two, then a short check on those
    wait_soft("two pp pods on two machines", lambda: len({p["machine"] for p in find_pods()}) == 2, 120)
    ok_pods, detail = pod_pair_once("pods after the leave", rounds=3)
    check("after the leave, two pods of pp on two machines: tcp/8081 never opens, tcp/8080 always answers", ok_pods, detail)
    PH["leave"][1] = PH["uninstall"] = time.time()
    PH["uninstall"] = [PH["uninstall"], None]

    # ---- uninstall: m3 and m1 plain, m2 with --purge
    outs = {}
    for m, args in (("m3", ["uninstall"]), ("m1", ["uninstall"]), ("m2", ["uninstall", "--purge"])):
        try:
            outs[m] = mx(m, "nca", *args, timeout=300)
        except Exception as e:  # noqa: BLE001
            outs[m] = f"FAILED {e}"
        log(f"nca {' '.join(args)} on {m}: {str(outs[m]).strip()[:300]}")
    time.sleep(5)
    res, _ = snapshot_all("S5-after-uninstall")
    judge("S5-after-uninstall", res, "after uninstall (m1 and m3 plain, m2 --purge)")
    check("m2 after uninstall --purge: nca's tables and DOCKER-USER line are gone",
          not res["m2"]["info"]["nca_tables"] and not res["m2"]["info"]["nca_iptables_lines"],
          f"tables {res['m2']['info']['nca_tables']}, lines {len(res['m2']['info']['nca_iptables_lines'])}")
    log(f"after the plain uninstall, m1 still has tables {res['m1']['info']['nca_tables']} and "
        f"{len(res['m1']['info']['nca_iptables_lines'])} nca iptables line(s) (reported, not judged)")
    PH["uninstall"][1] = time.time()
    time.sleep(4)
    return finish(False)


def finish_probe():
    rows = read_probe("probe-main.log")
    st = probe_stats(rows, PH)
    RESULTS["probe_main"] = st
    RESULTS["phase_windows"] = PH
    span = max((v["span_s"] for v in st.values()), default=0)
    tot = collections.Counter()
    for v in st.values():
        tot.update(v["results"])
    check("probe: no connection to 9999/tcp was ever open", tot.get("open", 0) == 0,
          f"{sum(tot.values())} attempts: {dict(tot)}")
    check("probe: every attempt was refused or timed out (nothing else)", set(tot) <= {"refused", "timeout"}, str(dict(tot)))
    check("probe: one attempt a second to each machine for the whole run (at least 95 percent of the seconds)",
          all(v["attempts"] >= 0.95 * v["span_s"] for v in st.values()),
          ", ".join(f"{ip}: {v['attempts']} attempts in {v['span_s']} s, longest gap {v['max_gap_s']} s" for ip, v in st.items()))
    log(f"probe table: {json.dumps(st)}")
    # pod to pod: two pods of one app on two machines; the operator's DROP of tcp/8081 holds, tcp/8080 answers
    POD_STOP.set()
    for t in POD_THREADS:
        t.join(timeout=20)
    if POD_ROWS:
        ps = pod_stats(PH)
        RESULTS["pod_probe"] = ps
        with open(os.path.join(OUT, "probe-pods.log"), "w") as f:
            for t, d, port, res, ms in sorted(POD_ROWS):
                f.write(f"{t:.3f} {d} {port} {res} {ms}\n")
        drop_rows = [r for r in POD_ROWS if r[2] == DROP_PORT]
        open_rows = [r for r in POD_ROWS if r[2] == OPEN_PORT]
        leave_start = PH.get("leave", [9e12])[0]
        open_before = [r for r in open_rows if r[0] < leave_start]
        dc = collections.Counter(r[3] for r in drop_rows)
        oc = collections.Counter(r[3] for r in open_before)
        check(f"pod probe: no connection from a pod to tcp/{DROP_PORT} (operator's drop in DOCKER-USER) of a pod on another machine was ever open",
              bool(drop_rows) and dc.get("open", 0) == 0, f"{len(drop_rows)} attempts: {dict(dc)}")
        drop_before = collections.Counter(r[3] for r in drop_rows if r[0] < leave_start)
        check(f"pod probe: until the leave every attempt to tcp/{DROP_PORT} timed out (a drop; no other failure)",
              bool(drop_before) and set(drop_before) == {"timeout"}, str(dict(drop_before)))
        check(f"pod probe: tcp/{OPEN_PORT} of the same pods answered in every attempt until the leave", bool(open_before) and set(oc) == {"open"},
              f"{len(open_before)} attempts: {dict(oc)}")
        log(f"pod probe table: {json.dumps(ps)}")
    else:
        check("pod probe: it ran", False, "no attempt")


def tar_up():
    path = os.path.join(OUT, "snapshots.tar.gz")
    with tarfile.open(path, "w:gz") as t:
        t.add(SNAP, arcname="snap")
    shutil.rmtree(SNAP)
    log(f"snapshots: {path} ({os.path.getsize(path)} bytes)")


if __name__ == "__main__":
    start_load = load()
    t_start = time.time()
    failed_early = False
    try:
        failed_early = main()
    except Exception as e:  # noqa: BLE001
        import traceback
        log("HARNESS ERROR " + "".join(traceback.format_exception(e))[-1500:])
        check("the run completed", False, f"{type(e).__name__}")
        try:
            host("docker", "exec", CLIENT, "touch", "/tmp/probe.stop")
            time.sleep(3)
        except Exception:  # noqa: BLE001
            pass
    try:
        finish_probe()
    except Exception as e:  # noqa: BLE001
        log(f"probe read failed: {e}")
        check("probe log read", False, str(e))
    RESULTS["load_start"], RESULTS["load_end"] = start_load, load()
    RESULTS["seconds"] = round(time.time() - t_start)
    RESULTS["checks"] = CHECKS
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, default=str)
    tar_up()
    failing = [c["name"] for c in CHECKS if not c["ok"]]
    if MODE == "control":
        target = [n for n in failing if "operator table" in n]
        other = [n for n in failing if "operator table" not in n and "legacy" not in n and "tables, chains" not in n
                 and "evaluation order" not in n and "container runtime" not in n and "update" not in n]
        log(f"CONTROL: criteria that failed on the operator's rules: {len(target)}; other failing checks: {other}")
        log(f"CONTROL: DOCKER-USER checks that failed: {[n for n in failing if 'DOCKER-USER' in n]}; "
            f"pod probe checks that failed: {[n for n in failing if n.startswith('pod probe')]}")
        print("CONTROL " + ("FAILED AS INTENDED" if target else "DID NOT FAIL: the check is not sensitive to the mutant"))
        sys.exit(0 if target else 1)
    log(f"RESULT {len(CHECKS) - len(failing)} of {len(CHECKS)} checks OK" + (f"; failing: {failing}" if failing else ""))
    sys.exit(1 if failing else 0)
