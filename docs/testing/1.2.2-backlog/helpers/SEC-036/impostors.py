#!/usr/bin/env python3
"""SEC-036 server-side checks: what the daemon, the joiner, the SDK and the CLI do as TLS *clients* when the server shows
a worker's certificate or another certificate that must not be accepted.

    python3 impostors.py all     # certificates, impostor servers, the five dialers, the stop

The impostors are TLS servers on the network's gateway address (``helpers/SEC-004/impostor.py``, which does the TLS work
over memory buffers and logs one JSON line per connection: handshake result, decrypted bytes, request lines). A daemon
is made to dial one by a NAT rule inside its machine container (the dialed address is redirected), as SEC-004 did.

Cases (every certificate covers the names that are dialed, so a case is refused for the defect it carries and not for its
name, except C2, which is about the name):
  W1  a real worker's certificate and key (worker m3), chain leaf + worker CA: what a worker's own TLS server shows
  W2  the same leaf, chain leaf + the cluster CA certificate (public): a worker leaf that names the right CA
  W3  a certificate of the worker CA that claims a controller's name, unit and addresses
  C1  the cluster CA, controller's name and unit, expired
  C2  the cluster CA, the right unit, names that are not the dialed ones
  C3  the cluster CA, the right names, extended key usage clientAuth only: a client certificate used as a server certificate
  C4  a CA of another cluster, the right names
  C5  control: the cluster CA, the right names and usage, valid: the dialer must accept it
"""

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
import matrix as M  # noqa: E402
import pki  # noqa: E402
from lib import live  # noqa: E402

OUT = M.OUT
GW = f"{live.SUBNET}.1"
IMPOSTOR = os.path.join(HERE, "..", "SEC-004", "impostor.py")
PORTS = {"W1": 17461, "W2": 17462, "W3": 17463, "C1": 17464, "C2": 17465, "C3": 17466, "C4": 17467, "C5": 17468}
DESC = {"W1": "worker m3's own certificate, chain leaf + worker CA",
        "W2": "worker m3's leaf, chain leaf + cluster CA certificate",
        "W3": "worker-CA certificate claiming controller m1's name, unit, names and addresses",
        "C1": "cluster-CA controller certificate, expired",
        "C2": "cluster-CA controller certificate, names that are not the dialed ones",
        "C3": "cluster-CA controller certificate, clientAuth only (no serverAuth)",
        "C4": "controller certificate of another cluster's CA",
        "C5": "control: valid cluster-CA controller certificate, right names"}
IMP_DIR = os.path.join(lib.STORE, "imp")
PROCS = []
NEEDLES = os.path.join(IMP_DIR, "needles.json")


def log(*a):
    M.log(*a)


def ips():
    return [live.ip_of(m) for m in ("m1", "m2", "m3", "m4", "m5", "m6")] + [GW]


# ================================================================ certificates and servers

