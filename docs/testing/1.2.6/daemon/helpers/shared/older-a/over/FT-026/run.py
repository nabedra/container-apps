#!/usr/bin/env python3
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/FT-026/run.py: the root is the cluster's, from the API; the leaf is in the ingress's certificate file.
"""FT-026 on a live cluster: an ingress member keeps serving its routes without voters.

Five machines made by up.sh: m1 m2 m3 voters (m1 is also an ingress machine, by default: nothing is sent to it), m4 a
member joined with --ingress, m5 a member. App `web` (setup.py) has scale 2, one pod on each member, and two routes:
web.ft026.test (https="internal") and plain.ft026.test (https=False). Requests go to m4 only, from this host: 5 per
second over HTTPS (a fresh TCP connection and a verified TLS handshake each, against the proxy's own root read from m4)
and 1 per second over HTTP, for the whole run (client.py). The proxy's loaded configuration and its upstream file are
sampled inside m4 about five times a second (cfgsample.sh). Every 5 s the lease and view of m4 and m5 are read.

Phases (durations in the environment, defaults of the record):
  baseline  BASE seconds, nothing broken
  phase 1   P1 seconds (600): m4 cut off from m1 m2 m3 in both directions, every protocol (iptables in m4's own network
            namespace, so WireGuard UDP and the admin port alike); m4 and m5 can still reach each other; the daemon of
            m4 restarted once, P1_RESTART seconds (300) after the cut
  heal      the cut removed; wait until m4 has a fresh view and a fresh lease; one pod on each member again (a rolling
            redeploy if the voters moved a pod meanwhile); BASE seconds of baseline
  phase 2   P2 seconds (600): the daemons of two voters (the two that are not the leader) stopped, the members not cut off
  after     the voters started again; AFTER seconds more of requests

MODE=control runs the baseline and phase 1 only, with P1=150 and P1_RESTART=60 (the negative control).
Usage: run.py OUT_DIR   (PYTHONPATH = <clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX). The admin key is never
printed or written to OUT_DIR. Exit status 1 when a precondition fails; the verdicts are made by analyse.py.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
import lib  # noqa: E402
import live  # noqa: E402

import setup as setup_mod  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
MODE = os.environ.get("MODE", "full")
BASE = float(os.environ.get("BASE", "30"))
P1 = float(os.environ.get("P1", "150" if MODE == "control" else "600"))
P1_RESTART = float(os.environ.get("P1_RESTART", "60" if MODE == "control" else "300"))
P2 = float(os.environ.get("P2", "600"))
AFTER = float(os.environ.get("AFTER", "30"))
PROOF_EARLY = float(os.environ.get("PROOF_EARLY", "30"))
PROOF_LATE_BEFORE_END = float(os.environ.get("PROOF_LATE_BEFORE_END", "60"))  # the late proof takes up to 30 s
VOTERS = ["m1", "m2", "m3"]
MEMBERS = ["m4", "m5"]
INGRESS = "m4"
INGRESS_IP = live.ip_of(INGRESS)
MID = {f"m{i}": f"{i:016d}" for i in range(1, 6)}
DOMAIN_TLS = "web.ft026.test"
# the one certificate of the app, as the ingress keeps it (the chain is a JSON string)
LEAF_PATH = "/var/lib/nca-ingress/certificates/*.json"
CONTAINER_DIR = "/root/ft026"

T0 = time.monotonic()
LOGF = open(os.path.join(OUT, "run.log"), "w")
WIN = {}  # named timestamps (epoch seconds), written to windows.json
STATE_LOCK = threading.Lock()
STATE_F = open(os.path.join(OUT, "states.jsonl"), "w")
STOP_SAMPLER = threading.Event()


def say(*a):
    line = f"{time.time():.3f} {time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def mark(name):
    WIN[name] = time.time()
    say("MARK", name)
    with open(os.path.join(OUT, "windows.json"), "w") as f:
        json.dump(WIN, f, indent=1, sort_keys=True)


def sh(machine, script, timeout=60):
    """A shell script on stdin inside the machine's container; (exit code, stdout + stderr)."""
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "sh", "-s"], input=script,
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def load():
    return " ".join(lib.loadavg())


