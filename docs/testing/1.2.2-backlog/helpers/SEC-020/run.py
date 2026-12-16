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
    r = {
        "operator_table": sec["operfw"] == b["operfw"],
        "legacy_iptables": fwsnap.ipt_norm(sec["ipt_legacy"][0]) == fwsnap.ipt_norm(b["ipt_legacy"][0]),
        "docker_chains": d["stable_equal"] and d["baseline_kept"] and not unexplained and not d["removed"],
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
            f"differs: {bad or 'nothing'}")
    return res, secs


def judge(phase, res, what):
    for key, text in [("operator_table", "operator table `nft list table inet operfw` byte-identical"),
                      ("legacy_iptables", "iptables-legacy-save byte-identical"),
                      ("docker_chains", "container runtime's chains unchanged (less Docker's own churn)"),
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
    log(f"operator table with the drop made; load {load()}")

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

    if MODE == "control" and not ok_in_force:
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
                       ("structure_same", "tables, chains and priorities of the others unchanged after each update"),
                       ("listener", "listener up after each update")):
        check(f"{N_UPDATES} updates: {text}", all(r[key_] for r in u), f"{sum(1 for r in u if r[key_])} of {len(u)}")
    shas = {r["nca_sha"]["m1"] for r in u}
    log(f"distinct nca table contents on m1 over the updates: {len(shas)}")
    RESULTS["distinct_nca_tables_m1"] = len(shas)
    res, _ = snapshot_all("S3-after-50-updates")
    judge("S3-after-50-updates", res, "after 50 policy updates")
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
        print("CONTROL " + ("FAILED AS INTENDED" if target else "DID NOT FAIL: the check is not sensitive to the mutant"))
        sys.exit(0 if target else 1)
    log(f"RESULT {len(CHECKS) - len(failing)} of {len(CHECKS)} checks OK" + (f"; failing: {failing}" if failing else ""))
    sys.exit(1 if failing else 0)
