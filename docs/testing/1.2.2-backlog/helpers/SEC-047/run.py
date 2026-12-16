#!/usr/bin/env python3
"""SEC-047 run: one revocation, one connected receiver, three isolated receivers, one healthy control.

    LIVE_PREFIX=nca-bl-sec047 LIVE_SUBNET_PREFIX=172.31.242 python3 run.py OUTDIR [--stop-after baseline] [--no-part-c]

Topology (made by up.sh): voters m1 m2 m3; workers m4 = W (revoked), m5 = H (healthy control), m6 = Rc (a receiver that
keeps reaching the voters), m7 = Ri1, m8 = Ri2, m9 = Ri3 (receivers cut off from all three voters).

Traffic, all of it from the two senders W and H to the four receivers, all the time:
  peer RPC   `GET /peer/v1/ping` with the sender's own certificate, from the host (rpc.py), on one session kept open and
             on a new connection each time;
  gossip     the senders' own daemons (SWIM); a receiver shows an accepted message by the debug line
             `swim: authenticated packet accepted sender=<id>` (NCA_LOG=debug); attempts are counted with tcpdump;
  overlay    a client pod on the sender's machine and a server pod on each receiver's machine (pod.py): TCP in a new
             connection, TCP in a connection that stays open, UDP. The server logs every line it receives.

Timeline, seconds after T0 (the moment Ri1, Ri2, Ri3 are cut off from the voters):
  -120 .. 0   baseline, everything accepted everywhere
  0           Ri1, Ri2, Ri3 cut off from m1, m2, m3 (nft in their own containers)
  400         W cut off from m1, m2, m3 (its daemon keeps running and keeps trying, with a fresh authorization)
  405         `nca machine remove W --force` through m1; the commit time is read from the voters' Raft logs
  500         Ri2: daemon restarted (systemctl restart nca)
  570         Ri3: the wall clock of its daemon steps back 3600 s (LD_PRELOAD clock_step.so, one file)
  ~900        the three authorizations expire (their deadlines are read from the receivers' own debug lines)
  expiry+90   Ri1, Ri2, Ri3 reach the voters again
  +150        end of the main run

EXPECTATIONS (written before the first run; analyse.py implements exactly these, nothing is changed after a result):
 E0 Baseline: in the last 30 s before T0, for each of W and H and each receiver: RPC 200 on both flows, overlay receipts
    of all three kinds; in the last 120 s: one accepted gossip message.
 E1 Connected bound (Rc, W): the last accepted RPC (both flows), overlay receipt (TCP new, TCP established, UDP) and gossip
    message is at most 5 s after the commit time C; no operation of W is accepted later (until the end of the run), and W
    kept trying (at least 20 RPCs and 20 overlay attempts of each kind after C + 5 s). Commit time C = the leader's stamp
    `at` of the RemoveMachine entry in the voters' Raft log (the earliest possible instant); the instant the CLI
    answered is reported beside it.
 E2 Control (Rc, H): every RPC of H is answered 200 from the baseline to the end of the run; no gap longer than 5 s between
    two accepted overlay receipts of any kind; no gap longer than 30 s between two accepted gossip messages.
 E3 Isolated receivers before expiry (Ri1, Ri2, Ri3, W and H): from T0 + 5 s to the deadline D_i of the last authorization
    each of them received, no gap longer than 5 s between accepted RPCs and overlay receipts (30 s for gossip), and the
    last accepted RPC is within 3 s before D_i, the last accepted gossip within 30 s, the last overlay receipt within 45 s
    (the kernel's table stops 16 s early and is renewed every 15 s).
 E4 After expiry (Ri1, Ri2, Ri3): zero accepted RPC, gossip message and overlay receipt of W later than D_i + 1 s, up to the
    moment the receiver reaches the voters again, with at least 20 RPC attempts and 20 overlay attempts of each kind in
    that window, and the packets of W's tunnel still arriving at the receiver (WireGuard receive counter of W's peer
    grows). H, whose authorization at the receiver lapsed with the receiver's own, is also not accepted (reported).
 E5 Restart (Ri2): the authorization saved in local.db before the restart has a deadline not later than D_2; after the
    restart W's RPC is accepted again within 30 s (the saved authorization is used) and E4 holds with the original D_2.
 E6 Clock step (Ri3): the daemon saw the step (the shim's line in the journal, and the timestamps inside the daemon's own
    log lines are 3600 s behind the journal's); E4 holds with the original D_3.
 E7 Isolation: after T0 + 4 s no receiver of Ri1..Ri3 accepted a new authorization until it reached the voters again;
    each Ri's cut table dropped packets in both directions; the voters did not answer a connection from Ri.
 E8 Recovery: within 30 s after the cut ends each Ri holds a new authorization (issued after the end of the cut); within
    60 s H is accepted again on every kind (gossip: 120 s); W is accepted on no kind from that moment to the end, with
    at least 20 RPC attempts.
 E9 Part C (revocation without --force): see run.py part_c.
 E10 The wall clock and CLOCK_BOOTTIME of the host keep their difference (250 ms) from start to end of the run.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
from lib import VOTERS, ctr, dx, ip, mid, nca  # noqa: E402

ROLES = {"m4": "w", "m5": "h", "m6": "c", "m7": "i1", "m8": "i2", "m9": "i3"}
RECEIVERS = {"c": "m6", "i1": "m7", "i2": "m8", "i3": "m9"}
ISOLATED = ["m7", "m8", "m9"]
SERVERS = {"c": "s-c", "i1": "s-1", "i2": "s-2", "i3": "s-3"}
DEBUG = ["m5", "m6", "m7", "m8", "m9"]
PORT = 9000
IMAGE = f"{lib.SUBNET}.29:5000/live/py:3.11"
T_CUT_W, T_RESTART, T_STEP = 400, 500, 570
POST_EXPIRY, RECOVERY = 90, 150

OUT = None
TL = {}
PROCS = []
THREADS_STOP = threading.Event()
T_START = time.monotonic()


def log(msg, **kw):
    line = f"[+{time.monotonic() - T_START:7.1f}s] {msg}"
    if kw:
        line += " " + json.dumps(kw, default=str, sort_keys=True)
    print(line, flush=True)


def save():
    with open(os.path.join(OUT, "timeline.json"), "w") as f:
        json.dump(TL, f, indent=1, sort_keys=True, default=str)


def mark(name, **kw):
    kw.update(wall_ns=lib.wall_ns(), boot_ms=lib.boot_ms(), load=lib.loadavg())
    TL[name] = kw
    log(name, **{k: v for k, v in kw.items() if k not in ("wall_ns", "boot_ms")})
    save()


def sleep_until(wall_target_ns, label):
    last = 0.0
    while True:
        now = lib.wall_ns()
        if now >= wall_target_ns:
            return
        if time.monotonic() - last >= 60:
            log(f"waiting for {label}", remaining_s=round((wall_target_ns - now) / 1e9), load=lib.loadavg())
            last = time.monotonic()
        time.sleep(min(1.0, (wall_target_ns - now) / 1e9))


# ------------------------------------------------------------------ setup

def configure_receiver(m, shim=False):
    lines = ["[Service]", 'Environment="NCA_LOG=debug"', 'Environment="NO_COLOR=1"']
    if shim:
        lines.append('Environment="LD_PRELOAD=/usr/local/lib/sec047-clock-step.so"')
    dx(m, "mkdir", "-p", "/etc/systemd/system/nca.service.d", "/etc/systemd/journald.conf.d")
    dx(m, "sh", "-c", "cat >/etc/systemd/system/nca.service.d/sec047.conf", input="\n".join(lines) + "\n")
    dx(m, "sh", "-c", "cat >/etc/systemd/journald.conf.d/sec047.conf",
       input="[Journal]\nRateLimitIntervalSec=0\nRateLimitBurst=0\n")
    dx(m, "systemctl", "restart", "systemd-journald")
    dx(m, "systemctl", "daemon-reload")
    dx(m, "systemctl", "restart", "nca.service")

    def ready():
        s = nca(m, "status", check=False)
        return isinstance(s, dict) and s.get("local", {}).get("view_age_ms", 10 ** 9) < 15000 and lib.lease_row(m)
    lib.wait_until(f"{m} daemon ready", ready, 120, 3)
    if shim:
        pid = dx(m, "systemctl", "show", "nca.service", "-p", "MainPID", "--value").strip()
        maps = dx(m, "cat", f"/proc/{pid}/maps")
        if "sec047-clock-step.so" not in maps:
            raise RuntimeError("the clock step shim is not loaded in the daemon of " + m)


def deploy(resources, wait="240s"):
    body = json.dumps({"resources": [{"kind": "app", "spec": r} for r in resources]})
    dx("m1", "sh", "-c", "cat >/tmp/sec047-deploy.json", input=body)
    out = dx("m1", "nca", "--json", "deploy", "-f", "/tmp/sec047-deploy.json", "--wait", wait, timeout=400)
    return out


def pods(app):
    return nca("m1", "app", "pods", app)["items"]


def server_spec(role, code):
    return {"id": SERVERS[role], "image": IMAGE, "command": ["python3", "-u", "-c", code, "server", str(PORT)], "port": PORT,
            "reserved_cpu": 0.05, "reserved_memory": "64Mi", "stop_timeout": "1s", "requires": {"sec047": role}}


def client_spec(tag, role, code, targets):
    grants = []
    for r in RECEIVERS:
        grants += [SERVERS[r], SERVERS[r] + "/udp"]
    return {"id": "c" + tag, "image": IMAGE, "command": ["python3", "-u", "-c", code, "client", tag, str(PORT), ",".join(targets)],
            "port": None, "reserved_cpu": 0.05, "reserved_memory": "64Mi", "stop_timeout": "1s",
            "requires": {"sec047": role}, "connects_to": grants}


def setup():
    code = open(os.path.join(HERE, "pod.py")).read()
    lib.wait_until("nine active machines", lambda: len([m for m in nca("m1", "machines")["items"] if m["state"] == "active"]) == 9, 120, 3)
    for m, role in ROLES.items():
        nca("m1", "machine", "label", mid(m), f"sec047={role}")
    so = os.path.join(OUT, "clock_step.so")
    subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror", "-o", so,
                    os.path.join(HERE, "clock_step.c"), "-ldl"], check=True)
    lib.run("docker", "cp", so, f"{ctr('m9')}:/usr/local/lib/sec047-clock-step.so")
    for m in DEBUG:
        configure_receiver(m, shim=(m == "m9"))
    log("receivers configured", load=lib.loadavg())
    deploy([server_spec(r, code) for r in RECEIVERS])
    lib.wait_until("servers ready", lambda: all(len(pods(a)) == 1 and pods(a)[0]["ready"] for a in SERVERS.values()), 180, 3)
    ips = {r: pods(a)[0]["addresses"][0] for r, a in SERVERS.items()}
    for r, a in SERVERS.items():
        assert pods(a)[0]["machine_id"] == mid(RECEIVERS[r]), (a, pods(a)[0]["machine_id"])
    targets = [ips[r] for r in RECEIVERS]
    deploy([client_spec("w", "w", code, targets), client_spec("h", "h", code, targets)])
    lib.wait_until("clients ready", lambda: all(len(pods(a)) == 1 and pods(a)[0]["ready"] for a in ("cw", "ch")), 180, 3)
    cw, ch = pods("cw")[0], pods("ch")[0]
    assert cw["machine_id"] == mid("m4") and ch["machine_id"] == mid("m5")
    TL["ips"] = {"servers": ips, "w": cw["addresses"][0], "h": ch["addresses"][0]}
    TL["pods"] = {"cw": cw["id"], "ch": ch["id"], **{a: pods(a)[0]["id"] for a in SERVERS.values()}}
    TL["wg_keys"] = {m: dx(m, "wg", "show", "nca-wg", "public-key").strip() for m in ("m4", "m5")}
    TL["machine_ids"] = {m: mid(m) for m in ("m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8", "m9")}
    mark("setup-done")


def start_background():
    targets = ",".join(f"{r}={ip(m)}" for r, m in RECEIVERS.items())
    for tag, m in (("w", "m4"), ("h", "m5")):
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "rpc.py"), ctr(m), os.path.join(OUT, f"rpc-{tag}.jsonl"), targets],
                             stderr=open(os.path.join(OUT, f"rpc-{tag}.err"), "w"))
        PROCS.append(p)
    for m in DEBUG:
        f = open(os.path.join(OUT, f"gossip-{m}.txt"), "w")
        e = open(os.path.join(OUT, f"gossip-{m}.err"), "w")
        p = subprocess.Popen(["docker", "exec", ctr(m), "tcpdump", "--immediate-mode", "-p", "-i", "eth0", "-nn", "-tt", "-l", "-q",
                              "udp", "and", "dst", "port", "7400"], stdout=f, stderr=e)
        PROCS.append(p)

    def wg_sampler():
        with open(os.path.join(OUT, "wg.jsonl"), "w", buffering=1) as f:
            while not THREADS_STOP.is_set():
                for m in DEBUG:
                    try:
                        text = dx(m, "wg", "show", "nca-wg", "transfer", timeout=20)
                        rows = {l.split()[0]: [int(l.split()[1]), int(l.split()[2])] for l in text.splitlines() if l.strip()}
                        f.write(json.dumps({"t": lib.wall_ns(), "m": m, "peers": rows}) + "\n")
                    except Exception as e:  # a sample may fail while a daemon restarts
                        f.write(json.dumps({"t": lib.wall_ns(), "m": m, "err": type(e).__name__}) + "\n")
                THREADS_STOP.wait(3)

    def status_sampler():
        with open(os.path.join(OUT, "status.jsonl"), "w", buffering=1) as f:
            while not THREADS_STOP.is_set():
                for m in ["m4"] + DEBUG:
                    try:
                        s = nca(m, "status", timeout=20, check=False)
                        loc = s.get("local", {}) if isinstance(s, dict) else {}
                        f.write(json.dumps({"t": lib.wall_ns(), "m": m, "view_age_ms": loc.get("view_age_ms"), "leader": loc.get("leader"),
                                            "unit": s.get("unit") if isinstance(s, dict) else None}) + "\n")
                    except Exception as e:
                        f.write(json.dumps({"t": lib.wall_ns(), "m": m, "err": type(e).__name__}) + "\n")
                THREADS_STOP.wait(15)

    def stall_monitor():
        """The host's own stalls: a sleep of 0.1 s that took longer. Every container shares the VM, so a stall of the VM
        freezes them all (see analyse.py: a bound missed inside a stall is reported with it)."""
        with open(os.path.join(OUT, "stalls.jsonl"), "w", buffering=1) as f:
            last = time.monotonic()
            while not THREADS_STOP.is_set():
                time.sleep(0.1)
                now = time.monotonic()
                if now - last > 0.5:
                    f.write(json.dumps({"t": lib.wall_ns(), "gap_s": round(now - last - 0.1, 3)}) + "\n")
                last = now

    for fn in (wg_sampler, status_sampler, stall_monitor):
        t = threading.Thread(target=fn, daemon=True)
        t.start()


# ------------------------------------------------------------------ the steps

def lease_lines(m, since_ns):
    return [lib.parse_lease_line(r) for r in lib.journal(m, "worker authorization accepted", since_ns)]


def raft_entry(removed_id, voters=VOTERS):
    """The RemoveMachine entry of `removed_id` in the voters' Raft logs: {voter: {idx, at, force}}."""
    found = {}
    for v in voters:
        text = dx(v, "sqlite3", "-readonly", "/var/lib/nca/raft.db",
                  "select idx, hex(entry) from log order by idx desc limit 80", timeout=60, check=False)
        for line in text.splitlines():
            idx, _, h = line.partition("|")
            try:
                node = json.loads(bytes.fromhex(h))
            except ValueError:
                continue
            stack = [node]
            while stack:
                n = stack.pop()
                if isinstance(n, dict):
                    cmd = n.get("command")
                    if isinstance(cmd, dict) and cmd.get("type") == "remove_machine" and str(cmd.get("id")).lstrip("0") == removed_id.lstrip("0") and "at" in n:
                        found[v] = {"idx": int(idx), "at_ms": n["at"], "force": cmd.get("force")}
                    stack.extend(n.values())
                elif isinstance(n, list):
                    stack.extend(n)
    return found


