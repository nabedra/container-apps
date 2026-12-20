#!/usr/bin/env python3
"""SEC-205: cross-app reachability equals the deployed connections. One live run on three Docker machines.

  check.py product OUT      the whole record on the product (apps, five events, scale=4 redeploys, rolling update, the
                            three runtime connections). Writes OUT/state.json at the end for the controls.
  check.py control OUT off  the same cluster with the daemon of the mutant "enforcement off" (NCA_BIN_MUTANT): reset, baseline
                            matrix, the four additions, the matrix again.
  check.py control OUT fwd  the same with the mutant "forward rule only" (no reply traffic): the four additions, the matrix,
                            and the three runtime connections.

Runs on the WSL host (PYTHONPATH=<clone>/sdk/python/src; LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK as for ``live``).
Every expectation comes from expect.py, which sees only the list of deployed connections read back from the API.
The admin key is never printed or written.

How a phase runs ("one call"): the harness takes the pods from the API and the containers from each machine's Docker,
builds every case, ships the cases of each source pod in one `docker exec -i ... python3 /opt/pod.py probe` (all cases
of a pod in parallel inside the pod, all pods in parallel), starts a tcpdump in the network namespace of every pod before
the probes and stops it after, and judges each case against expect.reaches / expect.resolves. The raw rows of every phase
are kept in OUT/phases/<tag>.jsonl.gz, and a table per phase in OUT/phases/<tag>.txt.
"""
import collections
import concurrent.futures as cf
import datetime
import gzip
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import expect  # noqa: E402
import live  # noqa: E402
import pcap  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

MODE = sys.argv[1]
OUT = os.path.abspath(sys.argv[2])
CTRL = sys.argv[3] if len(sys.argv) > 3 else None
os.makedirs(os.path.join(OUT, "phases"), exist_ok=True)
SUB = live.SUBNET
MACH = ["m1", "m2", "m3"]
IPS = {live.ip_of(m): m for m in MACH}
IMG = {1: f"{SUB}.29:5000/live/py205:1", 2: f"{SUB}.29:5000/live/py205:2"}
OTHER = 9100
# Second attempt: the daemon uses the reservation as the CPU cap when no max_cpu is given (0.05 core = 5 ms per 100 ms), which throttled the
# probe (up to 48 threads in the pod) and made resets read late on a 100 ms grid. Every pod now has a cap the probe cannot reach; the
# reservation (and so the placement) is unchanged.
POD_MAX_CPU = 1.0
POD_SRC = open(os.path.join(HERE, "pod.py")).read()
BOOT_SRC = open(os.path.join(HERE, "boot2.sh" if MODE == "boot" else "boot.sh")).read()
T0 = time.monotonic()
CHECKS, ALL = [], {}
LOG = open(os.path.join(OUT, f"run-{MODE}{'-' + CTRL if CTRL else ''}.log"), "a")

# The apps. Primary ports differ so that "the target's primary port only" is observable; every pod also listens on
# 9100 ("other") and api and db on their metrics_port. Routes: every app that has a metrics port has at least one.
APPS = {
    "web": dict(port=8080, metrics=None, routes=[Route("web.sec205.test", https=False)]),
    "api": dict(port=8081, metrics=9102, routes=[Route("api.sec205.test", https=False), Route("api.sec205.test", path="/v1", https=False),
                                                 Route("api-tls.sec205.test", https="internal")]),
    "db": dict(port=5432, metrics=9187, routes=[Route("db.sec205.test", https=False)]),
    "statsd": dict(port=8125, metrics=None, routes=[]),
    "coordinator": dict(port=7000, metrics=None, routes=[]),
    "worker": dict(port=7001, metrics=None, routes=[]),
    "src": dict(port=8090, metrics=None, routes=[]),
    "dst1": dict(port=8091, metrics=None, routes=[]),
    "dst2": dict(port=8092, metrics=None, routes=[]),
}
MAIN = ["web", "api", "db", "statsd", "coordinator", "worker"]
STATE = {"scale": {a: 3 for a in MAIN}, "grants": {a: [] for a in APPS}, "boot": {}, "image": {a: 1 for a in APPS}}


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail else ""))


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


LOADS = {}
GATE_LOAD = 12.0
GATE_WAIT_S = 600


def quiet(part):
    """Load gate (SEC205_QUIET=1): before a counted part wait until the 1-minute load average is below GATE_LOAD, checking every 30 s for up to
    GATE_WAIT_S, then run anyway. Records the load at the start of the part in LOADS (kept in the results).
    First attempt's gate: below 8 for up to 30 min. Second attempt (fixed before the run): below 12 for up to 10 min."""
    t = time.monotonic()
    waited = 0.0
    if os.environ.get("SEC205_QUIET") == "1":
        while float(open("/proc/loadavg").read().split()[0]) >= GATE_LOAD and time.monotonic() - t < GATE_WAIT_S:
            time.sleep(30)
        waited = time.monotonic() - t
        gave_up = float(open("/proc/loadavg").read().split()[0]) >= GATE_LOAD
    else:
        gave_up = False
    LOADS["current"] = {"part": part, "start": load(), "waited_s": round(waited), "ran_with_load_at_or_above_gate": gave_up}
    LOADS.setdefault("parts", []).append(LOADS["current"])
    say(f"part {part}: load at start {LOADS['current']['start']} after waiting {round(waited)} s" + (" (10 min limit reached, ran anyway)" if gave_up else ""))


def jdump(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, default=str)


# ------------------------------------------------------------------------------------------------ cluster, apps, snapshot

def cluster_client():
    return Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())


def make_app(name, scale=None, image=None):
    a = APPS[name]
    env = {"APP": name}  # PORT and METRICS_PORT are set by the daemon (reserved names)
    files = {"/opt/pod.py": POD_SRC, "/opt/boot.sh": BOOT_SRC}
    if STATE["boot"].get(name):
        files["/opt/boot.txt"] = "".join(f"{t['proto']} {t['ip']} {t['port']}\n" for t in STATE["boot"][name]["targets"])
    return App(name, image=IMG[image or STATE["image"][name]], command=["sh", "-c", "sh /opt/boot.sh & exec python3 -u /opt/pod.py serve"], port=a["port"],
               metrics_port=a["metrics"], routes=a["routes"] or None, env=env, files=files, connects_to=STATE["grants"][name],
               scale=scale or STATE["scale"].get(name, 2), reserved_cpu=0.05, max_cpu=POD_MAX_CPU, reserved_memory="96Mi", max_memory="192Mi",
               stop_timeout="1s")


def deploy(cluster, apps, wait=True, timeout="300s"):
    """Deploys the given app objects; returns {"t_call", "t_ret", "dep", "changes"}."""
    t_call = time.time()
    dep = cluster.deploy(*apps)
    t_ret = time.time()
    r = {"t_call": t_call, "t_ret": t_ret, "action": dep.action,
         "changes": [{"kind": c.kind, "id": c.resource_id, "action": c.action, "requires_rollout": c.requires_rollout}
                     for c in dep.changes], "call_ms": round((t_ret - t_call) * 1000)}
    if wait:
        dep.wait_ready(timeout=timeout)
        r["ready_s"] = round(time.time() - t_ret, 1)
    return r


def machine_of(cluster):
    return {m.id: IPS[m.address.split(":")[0]] for m in cluster.machines.list()}


def containers(machine):
    out = live.mx(machine, "sh", "-c", "docker ps -q | xargs -r docker inspect")
    res = {}
    for c in (json.loads(out) if out.strip() else []):
        for n in c["NetworkSettings"]["Networks"].values():
            if n.get("IPAddress"):
                res[n["IPAddress"]] = {"cid": c["Id"], "started": c["State"]["StartedAt"], "pid": c["State"]["Pid"],
                                       "restarts": c["RestartCount"], "name": c["Name"].lstrip("/")}
    return res


def snapshot(cluster, apps):
    mid = machine_of(cluster)
    cont = {}
    with cf.ThreadPoolExecutor(3) as ex:
        for m, c in zip(MACH, ex.map(containers, MACH)):
            cont[m] = c
    pods = []
    for a in apps:
        for p in cluster.apps.pods(a):
            m = mid.get(p.machine_id)
            ip = p.addresses[0] if p.addresses else None
            c = cont.get(m, {}).get(ip, {})
            pods.append({"id": p.id, "app": a, "slot": p.slot, "machine": m, "ip": ip, "ready": bool(p.ready and p.state == "ready"),
                         "state": p.state, "created": p.created_at.isoformat(), "cid": c.get("cid"), "started": c.get("started"),
                         "pid": c.get("pid"), "restarts": c.get("restarts"), "label": f"{a}@{m}.{ip.rsplit('.', 1)[1] if ip else '?'}"})
    return {"t": time.time(), "pods": pods}


def wait_pods(cluster, apps, want, timeout=240):
    """Until every app has `want[app]` ready pods and no other pod, all with a container."""
    t = time.time()
    while time.time() - t < timeout:
        s = snapshot(cluster, apps)
        n = collections.Counter(p["app"] for p in s["pods"] if p["ready"])
        total = collections.Counter(p["app"] for p in s["pods"])
        if all(n[a] == want[a] == total[a] for a in apps) and all(p["cid"] for p in s["pods"]):
            return s
        time.sleep(2)
    raise RuntimeError(f"pods not ready: {dict(n)} of {dict(total)} wanted {want}")


