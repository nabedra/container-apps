#!/usr/bin/env python3
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-083/run.py: the process is `nca`; the machines' own probes on port 80 are not requests of a client (READINGS).
"""COR-083 on a live cluster: the ingress passes the client's address in X-Forwarded-For.

Runs on the WSL host against a cluster made by ``enroll.sh`` (m1 init and ingress, m2 joined with --ingress,
m3 worker without ingress) and two client containers c1 (<subnet>.41) and c2 (<subnet>.42) made by ``run.sh``.
They are on the fixture network, are not machines of the cluster, and send the requests.

Fixed before the run (the definitions the checks use):
  * the 400 requests: 2 clients x 2 routes x 2 ingress machines x 50. Routes: ``plain.test`` with
    ``https=False`` (HTTP, port 80) and ``secure.test`` with ``https="internal"`` (HTTPS, port 443, certificate not
    verified), both on app ``echo`` (2 pods). In each (client, route, machine) group 25 of the 50 requests, chosen
    with a fixed seed, carry the line ``X-Forwarded-For: 192.0.2.1``. A new connection for each request.
  * a request is GOOD when: status 200 and the echo is present; the last entry of the last ``X-Forwarded-For``
    line the backend received (entries split at commas, white space removed) equals the client's fixed address
    (also equal to the local address of the client's socket); the forged value 192.0.2.1 is not the last entry
    (if it appears at all it is before the last); the ``X-Forwarded-Proto`` lines the backend received are exactly one,
    equal to the scheme used (``http`` on the plain route, ``https`` on the internal one).
  * pass: 400 of 400 GOOD.
  * the extra variants, the True route, the app at zero pods and the pod placement are reported, not counted
    in the 400.
The backend (backend.py) echoes every header line as received. The admin key is never printed or written.
Usage: run.py OUT_DIR (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX).
"""
import collections
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import live  # noqa: E402
import client as cl  # noqa: E402

from nabedra_container_apps import App, Autoscale, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
FORGED = "192.0.2.1"
N = 50
INGRESS = ["m1", "m2"]
CLIENTS = {"c1": f"{live.SUBNET}.41", "c2": f"{live.SUBNET}.42"}
ROUTES = {
    "plain": {"host": "plain.test", "scheme": "http", "port": 80},
    "secure": {"host": "secure.test", "scheme": "https", "port": 443},
}
SLEEPY = {"plain": "sleepy.test", "secure": "sleepy-s.test"}
ACME = "acme.test"

T0 = time.monotonic()
RAW = {}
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


def ip(m):
    return live.ip_of(m)


def cname(c):
    return f"{live.PREFIX}-{c}"


def run_client(c, tasks, parallel=False, timeout=900):
    """Run tasks inside client container c; one record per task."""
    r = subprocess.run(["docker", "exec", "-i", cname(c), "python3", "/client.py"],
                       input=json.dumps({"tasks": tasks, "parallel": parallel}), capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"client {c} exited {r.returncode}: {r.stderr[:400]}")
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


def task(machine, route, target, lines=(), host=None, **kw):
    spec = ROUTES[route] if route in ROUTES else {"host": host, "scheme": "http", "port": 80}
    t = {"machine": machine, "route": route, "ip": ip(machine), "port": spec["port"], "scheme": spec["scheme"],
         "host": host or spec["host"], "target": target, "lines": list(lines)}
    t.update(kw)
    return t


def split_line(line):
    name, _, value = line.partition(":")
    return name.strip(), value.strip()


def lines_named(raw, name):
    return [split_line(x)[1] for x in raw if split_line(x)[0].lower() == name.lower()]


