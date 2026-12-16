#!/usr/bin/env python3
"""COR-071 on a live cluster: pod traffic keeps its source address.

Runs on the WSL host against a cluster made by ``live prepare`` and ``live enroll`` (m1, m2, m4 controllers, m3
worker). Usage: ``run.py OUT_DIR product|control``  (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX,
LIVE_SUBNET_PREFIX). ``product`` exits 0 when every check holds. ``control`` (a daemon that translates the source of traffic inside the pod
CIDR; the pairs of one app are skipped) exits 0 when the control did what it must: at least CONTROL_WRONG of the 18 exchanges record a wrong source.

Fixed before the run (nothing is changed after seeing a result):
  Apps (API v3, ``connects_to`` is the 1.2.2 form of ``Connection``): ``echo`` with scale 3 and
  connects_to ["client", "client/udp"], ``client`` with scale 3 and connects_to ["echo", "echo/udp"]; the two
  declarations together give both directions for TCP and UDP. Same image, same program (agent.py), port 8080.
  Precondition: the 3 pods of each app run on 3 different machines (the pod listing). Taken as the scheduler
  gives it; nothing is forced unless COR071_PLACE=labels (then machines are labelled and ``requires`` is used).
  The 18 exchanges: every client pod, from inside the pod (``docker exec`` of probe.py), to every echo pod: one TCP
  request (GET /hit) and one UDP datagram (HIT) to port 8080. The echo pod records the source address and port it
  saw and calls back to that address on port 8080 (TCP request GET /whoami, UDP datagram CB answered by ACK); the
  answer carries a random nonce of the answering process (the identity).
  An exchange PASSES when: the source the echo recorded (its own log, and in the reply) equals the client's address from the API
  (pod.addresses), the address the client's pod holds (fib_trie in the pod), and the local address of the client's
  socket; and the call back succeeded and was answered with the nonce of the client pod that made the exchange (and
  its app, client), and the client pod's own log shows the call back arriving from the echo pod's address.
  Crossing machines: client pod and echo pod on different machines (at least 12 of 18 must).
  Observed apart from the 18: pairs of one app (app ``pair``, scale 5 on 4 machines, so two share a machine), and
  traffic from a pod to a listener outside the pod CIDR (the gateway of the cluster's Docker network): there the source
  must be the machine's own address (172.31.<n>.1x), outside 100.64.0.0/10, for TCP and UDP.
"""
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
os.makedirs(OUT, exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
POD_CIDR = ipaddress.ip_network("100.64.0.0/10")
CONTROL_WRONG = 12
OUTSIDE_PORT = 9099
T0 = time.monotonic()
RAW = {"mode": MODE}
CHECKS = []
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def uptime():
    return sh(["uptime"]).stdout.strip()


def machine_name(address):
    return "m" + str(int(address.split(":")[0].split(".")[3]) - 10)


def containers(machine):
    """{pod address: container id} of the machine's inner Docker."""
    out = live.mx(machine, "sh", "-c",
                  "ids=$(docker ps -q); [ -z \"$ids\" ] || docker inspect -f '{{.Id}} {{range $k,$v := .NetworkSettings.Networks}}{{$v.IPAddress}} {{end}}' $ids")
    found = {}
    for line in out.splitlines():
        parts = line.split()
        for a in parts[1:]:
            found[a] = parts[0]
    return found


def pod_rows(cluster, app, names):
    rows = []
    for p in sorted(cluster.apps.pods(app), key=lambda p: (p.slot is None, p.slot)):
        rows.append({"id": p.id, "slot": p.slot, "machine": names.get(p.machine_id), "machine_id": p.machine_id,
                     "state": p.state, "ready": p.ready, "addresses": list(p.addresses)})
    return rows


def ready_count(cluster, app):
    return sum(1 for p in cluster.apps.pods(app) if p.ready and p.state == "ready")


def probe(machine, ctr, args):
    src = open(os.path.join(HERE, "probe.py")).read()
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "docker", "exec", "-i", ctr, "python3", "-", json.dumps(args)],
                       input=src, capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise RuntimeError(f"probe on {machine}: exit {r.returncode}: {r.stderr.strip()[:500]}")
    return json.loads(r.stdout)