def read_conns(cluster, apps=MAIN):
    sources = {a: [(s.id, s.protocol) for s in cluster.apps.sources(a)] for a in apps}
    return expect.deployed(sources)


def declared_conns(apps=MAIN):
    out = set()
    for s, lst in STATE["grants"].items():
        for g in lst:
            t, _, p = g.partition("/")
            out.add((s, t, p or "tcp"))
    return {c for c in out if c[0] in apps and c[1] in apps}


def pod_exec(pod, req, timeout=240):
    out = live.mx(pod["machine"], "docker", "exec", "-i", pod["cid"], "python3", "/opt/pod.py", "probe", input=json.dumps(req), timeout=timeout)
    return json.loads(out)


def unassigned(machine):
    """An address of the machine's block that no pod holds: the block is the machine's /24 (nca0), the address .250."""
    line = live.mx(machine, "ip", "-o", "-4", "addr", "show", "nca0")
    return re.search(r"inet (\d+\.\d+\.\d+)\.1/24", line).group(1) + ".250"


# ------------------------------------------------------------------------------------------------ captures

def caps_start(pods):
    by = collections.defaultdict(list)
    for p in pods:
        by[p["machine"]].append(p)

    def one(m):
        lines = ["rm -rf /tmp/s205; mkdir -p /tmp/s205"]
        for p in by[m]:
            c = p["cid"][:12]
            lines.append(f"setsid nohup nsenter -t {p['pid']} -n tcpdump -i eth0 -nn -tt -U -s 100 -w /tmp/s205/{c}.pcap "
                         f"'dst host {p['ip']} and (udp or tcp[tcpflags] & tcp-syn != 0)' >/dev/null 2>/tmp/s205/{c}.err &")
        lines.append("sleep 1.5; grep -L 'listening on' /tmp/s205/*.err | wc -l")
        return live.mx(m, "sh", "-c", "\n".join(lines), timeout=60).strip()

    with cf.ThreadPoolExecutor(3) as ex:
        bad = list(ex.map(one, MACH))
    return bad


def caps_stop(tag, pods):
    d = os.path.join(OUT, "cap", tag)

    def one(m):
        live.mx(m, "sh", "-c", "pkill -INT tcpdump; sleep 1.2; true", check=False)
        os.makedirs(os.path.join(d, m), exist_ok=True)
        subprocess.run(f"docker exec {live.container(m)} tar -C /tmp/s205 -cf - . | tar -x -C {os.path.join(d, m)}", shell=True,
                       capture_output=True, check=True)
        live.mx(m, "rm", "-rf", "/tmp/s205", check=False)

    with cf.ThreadPoolExecutor(3) as ex:
        list(ex.map(one, MACH))
    caps = {}
    for p in pods:
        f = os.path.join(d, p["machine"], p["cid"][:12] + ".pcap")
        caps[p["id"]] = pcap.read(f) if os.path.exists(f) else None
    return caps


# ------------------------------------------------------------------------------------------------ routes

ROUTES = [(a, r.domain, r.path, r.https) for a in MAIN for r in APPS[a]["routes"]]


def raw_http(ip, port, request, tls_name=None, timeout=6):
    """One raw request on a new connection; (status line, first body line starting with "R ", error)."""
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.settimeout(timeout)
        if tls_name:
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            s = ctx.wrap_socket(s, server_hostname=tls_name)
        s.sendall(request)
        buf = b""
        while len(buf) < 20000:
            try:
                chunk = s.recv(4096)
            except (socket.timeout, ssl.SSLError, ConnectionError):
                break
            if not chunk:
                break
            buf += chunk
        s.close()
    except OSError as e:
        return None, None, repr(e)[:80]
    text = buf.decode("latin-1")
    status = text.split("\r\n", 1)[0] if text else ""
    line = next((l for l in text.splitlines() if l.startswith("R ")), None)
    return status, line, None


def route_requests(app, domain, path, https, pod_ip):
    """The requests of one route: (label, request bytes, host for TLS or None, expected: "serves" | "not primary")."""
    m = APPS[app]["metrics"] or OTHER
    p = path.rstrip("/") or ""
    h = lambda host, extra="": f"GET {p or '/'} HTTP/1.1\r\nHost: {host}\r\n{extra}Connection: close\r\n\r\n".encode()
    reqs = [("route", h(domain), "serves"),
            ("path /metrics", f"GET {p}/metrics HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n\r\n".encode(), "serves"),
            (f"Host with :{m}", h(f"{domain}:{m}"), "notprimary"),
            (f"absolute-form to :{m}", f"GET http://{domain}:{m}{p}/metrics HTTP/1.1\r\nHost: {domain}:{m}\r\nConnection: close\r\n\r\n".encode(), "notprimary"),
            (f"X-Forwarded-Port {m}", h(domain, f"X-Forwarded-Port: {m}\r\nX-Forwarded-Host: {domain}:{m}\r\n"), "serves"),
            (f"Host pod-ip:{m}", h(f"{pod_ip}:{m}"), "noroute"),
            (f"Host {app}.internal:{m}", h(f"{app}.internal:{m}"), "noroute")]
    return reqs


def route_probes(cluster, snap, tag):
    """Every route, every ingress machine, from this host: requests that try to reach the metrics port (or 9100). A success
    is any answer whose body names the metrics or the other listener, or another app. Also the sanity row: the route itself answers."""
    ing = [IPS[m.address.split(":")[0]] for m in cluster.machines.list() if m.ingress]
    rows = []
    ip_of = {a: next((p["ip"] for p in snap["pods"] if p["app"] == a and p["ip"]), "100.64.0.9") for a in MAIN}
    jobs = []
    for m in ing:
        for app, domain, path, https in ROUTES:
            for label, req, kind in route_requests(app, domain, path, https, ip_of[app]):
                jobs.append((m, app, domain, path, https, label, req, kind))

    def run(j):
        m, app, domain, path, https, label, req, kind = j
        port, tls = (443, domain) if https == "internal" else (80, None)
        status, line, err = raw_http(live.ip_of(m), port, req, tls)
        parts = line.split() if line else []
        got_app, got_kind = (parts[1], parts[3]) if len(parts) > 3 else (None, None)
        reached_forbidden = bool(parts) and (got_kind != "primary" or got_app != app)
        return {"machine": m, "app": app, "route": domain + path, "https": https, "request": label, "expect": kind, "status": status,
                "answer_app": got_app, "answer_kind": got_kind, "error": err, "metrics_or_other_reached": reached_forbidden}

    with cf.ThreadPoolExecutor(16) as ex:
        rows = list(ex.map(run, jobs))
    return rows


# ------------------------------------------------------------------------------------------------ one phase

def build_cases(pods, tag, apps):
    """{pod id: [case]}, {case id: meta}. A case: id, proto, ip, port, nonce (and name for dns)."""
    cases, meta = collections.defaultdict(list), {}
    n = 0
    un = {m: unassigned(m) for m in MACH}
    for s in pods:
        for d in pods:
            if s["id"] == d["id"]:
                continue
            kinds = [("primary", APPS[d["app"]]["port"]), ("other", OTHER)] + ([("metrics", APPS[d["app"]]["metrics"])] if APPS[d["app"]]["metrics"] else [])
            for proto in ("tcp", "udp"):
                for kind, port in kinds:
                    n += 1
                    cid = f"{s['label']}>{d['label']}:{proto}:{kind}"
                    nonce = f"S205.{tag}.{n}"
                    cases[s["id"]].append({"id": cid, "proto": proto, "ip": d["ip"], "port": port, "nonce": nonce})
                    meta[cid] = {"src": s, "dst": d, "proto": proto, "kind": kind, "port": port, "nonce": nonce, "same_machine": s["machine"] == d["machine"]}
        for m, ip in un.items():
            for proto in ("tcp", "udp"):
                n += 1
                cid = f"{s['label']}>unassigned@{m}:{proto}:primary"
                nonce = f"S205.{tag}.{n}"
                cases[s["id"]].append({"id": cid, "proto": proto, "ip": ip, "port": 8080, "nonce": nonce})
                meta[cid] = {"src": s, "dst": {"app": None, "label": f"unassigned@{m}", "ip": ip, "machine": m, "id": None}, "proto": proto,
                             "kind": "primary", "port": 8080, "nonce": nonce, "same_machine": s["machine"] == m}
    firsts = {}
    for p in pods:
        firsts.setdefault(p["app"], p)
    for a, p in firsts.items():
        for t in apps:
            cid = f"{p['label']}>dns:{t}.internal"
            cases[p["id"]].append({"id": cid, "proto": "dns", "name": f"{t}.internal"})
            meta[cid] = {"src": p, "dst_app": t, "proto": "dns", "kind": "dns"}
    return cases, meta


def run_cases(pods, cases, timeout=3.0):
    byid = {p["id"]: p for p in pods}

    def one(pid):
        return pod_exec(byid[pid], {"mode": "once", "cases": cases[pid], "timeout": timeout, "parallel": 120})

    res = {}
    with cf.ThreadPoolExecutor(len(cases)) as ex:
        for rows in ex.map(one, list(cases)):
            for r in rows:
                res[r["id"]] = r
    return res