def make_chains():
    os.makedirs(IMP_DIR, mode=0o700, exist_ok=True)
    cca, wca = M.load_ca("ca"), M.load_ca("wca")
    other = pki.new_ca("nca cluster CA sec036-other")
    now = pki.dt.datetime.now(pki.dt.timezone.utc).replace(microsecond=0)
    leafs = {}
    leafs["W1"] = (lib.get("cert-m3.pem"), lib.get("key-m3.pem"), wca.cert_pem)
    leafs["W2"] = (lib.get("cert-m3.pem"), lib.get("key-m3.pem"), cca.cert_pem)
    c, k = pki.mint(wca, 1, control=True, ips=ips())
    leafs["W3"] = (c, k, wca.cert_pem)
    c, k = pki.mint(cca, 1, control=True, ips=ips(), not_before=now - pki.dt.timedelta(days=3), not_after=now - pki.dt.timedelta(hours=1))
    leafs["C1"] = (c, k, cca.cert_pem)
    c, k = pki.mint(cca, 1, control=True, names=["wrong.example.invalid"], ips=[])
    leafs["C2"] = (c, k, cca.cert_pem)
    c, k = pki.mint(cca, 1, control=True, ips=ips(), server_auth=False, client_auth=True)
    leafs["C3"] = (c, k, cca.cert_pem)
    c, k = pki.mint(other, 1, control=True, ips=ips())
    leafs["C4"] = (c, k, other.cert_pem)
    c, k = pki.mint(cca, 1, control=True, ips=ips())
    leafs["C5"] = (c, k, cca.cert_pem)
    for case, (cert, key, ca) in leafs.items():
        with open(os.path.join(IMP_DIR, f"{case}.pem"), "wb") as f:
            f.write(cert + ca)
        fd = os.open(os.path.join(IMP_DIR, f"{case}.key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, key)
        os.close(fd)
        log(f"#   {case} ({DESC[case]}): leaf {pki.describe(cert)}")
    # the admin key is in the needle file so that a request an impostor decrypts is saved with the key redacted
    fd = os.open(NEEDLES, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, json.dumps({"groups": {"secret": {"admin_key": live.api_key()}}}).encode())
    os.close(fd)


def start_servers():
    for case, port in PORTS.items():
        lg = os.path.join(IMP_DIR, f"{case}.jsonl")
        open(lg, "w").close()
        p = subprocess.Popen([sys.executable, "-I", IMPOSTOR, "serve", "--listen", f"{GW}:{port}",
                              "--cert", os.path.join(IMP_DIR, f"{case}.pem"), "--key", os.path.join(IMP_DIR, f"{case}.key"),
                              "--log", lg, "--needles", NEEDLES, "--label", case],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        PROCS.append(p)
        assert p.stdout.readline().startswith(b"listening"), case


def stop_servers():
    for p in PROCS:
        p.terminate()
    for p in PROCS:
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


def records(case, since, peer=None):
    out = []
    for line in open(os.path.join(IMP_DIR, f"{case}.jsonl")):
        r = json.loads(line)
        if r["t_open"] >= since and (peer is None or r["peer"] == peer):
            out.append(r)
    return out


def summ(recs):
    hs = [r["handshake"] for r in recs]
    return {"connections": len(recs), "handshake_ok": sum(1 for h in hs if h == "ok"),
            "failures": sorted(set(h for h in hs if h != "ok")), "app_bytes": sum(r["app_bytes"] for r in recs),
            "request_lines": sum(r["request_lines"] for r in recs), "authorization_headers": sum(r["authorization_headers"] for r in recs),
            "key_in_decrypted_bytes": sum(sum(g.values()) for r in recs for g in r["needles_app"].values()),
            "raw_rx_bytes_per_conn": sorted(set(r["raw_rx_total"] for r in recs))[:4], "sni": sorted(set(str(r["sni"]) for r in recs))}


RESULT_ROWS = []


def judge(dialer, case, s, extra=""):
    """An impostor case is refused when the dialer connected, no handshake completed and the impostor read no
    decrypted byte; the control is accepted when a handshake completed and a request line arrived."""
    if case == "C5":
        ok = s["handshake_ok"] >= 1 and s["request_lines"] >= 1
        what = "accepted by the dialer (the control)"
    else:
        ok = s["connections"] >= 1 and s["handshake_ok"] == 0 and s["app_bytes"] == 0 and s["request_lines"] == 0
        what = "refused"
    RESULT_ROWS.append({"dialer": dialer, "case": case, "desc": DESC[case], "ok": ok, "summary": s, "extra": extra})
    M.result(f"{dialer}: {case} ({DESC[case]}) is {what}", ok,
             f"{s['connections']} connection(s), {s['handshake_ok']} handshake(s) completed, failures {s['failures']}, "
             f"{s['app_bytes']} decrypted bytes, {s['request_lines']} request line(s), {s['authorization_headers']} Authorization header(s)"
             + (f"; {extra}" if extra else ""))
    return ok


# ================================================================ dialers: the daemons

RULES = {}   # machine -> the NAT rules this check added (removed one by one: the inner Docker's own rules stay)


def redirect(machine, targets, port):
    unredirect(machine)
    specs = [f"-p tcp -d {ip} --dport 7400 -j DNAT --to-destination {GW}:{port}" for ip in targets]
    for sp in specs:
        rc, out, err = lib.dxs(machine, f"iptables -t nat -I OUTPUT 1 {sp}")
        assert rc == 0, err
    RULES[machine] = specs


def unredirect(machine):
    for sp in RULES.pop(machine, []):
        lib.dxs(machine, f"iptables -t nat -D OUTPUT {sp}")


def journal_tls(machine, since_epoch):
    rc, out, _ = lib.dxs(machine, f"journalctl -u nca --since @{int(since_epoch)} --no-pager -o cat")
    lines = [l for l in out.splitlines() if any(w in l.lower() for w in ("tls", "certificate", "handshake", "unknownissuer", "alert"))]
    return len(out.splitlines()), lines


def wait_socket(machine):
    lib.wait_until(f"socket on {machine}", lambda: lib.dx(machine, "test -S /run/nca/nca.sock")[0] == 0, 60, 2)


def dial_daemon(machine, cases, targets, trigger=None, settle=12):
    """A running daemon dials one of the impostors, case after case: the NAT rule is set, the daemon restarted (so that
    every peer connection is new), the daemon given ``settle`` seconds, ``trigger`` run once if there is one."""
    me = live.ip_of(machine)
    for case in cases:
        t0 = time.time()
        redirect(machine, targets, PORTS[case])
        lib.dxs(machine, "systemctl restart nca")
        wait_socket(machine)
        extra = ""
        if trigger:
            time.sleep(4)
            extra = trigger(case)
        time.sleep(settle)
        n_lines, tls_lines = journal_tls(machine, t0)
        s = summ(records(case, t0, me))
        distinct = sorted(set(l[:140] for l in tls_lines))[:3]
        judge(f"{machine} daemon", case, s, (extra + "; " if extra else "") + f"journal: {n_lines} lines, {len(tls_lines)} on TLS/certificates {distinct}")
        unredirect(machine)
    # leave the machine as it was
    lib.dxs(machine, "systemctl restart nca")
    wait_socket(machine)


def phase_worker_daemon(cases):
    # worker m3's daemon dials its voters: every voter address is redirected
    targets = [live.ip_of(m) for m in ("m1", "m2", "m4")]
    dial_daemon("m3", cases, targets)
    # the worker is served by its voters again
    time.sleep(10)
    ages = []
    for _ in range(15):
        rc, js, _ = lib.nca_json("m3", "status")
        ages.append(js["local"]["view_age_ms"])
        time.sleep(3)
    M.result("worker m3 is served by its voters again once the redirect is removed (`nca status` on m3: the age of its last view answer falls back within 45 s, never above 60 s)",
             max(ages) < 60000 and any(y < x for x, y in zip(ages, ages[1:])), f"view_age_ms samples every 3 s: {ages}")


def phase_controller_daemon(cases):
    rc, st, _ = lib.nca_json("m1", "cluster", "status")
    leader = int(st["leader_id"], 16)
    follower = next(m for m in ("m4", "m2") if M.MACHINES[m] != leader)
    others = [m for m in ("m1", "m2", "m4") if m != follower]
    log(f"# controller daemon under test: {follower} (a voter that is not the leader; leader is machine {leader}); it dials {others}")

    def trigger(case):
        rc, out, err = lib.dx(follower, "timeout 60 nca --json secret set s36viafollower --value-stdin", input=b"s36-via-follower")
        return f"a write through {follower} exited {rc} ({(err or out).decode()[:90].strip()!r})"
    dial_daemon(follower, cases, [live.ip_of(m) for m in others], trigger=trigger, settle=6)
    # nothing the impostors showed was committed
    n = lib.dxs("m1", f"sqlite3 -readonly {lib.DATA}/state.db \"select count(*) from secret where name='s36viafollower'\"")[1].strip()
    M.result("the write that went to an impostor was not committed (the controller's daemon did not accept the certificate)", n == "0",
             f"rows named s36viafollower on m1: {n}")
    rc, st, _ = lib.nca_json("m1", "cluster", "status")
    M.result("the Raft group has its quorum and a leader after the redirects are removed", rc == 0 and st["quorum_available"],
             f"leader {st['leader_id']}, voters {st['voter_ids']}")


def phase_joiner(cases):
    # m6 left the cluster; it is made a fresh uninitialised machine again
    rc, out, err = lib.dxs("m6", "nca uninstall --purge >/dev/null 2>&1; nca install >/dev/null 2>&1; echo done")
    wait_socket("m6")
    rc, tok, _ = lib.nca_json("m1", "machine", "invite", "--role", "worker")
    token = tok["value"]
    before = [m["id"] for m in lib.nca_json("m1", "machines")[1]["items"]]
    # the real controllers are made unreachable for the joiner, so that the impostor is the only peer it can try
    block = [f"-p tcp -d {live.ip_of(m)} --dport 7400 -j REJECT" for m in ("m1", "m2", "m4")]
    for sp in block:
        lib.dxs("m6", f"iptables -I OUTPUT {sp}")
    for case in cases:
        t0 = time.time()
        t1 = time.monotonic()
        rc, out, err = lib.dx("m6", f"timeout 90 nca join --peer {GW}:{PORTS[case]} --token-stdin", input=(token + "\n").encode(), timeout=120)
        dt = time.monotonic() - t1
        msg = (err or out).decode().strip()
        assert token not in msg
        s = summ(records(case, t0, live.ip_of("m6")))
        idrows = lib.dxs("m6", f"sqlite3 -readonly {lib.DATA}/local.db \"select key from identity order by key\"")[1].split()
        judge("joining machine m6", case, s, f"`nca join` exit {rc} in {dt:.1f} s: {msg[:230]!r}; identity rows after: {idrows}")
    for sp in block:
        lib.dxs("m6", f"iptables -D OUTPUT {sp}")
    after = [m["id"] for m in lib.nca_json("m1", "machines")[1]["items"]]
    M.result("the cluster's machine table is unchanged by the refused join attempts", before == after, f"{len(before)} machines before, {len(after)} after")
    # the token was never used: the real peer takes it
    rc, out, err = lib.dx("m6", f"nca --json join --peer {live.ip_of('m1')}:7400 --token-stdin", input=(token + "\n").encode(), timeout=120)
    M.result("control: the same token, the same joiner, the real controller: the join succeeds (the refused attempts did not use or burn it)", rc == 0,
             f"exit {rc}")
    del token


# ================================================================ dialers: the SDK and the CLI

SDK_SCRIPT = r'''
import os, sys
import nabedra_container_apps as nca
key = os.environ["NCA_API_KEY"]
try:
    c = nca.Cluster(sys.argv[1], api_key=key, timeout="10s")
    s = c.status()
    print("RESULT accepted", type(s).__name__)
except Exception as e:
    print("RESULT", type(e).__name__, str(e)[:260].replace(key, "[key]"))
'''


def sdk_run(endpoint):
    cmd = ["docker", "exec", "-i", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_API_KEY={live.api_key()}", f"{lib.PREFIX}-client",
           "python3", "-", endpoint]
    r = subprocess.run(cmd, input=SDK_SCRIPT.encode(), capture_output=True, timeout=120)
    out = r.stdout.decode().strip().splitlines()
    return (out[-1] if out else r.stderr.decode()[-200:]).replace(live.api_key(), "[key]")


def cli_run(case_name, endpoint):
    """`nca context add` dials the endpoint (it reads /v3/info) and keeps the context only if that works;
    when it does, `nca machines` through the context is a second dial."""
    key = live.api_key().encode() + b"\n"
    rc, out, err = lib.dx("m1", f"timeout 60 nca --json context add {case_name} --endpoint {endpoint} --api-key-stdin", input=key, timeout=90)
    msg = (err or out).decode().strip().replace(live.api_key(), "[key]")
    if rc != 0:
        return rc, "context add: " + msg
    rc, out, err = lib.dx("m1", f"timeout 60 nca --context {case_name} --json machines", timeout=90)
    return rc, "machines: " + (err or out).decode().strip().replace(live.api_key(), "[key]")


def phase_sdk_cli(cases):
    real = f"https://{live.ip_of('m2')}:7400"
    out = sdk_run(real)
    M.result("control: the SDK reaches the real cluster with the same key and CA", "RESULT accepted" in out, out[:120])
    rc, msg = cli_run("s36real", real)
    M.result("control: the CLI reaches the real cluster with the same key and CA", rc == 0, f"exit {rc}")
    for case in cases:
        t0 = time.time()
        out = sdk_run(f"https://{GW}:{PORTS[case]}")
        s = summ(records(case, t0))   # the impostor of a case is dialed by one client at a time: every connection of the window
        judge("Python SDK", case, s, f"SDK: {out[:200]!r}")
        t0 = time.time()
        rc, msg = cli_run(f"s36{case.lower()}", f"https://{GW}:{PORTS[case]}")
        s = summ(records(case, t0))
        judge("nca CLI", case, s, f"CLI exit {rc}: {msg[:200]!r}")
    lib.dxs("m1", "rm -f /root/.config/nca/contexts.json")


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    M.log(f"# impostors load average at the start {lib.load_avg()}; {lib.now()}")
    log("# certificates of the impostors (public facts only):")
    make_chains()
    start_servers()
    refuse = ["W1", "W2", "W3", "C1", "C2", "C3", "C4"]
    try:
        phase_sdk_cli(refuse + ["C5"])
        phase_worker_daemon(refuse + ["C5"])
        phase_controller_daemon(["W1", "W2", "W3", "C1", "C3", "C4", "C5"])
        phase_joiner(refuse)
    finally:
        stop_servers()
        for m in list(RULES):
            unredirect(m)
        with open(os.path.join(OUT, "impostors.json"), "w") as f:
            json.dump(RESULT_ROWS, f, indent=1)
    M.log(f"# impostors load average at the end {lib.load_avg()}; {lib.now()}")
    M.log(f"# impostors: {sum(1 for _, ok in M.RESULTS if ok)} HOLDS, {sum(1 for _, ok in M.RESULTS if not ok)} FAILS")


if __name__ == "__main__":
    main()