def pod_log(machine, ctr):
    out = live.mx(machine, "docker", "exec", ctr, "python3", "-c",
                  "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/log').read().decode())")
    return json.loads(out)


class Outside:
    """A TCP and UDP listener on the host side of the cluster's Docker network (outside the pod CIDR)."""

    def __init__(self, host, port):
        self.seen = []
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind((host, port))
        self.tcp.listen(16)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind((host, port))
        threading.Thread(target=self._tcp, daemon=True).start()
        threading.Thread(target=self._udp, daemon=True).start()

    def _tcp(self):
        while True:
            c, (src, sport) = self.tcp.accept()
            try:
                line = c.makefile().readline().strip()
                self.seen.append({"proto": "tcp", "src": src, "sport": sport, "hello": line})
                c.sendall(f"SEEN {src} {sport}\n".encode())
            finally:
                c.close()

    def _udp(self):
        while True:
            data, (src, sport) = self.udp.recvfrom(65535)
            self.seen.append({"proto": "udp", "src": src, "sport": sport, "hello": data.decode(errors="replace")})
            self.udp.sendto(f"SEEN {src} {sport}".encode(), (src, sport))


def nft_proof(machines):
    proof = {}
    for m in machines:
        listing = live.mx(m, "nft", "list", "chain", "inet", "nca", "postrouting")
        rule = [ln.strip() for ln in listing.splitlines() if "masquerade" in ln]
        pid = live.mx(m, "sh", "-c", "pgrep -x nca | head -1", check=False).strip()
        exe = live.mx(m, "sh", "-c", f"sha256sum /proc/{pid}/exe 2>/dev/null | cut -d' ' -f1", check=False).strip() if pid else ""
        proof[m] = {"postrouting": listing, "masquerade_rules": rule, "daemon_pid": pid, "daemon_exe_sha256": exe}
        say(f"nft {m}: {rule}  daemon exe sha256 {exe[:16]}")
    return proof