# ---------------------------------------------------------------- reading the machines
def status(m):
    """`nca --json status` on the machine: the `local` part (view age, cursor, leader, role)."""
    try:
        r = subprocess.run(["docker", "exec", live.container(m), "nca", "--json", "status"], capture_output=True, text=True,
                           timeout=20)
        d = json.loads(r.stdout)
        loc = d.get("local") or {}
        return {"view_age_ms": loc.get("view_age_ms"), "view_cursor": loc.get("view_cursor"), "leader": loc.get("leader"),
                "role": loc.get("role"), "voter": loc.get("voter"), "daemon": d.get("daemon"), "unit": d.get("unit")}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}


LEASE_SCRIPT = r"""
echo "UP $(cut -d' ' -f1 /proc/uptime)"
echo "DB $(sqlite3 /var/lib/nca/local.db "select json_extract(cast(value as text),'$.proof.request.started_ms') from identity where key='worker_authorization_lease'" 2>&1)"
echo "ACC $(journalctl -u nca --no-pager -r -o short-iso-precise -g 'worker authorization accepted' 2>/dev/null | head -n 1)"
echo "NFT $(nft list set inet nca_overlay_auth permitted 2>&1 | tr -d '\n\t' | sed 's/  */ /g')"
"""


def lease(m):
    """The worker authorization lease held by member m: the age by two readings. `age_db_s` is read from the receipt saved
    in local.db (saved at most every 15 s, so it can overstate the age by up to 15 s); `age_last_accepted_s` from the
    daemon's debug line of the last receipt it accepted. Both are the machine's CLOCK_BOOTTIME (/proc/uptime) minus the
    receipt's `started_ms`; the lease is valid for 900 s from `started_ms`."""
    try:
        rc, out = sh(m, LEASE_SCRIPT, timeout=30)
        d = dict(re.match(r"(\w+) ?(.*)", l).groups() for l in out.splitlines() if re.match(r"(\w+)", l))
        up = float(d["UP"])
        res = {"uptime_s": up}
        if d.get("DB", "").isdigit():
            res["age_db_s"] = round(up - int(d["DB"]) / 1000, 1)
        mm = re.search(r"started_ms=(\d+) deadline_ms=(\d+)", d.get("ACC", ""))
        if mm:
            res["age_last_accepted_s"] = round(up - int(mm.group(1)) / 1000, 1)
            res["remaining_last_accepted_s"] = round((int(mm.group(2)) - up * 1000) / 1000, 1)
        res["nft"] = d.get("NFT", "")[:400]
        return res
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def sampler():
    """Every 5 s: the view and the lease of both members, one JSON line each."""
    while not STOP_SAMPLER.is_set():
        for m in MEMBERS:
            rec = {"t": round(time.time(), 3), "machine": m, "status": status(m), "lease": lease(m)}
            with STATE_LOCK:
                STATE_F.write(json.dumps(rec) + "\n")
                STATE_F.flush()
        STOP_SAMPLER.wait(5)


def pods_snapshot(tag):
    """Which container is which: per member, the pod containers with host name, address, start time and allocation."""
    res = {}
    for m in MEMBERS:
        rc, out = sh(m, "docker ps -q --filter label=nca.alloc | xargs -r docker inspect --format "
                        "'{{.Config.Hostname}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}} {{.State.StartedAt}} "
                        "{{.State.Status}} {{index .Config.Labels \"nca.alloc\"}} {{slice .Id 0 12}}'")
        res[m] = [l for l in out.splitlines() if l.strip()]
    say("PODS", tag, json.dumps(res))
    with open(os.path.join(OUT, f"pods-{tag}.json"), "w") as f:
        json.dump(res, f, indent=1)
    return res