def judge(rec, client_addr, scheme):
    """GOOD / not, with the reason and the parsed header values."""
    e = rec.get("echo")
    j = {"ok": False}
    if rec.get("status") != 200 or not e:
        j["why"] = f"status {rec.get('status')} {rec.get('error', '')}"[:120]
        return j
    xs = lines_named(e["raw_headers"], "x-forwarded-for")
    entries = [p.strip() for line in xs for p in line.split(",")]
    protos = lines_named(e["raw_headers"], "x-forwarded-proto")
    last = entries[-1] if entries else None
    j.update(xff_lines=xs, entries=entries, last=last, protos=protos,
             forged_present=FORGED in entries,
             last_is_client=(last == client_addr and rec.get("local", [None])[0] == client_addr),
             forged_not_last=(last != FORGED),
             forged_only_before=all(i < len(entries) - 1 for i, p in enumerate(entries) if p == FORGED),
             proto_ok=(protos == [scheme]))
    j["ok"] = j["last_is_client"] and j["forged_not_last"] and j["forged_only_before"] and j["proto_ok"]
    if not j["ok"]:
        j["why"] = f"last={last!r} xff={xs} proto={protos} local={rec.get('local')}"[:200]
    return j


def containers_of(app):
    """[(machine, container id)] of the app's pods on the machines (inner Docker, env APP_NAME)."""
    found = []
    for m in ("m1", "m2", "m3"):
        for cid in live.mx(m, "docker", "ps", "-q", check=False).split():
            env = live.mx(m, "docker", "inspect", "-f", "{{json .Config.Env}}", cid, check=False)
            if f'"APP_NAME={app}"' in env:
                found.append((m, cid))
    return found


def req_lines(app):
    """Number of REQ lines (requests answered, the daemon's health probes left out) in the logs of the app's pods."""
    n = 0
    for m, cid in containers_of(app):
        n += sum(1 for line in live.mx(m, "docker", "logs", cid, check=False).splitlines()
                 if line.startswith("REQ") and not line.split(" ", 2)[2].startswith('"/__nca_health'))
    return n


SRC = open(os.path.join(HERE, "backend.py")).read()