def isolate():
    t_before = lib.wall_ns()
    for m in ISOLATED:
        lib.cut(m, VOTERS)
    t_after = lib.wall_ns()
    TL["T0"] = {"before_ns": t_before, "after_ns": t_after}
    mark("receivers-cut", t0_before_ns=t_before, t0_after_ns=t_after)
    time.sleep(4)
    leases = {}
    for m in ISOLATED:
        rows = lease_lines(m, t_before - 120 * 10 ** 9)
        started = [r for r in rows if r[0] <= t_after + 1 * 10 ** 9]
        last = started[-1]
        leases[m] = {"journal_ns": last[0], "issued_at": last[1], "started_ms": last[2],
                     # the original expiry the spec speaks of: issuance start + the 15 min validity (equal to the logged
                     # deadline on the product; a build that stretches the validity logs a later one)
                     "deadline_boot_ms": last[2] + 900_000, "deadline_logged_ms": last[3],
                     "saved": lib.lease_row(m)}
        leases[m]["deadline_wall_ms"] = leases[m]["deadline_boot_ms"] + lib.clock_offset_ms()
    TL["leases"] = leases
    TL["clock_offset_ms_start"] = lib.clock_offset_ms()
    mark("leases-read", leases=leases)
    # Proof of the cut, after the first seconds: the voters do not answer, the cut table has dropped packets.
    proof = {}

    def probe(m, v):
        proof[f"{m}->{v}"] = lib.reachable(m, v)
    threads = [threading.Thread(target=probe, args=(m, v)) for m in ISOLATED for v in VOTERS]
    [t.start() for t in threads]
    [t.join() for t in threads]
    TL["isolation_proof_early"] = {"curl(exit, http)": proof, "dropped(in,out)": {m: lib.cut_counters(m) for m in ISOLATED}}
    mark("isolation-proof-early", **TL["isolation_proof_early"])
    return t_after