def main():
    say("uptime at start:", uptime())
    RAW["uptime_start"] = uptime()
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    machines = {m.id: m for m in cluster.machines.list()}
    names = {mid: machine_name(m.address) for mid, m in machines.items()}
    RAW["machines"] = [{"id": mid, "name": names[mid], "address": m.address, "role": getattr(m, "role", None),
                        "state": getattr(m, "state", None)} for mid, m in machines.items()]
    say("machines:", json.dumps(RAW["machines"]))
    all_m = sorted(names.values())

    RAW["nft"] = nft_proof(all_m)
    hashes = {m: RAW["nft"][m]["daemon_exe_sha256"] for m in all_m}
    check("every machine runs one daemon binary (sha256 of /proc/<pid>/exe)", len(set(hashes.values())) == 1 and all(hashes.values()),
          ", ".join(f"{m}={h[:12]}" for m, h in hashes.items()))
    rules = {m: RAW["nft"][m]["masquerade_rules"] for m in all_m}
    say("postrouting masquerade rules:", json.dumps(rules))

    def app(name, targets):
        return App(name, image=IMAGE, command=["python3", "-u", "/app/agent.py"], port=8080, health="/__nca_health",
                   scale=3 if name != "pair" else 5, env={"APP": name}, connects_to=targets or None,
                   files={"/app/agent.py": open(os.path.join(HERE, "agent.py")).read()},
                   reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")

    echo = app("echo", ["client", "client/udp"])
    client = app("client", ["echo", "echo/udp"])
    say("echo connects_to", echo.connects_to, "client connects_to", client.connects_to)
    t = time.monotonic()
    cluster.deploy(echo, client).wait_ready(timeout="300s")
    live.wait_until("6 ready pods", lambda: ready_count(cluster, "echo") == 3 and ready_count(cluster, "client") == 3, 240, every=2)
    say(f"deployed, 6 pods ready after {time.monotonic() - t:.1f} s")
    placement = {a: pod_rows(cluster, a, names) for a in ("echo", "client")}
    RAW["placement"] = placement
    for a, rows in placement.items():
        for r in rows:
            say(f"placement {a} slot {r['slot']}: pod {r['id']} on {r['machine']} ({r['machine_id']}) address {r['addresses']} state {r['state']} ready {r['ready']}")
    for a, rows in placement.items():
        check(f"precondition: the 3 pods of {a} run on 3 different machines", len({r["machine"] for r in rows}) == 3 and len(rows) == 3,
              ", ".join(f"{r['id']}@{r['machine']}" for r in rows))
    time.sleep(5)  # let the policy of the new pods reach every machine

    ctr = {m: containers(m) for m in all_m}
    RAW["containers"] = {m: ctr[m] for m in all_m}

    # The 18 exchanges
    results = []
    for c in placement["client"]:
        caddr = c["addresses"][0]
        cctr = ctr[c["machine"]][caddr]
        targets = [e["addresses"][0] for e in placement["echo"]]
        t1 = time.monotonic()
        out = probe(c["machine"], cctr, {"mode": "exchange", "prefix": c["id"], "targets": targets})
        say(f"client {c['id']} on {c['machine']} ({caddr}) done in {time.monotonic() - t1:.1f} s")
        results.append((c, out))
    RAW["probe_outputs"] = [{"client": c["id"], "out": o} for c, o in results]
    echo_logs = {e["id"]: pod_log(e["machine"], ctr[e["machine"]][e["addresses"][0]]) for e in placement["echo"]}
    client_logs = {c["id"]: pod_log(c["machine"], ctr[c["machine"]][c["addresses"][0]]) for c in placement["client"]}
    RAW["echo_logs"], RAW["client_logs"] = echo_logs, client_logs

    table = evaluate(results, placement["echo"], echo_logs, client_logs, peer_app="client")
    RAW["exchanges"] = table
    finish_exchange_checks("", table, 18)

    # pairs of one app
    pair_table = None
    out_table = None
    try:
        if MODE == "product":  # the pairs of one app are an observation of the product only
            pair_table = pairs(cluster, names, all_m)
        out_table = outside(placement["client"], ctr)
    finally:
        RAW["pairs"] = pair_table
        RAW["outside"] = out_table

    RAW["nft_after"] = nft_proof(all_m)
    RAW["uptime_end"] = uptime()
    say("uptime at end:", RAW["uptime_end"])
    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1)
    write_table(table, pair_table, out_table)
    failed = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(failed)} of {len(CHECKS)} checks hold; failed: {[c['name'] for c in failed]}")
    if MODE == "control":
        wrong = sum(1 for r in table if r["seen_log"] and r["seen_log"] != [r["client_api"]])
        lost = sum(1 for r in table if not r["seen_log"])
        ok = wrong >= CONTROL_WRONG
        say(f"CONTROL: a wrong source recorded in {wrong} of {len(table)} exchanges, no source recorded (exchange lost) in {lost}, "
            f"{sum(r['ok'] for r in table)} of {len(table)} pass the product check (the control needs a wrong source in at least {CONTROL_WRONG}): "
            f"{'as required' if ok else 'NOT as required'}")
        return 0 if ok else 1
    return 0 if not failed else 1


def evaluate(results, echo_pods, echo_logs, client_logs, peer_app):
    by_addr = {e["addresses"][0]: e for e in echo_pods}
    table = []
    n = 0
    for c, out in results:
        me = out["me"]
        caddr = c["addresses"][0]
        for row in out["rows"]:
            n += 1
            e = by_addr[row["target"]]
            reply = row.get("reply") if isinstance(row.get("reply"), dict) else {}
            seen_log = [x for x in echo_logs[e["id"]]["echo"] if x["xid"] == row["xid"] and x["proto"] == row["proto"]]
            seen_srcs = sorted({x["src"] for x in seen_log})
            cb = reply.get("callback", {}) or {}
            ans = cb.get("answer", {}) or {}
            recv = [x for x in client_logs[c["id"]]["recv"] if x.get("xid") == row["xid"] and x["proto"] == row["proto"]]
            local = row.get("local", [None])[0]
            src_ok = bool(seen_srcs) and seen_srcs == [caddr] and reply.get("src") == caddr and local == caddr and caddr in me["own"]
            cb_ok = bool(cb.get("ok")) and ans.get("nonce") == me["nonce"] and ans.get("app") == peer_app and caddr in ans.get("own", []) \
                and bool(recv) and all(x["src"] == e["addresses"][0] for x in recv)
            table.append({
                "n": n, "proto": row["proto"], "client": c["id"], "client_machine": c["machine"], "client_api": caddr,
                "client_inpod": me["own"], "client_local": row.get("local"), "echo": e["id"], "echo_machine": e["machine"],
                "echo_api": e["addresses"][0], "seen_log": seen_srcs, "seen_reply": reply.get("src"), "seen_sport": reply.get("sport"),
                "cb_ok": bool(cb.get("ok")), "cb_nonce_match": ans.get("nonce") == me["nonce"], "cb_answer_app": ans.get("app"),
                "cb_answer_own": ans.get("own"), "cb_tries": cb.get("attempts"), "client_recv_from": sorted({x["src"] for x in recv}),
                "udp_tries": row.get("tries"), "error": row.get("error"),
                "cross": c["machine"] != e["machine"], "src_ok": src_ok, "cb_ok_all": cb_ok, "ok": src_ok and cb_ok})
    return table