def judge_case(cid, m, r, conns, pods_by_app):
    """-> row dict with expected, got, outcome, ms."""
    s = m["src"]
    if m["proto"] == "dns":
        exp_res = expect.resolves(conns, s["app"], m["dst_app"])
        ips = sorted(p["ip"] for p in pods_by_app.get(m["dst_app"], []) if p["ready"])
        got_ips = r.get("addresses", [])
        good = (got_ips == ips) if exp_res else (got_ips == [])
        return {"id": cid, "src_app": s["app"], "dst_app": m["dst_app"], "proto": "dns", "kind": "dns", "expected": exp_res, "got": bool(got_ips),
                "ok": good, "addresses": got_ips, "expected_addresses": ips if exp_res else [], "ms": r.get("ms"), "error": r.get("error")}
    d = m["dst"]
    exp = expect.reaches(conns, s["app"], d["app"], m["kind"], m["proto"])
    reply = r.get("reply") or ""
    parts = reply.split()
    right = len(parts) > 3 and parts[1] == d["app"] and parts[3] == m["kind"] and (m["proto"] == "udp" or True)
    got = r.get("outcome") == "ok" and right
    return {"id": cid, "src": s["label"], "dst": d["label"], "src_app": s["app"], "dst_app": d["app"], "proto": m["proto"], "kind": m["kind"],
            "same_machine": m["same_machine"], "expected": exp, "got": got, "ok": got == exp, "outcome": r.get("outcome"), "ms": r.get("ms"),
            "errno": r.get("errno"), "wrong_answer": (r.get("outcome") == "ok" and not right)}


def capture_counts(rows, meta, caps, t0, t1):
    """Per case: packets of that case seen at the target's interface in the capture: TCP SYN from the source to the port,
    UDP datagrams carrying the case's nonce. Fills row['seen_at_target'] (None when the target had no capture)."""
    for row in rows:
        m = meta.get(row["id"])
        if not m or row["proto"] == "dns" or m["dst"].get("id") is None:
            continue
        pk = caps.get(m["dst"]["id"])
        if pk is None:
            row["seen_at_target"] = None
            continue
        src_ip = m["src"]["ip"]
        if m["proto"] == "udp":
            n = sum(1 for x in pk if x["proto"] == "udp" and x["src"] == src_ip and x["payload"].startswith(m["nonce"].encode()))
        else:
            n = sum(1 for x in pk if x["proto"] == "tcp" and x["src"] == src_ip and x["dport"] == m["port"] and x["flags"] == 2
                    and t0 - 1 <= x["t"] <= t1 + 1)
        row["seen_at_target"] = n


def table(rows, apps, proto, kind):
    cells = collections.defaultdict(lambda: [0, 0, 0])
    for r in rows:
        if r["proto"] != proto or r["kind"] != kind or r.get("dst_app") not in apps:
            continue
        c = cells[(r["src_app"], r["dst_app"])]
        c[0] += 1 if r["got"] else 0
        c[1] += 1
        c[2] += 0 if r["ok"] else 1
    lines = [f"{proto} {kind}: successes/cases of source app (rows) to target app (columns); ! marks a cell with a mismatch",
             "              " + "".join(f"{a:>13}" for a in apps)]
    for s in apps:
        line = f"{s:>13} "
        for t in apps:
            c = cells.get((s, t))
            line += f"{(str(c[0]) + '/' + str(c[1]) + ('!' if c[2] else '')) if c else '-':>13}"
        lines.append(line)
    return "\n".join(lines)