def revoke(t0_ns):
    sleep_until(t0_ns + T_CUT_W * 10 ** 9, "the cut of W")
    TL["W_lease_saved_before_cut"] = lib.lease_row("m4")
    lib.cut("m4", VOTERS)
    mark("W-cut", saved_lease=TL["W_lease_saved_before_cut"])
    time.sleep(5)
    t_b = lib.wall_ns()
    out = nca("m1", "machine", "remove", mid("m4"), "--force")
    t_a = lib.wall_ns()
    entries = raft_entry(mid("m4"))
    mark("W-removed", cli_before_ns=t_b, cli_after_ns=t_a, answer=out, raft=entries)
    TL["C_ns"] = min(e["at_ms"] for e in entries.values()) * 10 ** 6 if entries else t_b
    TL["C_source"] = "raft-at" if entries else "cli-before"
    save()
    machines = [m["id"] for m in nca("m1", "machines")["items"]]
    TL["W_listed_after_removal"] = mid("m4") in machines
    TL["cw_pods_after_removal"] = [(p["id"], p["state"], p["machine_id"]) for p in pods("cw")]
    mark("W-removal-state", listed=TL["W_listed_after_removal"], cw_pods=TL["cw_pods_after_removal"])


def restart_ri2(t0_ns):
    sleep_until(t0_ns + T_RESTART * 10 ** 9, "the restart of Ri2")
    before = lib.lease_row("m8")
    t_b = lib.wall_ns()
    dx("m8", "systemctl", "restart", "nca.service", timeout=120)
    lib.wait_until("m8 daemon active", lambda: dx("m8", "systemctl", "is-active", "nca.service", check=False).strip() == "active", 60, 1)
    t_a = lib.wall_ns()
    time.sleep(3)
    after = lib.lease_row("m8")
    mark("Ri2-restarted", before_ns=t_b, after_ns=t_a, saved_before=before, saved_after=after,
         boot_same=before["boot_id"] == after["boot_id"])