def finish_exchange_checks(label, table, expected_n):
    for proto in ("tcp", "udp"):
        rows = [r for r in table if r["proto"] == proto]
        say(f"{label}{proto}: {sum(r['ok'] for r in rows)} of {len(rows)} exchanges pass")
    for r in table:
        say(f"{label}#{r['n']} {r['proto']} {r['client']}@{r['client_machine']} -> {r['echo']}@{r['echo_machine']} cross={r['cross']} "
            f"client_api={r['client_api']} inpod={r['client_inpod']} local={r['client_local']} echo_saw={r['seen_log']} "
            f"reply_src={r['seen_reply']} cb_ok={r['cb_ok']} nonce={r['cb_nonce_match']} src_ok={r['src_ok']} ok={r['ok']}"
            + (f" error={r['error']}" if r['error'] else ""))
    check(f"{label}{expected_n} exchanges were made", len(table) == expected_n, str(len(table)))
    crossing = sum(1 for r in table if r["cross"])
    check(f"{label}at least 12 of the {expected_n} exchanges cross machines", crossing >= 12, f"{crossing} cross, {len(table) - crossing} same machine")
    check(f"{label}the source the echo recorded equals the client's own address in {expected_n} of {expected_n} (API, in-pod, socket)",
          sum(r["src_ok"] for r in table) == expected_n, f"{sum(r['src_ok'] for r in table)} of {len(table)}")
    check(f"{label}the call back reaches the same client pod (nonce) in {expected_n} of {expected_n}",
          sum(r["cb_ok_all"] for r in table) == expected_n, f"{sum(r['cb_ok_all'] for r in table)} of {len(table)}")
    check(f"{label}{expected_n} of {expected_n} exchanges pass both", sum(r["ok"] for r in table) == expected_n, f"{sum(r['ok'] for r in table)} of {len(table)}")