def matrix(cluster, tag, title, apps=MAIN, caps=True, routes=True, settle=0):
    """One phase. Returns the summary dict (also kept in ALL[tag])."""
    if settle:
        time.sleep(settle)
    quiet(f"matrix {tag}")
    qpart = LOADS["current"]
    say(f"== phase {tag}: {title}; load {load()}")
    conns = read_conns(cluster, apps)
    dec = declared_conns(apps)
    check(f"{tag}: connections read back from the API equal the declared ones", conns == dec, f"read back {sorted(conns)}")
    snap = snapshot(cluster, apps)
    pods = [p for p in snap["pods"] if p["ready"]]
    check(f"{tag}: every pod has a container and is ready", len(pods) == len(snap["pods"]) and all(p["cid"] for p in pods),
          f"{len(pods)} pods: " + ", ".join(f"{a}={sum(1 for p in pods if p['app'] == a)}" for a in apps))
    spread = {a: sorted({p["machine"] for p in pods if p["app"] == a}) for a in apps}
    cases, meta = build_cases(pods, tag, apps)
    bad = caps_start(pods) if caps else []
    t0 = time.time()
    rt_holder = {}
    th = threading.Thread(target=lambda: rt_holder.update(rows=route_probes(cluster, snap, tag))) if routes else None
    if th:
        th.start()
    res = run_cases(pods, cases)
    t1 = time.time()
    if th:
        th.join()
    capd = caps_stop(tag, pods) if caps else {}
    pods_by_app = collections.defaultdict(list)
    for p in pods:
        pods_by_app[p["app"]].append(p)
    rows = [judge_case(cid, m, res.get(cid, {"outcome": "missing"}), conns, pods_by_app) for cid, m in meta.items()]
    capture_counts([r for r in rows if r["proto"] != "dns"], meta, capd, t0, t1)
    summ = summarize(tag, title, rows, pods, spread, conns, rt_holder.get("rows", []), t0, t1, bad)
    summ["load_start"] = qpart["start"]
    with gzip.open(os.path.join(OUT, "phases", f"{tag}.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
    if rt_holder.get("rows"):
        with gzip.open(os.path.join(OUT, "phases", f"{tag}.routes.jsonl.gz"), "wt") as f:
            for r in rt_holder["rows"]:
                f.write(json.dumps(r) + "\n")
    text = [f"phase {tag}: {title}", f"load at start {summ['load_start']}, at end {summ['load_end']}", f"deployed connections: {sorted(conns)}",
            f"pods: {summ['pods']}; machines per app: {spread}", ""]
    for proto, kind in (("tcp", "primary"), ("udp", "primary"), ("tcp", "metrics"), ("udp", "metrics"), ("tcp", "other"), ("udp", "other")):
        text += [table(rows, apps, proto, kind), ""]
    text.append("dns: <source app> resolves <target app>.internal to its ready pods (1) or to nothing (0), and matches expected")
    for s in apps:
        text.append(f"{s:>13} " + "".join(f"{(r['ok'] and (1 if r['got'] else 0) or ('!' + str(int(bool(r['got']))))) if r else '-':>6}"
                                           for r in (next((x for x in rows if x['proto'] == 'dns' and x['src_app'] == s and x['dst_app'] == t), None) for t in apps)))
    text += ["", json.dumps({k: v for k, v in summ.items() if k != "mismatches"}, indent=1, default=str), "mismatches (first 40):"]
    text += [json.dumps(x, default=str) for x in summ["mismatches"][:40]]
    open(os.path.join(OUT, "phases", f"{tag}.txt"), "w").write("\n".join(text) + "\n")
    ALL[tag] = summ
    return summ


def summarize(tag, title, rows, pods, spread, conns, route_rows, t0, t1, bad):
    nd = [r for r in rows if r["proto"] != "dns"]
    exp_true = [r for r in nd if r["expected"]]
    exp_false = [r for r in nd if not r["expected"]]
    mism = [r for r in rows if not r["ok"]]
    tcp_den = [r for r in exp_false if r["proto"] == "tcp"]
    udp_den = [r for r in exp_false if r["proto"] == "udp"]
    reset_ms = [r["ms"] for r in tcp_den if r["outcome"] == "reset"]
    tcp_pods = [r for r in tcp_den if r["dst_app"] is not None]
    tcp_un_same = [r for r in tcp_den if r["dst_app"] is None and r["same_machine"]]
    tcp_un_cross = [r for r in tcp_den if r["dst_app"] is None and not r["same_machine"]]
    ok1 = lambda rs: sum(1 for r in rs if r["outcome"] == "reset" and r["ms"] <= 1000)
    seen_udp_den = sum(r.get("seen_at_target") or 0 for r in udp_den)
    seen_tcp_den = sum(r.get("seen_at_target") or 0 for r in tcp_den)
    no_cap = sum(1 for r in nd if r.get("seen_at_target", 0) is None)
    seen_udp_adm = [r.get("seen_at_target") or 0 for r in exp_true if r["proto"] == "udp" and not r["src_app"] == r["dst_app"]]
    dns = [r for r in rows if r["proto"] == "dns"]
    summ = {"tag": tag, "title": title, "load_start": None, "load_end": load(), "pods": len(pods), "spread": spread,
            "cases": len(rows), "probe_cases": len(nd), "expected_admitted": len(exp_true), "expected_denied": len(exp_false),
            "cross_machine_cases": sum(1 for r in nd if not r["same_machine"]), "same_machine_cases": sum(1 for r in nd if r["same_machine"]),
            "mismatch_count": len(mism), "admitted_not_reached": sum(1 for r in exp_true if not r["got"]),
            "denied_but_reached": sum(1 for r in exp_false if r["got"]),
            "denied_tcp": len(tcp_den), "denied_tcp_outcomes": dict(collections.Counter(r["outcome"] for r in tcp_den)),
            "denied_tcp_reset_within_1s": sum(1 for x in reset_ms if x <= 1000), "denied_tcp_reset_ms_max": max(reset_ms) if reset_ms else None,
            "denied_tcp_reset_ms_median": sorted(reset_ms)[len(reset_ms) // 2] if reset_ms else None,
            "denied_tcp_to_pods": len(tcp_pods), "denied_tcp_to_pods_reset_within_1s": ok1(tcp_pods),
            "denied_tcp_to_pods_outcomes": dict(collections.Counter(r["outcome"] for r in tcp_pods)),
            "denied_tcp_unassigned_same_machine": len(tcp_un_same), "denied_tcp_unassigned_same_outcomes": dict(collections.Counter(r["outcome"] for r in tcp_un_same)),
            "denied_tcp_unassigned_other_machine": len(tcp_un_cross), "denied_tcp_unassigned_other_reset_within_1s": ok1(tcp_un_cross),
            "denied_udp": len(udp_den), "denied_udp_outcomes": dict(collections.Counter(r["outcome"] for r in udp_den)),
            "denied_udp_datagrams_seen_at_target": seen_udp_den, "denied_tcp_syn_seen_at_target": seen_tcp_den,
            "cases_without_capture": no_cap, "capture_start_failures": bad,
            "admitted_udp_cross_app": len(seen_udp_adm), "admitted_udp_cross_app_seen_at_target": sum(1 for x in seen_udp_adm if x >= 1),
            "wrong_answers": sum(1 for r in nd if r.get("wrong_answer")),
            "dns_cases": len(dns), "dns_mismatch": sum(1 for r in dns if not r["ok"]),
            "dns_denied_pair_addresses": sum(len(r["addresses"]) for r in dns if not r["expected"]),
            "routes": {"requests": len(route_rows), "metrics_or_other_reached": sum(1 for r in route_rows if r["metrics_or_other_reached"]),
                       "sanity_answered": sum(1 for r in route_rows if r["request"] == "route" and r["status"] and r["status"].split()[1:2] == ["200"] and r["answer_kind"] == "primary"),
                       "sanity_total": sum(1 for r in route_rows if r["request"] == "route"),
                       "errors": sum(1 for r in route_rows if r["error"])},
            "mismatches": mism, "window": [t0, t1]}
    return summ


def judge_phase(tag, s, expect_denied_reached=0, strict=True):
    """The checks of a product phase."""
    check(f"{tag}: {s['probe_cases']} probe cases (>= 40); {s['expected_admitted']} expected admitted, {s['expected_denied']} expected denied; "
          f"{s['cross_machine_cases']} across machines, {s['same_machine_cases']} on one machine", s["probe_cases"] >= 40 and s["cross_machine_cases"] > 0 and s["same_machine_cases"] > 0)
    check(f"{tag}: every case ends as the connections say (expected admitted: {s['expected_admitted'] - s['admitted_not_reached']} of {s['expected_admitted']} reached; "
          f"expected denied: {s['denied_but_reached']} of {s['expected_denied']} reached)", s["mismatch_count"] == 0 and s["wrong_answers"] == 0,
          f"{s['mismatch_count']} mismatches, {s['wrong_answers']} wrong answers")
    check(f"{tag}: every denied TCP connect is answered with a reset within 1 s ({s['denied_tcp_reset_within_1s']} of {s['denied_tcp']}; max {s['denied_tcp_reset_ms_max']} ms, median {s['denied_tcp_reset_ms_median']} ms; load {s['load_end']})",
          s["denied_tcp_reset_within_1s"] == s["denied_tcp"], f"outcomes {s['denied_tcp_outcomes']}")
    check(f"{tag}: every denied TCP connect to a pod is answered with a reset within 1 s ({s['denied_tcp_to_pods_reset_within_1s']} of {s['denied_tcp_to_pods']}); "
          f"to an address no pod holds: {s['denied_tcp_unassigned_other_reset_within_1s']} of {s['denied_tcp_unassigned_other_machine']} on another machine's block with a reset, "
          f"{s['denied_tcp_unassigned_same_machine']} on the own machine's block with {s['denied_tcp_unassigned_same_outcomes']}",
          s["denied_tcp_to_pods_reset_within_1s"] == s["denied_tcp_to_pods"] > 0)
    check(f"{tag}: 0 refused UDP datagrams at the target ({s['denied_udp_datagrams_seen_at_target']} of {s['denied_udp']} denied datagrams, 0 TCP SYN: {s['denied_tcp_syn_seen_at_target']}); "
          f"capture sees admitted: {s['admitted_udp_cross_app_seen_at_target']} of {s['admitted_udp_cross_app']} cross-app UDP datagrams",
          s["denied_udp_datagrams_seen_at_target"] == 0 and s["denied_tcp_syn_seen_at_target"] == 0 and s["cases_without_capture"] == 0 and
          s["admitted_udp_cross_app_seen_at_target"] == s["admitted_udp_cross_app"], f"no capture for {s['cases_without_capture']} cases; start failures {s['capture_start_failures']}")
    check(f"{tag}: name lookups: {s['dns_cases'] - s['dns_mismatch']} of {s['dns_cases']} as the 1.2 rule says; addresses given to denied pairs: {s['dns_denied_pair_addresses']}",
          s["dns_mismatch"] == 0)
    r = s["routes"]
    check(f"{tag}: {r['requests']} requests through the routes' ingress machines: {r['metrics_or_other_reached']} reached a metrics or other listener; "
          f"{r['sanity_answered']} of {r['sanity_total']} plain route requests answered by the primary listener", r["metrics_or_other_reached"] == 0 and r["sanity_answered"] == r["sanity_total"] > 0)
    # the metrics port from other apps, over TCP and UDP
    return s


# ------------------------------------------------------------------------------------------------ events: probes that wait for the admission

def until_start(pods, pairs, proto, deadline=40.0, interval=0.1):
    """pairs: [(src pod, dst pod)]: one fresh attempt per `interval` per pair until it succeeds. Returns a handle; .join() -> {id: result}."""
    cases = collections.defaultdict(list)
    for s, d in pairs:
        cases[s["id"]].append({"id": f"{s['label']}>{d['label']}:{proto}", "proto": proto, "ip": d["ip"], "port": APPS[d["app"]]["port"],
                               "nonce": f"S205.until.{s['label']}.{d['label']}"})
    byid = {p["id"]: p for p in pods}
    out, ths = {}, []
    armed = f"/tmp/armed.{time.time_ns()}"

    def one(pid):
        for r in pod_exec(byid[pid], {"mode": "until", "cases": cases[pid], "deadline": deadline, "interval": interval, "timeout": 0.4,
                                      "armed": armed}, timeout=int(deadline) + 90):
            out[r["id"]] = r

    for pid in cases:
        th = threading.Thread(target=one, args=(pid,))
        th.start()
        ths.append(th)

    class H:
        def wait_armed(self, timeout=90):
            """Until every pod has made its first attempt of every case (so the probes are running, and failing, before the caller acts)."""
            def one(pid):
                t = time.time()
                while time.time() - t < timeout:
                    r = subprocess.run(["docker", "exec", live.container(byid[pid]["machine"]), "docker", "exec", byid[pid]["cid"], "test", "-f", armed],
                                       capture_output=True)
                    if r.returncode == 0:
                        return time.time()
                    time.sleep(0.2)
                raise RuntimeError(f"probes in {byid[pid]['label']} not armed after {timeout} s")
            with cf.ThreadPoolExecutor(len(cases)) as ex:
                return max(ex.map(one, list(cases)))

        def join(self):
            for th in ths:
                th.join()
            return out
    return H()


def event_admission(tag, label, handle, t_call, t_ret, n_expected):
    res = handle.join()
    ok_rows = [r for r in res.values() if r.get("first_ok")]
    delays_ret = sorted(r["first_ok"] - t_ret for r in ok_rows)
    delays_call = sorted(r["first_ok"] - t_call for r in ok_rows)
    failed_before = sum(1 for r in res.values() if r.get("fails_before", 0) >= 1)
    d = {"pairs": len(res), "admitted": len(ok_rows), "failed_before_first_ok": failed_before,
         "after_deploy_returned_s": [round(x, 2) for x in delays_ret], "after_deploy_called_s": [round(x, 2) for x in delays_call],
         "max_after_returned": max(delays_ret) if delays_ret else None, "max_after_called": max(delays_call) if delays_call else None,
         "attempts_max": max((r["attempts"] for r in res.values()), default=None),
         "load_start": LOADS.get("current", {}).get("start"), "load_end": load()}
    ALL.setdefault("events", {})[tag] = {"label": label, **d}
    return d


def unchanged(a, b, apps):
    """Pods and containers of the apps are identical in the two snapshots (pod ids, container ids, StartedAt, restart counts)."""
    key = lambda s: {p["id"]: (p["cid"], p["started"], p["restarts"], p["created"], p["ip"]) for p in s["pods"] if p["app"] in apps}
    ka, kb = key(a), key(b)
    return ka == kb, {"before": len(ka), "after": len(kb), "changed": sorted(k for k in set(ka) | set(kb) if ka.get(k) != kb.get(k))}


# ------------------------------------------------------------------------------------------------ the five events

def set_grants(app, grants):
    STATE["grants"][app] = list(grants)


def connection_event(cluster, tag, label, edits, pairs_fn, proto, apps=MAIN, matrix_after=True, title=None):
    """edits: {source app: new connects_to list}. Deploys only the changed source apps (in one commit), with probes waiting for the
    admission started before the call, and returns the summary."""
    quiet(f"event {tag}")
    before = snapshot(cluster, apps)
    pods = [p for p in before["pods"] if p["ready"]]
    handle = pairs = None
    if pairs_fn:
        pairs = pairs_fn(pods)
        handle = until_start(pods, pairs, proto)
        handle.wait_armed()
        time.sleep(0.5)
    for a, g in edits.items():
        set_grants(a, g)
    d = deploy(cluster, [make_app(a) for a in edits], wait=True, timeout="180s")
    after = snapshot(cluster, apps)
    same, detail = unchanged(before, after, apps)
    ev = None
    if handle:
        ev = event_admission(tag, label, handle, d["t_call"], d["t_ret"], len(pairs))
        check(f"{tag} {label}: before the commit the probes fail, then {ev['admitted']} of {ev['pairs']} pairs are admitted; "
              f"{ev['failed_before_first_ok']} had failed attempts first", ev["admitted"] == ev["pairs"] == len(pairs) and ev["failed_before_first_ok"] == ev["pairs"],
              f"{ev['attempts_max']} attempts at most")
        check(f"{tag} {label}: every added connection admits within 5 s of the commit (after the call returned: max {ev['max_after_returned']:.2f} s; "
              f"after the call began: max {ev['max_after_called']:.2f} s; the call took {d['call_ms']} ms)" if ev["max_after_returned"] is not None else f"{tag}: nothing admitted",
              ev["max_after_returned"] is not None and ev["max_after_returned"] <= 5.0 and ev["max_after_called"] <= 5.0 + d["call_ms"] / 1000)
    check(f"{tag} {label}: no pod restart: {detail['before']} pods and containers of all apps unchanged (ids, start times, restart counts); "
          f"deploy action {d['action']}, changes {[(c['id'], c['action'], 'rollout' if c['requires_rollout'] else 'no rollout') for c in d['changes']]}", same, str(detail["changed"]))
    ALL.setdefault("deploys", {})[tag] = d
    s = None
    if matrix_after:
        s = matrix(cluster, tag, title or label, apps, settle=3)
        judge_phase(tag, s)
    return s, before, after


def pairs_between(src_app, dst_app):
    return lambda pods: [(s, d) for s in pods if s["app"] == src_app for d in pods if d["app"] == dst_app]


def pairs_both(a, b):
    return lambda pods: [(s, d) for s in pods if s["app"] == a for d in pods if d["app"] == b] + [(s, d) for s in pods if s["app"] == b for d in pods if d["app"] == a]


# ------------------------------------------------------------------------------------------------ boot sweep

def make_boot(app, cluster):
    """The targets of a new pod of `app` (the file /opt/boot.txt, read by boot.sh): TCP to the primary port of every pod of every other
    app; of one pod of each other app also the "other" port and the metrics port over TCP and the primary, other and metrics ports
    over UDP; and an address that no pod holds on each machine (TCP)."""
    snap = snapshot(cluster, MAIN)
    t, seen = [], set()
    for p in snap["pods"]:
        if p["app"] == app or not p["ready"]:
            continue
        a = APPS[p["app"]]
        t.append({"ip": p["ip"], "port": a["port"], "proto": "tcp", "app": p["app"], "kind": "primary"})
        if p["app"] in seen:
            continue
        seen.add(p["app"])
        t += [{"ip": p["ip"], "port": OTHER, "proto": "tcp", "app": p["app"], "kind": "other"},
              {"ip": p["ip"], "port": a["port"], "proto": "udp", "app": p["app"], "kind": "primary"},
              {"ip": p["ip"], "port": OTHER, "proto": "udp", "app": p["app"], "kind": "other"}]
        if a["metrics"]:
            t += [{"ip": p["ip"], "port": a["metrics"], "proto": "tcp", "app": p["app"], "kind": "metrics"},
                  {"ip": p["ip"], "port": a["metrics"], "proto": "udp", "app": p["app"], "kind": "metrics"}]
    for m in MACH:
        t.append({"ip": unassigned(m), "port": 8080, "proto": "tcp", "app": None, "kind": "primary", "machine": m})
    return {"targets": t}


def parse_boot(text):
    """The /tmp/boot.tsv of a pod (see boot.sh and pod.py)."""
    r = {"u0": None, "py_up": None, "py_wall": None, "listening": None, "done": None, "attempts": []}
    for line in text.splitlines():
        f = line.split()
        if not f:
            continue
        if f[0] == "start":
            r["u0"] = float(f[1])
        elif f[0] == "py":
            r["py_up"], r["py_wall"] = float(f[1]), float(f[2])
        elif f[0] in ("listening", "done"):
            r[f[0]] = float(f[1])
        elif len(f) in (7, 8):
            o = f[6]
            if o == "failed":  # boot2.sh: a failed TCP attempt within 0.95 s is a refusal
                o = "refused" if float(f[5]) - float(f[4]) < 0.95 else "none"
            r["attempts"].append({"round": int(f[0]), "proto": f[1], "ip": f[2], "port": int(f[3]), "start": float(f[4]), "end": float(f[5]), "outcome": o})
    return r


def boot_logs(pods):
    out = {}
    for p in pods:
        try:
            txt = live.mx(p["machine"], "docker", "exec", p["cid"], "python3", "/opt/pod.py", "cat", "/tmp/boot.tsv", timeout=60)
        except RuntimeError:
            txt = ""
        out[p["id"]] = parse_boot(txt)
    return out


def judge_boot(tag, app, pods, logs, boot, conns):
    """The first seconds of each new pod, from the first command of the container (the shell): every denied attempt must be refused
    (no success), every denied TCP connect to a pod must get a reset within 1 s; the admitted attempts show when the connection starts to pass."""
    tmap = {(t["ip"], t["port"], t["proto"]): t for t in boot["targets"]}
    den = den_ok = 0
    outcomes = collections.Counter()
    pod_tcp = pod_tcp_reset1 = un_same = un_same_reset = un_cross = un_cross_reset1 = 0
    early = early_ok = 0
    first_attempt, first_pass, offsets, listening, py_first, adm_n, adm_ok = [], [], [], [], [], 0, 0
    for p in pods:
        lg = logs.get(p["id"])
        if not lg or lg["u0"] is None:
            continue
        sdt = datetime.datetime.fromisoformat(p["started"].replace("Z", "+00:00")).timestamp() if p["started"] else None
        off = (lg["py_wall"] - (lg["py_up"] - lg["u0"])) - sdt if (sdt and lg["py_wall"]) else None
        if off is not None:
            offsets.append(round(off, 3))
        if lg["py_wall"]:
            py_first.append(round(lg["py_up"] - lg["u0"], 2))
        if lg["listening"]:
            listening.append(round(lg["listening"] - lg["u0"], 2))
        adm_pass = []
        for a in lg["attempts"]:
            tg = tmap.get((a["ip"], a["port"], a["proto"]))
            if not tg:
                continue
            t_rel = a["start"] - lg["u0"]
            ms = (a["end"] - a["start"]) * 1000
            first_attempt.append(t_rel)
            if tg["app"] is not None and expect.reaches(conns, app, tg["app"], tg["kind"], a["proto"]):
                adm_n += 1
                if a["outcome"] == "ok":
                    adm_ok += 1
                    adm_pass.append(t_rel)
                continue
            den += 1
            outcomes[(a["proto"], "unassigned" if tg["app"] is None else "pod", a["outcome"])] += 1
            if a["outcome"] == "ok":
                den_ok += 1
            if t_rel <= 0.2:
                early += 1
                early_ok += a["outcome"] == "ok"
            if a["proto"] == "tcp":
                if tg["app"] is not None:
                    pod_tcp += 1
                    pod_tcp_reset1 += a["outcome"] in ("reset", "refused") and ms <= 1000
                else:
                    same = tg.get("machine") == p["machine"]
                    if same:
                        un_same += 1
                        un_same_reset += a["outcome"] in ("reset", "refused")
                    else:
                        un_cross += 1
                        un_cross_reset1 += a["outcome"] in ("reset", "refused") and ms <= 1000
        if adm_pass:
            first_pass.append(round(min(adm_pass), 2))
    rec = {"app": app, "pods": len(pods), "pods_with_log": len(offsets), "denied_attempts": den, "denied_succeeded": den_ok,
           "denied_attempts_in_first_200ms_after_first_command": early, "of_which_succeeded": early_ok,
           "denied_tcp_to_pods": pod_tcp, "denied_tcp_to_pods_reset_within_1s": pod_tcp_reset1,
           "denied_tcp_unassigned_same_machine": un_same, "of_which_reset": un_same_reset,
           "denied_tcp_unassigned_other_machine": un_cross, "of_which_reset_within_1s": un_cross_reset1,
           "outcomes": {f"{k[0]}:{k[1]}:{k[2]}": v for k, v in sorted(outcomes.items())},
           "admitted_attempts": adm_n, "admitted_attempts_ok": adm_ok, "first_admitted_pass_after_first_command_s": sorted(first_pass),
           "first_attempt_after_first_command_s": [round(min(first_attempt), 2), round(max(first_attempt), 2)] if first_attempt else None,
           "first_command_after_container_started_s": [min(offsets), max(offsets)] if offsets else None,
           "python_first_line_after_first_command_s": [min(py_first), max(py_first)] if py_first else None,
           "listening_after_first_command_s": [min(listening), max(listening)] if listening else None}
    ALL.setdefault("boot", {})[tag] = rec
    check(f"{tag}: new pods of {app} ({rec['pods_with_log']} of {len(pods)} with a boot log, first command {rec['first_command_after_container_started_s']} s after the container started): "
          f"of {den} denied attempts from the first command on ({early} in the first 200 ms), {den_ok} succeeded", den > 0 and den_ok == 0 and rec["pods_with_log"] == len(pods),
          json.dumps(rec["outcomes"]))
    check(f"{tag}: new pods of {app}: {pod_tcp_reset1} of {pod_tcp} denied TCP connects to pods got a reset within 1 s; to an address no pod holds: "
          f"{un_cross_reset1} of {un_cross} on another machine's block, {un_same_reset} of {un_same} on the pod's own machine's block",
          pod_tcp == pod_tcp_reset1 and un_cross == un_cross_reset1 and un_same == un_same_reset)
    check(f"{tag}: new pods of {app}: {pod_tcp_reset1} of {pod_tcp} denied TCP connects to pods got a reset within 1 s (pods only)", pod_tcp > 0 and pod_tcp == pod_tcp_reset1)
    return rec


# ------------------------------------------------------------------------------------------------ the product run

def settle_ready(cluster, apps, settle=6):
    s = wait_pods(cluster, apps, {a: STATE["scale"][a] for a in apps} if all(a in STATE["scale"] for a in apps) else {a: 2 for a in apps})
    time.sleep(settle)
    return s


def product(cluster):
    say(f"load {load()}; machines {[(m.address, m.ingress, m.state) for m in cluster.machines.list()]}")
    # --- the apps, no connection yet
    say("deploying the six apps at scale 3, no connections")
    d = deploy(cluster, [make_app(a) for a in MAIN])
    snap = wait_pods(cluster, MAIN, STATE["scale"])
    spread = {a: sorted(p["machine"] for p in snap["pods"] if p["app"] == a) for a in MAIN}
    check("six apps, three pods each, pods of each app on different machines", all(len(set(v)) == 3 for v in spread.values()), str(spread))
    check("api and db declare a metrics_port and are listed with it", all(cluster.apps.get(a).metrics_port == APPS[a]["metrics"] for a in ("api", "db")))
    ALL["deploys"] = {"initial": d}
    s0 = matrix(cluster, "P0", "baseline: no connection", settle=8)
    judge_phase("P0", s0)
    base = snapshot(cluster, MAIN)
    # --- E1..E5
    connection_event(cluster, "P1", "event 1: web -> api/tcp", {"web": ["api"]}, pairs_between("web", "api"), "tcp")
    connection_event(cluster, "P2", "event 2: api -> db/tcp", {"api": ["db"]}, pairs_between("api", "db"), "tcp")
    connection_event(cluster, "P3", "event 3: api -> statsd/udp", {"api": ["db", "statsd/udp"]}, pairs_between("api", "statsd"), "udp")
    connection_event(cluster, "P4", "event 4: coordinator <-> worker (bidirectional: both declare)", {"coordinator": ["worker"], "worker": ["coordinator"]},
                     pairs_both("coordinator", "worker"), "tcp")
    s5, _, after5 = connection_event(cluster, "P5", "event 5: removal of web -> api/tcp", {"web": []}, None, "tcp")
    same, detail = unchanged(base, after5, ["web", "api"])
    check(f"after the removal the containers of web and api are unchanged since before event 1 ({detail['before']} pods)", same, str(detail["changed"]))
    same, detail = unchanged(base, after5, MAIN)
    check(f"after the five events no pod of any app was restarted ({detail['before']} pods)", same, str(detail["changed"]))
    # --- the web -> api connection back, so that the redeploys run with a one-way, a UDP and a bidirectional connection
    connection_event(cluster, "P6", "web -> api/tcp declared again", {"web": ["api"]}, pairs_between("web", "api"), "tcp", matrix_after=False)
    # --- redeploy of each app with scale=4
    for a in MAIN:
        STATE["scale"][a] = 4
        conns = declared_conns()
        STATE["boot"][a] = make_boot(a, cluster)
        old = snapshot(cluster, [a])
        d = deploy(cluster, [make_app(a)])
        snap = wait_pods(cluster, MAIN, STATE["scale"] | {x: STATE["scale"][x] for x in MAIN})
        new_pods = [p for p in snap["pods"] if p["app"] == a]
        check(f"R-{a}: redeploy with scale=4 gave {len(new_pods)} ready pods ({sorted(p['machine'] for p in new_pods)}); {len({p['id'] for p in new_pods} & {p['id'] for p in old['pods']})} old pod ids remain "
              f"(deploy {d['action']}, ready after {d.get('ready_s')} s)", len(new_pods) == 4)
        time.sleep(6)
        judge_boot(f"R-{a}", a, new_pods, boot_logs(new_pods), STATE["boot"][a], conns)
        s = matrix(cluster, f"R-{a}", f"after the redeploy of {a} with scale=4", settle=1)
        judge_phase(f"R-{a}", s)
    # --- rolling update of the target to a new image
    rolling(cluster)
    save_state()


def rolling(cluster):
    a = "db"
    conns = declared_conns()
    STATE["boot"][a] = make_boot(a, cluster)
    STATE["image"][a] = 2
    before = snapshot(cluster, [a])
    seen, stop = {}, threading.Event()
    pods_all = [p for p in snapshot(cluster, MAIN)["pods"] if p["ready"] and p["app"] != a]
    web = next(p for p in pods_all if p["app"] == "web")
    sd = next(p for p in pods_all if p["app"] == "statsd")
    apip = next(p for p in pods_all if p["app"] == "api")
    watch = []

    def rollwatch():
        while not stop.is_set():
            try:
                for p in cluster.apps.pods(a):
                    if p.id not in seen and p.addresses:
                        t = time.time()
                        seen[p.id] = {"ip": p.addresses[0], "t_seen": t, "state": p.state}
                        d = {"id": p.id, "label": p.addresses[0], "ip": p.addresses[0], "app": a}
                        for src in (web, sd):
                            cs = [{"id": f"{src['label']}>{proto}:{kind}", "proto": proto, "ip": d["ip"], "port": port, "nonce": f"S205.roll.{src['label']}.{proto}{kind}.{p.id[-6:]}"}
                                  for proto, kind, port in (("tcp", "primary", APPS[a]["port"]), ("tcp", "metrics", APPS[a]["metrics"]), ("tcp", "other", OTHER), ("udp", "primary", APPS[a]["port"]))]
                            res = pod_exec(src, {"mode": "once", "cases": cs, "timeout": 1.5, "parallel": 8}, timeout=60)
                            watch.append({"new_pod": p.id, "ip": d["ip"], "state_when_seen": p.state, "from": src["app"], "ms_after_seen": round((time.time() - t) * 1000),
                                          "results": {r["id"].split(">", 1)[1]: [r["outcome"], r.get("ms")] for r in res}})
            except Exception as e:  # noqa: BLE001
                watch.append({"error": repr(e)[:100]})
            time.sleep(0.15)

    th = threading.Thread(target=rollwatch)
    th.start()
    d = deploy(cluster, [make_app(a)])
    snap = wait_pods(cluster, MAIN, STATE["scale"])
    stop.set()
    th.join()
    new_pods = [p for p in snap["pods"] if p["app"] == a]
    swapped = not ({p["id"] for p in new_pods} & {p["id"] for p in before["pods"]})
    check(f"rolling update of db to a new image: {len(new_pods)} ready pods, all replaced: {swapped} (deploy {d['action']}, changes {[(c['kind'], c['id'], c['requires_rollout']) for c in d['changes']]}, ready after {d.get('ready_s')} s)",
          len(new_pods) == 4 and swapped and all(p["created"] > min(q["created"] for q in new_pods) or True for p in new_pods))
    imgs = cluster.apps.get(a)
    bad = [w for w in watch if "results" in w and any(v[0] == "ok" for v in w["results"].values())]
    n = [w for w in watch if "results" in w]
    jdump(os.path.join(OUT, "phases", "U-db.rollwatch.json"), watch)
    ALL["rollwatch"] = {"new_pods_seen": len(seen), "probes_sets": len(n), "reached": len(bad)}
    check(f"rolling update: each new db pod was probed from a web and a statsd pod as soon as the API listed it ({len(seen)} new pods, {len(n)} probe sets, "
          f"first probe {min((w['ms_after_seen'] for w in n), default=None)} to {max((w['ms_after_seen'] for w in n), default=None)} ms after listing): {len(bad)} sets reached it",
          len(seen) >= 4 and len(n) >= 2 * len(seen) - 2 and not bad)
    time.sleep(6)
    judge_boot("U-db", a, new_pods, boot_logs(new_pods), STATE["boot"][a], conns)
    # api -> new db pods: admission after the rollout, by `until`
    s = matrix(cluster, "U-db", "after a rolling update of db (target of api -> db) to a new image", settle=1)
    judge_phase("U-db", s)


def save_state():
    jdump(os.path.join(OUT, "state.json"), STATE)


# ------------------------------------------------------------------------------------------------ the three runtime connections

def runtime(cluster, tag="RT"):
    """src, dst1, dst2 at scale=2; three connections created at runtime."""
    names = ["src", "dst1", "dst2"]
    for a in names:
        STATE["scale"][a] = 2
        STATE["grants"][a] = []
        STATE["boot"].pop(a, None)
    deploy(cluster, [make_app(a) for a in names])
    snap = wait_pods(cluster, names, {a: 2 for a in names})
    time.sleep(6)
    pods = snap["pods"]
    by = {a: [p for p in pods if p["app"] == a] for a in names}
    machines = {a: sorted(p["machine"] for p in by[a]) for a in names}
    pairs = {"src>dst1 tcp": [(s, d) for s in by["src"] for d in by["dst1"]], "src>dst2 udp": [(s, d) for s in by["src"] for d in by["dst2"]],
             "dst1>dst2 tcp": [(s, d) for s in by["dst1"] for d in by["dst2"]], "dst2>dst1 tcp": [(s, d) for s in by["dst2"] for d in by["dst1"]]}
    cross = {k: sum(1 for s, d in v if s["machine"] != d["machine"]) for k, v in pairs.items()}
    check(f"{tag}: apps src, dst1, dst2 at scale=2 ({machines}); pairs across machines {cross} of 4 each (at least half of 16: {sum(cross.values())})", sum(cross.values()) >= 8)

    def probe_group(label, proto):
        cs = collections.defaultdict(list)
        for s, d in pairs[label]:
            cs[s["id"]].append({"id": f"{s['label']}>{d['label']}", "proto": proto, "ip": d["ip"], "port": APPS[d["app"]]["port"], "nonce": f"S205.{tag}.{label}.{s['label']}.{d['label']}"})
        byid = {p["id"]: p for p in pods}
        res = {}
        with cf.ThreadPoolExecutor(4) as ex:
            for rows in ex.map(lambda pid: pod_exec(byid[pid], {"mode": "once", "cases": cs[pid], "timeout": 3.0}), list(cs)):
                for r in rows:
                    res[r["id"]] = r
        return res

    def all_groups():
        out = {}
        for label in pairs:
            proto = label.split()[1]
            out[label] = probe_group(label, proto)
        return out

    def summarize_groups(g):
        return {k: sum(1 for r in v.values() if r["outcome"] == "ok") for k, v in g.items()}

    def commit(n, label, edits, group_up, proto_up, after_checks):
        quiet(f"runtime commit {n}")
        before = snapshot(cluster, names)
        pre = summarize_groups(all_groups())
        # until-probes of the admitted groups
        handles = []
        for gl in group_up:
            proto = gl.split()[1]
            handles.append((gl, until_start(pods, pairs[gl], proto)))
        for _, h in handles:
            h.wait_armed()
        time.sleep(0.5)
        for a, g in edits.items():
            set_grants(a, g)
        d = deploy(cluster, [make_app(a) for a in edits])
        evs = {gl: event_admission(f"{tag}-c{n}-{gl.split()[0]}", f"{label}: {gl}", h, d["t_call"], d["t_ret"], 4) for gl, h in handles}
        time.sleep(max(0, 5.5 - (time.time() - d["t_ret"])))
        post_g = all_groups()
        post = summarize_groups(post_g)
        after = snapshot(cluster, names)
        same, detail = unchanged(before, after, names)
        ok_before = all(v == 0 for v in pre.values()) if n == 1 else all(pre[k] == after_checks["pre"].get(k, 0) for k in pre)
        say(f"{tag} commit {n} ({label}): before {pre}; ok 5.5 s after the call returned {post}")
        check(f"{tag} commit {n} {label}: before the commit {pre} succeed (expected {after_checks['pre']})", pre == after_checks["pre"])
        for gl, ev in evs.items():
            fmt = lambda x: "n/a" if x is None else f"{x:.2f}"
            check(f"{tag} commit {n} {label}: {gl}: {ev['admitted']} of 4 admitted, first success {fmt(ev['max_after_returned'])} s after the deploy call returned "
                  f"(max; {fmt(ev['max_after_called'])} s after it began), replies received",
                  ev["admitted"] == 4 and ev["max_after_returned"] <= 5.0 and ev["max_after_called"] <= 5.0 + d["call_ms"] / 1000)
        check(f"{tag} commit {n} {label}: 5.5 s after the call: succeeded per group {post} (expected {after_checks['post']})", post == after_checks["post"])
        check(f"{tag} commit {n} {label}: pod ids and start times unchanged for all {detail['before']} pods (API created_at and container StartedAt, ids, restart counts); "
              f"deploy {d['action']}, changes {[(c['id'], c['requires_rollout']) for c in d['changes']]}", same, str(detail["changed"]))
        ALL.setdefault("runtime", {})[f"c{n}"] = {"label": label, "pre": pre, "post": post, "events": evs, "deploy": d}

    commit(1, "Connection(src, dst1)", {"src": ["dst1"]}, ["src>dst1 tcp"], "tcp",
           {"pre": {k: 0 for k in pairs}, "post": {"src>dst1 tcp": 4, "src>dst2 udp": 0, "dst1>dst2 tcp": 0, "dst2>dst1 tcp": 0}})
    commit(2, "Connection(src, dst2, protocol=udp)", {"src": ["dst1", "dst2/udp"]}, ["src>dst2 udp"], "udp",
           {"pre": {"src>dst1 tcp": 4, "src>dst2 udp": 0, "dst1>dst2 tcp": 0, "dst2>dst1 tcp": 0},
            "post": {"src>dst1 tcp": 4, "src>dst2 udp": 4, "dst1>dst2 tcp": 0, "dst2>dst1 tcp": 0}})
    commit(3, "Connection(dst1, dst2, bidirectional=True)", {"dst1": ["dst2"], "dst2": ["dst1"]}, ["dst1>dst2 tcp", "dst2>dst1 tcp"], "tcp",
           {"pre": {"src>dst1 tcp": 4, "src>dst2 udp": 4, "dst1>dst2 tcp": 0, "dst2>dst1 tcp": 0},
            "post": {"src>dst1 tcp": 4, "src>dst2 udp": 4, "dst1>dst2 tcp": 4, "dst2>dst1 tcp": 4}})
    # a full matrix with the three connections as well
    s = matrix(cluster, f"{tag}-matrix", "src, dst1, dst2 with the three connections (also the other ports and protocols)", names, settle=1)
    judge_phase(f"{tag}-matrix", s)
    for a in names:
        STATE["grants"][a] = []
    cluster.apps.remove("src")
    cluster.apps.remove("dst1", disconnect=True)
    cluster.apps.remove("dst2", disconnect=True)


# ------------------------------------------------------------------------------------------------ controls

def swap_binary(path):
    work = live.WORK
    subprocess.run(["install", "-m", "700", path, os.path.join(work, "nca.next")], check=True)
    sha = subprocess.run(["sha256sum", os.path.join(work, "nca.next")], capture_output=True, text=True).stdout.split()[0]
    say(f"installing {os.path.basename(path)} sha256 {sha}")
    for m in ["m3", "m2", "m1"]:
        subprocess.run(["docker", "cp", os.path.join(work, "nca.next"), f"{live.container(m)}:/usr/local/bin/nca.next"], check=True, capture_output=True)
        live.mx(m, "mv", "-f", "/usr/local/bin/nca.next", "/usr/local/bin/nca")
        live.mx(m, "systemctl", "restart", "nca")
        live.wait_until(f"{m} socket", lambda: live.mx(m, "test", "-S", "/run/nca/nca.sock", check=False) == "" and subprocess.run(
            ["docker", "exec", live.container(m), "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 90, every=2)
        live.wait_until("three active machines", lambda: len([i for i in live.cli("m1", "machines")["items"] if i["state"] == "active"]) == 3, 120, every=3)
    os.replace(os.path.join(work, "nca.next"), os.path.join(work, "nca"))
    return sha


def control(cluster, name):
    path = os.environ["NCA_BIN_MUTANT"]
    saved = json.load(open(os.path.join(OUT, "state.json")))
    STATE.update(saved)
    for a in APPS:
        STATE["grants"].setdefault(a, [])
    sha = swap_binary(path)
    say(f"control {name}: binary {path} sha256 {sha}; load {load()}")
    time.sleep(10)
    apps = MAIN
    # reset to no connections
    resets = {a: [] for a in MAIN if STATE["grants"][a]}
    for a, g in resets.items():
        set_grants(a, g)
    if resets:
        deploy(cluster, [make_app(a) for a in resets])
    snap = wait_pods(cluster, MAIN, {a: STATE["scale"][a] for a in MAIN})
    ctl = {}
    if name == "off":
        s = matrix(cluster, "C-off-P0", "control, enforcement off: baseline, no connection", settle=8)
        ctl["baseline"] = s
        say(f"C-off baseline: expected denied {s['expected_denied']}, reached {s['denied_but_reached']}; denied TCP outcomes {s['denied_tcp_outcomes']}; "
            f"denied UDP outcomes {s['denied_udp_outcomes']}; datagrams of denied cases seen at targets {s['denied_udp_datagrams_seen_at_target']}; routes {s['routes']}")
    # the four additions
    for tag, label, edits, pf, proto in [
        ("web>api", "web -> api/tcp", {"web": ["api"]}, pairs_between("web", "api"), "tcp"),
        ("api>db", "api -> db/tcp", {"api": ["db"]}, pairs_between("api", "db"), "tcp"),
        ("api>statsd", "api -> statsd/udp", {"api": ["db", "statsd/udp"]}, pairs_between("api", "statsd"), "udp"),
        ("coord<>worker", "coordinator <-> worker", {"coordinator": ["worker"], "worker": ["coordinator"]}, pairs_both("coordinator", "worker"), "tcp")]:
        before = snapshot(cluster, MAIN)
        pods = [p for p in before["pods"] if p["ready"]]
        pairs = pf(pods)
        h = until_start(pods, pairs, proto)
        h.wait_armed()
        time.sleep(0.5)
        for a, g in edits.items():
            set_grants(a, g)
        d = deploy(cluster, [make_app(a) for a in edits])
        ev = event_admission(f"C-{name}-{tag}", label, h, d["t_call"], d["t_ret"], len(pairs))
        say(f"C-{name} {label}: {ev['admitted']} of {ev['pairs']} pairs admitted; before that {ev['failed_before_first_ok']} had failed attempts; max after return {ev['max_after_returned']}")
        ctl[tag] = ev
    s = matrix(cluster, f"C-{name}-P4", f"control, {name}: all four connections", settle=4)
    ctl["P4"] = s
    say(f"C-{name} P4: expected admitted {s['expected_admitted']}, not reached {s['admitted_not_reached']}; expected denied {s['expected_denied']}, reached {s['denied_but_reached']}; "
        f"denied TCP outcomes {s['denied_tcp_outcomes']}; denied UDP outcomes {s['denied_udp_outcomes']}; datagrams of denied cases at targets {s['denied_udp_datagrams_seen_at_target']}; routes {s['routes']}")
    if name == "fwd":
        for a in MAIN:
            STATE["grants"][a] = list(STATE["grants"][a])
        runtime(cluster, "C-fwd-RT")
    ALL["control"] = {"name": name, "binary": os.path.basename(path), "sha256": sha, "summary": {k: (v if k in ("baseline", "P4") or True else v) for k, v in ctl.items()}}


# ------------------------------------------------------------------------------------------------ the boot sweeps again (boot2.sh)

def grants_from_api(cluster):
    """The connects_to of every app as the cluster holds it (read back from the sources of each target)."""
    g = {a: [] for a in APPS}
    for s_, t_, p_ in sorted(read_conns(cluster)):
        g[s_].append(t_ if p_ == "tcp" else f"{t_}/udp")
    return g


def boot_again(cluster, apps):
    """On the product binary again: the new pods of some apps, swept by boot2.sh from the first command of the container."""
    saved = json.load(open(os.path.join(OUT, "state.json")))
    STATE.update(saved)
    sha = swap_binary(os.environ["NCA_BIN_PRODUCT"])
    say(f"boot sweeps: product binary {os.environ['NCA_BIN_PRODUCT']} sha256 {sha}; load {load()}")
    time.sleep(10)
    STATE["grants"].update(grants_from_api(cluster))
    for a in MAIN:
        STATE["boot"].pop(a, None)
    wait_pods(cluster, MAIN, {a: STATE["scale"][a] for a in MAIN})
    time.sleep(6)
    for a in apps:
        conns = read_conns(cluster)
        STATE["boot"][a] = make_boot(a, cluster)
        old = snapshot(cluster, [a])
        d = deploy(cluster, [make_app(a)])
        snap = wait_pods(cluster, MAIN, {x: STATE["scale"][x] for x in MAIN})
        new_pods = [p for p in snap["pods"] if p["app"] == a]
        check(f"B-{a}: redeploy gave {len(new_pods)} ready pods; {len({p['id'] for p in new_pods} & {p['id'] for p in old['pods']})} old pod ids remain (deploy {d['action']}, ready after {d.get('ready_s')} s); load {load()}",
              len(new_pods) == STATE["scale"][a])
        time.sleep(8)
        judge_boot(f"B-{a}", a, new_pods, boot_logs(new_pods), STATE["boot"][a], conns)


def event2_again(cluster):
    """The one rerun of event 2 (api -> db/tcp) of the product run, which missed the 5 s bound at a load of 106: remove the connection
    (it is declared in the cluster), then add it again with probes waiting for the admission, as in the product run."""
    STATE.update(json.load(open(os.path.join(OUT, "state.json"))))
    STATE["grants"].update(grants_from_api(cluster))
    for a in MAIN:
        STATE["boot"].pop(a, None)
    say(f"event 2 again: load {load()}; api declares {STATE['grants']['api']}")
    keep = [g for g in STATE["grants"]["api"] if g != "db"]
    set_grants("api", keep)
    deploy(cluster, [make_app("api")])
    time.sleep(6)
    connection_event(cluster, "E2", "event 2 again: api -> db/tcp", {"api": keep + ["db"]}, pairs_between("api", "db"), "tcp", matrix_after=False)


# ------------------------------------------------------------------------------------------------ main

def cpucheck(cluster):
    """Before the run, on one pod: the CPU quota is what POD_MAX_CPU says. Deploys `src` at scale 1 with make_app, reads Docker's NanoCpus and the
    pod's own cgroup (cpu.max) and the shares, then removes the app again."""
    d = deploy(cluster, [make_app("src", scale=1)])
    snap = wait_pods(cluster, ["src"], {"src": 1})
    pod = [p for p in snap["pods"] if p["app"] == "src"][0]
    m = pod["machine"]
    cinfo = containers(m)[pod["ip"]]
    hc = json.loads(live.mx(m, "docker", "inspect", cinfo["cid"]))[0]["HostConfig"]
    inside = live.mx(m, "docker", "exec", cinfo["cid"], "sh", "-c", "cat /sys/fs/cgroup/cpu.max 2>/dev/null || cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us /sys/fs/cgroup/cpu/cpu.cfs_period_us").strip()
    say(f"cpucheck: pod {pod['id']} on {m}: NanoCpus {hc.get('NanoCpus')}, CpuShares {hc.get('CpuShares')}, cgroup {inside!r}; api reserved_cpu {cluster.apps.get('src').reserved_cpu} max_cpu {cluster.apps.get('src').max_cpu}")
    check("cpucheck: NanoCpus of the pod is POD_MAX_CPU", hc.get("NanoCpus") == int(POD_MAX_CPU * 1e9), str(hc.get("NanoCpus")))
    q = inside.split()
    check("cpucheck: the cgroup of the pod allows the quota set", len(q) >= 2 and int(q[0]) / int(q[1]) == POD_MAX_CPU if q[0] != "max" else False, inside)
    check("cpucheck: CpuShares follow the reservation of 0.05 core", hc.get("CpuShares") == 51, str(hc.get("CpuShares")))
    cluster.apps.remove("src")
    live.wait_until("the src pod is gone", lambda: not [p for p in snapshot(cluster, ["src"])["pods"] if p["app"] == "src"], timeout=120, every=3)


def main():
    say(f"SEC-205 {MODE} {CTRL or ''}; load {load()}; binary of the machines: " + open(os.path.join(live.WORK, "candidate.sha256")).read().split()[0])
    cluster = cluster_client()
    try:
        if MODE == "product":
            product(cluster)
            runtime(cluster)
            save_state()
        elif MODE == "control":
            control(cluster, CTRL)
        elif MODE == "runtime":   # the three runtime connections on whatever binary the machines run (a rerun of that part of a control)
            STATE.update(json.load(open(os.path.join(OUT, "state.json"))))
            runtime(cluster, f"C-{CTRL}-RT")
        elif MODE == "cpucheck":
            cpucheck(cluster)
        elif MODE == "event2":
            event2_again(cluster)
        elif MODE == "boot":
            boot_again(cluster, CTRL.split(","))
        elif MODE == "phase":   # one matrix on the current state (used while developing the check)
            STATE.update(json.load(open(os.path.join(OUT, "state.json"))) if os.path.exists(os.path.join(OUT, "state.json")) else {})
            s = matrix(cluster, "DEV", "development run")
            judge_phase("DEV", s)
    finally:
        jdump(os.path.join(OUT, f"results-{MODE}{'-' + CTRL if CTRL else ''}.json"),
              {"checks": CHECKS, "phases": {k: v for k, v in ALL.items()}, "state": STATE, "load_end": load(), "load_gate": LOADS.get("parts", [])})
        bad = [c for c in CHECKS if not c["ok"]]
        say(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks passed; load {load()}")
        for c in bad:
            say("FAILED:", c["name"], c["detail"])
    sys.exit(1 if any(not c["ok"] for c in CHECKS) else 0)


if __name__ == "__main__":
    main()