def step_ri3(t0_ns):
    sleep_until(t0_ns + T_STEP * 10 ** 9, "the clock step of Ri3")
    t_b = lib.wall_ns()
    dx("m9", "sh", "-c", "echo 3600 > /run/sec047-step")
    time.sleep(4)
    rows = lib.journal("m9", "SEC047 fixture", t_b - 10 ** 9)
    mark("Ri3-stepped", before_ns=t_b, shim_lines=[(int(r["__REALTIME_TIMESTAMP"]) * 1000, r["MESSAGE"][:100]) for r in rows])


def final_proofs_and_heal():
    proof = {}

    def probe(m, v):
        proof[f"{m}->{v}"] = lib.reachable(m, v)
    threads = [threading.Thread(target=probe, args=(m, v)) for m in ISOLATED for v in VOTERS]
    [t.start() for t in threads]
    [t.join() for t in threads]
    TL["isolation_proof_late"] = {"curl(exit, http)": proof, "dropped(in,out)": {m: lib.cut_counters(m) for m in ISOLATED}}
    t_b = lib.wall_ns()
    for m in ISOLATED:
        lib.heal(m)
    t_a = lib.wall_ns()
    mark("receivers-healed", before_ns=t_b, after_ns=t_a, **TL["isolation_proof_late"])
    return t_b