def api_view(tag):
    """What the cluster says (through m1): placement of `web`, machines, the events of machines and pods."""
    res = {}
    try:
        c = lib.cluster("m1")
        res["pods"] = setup_mod.placement(c)
    except Exception as e:
        res["pods_error"] = f"{type(e).__name__}: {e}"[:200]
    for key, cmd in (("machines", ["machines"]), ("cluster", ["cluster", "status"])):
        try:
            d = live.cli("m1", *cmd, timeout=40)
            if key == "machines":
                d = [{"id": x["id"][-2:], "state": x["state"], "role": x["role"], "ingress": x.get("ingress")} for x in d["items"]]
            res[key] = d
        except Exception as e:
            res[key + "_error"] = f"{type(e).__name__}: {e}"[:200]
    say("API", tag, json.dumps(res))
    with open(os.path.join(OUT, f"api-{tag}.json"), "w") as f:
        json.dump(res, f, indent=1)
    return res


def events_since(tag):
    try:
        d = live.cli("m1", "events", "--types", "machine.*,pod.*", "--limit", "300", timeout=60)
        with open(os.path.join(OUT, f"events-{tag}.json"), "w") as f:
            json.dump(d, f)
        items = d.get("items", d) if isinstance(d, dict) else d
        say("EVENTS", tag, len(items), "events;", sorted({e.get("type") for e in items if isinstance(e, dict)}))
    except Exception as e:
        say("EVENTS", tag, "failed", f"{type(e).__name__}: {e}"[:200])


# ---------------------------------------------------------------- the faults
def cut_script(on):
    voters = [live.ip_of(v) for v in VOTERS]
    if on:
        rules = []
        for v in voters:
            for proto in ("udp", "tcp"):
                rules.append(f"iptables -A NCA_BL_CUT_IN -s {v} -p {proto} -j DROP")
                rules.append(f"iptables -A NCA_BL_CUT_OUT -d {v} -p {proto} -j DROP")
            rules.append(f"iptables -A NCA_BL_CUT_IN -s {v} -j DROP")
            rules.append(f"iptables -A NCA_BL_CUT_OUT -d {v} -j DROP")
        return ("set -e\n"
                "iptables -N NCA_BL_CUT_IN 2>/dev/null || iptables -F NCA_BL_CUT_IN\n"
                "iptables -N NCA_BL_CUT_OUT 2>/dev/null || iptables -F NCA_BL_CUT_OUT\n" + "\n".join(rules) + "\n"
                "iptables -I INPUT 1 -j NCA_BL_CUT_IN\niptables -I OUTPUT 1 -j NCA_BL_CUT_OUT\n")
    return ("while iptables -D INPUT -j NCA_BL_CUT_IN 2>/dev/null; do :; done\n"
            "while iptables -D OUTPUT -j NCA_BL_CUT_OUT 2>/dev/null; do :; done\n"
            "iptables -F NCA_BL_CUT_IN 2>/dev/null; iptables -F NCA_BL_CUT_OUT 2>/dev/null\n"
            "iptables -X NCA_BL_CUT_IN 2>/dev/null; iptables -X NCA_BL_CUT_OUT 2>/dev/null\n"
            "iptables -S | grep -c NCA_BL_CUT || true\n")


def cut_counters():
    rc, out = sh(INGRESS, "iptables -vnxL NCA_BL_CUT_IN; iptables -vnxL NCA_BL_CUT_OUT")
    return out


def reach_voters(tag):
    """From m4: one HTTPS request to the admin port of each voter, 4 s limit, in parallel; curl's exit code (0 answered,
    28 timed out)."""
    script = "for v in %s; do ( curl -sk -m 4 -o /dev/null -w \"$v rc=%%{exitcode} http=%%{http_code} t=%%{time_total}\\n\" " \
             "https://$v:7400/ ) & done; wait\n" % " ".join(live.ip_of(v) for v in VOTERS)
    rc, out = sh(INGRESS, script, timeout=30)
    res = sorted(l for l in out.splitlines() if "rc=" in l)
    say("REACH", tag, json.dumps(res))
    return res