def app(name, routes, **kw):
    return App(name, image=IMAGE, command=["python3", "-u", "-c", SRC], port=8080, health="/__nca_health",
               env={"APP_NAME": name}, routes=routes, reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s", **kw)


def machine_names(cluster):
    """(machine id -> "m<n>", list of machine descriptions)."""
    names, info = {}, []
    for m in cluster.machines.list():
        host = m.address.split(":")[0]
        nm = "m" + str(int(host.rsplit(".", 1)[1]) - 10)
        names[m.id] = nm
        info.append({"name": nm, "id": m.id, "address": m.address, "role": getattr(m, "role", None),
                     "ingress": getattr(m, "ingress", None), "state": getattr(m, "state", None)})
    return names, info


def pods_of(cluster, mach_name, a):
    return [{"id": p.id, "machine": mach_name.get(p.machine_id, p.machine_id), "state": p.state, "ready": p.ready,
             "addresses": list(p.addresses)} for p in cluster.apps.pods(a)]


def redirect_part(cluster, mach_name):
    # ---- reported apart: https=True and the redirect, plain HTTP to the internal route ----
    acme = app("acme", [Route(ACME, https=True)], scale=1)
    secure_before = req_lines("echo")
    t = time.monotonic()
    cluster.deploy(acme).wait_ready(timeout="300s")
    live.wait_until("acme pod ready", lambda: any(p.ready and p.state == "ready" for p in cluster.apps.pods("acme")), 240, every=2)
    say(f"acme deployed after {time.monotonic() - t:.1f} s; pods", pods_of(cluster, mach_name, "acme"))
    acme_probe = []
    deadline = time.monotonic() + 120
    seen = {}
    while time.monotonic() < deadline and len(seen) < 2:
        for m in INGRESS:
            if m in seen:
                continue
            rec = cl.request(task(m, "acme", "/probe", host=ACME, timeout=5))
            acme_probe.append(rec)
            if rec.get("status") == 308:
                seen[m] = rec
        time.sleep(2)
    acme_before = req_lines("acme")
    red = []
    for m in INGRESS:
        for c in CLIENTS:
            red.append(task(m, "acme", f"/redir?c={c}&m={m}", [f"X-Forwarded-For: {FORGED}"], host=ACME, label="True route, HTTP", client=c))
            red.append(task(m, "secure", f"/redir?c={c}&m={m}", [f"X-Forwarded-For: {FORGED}"], host="secure.test", label="internal route, HTTP", client=c, port=80, scheme="http"))
    rrows = []
    for c in CLIENTS:
        rrows += run_client(c, [x for x in red if x["client"] == c])
    tls = []
    for m in INGRESS:
        tls.append(cl.request(task(m, "acme", "/tls", host=ACME, scheme="https", port=443, timeout=10, label="True route, HTTPS handshake")))
    acme_after = req_lines("acme")
    secure_after = req_lines("echo")
    RAW["redirects"] = rrows
    RAW["acme_tls"] = tls
    for x in rrows:
        loc = [v for k, v in (x.get("reply_headers") or []) if k.lower() == "location"]
        say("  redirect |", x["label"], "|", x["machine"], "|", x["client"], "| status", x.get("status") or x.get("error"), "| Location", loc, "| echo present", bool(x.get("echo")))
    for x in tls:
        say("  TLS to the True route on", x["machine"], "->", x.get("status") or x.get("error"))
    say(f"REQ lines in the logs of the acme pod: before {acme_before}, after {acme_after}; of echo pods: before {secure_before}, after {secure_after}")
    check("reported: HTTP requests to the https=True and the internal routes got a redirect and no pod answered",
          all(x.get("status") == 308 and not x.get("echo") for x in rrows) and acme_before == acme_after == 0 and secure_before == secure_after,
          f"statuses {dict(collections.Counter(x.get('status') or x.get('error') for x in rrows))}")


def main():
    cluster = Cluster(f"https://{ip('m2')}:7400", api_key=live.api_key())
    mach_name, mach_info = machine_names(cluster)
    RAW["machines"] = mach_info
    say("machines:", json.dumps(mach_info))
    by = {m["name"]: m for m in mach_info}
    check("m1 and m2 are ingress machines, m3 is not (machine list)",
          by["m1"]["ingress"] is True and by["m2"]["ingress"] is True and by["m3"]["ingress"] is False,
          ", ".join(f"{k}={by[k]['ingress']}" for k in ("m1", "m2", "m3")))

    # clients: fixed addresses on the fixture network, not machines of the cluster
    machine_ips = {m["address"].split(":")[0] for m in mach_info}
    net = f"{live.PREFIX}-net"
    info = {}
    for c, caddr in CLIENTS.items():
        got = subprocess.run(["docker", "inspect", "-f", "{{(index .NetworkSettings.Networks \"" + net + "\").IPAddress}}", cname(c)],
                             capture_output=True, text=True).stdout.strip()
        own = subprocess.run(["docker", "exec", cname(c), "sh", "-c", "hostname -i; command -v nca || echo no-nca; ls /run/nca 2>&1 | head -1; ps -e | wc -l"],
                             capture_output=True, text=True).stdout.split("\n")
        info[c] = {"docker_ip": got, "inside": own}
        say(f"client {c}: fixed address {caddr}, docker says {got}, inside the container: {own}")
    RAW["clients"] = info
    check("two client containers have the fixed addresses and are not cluster machines",
          all(info[c]["docker_ip"] == CLIENTS[c] for c in CLIENTS) and not (set(CLIENTS.values()) & machine_ips)
          and all("no-nca" in info[c]["inside"] for c in CLIENTS),
          f"{CLIENTS}; machines {sorted(machine_ips)}")

    # NAT rules of the ingress machines
    nat = {}
    for m in INGRESS:
        rules = live.mx(m, "iptables", "-t", "nat", "-S", check=False).splitlines()
        nat[m] = [x for x in rules if re.search(r"DNAT|SNAT|MASQUERADE|REDIRECT", x)]
        say(f"{m}: nat rules with DNAT/SNAT/MASQUERADE/REDIRECT: {len(nat[m])}; touching port 80 or 443: "
            f"{[x for x in nat[m] if re.search(r'--dport (80|443)\b|:(80|443)\b', x)]}")
    RAW["nat_rules"] = nat

    # deploy echo
    echo = app("echo", [Route("plain.test", https=False), Route("secure.test", https="internal")], scale=2)
    say("routes of echo:", [(r.id, r.https) for r in echo.routes])
    t = time.monotonic()
    cluster.deploy(echo).wait_ready(timeout="300s")
    live.wait_until("2 ready pods", lambda: sum(1 for p in cluster.apps.pods("echo") if p.ready and p.state == "ready") == 2, 240, every=2)
    say(f"echo deployed, 2 pods ready after {time.monotonic() - t:.1f} s")

    pods = pods_of(cluster, mach_name, "echo")
    RAW["echo_pods_before"] = pods
    say("pods of echo:", json.dumps(pods))
    addr_machine = {a: p["machine"] for p in pods for a in p["addresses"]}
    place = {m: {"local": sum(1 for p in pods if p["machine"] == m), "remote": sum(1 for p in pods if p["machine"] != m)} for m in INGRESS}
    say("placement seen from each ingress machine:", place)
    if not all(v["local"] >= 1 and v["remote"] >= 1 for v in place.values()):
        check("each ingress machine has a ready pod of echo on its own machine and one on another machine", False, str(place))
        raise SystemExit("placement does not allow local and remote pods; no request sent")
    check("each ingress machine has a ready pod of echo on its own machine and one on another machine", True, str(place))

    # routes loaded on both ingress machines (probes from this host; not part of the 400)
    probes = []
    state = {}
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        for m in INGRESS:
            for r in ROUTES:
                if state.get((m, r)):
                    continue
                rec = cl.request(task(m, r, "/probe", timeout=5))
                probes.append(rec)
                state[(m, r)] = rec.get("status") == 200 and (rec.get("echo") or {}).get("app") == "echo"
        if all(state.get((m, r)) for m in INGRESS for r in ROUTES):
            break
        time.sleep(2)
    RAW["probes"] = probes
    say(f"probes: {len(probes)} requests from the host, ready: { {f'{m}/{r}': v for (m, r), v in state.items()} }")
    if not all(state.get((m, r)) for m in INGRESS for r in ROUTES):
        raise SystemExit("routes not served on both machines after 240 s; no request of the check sent")

    # the proxy's own view of a connection: hold one request open from each client and read ss on the machine
    holds = {}

    def hold(c, m, r):
        holds[(c, m, r)] = run_client(c, [task(m, r, f"/hold?c={c}", hold_s=6, timeout=30)])[0]

    ths = [threading.Thread(target=hold, args=("c1", "m1", "plain")), threading.Thread(target=hold, args=("c2", "m2", "secure"))]
    for th in ths:
        th.start()
    time.sleep(3)
    ss = {}
    for m, port in (("m1", 80), ("m2", 443)):
        ss[m] = live.mx(m, "ss", "-tnpH", "state", "established", "(", "sport", "=", f":{port}", ")", check=False).strip().splitlines()
        say(f"ss on {m} while a client holds a request open on port {port}:", ss[m])
    for th in ths:
        th.join()
    RAW["ss"] = ss
    RAW["holds"] = {f"{c}/{m}/{r}": {"status": v.get("status"), "local": v.get("local"), "error": v.get("error")} for (c, m, r), v in holds.items()}
    ok_ss = True
    for (m, port, c) in (("m1", 80, "c1"), ("m2", 443, "c2")):
        ok_ss &= any(CLIENTS[c] in line and f":{port} " in line and '"nca' in line for line in ss[m])
    check("proxy connection: ss on the ingress machine shows the held connection, peer = the client's address, process nca",
          ok_ss, str({m: ss[m] for m in ss}))

    # capture of SYNs on the ingress machines during the 400
    for m in INGRESS:
        live.mx(m, "sh", "-c", "rm -f /tmp/cor083-syn.txt; "
                "nohup tcpdump -i any -nn -l 'tcp[tcpflags] & (tcp-syn|tcp-ack) == tcp-syn and (dst port 80 or dst port 443)' "
                ">/tmp/cor083-syn.txt 2>/tmp/cor083-syn.err &", check=False)
    time.sleep(2)

    # the 400
    rng = random.Random(20261216)
    forged_sets = {(c, m, r): set(rng.sample(range(N), N // 2)) for c in CLIENTS for m in INGRESS for r in ROUTES}
    tasks_by = {c: [] for c in CLIENTS}
    for c in CLIENTS:
        for i in range(N):
            for m in INGRESS:
                for r in ROUTES:
                    forged = i in forged_sets[(c, m, r)]
                    tasks_by[c].append(task(m, r, f"/echo?c={c}&m={m}&r={r}&i={i}", [f"X-Forwarded-For: {FORGED}"] if forged else [],
                                            label="criteria", client=c, i=i, forged=forged))
    rows = []
    load_start = open("/proc/loadavg").read().split()[:3]
    for c in CLIENTS:
        t = time.monotonic()
        rows += run_client(c, tasks_by[c])
        say(f"client {c}: {len(tasks_by[c])} requests in {time.monotonic() - t:.1f} s")
    time.sleep(1)
    syn = {}
    for m in INGRESS:
        live.mx(m, "sh", "-c", "pkill tcpdump; sleep 1", check=False)
        syn[m] = live.mx(m, "cat", "/tmp/cor083-syn.txt", check=False).splitlines()
    pat = re.compile(r"IP (\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.(\d+):")
    syn_tuples = {m: collections.Counter() for m in INGRESS}
    for m in INGRESS:
        for line in syn[m]:
            mt = pat.search(line)
            if mt:
                syn_tuples[m][(mt.group(1), int(mt.group(2)), mt.group(3), int(mt.group(4)))] += 1
    with open(os.path.join(OUT, "syn-capture.txt"), "w") as f:
        for m in INGRESS:
            f.write(f"## {m}\n" + "\n".join(syn[m]) + "\n")

    for r in rows:
        e = r.get("echo") or {}
        r["pod_machine"] = addr_machine.get(e.get("addr"))
        r["pod_local"] = (r["pod_machine"] == r["machine"]) if r["pod_machine"] else None
        r["judge"] = judge(r, CLIENTS[r["client"]], ROUTES[r["route"]]["scheme"])
    with open(os.path.join(OUT, "requests.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")

    good = lambda rs: sum(1 for r in rs if r["judge"]["ok"])  # noqa: E731
    say("group table: client route machine | sent forged | GOOD | pods local/remote | forged present at pod")
    for c in CLIENTS:
        for r_ in ROUTES:
            for m in INGRESS:
                rs = [r for r in rows if r["client"] == c and r["route"] == r_ and r["machine"] == m]
                say(f"  {c} {r_:6} {m} | {len(rs)} {sum(1 for r in rs if r['forged'])} | {good(rs)} | "
                    f"{sum(1 for r in rs if r['pod_local'])}/{sum(1 for r in rs if r['pod_local'] is False)} | "
                    f"{sum(1 for r in rs if r['judge'].get('forged_present'))}")
    forged_rows = [r for r in rows if r["forged"]]
    plain_rows = [r for r in rows if not r["forged"]]
    check("400 requests sent (200 with the forged header, 200 without)", len(rows) == 400 and len(forged_rows) == 200 and len(plain_rows) == 200,
          f"{len(rows)} sent, {len(forged_rows)} forged")
    check("400 of 400 requests GOOD (last X-Forwarded-For entry = the client's address, forged value not last, X-Forwarded-Proto = scheme)",
          good(rows) == 400, f"{good(rows)} of {len(rows)}")
    check("200 of 200 forged requests GOOD", good(forged_rows) == 200, f"{good(forged_rows)} of {len(forged_rows)}")
    check("200 of 200 requests without the header GOOD", good(plain_rows) == 200, f"{good(plain_rows)} of {len(plain_rows)}")
    for m in INGRESS:
        rs = [r for r in rows if r["machine"] == m]
        check(f"{m}: 200 of 200 GOOD", good(rs) == len(rs) == 200, f"{good(rs)} of {len(rs)}")
    for c in CLIENTS:
        rs = [r for r in rows if r["client"] == c]
        check(f"{c} (address {CLIENTS[c]}): 200 of 200 GOOD", good(rs) == len(rs) == 200, f"{good(rs)} of {len(rs)}")
    for r_, spec in ROUTES.items():
        rs = [r for r in rows if r["route"] == r_]
        check(f"route {r_} ({spec['host']}): 200 of 200 GOOD, X-Forwarded-Proto {spec['scheme']} in {sum(1 for r in rs if r['judge'].get('proto_ok'))} of {len(rs)}",
              good(rs) == len(rs) == 200 and all(r["judge"].get("proto_ok") for r in rs), f"{good(rs)} of {len(rs)}")
    check("the client's socket address was the fixed address in 400 of 400 requests",
          sum(1 for r in rows if r.get("local") and r["local"][0] == CLIENTS[r["client"]]) == 400,
          f"{sum(1 for r in rows if r.get('local') and r['local'][0] == CLIENTS[r['client']])} of 400")
    fp = sum(1 for r in forged_rows if r["judge"].get("forged_present"))
    say(f"forged value present anywhere in X-Forwarded-For at the pod: {fp} of {len(forged_rows)} forged requests, "
        f"{sum(1 for r in plain_rows if r['judge'].get('forged_present'))} of {len(plain_rows)} others")
    say("number of X-Forwarded-For lines at the pod:", dict(collections.Counter(len(r['judge'].get('xff_lines', [])) for r in rows)),
        "entries:", dict(collections.Counter(len(r['judge'].get('entries', [])) for r in rows)))
    # local and remote pods
    for m in INGRESS:
        for flag, label in ((True, "pod on this machine"), (False, "pod on another machine")):
            for forged in (True, False):
                rs = [r for r in rows if r["machine"] == m and r["pod_local"] is flag and r["forged"] is forged]
                say(f"  {m} {label}, {'forged' if forged else 'not forged'}: {len(rs)} requests, GOOD {good(rs)}")
        l = [r for r in rows if r["machine"] == m and r["pod_local"] is True]
        rm = [r for r in rows if r["machine"] == m and r["pod_local"] is False]
        check(f"{m}: requests served by a pod on the same machine ({len(l)}) and by a pod on another machine ({len(rm)}) both occur, all GOOD",
              len(l) > 0 and len(rm) > 0 and good(l) == len(l) and good(rm) == len(rm), f"local GOOD {good(l)}/{len(l)}, remote GOOD {good(rm)}/{len(rm)}")
    unknown = [r for r in rows if r["pod_local"] is None]
    check("every answering pod address maps to a pod listed by the API", not unknown, f"{len(unknown)} unmapped")
    say("pod peer address (what the pod saw on its connection):",
        dict(collections.Counter((r["machine"], "local" if r["pod_local"] else "remote", (r.get("echo") or {}).get("peer")) for r in rows)))
    # the capture
    for m in INGRESS:
        want = {(CLIENTS[r["client"]], r["local"][1], ip(m), ROUTES[r["route"]]["port"]) for r in rows if r["machine"] == m and r.get("local")}
        have = set(syn_tuples[m])
        sources = collections.Counter(k[0] for k in have if not (k[0].startswith("100.64.") and k[3] == 80))  # not the machine probes
        check(f"capture on {m}: a SYN from the client's own address and port exists for {len(want & have)} of {len(want)} requests; sources seen {dict(sources)}",
              want <= have and set(sources) <= set(CLIENTS.values()), f"{len(want & have)} of {len(want)}; other sources: {sorted(set(sources) - set(CLIENTS.values()))}")
    pods_after = pods_of(cluster, mach_name, "echo")
    RAW["echo_pods_after"] = pods_after
    check("the two pods of echo stayed ready on the same machines during the 400",
          [(p['id'], p['machine'], p['ready']) for p in pods] == [(p['id'], p['machine'], p['ready']) for p in pods_after],
          f"{[(p['id'], p['machine'], p['ready']) for p in pods_after]}")
    load_end = open("/proc/loadavg").read().split()[:3]
    say(f"load average at the start of the 400 {load_start}, after {load_end}")

    # ---- reported apart: variants of the header (not counted) ----
    def v_lines(route):
        other = "http" if route == "secure" else "https"
        return [
            ("forged XFF (the plain value)", [f"X-Forwarded-For: {FORGED}"]),
            ("two X-Forwarded-For lines", [f"X-Forwarded-For: {FORGED}", "X-Forwarded-For: 192.0.2.2"]),
            ("list of values in one line", [f"X-Forwarded-For: {FORGED}, 192.0.2.2, 192.0.2.3"]),
            ("empty value", ["X-Forwarded-For:"]),
            ("lower case name", [f"x-forwarded-for: {FORGED}"]),
            ("forged X-Forwarded-Proto", [f"X-Forwarded-Proto: {other}"]),
            ("forged X-Real-IP", ["X-Real-IP: 192.0.2.7"]),
            ("forged Forwarded", ["Forwarded: for=192.0.2.8;proto=https;by=192.0.2.9"]),
            ("IPv6 looking value", ["X-Forwarded-For: 2001:db8::1"]),
            ("IPv6 with brackets and port", ["X-Forwarded-For: [2001:db8::2]:4711"]),
            ("IPv4-mapped IPv6 value", ["X-Forwarded-For: ::ffff:192.0.2.1"]),
            ("forged X-Forwarded-Host", ["X-Forwarded-Host: evil.test"]),
            ("all of them together", [f"X-Forwarded-For: {FORGED}", f"X-Forwarded-Proto: {other}", "X-Real-IP: 192.0.2.7",
                                       "Forwarded: for=192.0.2.8", "X-Forwarded-Host: evil.test"]),
        ]

    vt = []
    for m in INGRESS:
        for r_ in ROUTES:
            for label, lines in v_lines(r_):
                for rep in (1, 2):
                    vt.append(task(m, r_, f"/variant?m={m}&r={r_}&rep={rep}", lines, label=label, client="c1", i=rep))
    vrows = run_client("c1", vt)
    for r in vrows:
        e = r.get("echo") or {}
        r["pod_machine"] = addr_machine.get(e.get("addr"))
        r["pod_local"] = (r["pod_machine"] == r["machine"]) if r["pod_machine"] else None
    with open(os.path.join(OUT, "variants.jsonl"), "w") as f:
        for r in vrows:
            f.write(json.dumps(r) + "\n")

    def classify(sent, raw):
        n, v = split_line(sent)
        recv = [(x, *split_line(x)) for x in raw]
        if any(x.rstrip() == sent.rstrip() for x, _, _ in recv):
            return "identical"
        if any(nn.lower() == n.lower() and vv == v for _, nn, vv in recv):
            return "same value, name written differently"
        if any(nn.lower() == n.lower() for _, nn, vv in recv):
            return "name present, value different"
        return "absent"

    say("variants (reported, not counted): label | route | machine | rep | status | per sent line: classification | X-Forwarded-For lines received | X-Forwarded-Proto | other forwarding lines received")
    summary = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    for r in vrows:
        e = r.get("echo") or {}
        raw = e.get("raw_headers", [])
        cls = [classify(s, raw) for s in r["lines"]]
        for s, c_ in zip(r["lines"], cls):
            summary[(r["label"], r["route"])][s][c_] += 1
        fwd = [x for x in raw if split_line(x)[0].lower() in ("x-real-ip", "forwarded", "x-forwarded-host", "via")]
        say("  v |", r["label"], "|", r["route"], "|", r["machine"], "|", r["i"], "|", r.get("status") or r.get("error"), "|", cls, "|",
            lines_named(raw, "x-forwarded-for"), "|", lines_named(raw, "x-forwarded-proto"), "|", fwd)
    RAW["variant_summary"] = {f"{k[0]} / {k[1]}": {s: dict(c_) for s, c_ in v.items()} for k, v in summary.items()}
    vlast = {}
    for r in vrows:
        j = judge(r, CLIENTS["c1"], ROUTES[r["route"]]["scheme"])
        vlast.setdefault((r["label"], r["route"]), []).append(j.get("last") if j.get("last") is not None else "(none)")
    say("variants: last X-Forwarded-For entry received per variant and route:",
        {f"{k[0]} / {k[1]}": dict(collections.Counter(v)) for k, v in vlast.items()})
    say(f"variants: {len(vrows)} requests, statuses {dict(collections.Counter(str(r.get('status') or r.get('error')) for r in vrows))}")

    redirect_part(cluster, mach_name)

    # ---- reported apart: an app at zero pods ----
    sleepy = app("sleepy", [Route(SLEEPY["plain"], https=False), Route(SLEEPY["secure"], https="internal")],
                 scale=Autoscale(min=0, max=1, scale_down_cooldown="30s"))
    cluster.deploy(sleepy).wait_ready(timeout="300s")
    say("sleepy deployed")

    def wait_zero():
        t = time.monotonic()
        zero = 0
        while time.monotonic() - t < 360:
            n = len(containers_of("sleepy"))
            zero = zero + 1 if n == 0 else 0
            if zero >= 2:
                say(f"sleepy at zero pods after {time.monotonic() - t:.0f} s")
                return True
            time.sleep(6)
        say("sleepy did not reach zero pods in 360 s; containers:", containers_of("sleepy"))
        return False

    wake = []
    for c, m in (("c1", "m1"), ("c2", "m2")):
        asleep = wait_zero()
        tl = []
        for r_ in ROUTES:
            for forged in (True, False):
                spec = ROUTES[r_]
                tl.append({"machine": m, "route": r_, "ip": ip(m), "port": spec["port"], "scheme": spec["scheme"], "host": SLEEPY[r_],
                           "target": f"/wake?c={c}&m={m}&r={r_}&f={int(forged)}", "client": c, "forged": forged, "timeout": 90,
                           "lines": [f"X-Forwarded-For: {FORGED}"] if forged else [], "label": "wake"})
        t = time.monotonic()
        res = run_client(c, tl, parallel=True, timeout=300)
        say(f"wake round via {m} from {c}: asleep before={asleep}, {len(res)} requests done in {time.monotonic() - t:.1f} s")
        for x in res:
            x["asleep_before"] = asleep
            j = judge(x, CLIENTS[c], ROUTES[x["route"]]["scheme"])
            x["judge"] = j
            e = x.get("echo") or {}
            say("  wake |", c, m, x["route"], "forged" if x["forged"] else "plain", "| status", x.get("status") or x.get("error"), "|", x.get("ms"), "ms | pod", e.get("pod"),
                "| raw headers at the pod:", e.get("raw_headers"))
            say("        judged like the 400:", "GOOD" if j["ok"] else "NOT GOOD " + j.get("why", ""))
        wake += res
    RAW["wake"] = wake
    with open(os.path.join(OUT, "wake.jsonl"), "w") as f:
        for x in wake:
            f.write(json.dumps(x) + "\n")

    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
    failed = [c for c in CHECKS if not c["ok"]]
    say(f"checks: {len(CHECKS) - len(failed)} passed, {len(failed)} FAILED")
    for c in failed:
        say("FAILED:", c["name"], "|", c["detail"][:300])
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        rc = main()
    except SystemExit as exc:
        say("STOP", exc)
        rc = 2
    except Exception as exc:
        import traceback
        say("ABORT", type(exc).__name__, str(exc)[:500])
        LOG.write(traceback.format_exc())
        rc = 2
    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
    sys.exit(rc)