def collect_pod_logs():
    for app, m in [("s-c", "m6"), ("s-1", "m7"), ("s-2", "m8"), ("s-3", "m9"), ("cw", "m4"), ("ch", "m5")]:
        cid = dx(m, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}}', check=False)
        ids = [l.split()[0] for l in cid.splitlines() if l.split()[1:] and l.split()[1].startswith(app + "/")]
        text = "".join(dx(m, "docker", "logs", i, check=False, timeout=300) for i in ids[:1])
        with open(os.path.join(OUT, f"pod-{app}.log"), "w") as f:
            f.write(text)


def collect():
    """Raw material of the run: journals, pod logs, captures, wg and status samples."""
    THREADS_STOP.set()
    for m in DEBUG:
        subprocess.run(["docker", "exec", ctr(m), "pkill", "-INT", "-x", "tcpdump"], capture_output=True)
    time.sleep(2)
    for p in PROCS:
        if p.poll() is None:
            p.terminate()
    for p in PROCS:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
    for m in DEBUG:
        rows = lib.journal(m, "swim: authenticated packet accepted|worker authorization accepted|SEC047 fixture|WARN|ERROR", None, timeout=300)
        with open(os.path.join(OUT, f"journal-{m}.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps({"ts": int(r["__REALTIME_TIMESTAMP"]) * 1000, "msg": r["MESSAGE"][:300]}) + "\n")
    since = TL["T0"]["before_ns"] - 300 * 10 ** 9 if "T0" in TL else None
    for m in VOTERS:
        rows = lib.journal(m, "quorum|became leader|HeartbeatWorker|audit", since, timeout=120)
        with open(os.path.join(OUT, f"voter-{m}.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps({"ts": int(r["__REALTIME_TIMESTAMP"]) * 1000, "msg": r["MESSAGE"][:260]}) + "\n")
    for m in ["m1", "m2", "m3"]:
        text = dx(m, "journalctl", "-u", "nca.service", "--no-pager", "-o", "short-iso", "-g", "machine.removed|remove", check=False, timeout=60)
        with open(os.path.join(OUT, f"audit-{m}.txt"), "w") as f:
            f.write(text[-20000:])
    TL["clock_offset_ms_end"] = lib.clock_offset_ms()
    TL["load_end"] = lib.loadavg()
    save()


def part_c():
    """Removal without --force. m7 (Ri1, healed, a normal worker again) is made idle: its server pod is removed. Then m7 is
    cut off from the voters, so it keeps trying, and `nca machine remove` (no --force) is sent. Traffic of m7: peer RPC with
    its certificate to m6 (still connected) and m5 (H), and its own daemon's gossip. No pod is left on m7, so no overlay
    traffic of m7 exists in this part."""
    log("part C starts", load=lib.loadavg())
    nca("m1", "app", "remove", "s-1", "--disconnect")
    lib.wait_until("m7 holds no pod", lambda: not any(p["machine_id"] == mid("m7") for a in ("cw", "ch", "s-c", "s-2", "s-3") for p in pods(a)), 60, 2)
    lib.wait_until("m7 has no container", lambda: "nca.alloc" not in dx("m7", "docker", "ps", "--format", "{{.Labels}}"), 60, 2)
    targets = f"c={ip('m6')},h={ip('m5')}"
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "rpc.py"), ctr("m7"), os.path.join(OUT, "rpc-m7.jsonl"), targets],
                         stderr=open(os.path.join(OUT, "rpc-m7.err"), "w"))
    PROCS.append(p)
    time.sleep(40)
    lib.cut("m7", VOTERS)
    mark("C-m7-cut")
    time.sleep(5)
    t_b = lib.wall_ns()
    out = nca("m1", "machine", "remove", mid("m7"), check=False)
    t_a = lib.wall_ns()
    mark("C-remove-sent", cli_before_ns=t_b, cli_after_ns=t_a, answer=out if isinstance(out, (dict, str)) else str(out))
    state = None
    deadline = time.monotonic() + 90
    entries = {}
    while time.monotonic() < deadline:
        items = nca("m1", "machines")["items"]
        row = [m for m in items if m["id"] == mid("m7")]
        state = row[0]["state"] if row else "removed"
        entries = raft_entry(mid("m7"))
        if entries or not row:
            break
        time.sleep(2)
    TL["C_part_c"] = {"state_end": state, "raft": entries, "cli_before_ns": t_b, "cli_after_ns": t_a}
    if entries:
        TL["C_part_c"]["commit_ns"] = min(e["at_ms"] for e in entries.values()) * 10 ** 6
        TL["C_part_c"]["force"] = {v: e["force"] for v, e in entries.items()}
    mark("C-removal-observed", **TL["C_part_c"])
    time.sleep(75)
    mark("C-end")


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--stop-after", choices=["baseline"])
    ap.add_argument("--no-part-c", action="store_true")
    ap.add_argument("--rehearse", action="store_true", help="test of the harness: short timeline, heal before any expiry, no verdict")
    args = ap.parse_args()
    global T_CUT_W, T_RESTART, T_STEP, RECOVERY
    if args.rehearse:
        T_CUT_W, T_RESTART, T_STEP, RECOVERY = 60, 80, 100, 40
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=False)
    TL["start"] = {"load": lib.loadavg(), "clock_offset_ms": lib.clock_offset_ms()}
    mark("start", uptime=open("/proc/uptime").read().split()[0])
    full = args.stop_after is None
    try:
        setup()
        start_background()
        t_end = lib.wall_ns() + 120 * 10 ** 9
        sleep_until(t_end, "the baseline")
        mark("baseline-end")
        if full:
            t0 = isolate()
            revoke(t0)
            restart_ri2(t0)
            step_ri3(t0)
            d_max = max(v["deadline_wall_ms"] for v in TL["leases"].values()) * 10 ** 6
            if args.rehearse:
                sleep_until(t0 + 130 * 10 ** 9, "the rehearsal's heal")
            else:
                sleep_until(d_max + POST_EXPIRY * 10 ** 9, "the expiry and 90 s after it")
            t_heal = final_proofs_and_heal()
            sleep_until(t_heal + RECOVERY * 10 ** 9, "the recovery")
            mark("main-end")
            collect_pod_logs()
            if not args.no_part_c:
                part_c()
    finally:
        try:
            if not full:
                collect_pod_logs()
            collect()
        except Exception as e:  # keep what exists
            log("collect failed", error=repr(e))
        for m in ISOLATED + ["m4", "m7"]:
            subprocess.run(["docker", "exec", ctr(m), "nft", "delete", "table", "inet", "sec047_cut"], capture_output=True)
    if full:
        import analyse
        sys.exit(analyse.main(OUT))


if __name__ == "__main__":
    main()