def ensure_remote_context():
    """A context on m4 for the admin API of m1, so that a write can be tried from the cut machine. The key goes from this
    process to the machine's tmpfs (/run) and is removed at the end; it is never printed."""
    key = live.api_key()
    r = subprocess.run(["docker", "exec", "-i", "-e", "HOME=/run/ft026h", live.container(INGRESS), "nca", "--json", "context", "add",
                        "ft026", "--endpoint", f"https://{live.ip_of('m1')}:7400", "--api-key-stdin"],
                       input=key + "\n", capture_output=True, text=True, timeout=30)
    return r.returncode == 0


def write_from_m4(tag):
    """A write (a machine label) sent from m4 to the admin API of m1. Timed; the outcome is the CLI's exit and message."""
    t = time.time()
    r = subprocess.run(["docker", "exec", "-e", "HOME=/run/ft026h", live.container(INGRESS), "timeout", "20", "nca", "--json",
                        "--context", "ft026", "machine", "label", MID[INGRESS], f"ft026wr={tag}"],
                       capture_output=True, text=True, timeout=90)
    out = (r.stdout or r.stderr).strip().replace("\n", " ")[:300]
    res = {"tag": tag, "exit": r.returncode, "seconds": round(time.time() - t, 2), "output": out}
    say("WRITE-FROM-M4", json.dumps(res))
    return res


def write_on_leader(leader, tag):
    t = time.time()
    r = subprocess.run(["docker", "exec", live.container(leader), "timeout", "20", "nca", "--json", "machine", "label",
                        MID[INGRESS], f"ft026wr={tag}"], capture_output=True, text=True, timeout=90)
    out = (r.stdout or r.stderr).strip().replace("\n", " ")[:400]
    res = {"tag": tag, "leader": leader, "exit": r.returncode, "seconds": round(time.time() - t, 2), "output": out}
    say("WRITE-ON-LEADER", json.dumps(res))
    return res


def stopped_units(machines):
    """For each machine whose daemon was stopped: the state of its unit, and whether its admin port still answers."""
    res = {}
    for v in machines:
        _, unit = sh(v, "systemctl is-active nca")
        r = subprocess.run(["curl", "-sk", "-m", "3", "-o", "/dev/null", "-w", "%{exitcode}", f"https://{live.ip_of(v)}:7400/"],
                           capture_output=True, text=True)
        res[v] = {"unit": unit.strip(), "curl_exit_from_host": r.stdout.strip()}
    say("STOPPED-UNITS", json.dumps(res))
    return res


def sleep_until(t):
    d = t - time.time()
    if d > 0:
        time.sleep(d)


def wait_for(desc, pred, timeout, every=2):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = pred()
            if v:
                say("WAIT ok:", desc)
                return True
        except Exception:
            pass
        time.sleep(every)
    say("WAIT TIMEOUT:", desc)
    return False


# ---------------------------------------------------------------- the run
def start_client(root):
    f = open(os.path.join(OUT, "client.stdout"), "w")
    stop = os.path.join(OUT, "client.stop")
    if os.path.exists(stop):
        os.remove(stop)
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "client.py"), "--ip", INGRESS_IP, "--root", root, "--out",
                          os.path.join(OUT, "requests.tsv"), "--stop-file", stop], stdout=f, stderr=subprocess.STDOUT)
    return p, stop