def pairs(cluster, names, all_m):
    say("--- pairs of one app (app pair, scale 5)")
    pa = App("pair", image=IMAGE, command=["python3", "-u", "/app/agent.py"], port=8080, health="/__nca_health", scale=5,
             env={"APP": "pair"}, files={"/app/agent.py": open(os.path.join(HERE, "agent.py")).read()},
             reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")
    cluster.deploy(pa).wait_ready(timeout="300s")
    live.wait_until("5 ready pair pods", lambda: ready_count(cluster, "pair") == 5, 240, every=2)
    rows = pod_rows(cluster, "pair", names)
    for r in rows:
        say(f"placement pair slot {r['slot']}: pod {r['id']} on {r['machine']} address {r['addresses']}")
    time.sleep(5)
    bym = {}
    for r in rows:
        bym.setdefault(r["machine"], []).append(r)
    shared = [m for m, v in bym.items() if len(v) >= 2]
    check("pair: two pods of one app share a machine and one is elsewhere", bool(shared) and len(bym) >= 2,
          {m: [r["id"] for r in v] for m, v in bym.items()}.__repr__())
    if not shared:
        return None
    a, b = bym[shared[0]][:2]
    other = [r for r in rows if r["machine"] != shared[0]]
    c = other[0]
    ctr = {m: containers(m) for m in all_m}
    plan = [(a, [b, c]), (b, [a, c]), (c, [a])]
    results = []
    for src_pod, dsts in plan:
        out = probe(src_pod["machine"], ctr[src_pod["machine"]][src_pod["addresses"][0]],
                    {"mode": "exchange", "prefix": "p-" + src_pod["id"], "targets": [d["addresses"][0] for d in dsts]})
        results.append((src_pod, out))
    echo_logs = {r["id"]: pod_log(r["machine"], ctr[r["machine"]][r["addresses"][0]]) for r in rows}
    table = evaluate(results, rows, echo_logs, echo_logs, peer_app="pair")
    # in evaluate, "client_logs" is looked up by the source pod id: all pair pods are in echo_logs
    same = [r for r in table if not r["cross"]]
    cross = [r for r in table if r["cross"]]
    for r in table:
        say(f"pair #{r['n']} {r['proto']} {r['client']}@{r['client_machine']} -> {r['echo']}@{r['echo_machine']} cross={r['cross']} "
            f"client_api={r['client_api']} local={r['client_local']} echo_saw={r['seen_log']} cb_ok={r['cb_ok']} nonce={r['cb_nonce_match']} ok={r['ok']}"
            + (f" error={r['error']}" if r['error'] else ""))
    check("pair: pod to pod inside one app on one machine keeps the source (TCP and UDP)", len(same) == 4 and all(r["ok"] for r in same),
          f"{sum(r['ok'] for r in same)} of {len(same)}")
    check("pair: pod to pod inside one app across machines keeps the source (TCP and UDP)", len(cross) == 6 and all(r["ok"] for r in cross),
          f"{sum(r['ok'] for r in cross)} of {len(cross)}")
    return {"placement": rows, "exchanges": table}


def outside(client_pods, ctr):
    say("--- traffic to an address outside the pod CIDR")
    gw = sh(["docker", "network", "inspect", f"{live.PREFIX}-net", "-f", "{{range .IPAM.Config}}{{.Gateway}}{{end}}"]).stdout.strip()
    srv = Outside(gw, OUTSIDE_PORT)
    say(f"listener outside the pod CIDR at {gw}:{OUTSIDE_PORT} (tcp and udp)")
    table = []
    for c in client_pods:
        caddr = c["addresses"][0]
        out = probe(c["machine"], ctr[c["machine"]][caddr], {"mode": "outside", "prefix": c["id"], "host": gw, "port": OUTSIDE_PORT})
        for row in out["rows"]:
            seen = row.get("reply", "")
            src = seen.split()[1] if seen.startswith("SEEN") else None
            want = live.ip_of(c["machine"])
            translated = src is not None and ipaddress.ip_address(src) not in POD_CIDR and src != caddr
            table.append({"proto": row["proto"], "client": c["id"], "machine": c["machine"], "client_addr": caddr, "client_local": row.get("local"),
                          "listener_saw": src, "machine_address": want, "translated": translated, "is_machine_address": src == want,
                          "error": row.get("error")})
            say(f"outside {row['proto']} {c['id']}@{c['machine']} pod {caddr} local {row.get('local')} -> listener saw {src} (machine {want}) {row.get('error', '')}")
    time.sleep(0.5)
    check("outside: traffic from a pod to an address outside the pod CIDR leaves with the machine's address (TCP and UDP, 3 pods)",
          len(table) == 6 and all(r["translated"] and r["is_machine_address"] for r in table),
          f"{sum(r['translated'] and r['is_machine_address'] for r in table)} of {len(table)}")
    return {"gateway": gw, "listener_log": srv.seen, "exchanges": table}


def write_table(table, pair_table, out_table):
    with open(os.path.join(OUT, "exchanges.tsv"), "w") as f:
        cols = ["n", "proto", "client", "client_machine", "client_api", "client_inpod", "client_local", "echo", "echo_machine", "echo_api",
                "seen_log", "seen_reply", "cb_ok", "cb_nonce_match", "cb_answer_app", "cb_tries", "client_recv_from", "udp_tries", "cross", "src_ok", "ok"]
        f.write("\t".join(cols) + "\n")
        for r in table + ((pair_table or {}).get("exchanges") or []):
            f.write("\t".join(str(r.get(c)) for c in cols) + "\n")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # keep what was gathered
        say("ABORTED:", repr(e))
        json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
        json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1)
        raise