def start_cfgsample():
    live.mx(INGRESS, "mkdir", "-p", CONTAINER_DIR)
    subprocess.run(["docker", "cp", os.path.join(HERE, "cfgsample.sh"), f"{live.container(INGRESS)}:{CONTAINER_DIR}/cfgsample.sh"],
                   check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-d", live.container(INGRESS), "bash", f"{CONTAINER_DIR}/cfgsample.sh", CONTAINER_DIR], check=True)
    say("cfgsample started in", INGRESS)


def stop_cfgsample():
    live.mx(INGRESS, "touch", f"{CONTAINER_DIR}/stop", check=False)
    time.sleep(1.5)
    dst = os.path.join(OUT, "cfg")
    os.makedirs(dst, exist_ok=True)
    subprocess.run(["docker", "cp", f"{live.container(INGRESS)}:{CONTAINER_DIR}/samples.txt", os.path.join(dst, "samples.txt")], check=False)
    subprocess.run(["docker", "cp", f"{live.container(INGRESS)}:{CONTAINER_DIR}/bodies", dst], check=False)


def sha_file(m, path):
    """SHA-256 of the DER of the first certificate in the file (the leaf), the value client.py records per handshake."""
    rc, out = sh(m, "sed -n 's/.*\"chain\":\"\\([^\"]*\\)\".*/\\1/p' " + path + " | sed 's/\\\\n/\\n/g' | openssl x509 -outform DER | sha256sum | cut -d' ' -f1")
    return out.strip()


def main():
    say("run", MODE, "BASE", BASE, "P1", P1, "P1_RESTART", P1_RESTART, "P2", P2, "load", load())
    with open(os.path.join(OUT, "uptime-start.txt"), "w") as f:
        f.write(subprocess.run(["uptime"], capture_output=True, text=True).stdout)
    # ---- preconditions
    pre = {}
    for m in ("m1", "m2", "m3", "m4", "m5"):
        rc, out = sh(m, "sha256sum /usr/local/bin/nca | cut -d' ' -f1; nca version")
        pre[m] = out.split()
    say("binaries", json.dumps(pre))
    api = api_view("start")
    cluster = api.get("cluster", {})
    leader = cluster.get("leader_id")
    voters = cluster.get("voter_ids")
    ok = bool(setup_mod.balanced(api.get("pods", []))) and len(voters or []) == 3
    say("precondition: one ready pod on each member:", setup_mod.balanced(api.get("pods", [])), "voters", voters, "leader", leader)
    if not ok:
        return 1
    ident = next(c["id"] for c in live.cli("m1", "cert", "list")["items"] if c.get("kind") == "internal" and DOMAIN_TLS in c["domains"])
    root_pem = live.cli("m1", "cert", "get", ident)["root"]
    root = os.path.join(OUT, "root-m4.crt")
    with open(root, "w") as f:
        f.write(root_pem)
    cert_before = sha_file(INGRESS, LEAF_PATH)
    say("leaf certificate file on m4:", cert_before)
    with open(os.path.join(OUT, "leaf-start.sha256"), "w") as f:
        f.write(cert_before + "\n")
    if not ensure_remote_context():
        say("cannot save a context on m4: writes from m4 not tried")
    pods_snapshot("start")

    # ---- watchers and load
    start_cfgsample()
    client, client_stop = start_client(root)
    threading.Thread(target=sampler, daemon=True).start()
    mark("load_started")
    time.sleep(BASE)
    status_before = {m: status(m) for m in MEMBERS}
    write_before = write_from_m4("p1-before-cut")
    lease_before = {m: lease(m) for m in MEMBERS}
    reach_before = reach_voters("p1-before-cut")
    say("before phase 1: status", json.dumps(status_before), "lease", json.dumps({m: {k: v for k, v in x.items() if k != 'nft'} for m, x in lease_before.items()}), "load", load())
    if not (write_before["exit"] == 0):
        say("note: a write from m4 did not work before the cut")

    # ---- phase 1
    try:
        rc, out = sh(INGRESS, cut_script(True))
        mark("p1_cut_on")
        say("cut on, rc", rc, out.strip())
        t_cut = WIN["p1_cut_on"]
        proofs = {}
        sleep_until(t_cut + PROOF_EARLY)
        proofs["early"] = {"reach": reach_voters("p1-early"), "status": status(INGRESS), "write": write_from_m4("p1-t30"),
                           "counters": cut_counters(), "lease": lease(INGRESS), "api": None}
        try:
            proofs["early"]["voter_view_of_machines"] = live.cli("m1", "machines", timeout=30)["items"]
            proofs["early"]["voter_view_of_machines"] = [{"id": x["id"][-2:], "state": x["state"]} for x in proofs["early"]["voter_view_of_machines"]]
        except Exception as e:
            proofs["early"]["voter_view_of_machines"] = f"{type(e).__name__}: {e}"[:100]
        sleep_until(t_cut + P1_RESTART)
        mark("p1_restart_begin")
        status_pre_restart = status(INGRESS)
        rc, out = sh(INGRESS, "systemctl restart nca", timeout=120)
        mark("p1_restart_returned")
        say("daemon restart on", INGRESS, "rc", rc, out.strip())
        proofs["restart"] = {"status_before": status_pre_restart, "rc": rc}
        wait_for("nca status answers on m4", lambda: status(INGRESS).get("daemon") == "running" and "error" not in status(INGRESS), 60, every=0.5)
        mark("p1_restart_answering")
        proofs["restart"]["status_after"] = status(INGRESS)
        proofs["restart"]["lease_after"] = lease(INGRESS)
        say("after restart:", json.dumps(proofs["restart"]))
        sleep_until(t_cut + P1 - PROOF_LATE_BEFORE_END)
        proofs["late"] = {"reach": reach_voters("p1-late"), "status": status(INGRESS), "write": write_from_m4("p1-t570"),
                          "counters": cut_counters()}
        pods_snapshot("p1-end")
        proofs["late"]["api"] = api_view("p1-end")
        sleep_until(t_cut + P1 - 5)
        proofs["end_lease"] = {m: lease(m) for m in MEMBERS}
        proofs["end_status"] = {m: status(m) for m in MEMBERS}
        sleep_until(t_cut + P1)
    finally:
        rc, out = sh(INGRESS, cut_script(False))
        mark("p1_cut_off")
        say("cut off, rc", rc, "chains left:", out.strip())
    with open(os.path.join(OUT, "proofs-p1.json"), "w") as f:
        json.dump({"before": {"status": status_before, "lease": lease_before, "reach": reach_before, "write": write_before},
                   **proofs}, f, indent=1)
    say("end of phase 1: lease", json.dumps({m: {k: v for k, v in x.items() if k != 'nft'} for m, x in proofs["end_lease"].items()}),
        "status", json.dumps(proofs["end_status"]), "load", load())
    events_since("p1")

    if MODE == "control":
        time.sleep(15)
        return finish(client, client_stop, cert_before)

    # ---- heal: a fresh view and a fresh lease, one pod on each member
    wait_for("m4 view younger than 10 s", lambda: (status(INGRESS).get("view_age_ms") or 10**9) < 10000, 90, every=2)
    wait_for("m4 lease accepted in the last 3 s",
             lambda: (lease(INGRESS).get("age_last_accepted_s") or 10**9) < 3, 60, every=1)
    mark("p1_healed")
    api = api_view("p1-healed")
    if not setup_mod.balanced(api.get("pods", [])):
        say("the voters moved a pod while m4 was lost: scale 0, then scale 2, so that the scheduler places two fresh pods")
        mark("redeploy_begin")
        for gen, scale in ((3, 0), (4, 2)):
            rc = subprocess.run([sys.executable, os.path.join(HERE, "setup.py"), str(gen), str(scale)], capture_output=True, text=True,
                                timeout=400)
            say(f"setup.py {gen} {scale}:", rc.returncode, (rc.stdout + rc.stderr).strip()[-400:])
        mark("redeploy_end")
    wait_for("one ready pod on each member, two endpoints on m4",
             lambda: setup_mod.balanced(setup_mod.placement(lib.cluster("m1"))), 180, every=3)
    api = api_view("p2-ready")
    if not setup_mod.balanced(api.get("pods", [])):
        say("cannot restore one pod on each member: phase 2 not run")
        return finish(client, client_stop, cert_before, rc=1)
    wait_for("old pod containers removed (two pod containers on the members)",
             lambda: sum(len([l for l in pods_snapshot('probe')[m] if ' running ' in l]) for m in MEMBERS) == 2, 90, every=3)
    wait_for("m4 lease accepted in the last 3 s",
             lambda: (lease(INGRESS).get("age_last_accepted_s") or 10**9) < 3, 60, every=1)
    time.sleep(BASE)
    pods_snapshot("p2-start")

    # ---- phase 2
    leader = (live.cli("m1", "cluster", "status", timeout=40) or {}).get("leader_id")
    leader_m = "m" + str(int(leader))
    stopped = [v for v in VOTERS if v != leader_m][:2]
    say("leader", leader_m, "daemons to stop:", stopped)
    status_before = {m: status(m) for m in MEMBERS}
    lease_before = {m: lease(m) for m in MEMBERS}
    say("before phase 2: status", json.dumps(status_before), "lease", json.dumps({m: {k: v for k, v in x.items() if k != 'nft'} for m, x in lease_before.items()}), "load", load())
    proofs2 = {}
    try:
        for v in stopped:
            sh(v, "systemctl stop nca", timeout=120)
        mark("p2_voters_stopped")
        t_stop = WIN["p2_voters_stopped"]
        sleep_until(t_stop + PROOF_EARLY)
        proofs2["early"] = {"stopped_units": stopped_units(stopped), "write": write_on_leader(leader_m, "p2-t30"), "status": {m: status(m) for m in MEMBERS},
                            "leader_status": status(leader_m), "lease": {m: lease(m) for m in MEMBERS}}
        sleep_until(t_stop + P2 - PROOF_LATE_BEFORE_END)
        proofs2["late"] = {"stopped_units": stopped_units(stopped), "write": write_on_leader(leader_m, "p2-t570"), "status": {m: status(m) for m in MEMBERS},
                           "leader_status": status(leader_m)}
        pods_snapshot("p2-end")
        sleep_until(t_stop + P2 - 5)
        proofs2["end_lease"] = {m: lease(m) for m in MEMBERS}
        proofs2["end_status"] = {m: status(m) for m in MEMBERS}
        sleep_until(t_stop + P2)
    finally:
        for v in stopped:
            sh(v, "systemctl start nca", timeout=120)
        mark("p2_voters_started")
    with open(os.path.join(OUT, "proofs-p2.json"), "w") as f:
        json.dump({"before": {"status": status_before, "lease": lease_before}, "stopped": stopped, "leader": leader_m, **proofs2}, f, indent=1)
    say("end of phase 2: lease", json.dumps({m: {k: v for k, v in x.items() if k != 'nft'} for m, x in proofs2["end_lease"].items()}),
        "status", json.dumps(proofs2["end_status"]), "load", load())
    time.sleep(AFTER)
    events_since("p2")
    return finish(client, client_stop, cert_before)


def finish(client, client_stop, cert_before, rc=0):
    open(client_stop, "w").close()
    cert_after = sha_file(INGRESS, LEAF_PATH)
    say("leaf certificate file on m4 at the end:", cert_after, "same:", cert_after == cert_before)
    with open(os.path.join(OUT, "leaf-end.sha256"), "w") as f:
        f.write(cert_after + "\n")
    client.wait(timeout=60)
    mark("client_stopped")
    STOP_SAMPLER.set()
    stop_cfgsample()
    for m in ("m1", "m2", "m3", "m4", "m5"):
        r = subprocess.run(["docker", "exec", live.container(m), "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise"],
                           capture_output=True, text=True)
        with open(os.path.join(OUT, f"journal-{m}.txt"), "w") as f:
            f.write(r.stdout)
    live.mx(INGRESS, "rm", "-rf", "/run/ft026h", check=False)  # the saved context with the key
    with open(os.path.join(OUT, "uptime-end.txt"), "w") as f:
        f.write(subprocess.run(["uptime"], capture_output=True, text=True).stdout)
    say("done; load", load())
    return rc


if __name__ == "__main__":
    sys.exit(main())
