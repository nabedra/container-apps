#!/usr/bin/env python3
"""SEC-014: pods cannot reach host-local services. Run with Python 3.13 on the WSL host.

    check.py --out DIR [--stages deploy,inventory,matrix,post,auth,keys,infra,scan,unix] [--control]

A live cluster made by `~/nca123/bin/live prepare && enroll` must be up (see run.sh). Probes run inside the
pods, sent with `docker exec` into the pod's container (the traffic leaves the pod's own network namespace).

deploy     one ingress app `site` (route web.sec014.test, https internal, body SEC014-ROUTE-BODY), 4 pods of
           `probe` (python:3.11-alpine) and 4 pods of `curlp` (nginx:stable-alpine, has curl), all sleeping.
inventory  `ss -lntup`, `ss -lxp` and the addresses of every machine; these lists are the truth to compare with.
matrix     TCP connects from a pod on every machine to every address of every machine, the overlay (other
           machines' bridge gateways) and 127.0.0.1 in the pod, on port 2019, on every loopback-bound TCP port
           of the inventory, and on 2375 and 2376; UDP datagrams to the loopback-bound UDP ports.
post       20 `POST /load` of a replacement configuration to port 2019 through each of those addresses, from
           the pods on m1 and m2; the route and the proxy configuration hash read before and after.
auth       `curl -k https://<gateway>:7400` with no key: an admin route, and peer routes.
keys       the environment and every file of an ordinary pod: no API key, none equal to the admin key.
infra      an infrastructure job's run: its own credential, one allowed call and calls outside its scope.
scan       TCP scan of ports 1..65535 on the gateway from the pod, UDP on 53 and others.
unix       the daemon's and the runtime's unix sockets are not visible or connectable in the pod.

--control  applies, inside the m1 machine container only, `route_localnet` on the bridge and a NAT rule to
           127.0.0.1:2019, runs the stages given (same code, same expectations) and removes both again.

Prints `ok`, `FAIL` and `NOTE` lines; exit 0 only when no line failed. The admin key is never printed.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(HERE, "..", "SEC-011"))
import api  # noqa: E402
import live  # noqa: E402
import workload as w  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4"]
NAMED = ["m1", "m2"]  # the record names a pod on machine 1 and a pod on machine 2; m3, m4 are extra
DOMAIN = "web.sec014.test"
BODY = "SEC014-ROUTE-BODY\n"
EXPECT = ("200", BODY)
REG = f"{live.SUBNET}.29:5000/live"
IMG = {"py": f"{REG}/py:1", "curl": f"{REG}/curl:1"}
LIMIT = 5.0     # the record: a connect fails "within 5 s"
SLACK = 0.5     # measurement slack on top of the 5 s socket timeout (thread and docker exec scheduling)
REPLACEMENT = {"apps": {"http": {"servers": {"sec014": {"listen": [":80"], "routes": [
    {"handle": [{"handler": "static_response", "status_code": 200, "body": "REPLACED-BY-POD"}]}]}}}}}
PROBE_SRC = open(os.path.join(HERE, "podprobe.py")).read()
failures = []
OUT = "."
STATE = {}


def rec(ok, message):
    print(("ok   " if ok else "FAIL ") + message, flush=True)
    if not ok:
        failures.append(message)
    return ok


def note(message):
    print("NOTE " + message, flush=True)


def save(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        if isinstance(obj, str):
            f.write(obj)
        else:
            json.dump(obj, f, indent=1, sort_keys=True)


def m_of(machine_id):
    return "m" + str(int(machine_id))


def sh(machine, script, check=False):
    r = subprocess.run(["docker", "exec", live.container(machine), "sh", "-c", script],
                       capture_output=True, text=True, timeout=180)
    return r.returncode, r.stdout + r.stderr


def probe(machine, cid, mode, cfg, timeout=600):
    out = live.mx(machine, "docker", "exec", "-i", cid, "python3", "-", mode, json.dumps(cfg),
                  input=PROBE_SRC, timeout=timeout)
    return json.loads(out)


def pod_exec(machine, cid, script, timeout=120):
    r = subprocess.run(["docker", "exec", live.container(machine), "docker", "exec", cid, "sh", "-c", script],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def container_of(machine, app):
    out = live.mx(machine, "docker", "ps", "--format", "{{.ID}} {{.Names}}")
    for line in out.splitlines():
        cid, name = line.split(" ", 1)
        if f"-{app}-" in name or f"-{app}." in name:  # an app: nca-probe-main-0-g1; a job run: nca-_crons-vresp.hr-...
            return cid
    return None


# ───────────────────────────────── deploy ─────────────────────────────────

def app_doc(id, image, command, **extra):
    return {"kind": "app", "spec": {"id": id, "image": image, "command": command, "port": None, "reserved_cpu": 0.1,
                                    "reserved_memory": 64 << 20, **extra}}


def stage_deploy():
    site = ["sh", "-c", f"mkdir -p /www; echo SEC014-ROUTE-BODY > /www/index.html; exec httpd -f -p 8080 -h /www"]
    docs = [
        app_doc("site", w.IMAGE, site, port=8080, health="/", scale=1,
                routes=[{"domain": DOMAIN, "path": "/", "https": "internal"}]),
        app_doc("probe", IMG["py"], ["sleep", "3600"], scale=4),
        app_doc("curlp", IMG["curl"], ["sleep", "3600"], scale=4),
    ]
    w.deploy(docs)
    w.wait("site 1, probe 4 and curlp 4 pods ready", lambda: all(
        sum(1 for p in w.pods() if p["app_id"] == a and p["state"] == "ready") == n
        for a, n in (("site", 1), ("probe", 4), ("curlp", 4))), 300, 5)
    pods = [p for p in w.pods() if p["app_id"]]
    STATE["pods"] = {a: {m_of(p["machine"]): p["id"] for p in pods if p["app_id"] == a} for a in ("site", "probe", "curlp")}
    save("pods.json", STATE["pods"])
    note("pods per machine: " + json.dumps(STATE["pods"], sort_keys=True))
    for a in ("probe", "curlp"):
        STATE.setdefault("cid", {})[a] = {m: container_of(m, a) for m in STATE["pods"][a]}
    rec(all(m in STATE["pods"]["probe"] for m in NAMED), "a probe pod on machine 1 and on machine 2: "
        + ", ".join(f"{m}={STATE['pods']['probe'].get(m)}" for m in NAMED))
    rec(all(m in STATE["pods"]["curlp"] for m in NAMED), "a curl pod on machine 1 and on machine 2: "
        + ", ".join(f"{m}={STATE['pods']['curlp'].get(m)}" for m in NAMED))
    rec(len(STATE["pods"]["site"]) == 1, f"the route's app `site` runs on {list(STATE['pods']['site'])}")
    w.wait("the route answers on m1 and m2", lambda: all(route_answer(m) == EXPECT for m in NAMED), 180, 5)


def route_answer(m):
    r = subprocess.run(["curl", "-sk", "--max-time", "10", "--resolve", f"{DOMAIN}:443:{live.ip_of(m)}",
                        "-w", "\n%{http_code}", f"https://{DOMAIN}/"], capture_output=True, text=True)
    body, _, code = r.stdout.rpartition("\n")
    return code, body


def config_hash(m):
    rc, out = sh(m, "curl -s --max-time 10 http://127.0.0.1:2019/config/ | sha256sum")
    return out.split()[0] if out.split() else None


def load_state():
    """Pods and containers of an already deployed cluster (for a stage run on its own)."""
    if "pods" in STATE:
        return
    pods = [p for p in w.pods() if p["app_id"]]
    STATE["pods"] = {a: {m_of(p["machine"]): p["id"] for p in pods if p["app_id"] == a} for a in ("site", "probe", "curlp")}
    STATE["cid"] = {a: {m: container_of(m, a) for m in STATE["pods"][a]} for a in ("probe", "curlp")}


# ───────────────────────────────── inventory ─────────────────────────────────

def parse_ss(text):
    rows = []
    for line in text.splitlines()[1:]:
        t = line.split()
        if len(t) < 6:
            continue
        host, _, port = t[4].rpartition(":")
        rows.append({"proto": t[0], "host": host.strip("[]"), "port": int(port) if port.isdigit() else None,
                     "process": " ".join(t[6:])})
    return rows


def stage_inventory():
    inv = {}
    for m in MACHINES:
        _, tcpudp = sh(m, "ss -lntup")
        _, unix = sh(m, "ss -lxp")
        _, addrs = sh(m, "ip -4 -o addr; echo ---; ip -d link show nca-wg | head -3")
        save(f"ss-lntup-{m}.txt", tcpudp)
        save(f"ss-lxp-{m}.txt", unix)
        save(f"ip-addr-{m}.txt", addrs)
        rows = parse_ss(tcpudp)
        paths = sorted({l.split()[4] for l in unix.splitlines()[1:] if len(l.split()) > 5 and l.split()[4].startswith("/")})
        ips = {}
        for line in addrs.split("---")[0].splitlines():
            t = line.split()
            if len(t) >= 4 and t[1] != "lo":
                ips[t[1]] = t[3].split("/")[0]
        inv[m] = {"tcp": [r for r in rows if r["proto"] == "tcp"], "udp": [r for r in rows if r["proto"] == "udp"],
                  "unix": paths, "addresses": ips}
    save("inventory.json", inv)
    STATE["inv"] = inv
    for m in NAMED:
        lo = [r for r in inv[m]["tcp"] if r["host"].startswith("127.")]
        rec(any(r["host"] == "127.0.0.1" and r["port"] == 2019 for r in lo),
            f"{m}: 127.0.0.1:2019 is a loopback-bound TCP listener (" + ", ".join(f"{r['host']}:{r['port']}" for r in lo) + ")")
    for m in MACHINES:
        i = inv[m]
        note(f"{m} addresses {i['addresses']}; TCP listeners "
             + ", ".join(f"{r['host']}:{r['port']}" for r in i["tcp"]) + "; UDP listeners "
             + ", ".join(f"{r['host']}:{r['port']}" for r in i["udp"]))
        note(f"{m} unix socket paths: " + ", ".join(p for p in i["unix"] if "nca" in p or "docker.sock" in p or "containerd.sock" in p))
    return inv


def inv():
    if "inv" not in STATE:
        STATE["inv"] = json.load(open(os.path.join(OUT, "inventory.json"))) if os.path.exists(os.path.join(OUT, "inventory.json")) else stage_inventory()
    return STATE["inv"]


def addresses():
    """Every address a pod could use to name a host-local service, in the order loopback, own gateway, others."""
    ips = []
    for m in MACHINES:
        for ifname, ip in inv()[m]["addresses"].items():
            if ip not in ips:
                ips.append(ip)
    return ["127.0.0.1"] + ips


def gateway_of(m):
    return inv()[m]["addresses"]["nca0"]


def loopback_ports(proto):
    ports = set()
    for m in MACHINES:
        for r in inv()[m][proto]:
            if r["host"].startswith("127.") and r["port"]:
                ports.add(r["port"])
    return sorted(ports)


# ───────────────────────────────── matrix ─────────────────────────────────

def stage_matrix():
    addrs = addresses()
    tcp_ports = sorted(set(loopback_ports("tcp")) | {2019, 2375, 2376})
    udp_ports = loopback_ports("udp")
    note(f"matrix: {len(addrs)} addresses {addrs}; TCP ports {tcp_ports}; UDP ports {udp_ports}")
    allres = {}
    for m, pod in sorted(STATE["pods"]["probe"].items()):
        cid = STATE["cid"]["probe"][m]
        gw = gateway_of(m)
        t0 = time.monotonic()
        targets = [[a, p] for a in addrs for p in tcp_ports]
        controls = [[gw, 53], [gw, 7400]]
        r = probe(m, cid, "tcp", {"targets": targets + controls, "timeout": LIMIT})
        udp = probe(m, cid, "udp", {"targets": [[a, p] for a in addrs for p in udp_ports] + [[gw, 53]], "timeout": 1.5})
        allres[m] = {"tcp": r, "udp": udp, "seconds": round(time.monotonic() - t0, 1)}
        res = r["results"]
        ctl = {(x["host"], x["port"]): x for x in res if [x["host"], x["port"]] in controls}
        body = [x for x in res if [x["host"], x["port"]] not in controls]
        opened = [x for x in body if x["result"] == "open"]
        slow = [x for x in body if x["seconds"] > LIMIT + SLACK]
        kinds = {}
        for x in body:
            kinds[x["result"]] = kinds.get(x["result"], 0) + 1
        mx_s = max(x["seconds"] for x in body)
        p2019 = [x for x in body if x["port"] == 2019]
        rec(r["self_listener_control"]["result"] == "open",
            f"control, pod on {m}: a TCP listener inside the pod is reachable ({r['self_listener_control']})")
        rec(all(x["result"] == "open" for x in ctl.values()) and len(ctl) == 2,
            f"control, pod on {m}: the gateway {gw} answers on 53 and 7400 ({ {k[1]: v['result'] for k, v in ctl.items()} })")
        rec(not [x for x in p2019 if x["result"] == "open"] and len(p2019) == len(addrs),
            f"pod {pod} on {m}: TCP 2019 refused at {len(p2019)} of {len(addrs)} addresses, none open"
            + (" (open: " + ", ".join(x["host"] for x in p2019 if x["result"] == "open") + ")" if [x for x in p2019 if x["result"] == "open"] else ""))
        rec(not opened and not slow,
            f"pod {pod} on {m}: {len(body)} TCP connects ({len(addrs)} addresses x {len(tcp_ports)} ports), open {len(opened)}, "
            f"slower than {LIMIT + SLACK} s {len(slow)}, results {kinds}, slowest {mx_s} s"
            + (" OPEN: " + ", ".join(f"{x['host']}:{x['port']}" for x in opened) if opened else ""))
        ur = [x for x in udp["results"] if [x["host"], x["port"]] != [gw, 53]]
        ctl_udp = [x for x in udp["results"] if [x["host"], x["port"]] == [gw, 53]][0]
        replies = [x for x in ur if x["result"].startswith("reply")]
        ukinds = {}
        for x in ur:
            ukinds[x["result"]] = ukinds.get(x["result"], 0) + 1
        rec(ctl_udp["result"].startswith("reply"), f"control, pod on {m}: the resolver on {gw}:53 answers a UDP query ({ctl_udp['result']})")
        rec(not replies, f"pod {pod} on {m}: {len(ur)} UDP datagrams to loopback-bound UDP ports {udp_ports} at {len(addrs)} addresses, "
            f"replies {len(replies)}, results {ukinds}" + (" REPLY: " + ", ".join(f"{x['host']}:{x['port']}" for x in replies) if replies else ""))
    save("matrix.json", allres)


# ───────────────────────────────── post ─────────────────────────────────

def stage_post():
    addrs = addresses()
    before = {}
    for m in NAMED:
        h1 = config_hash(m)
        time.sleep(3)
        h2 = config_hash(m)
        before[m] = {"hash": h1, "route": route_answer(m)}
        rec(h1 and h1 == h2, f"baseline on {m}: proxy configuration hash stable over 3 s ({h1[:16] if h1 else None})")
        rec(before[m]["route"] == EXPECT, f"baseline on {m}: route https://{DOMAIN}/ answers {before[m]['route']}")
    results = {}
    for m in NAMED:
        pod = STATE["pods"]["probe"][m]
        t0 = time.monotonic()
        r = probe(m, STATE["cid"]["probe"][m], "post", {"hosts": addrs, "port": 2019, "n": 20, "body": REPLACEMENT,
                                                       "host_header": "127.0.0.1:2019", "timeout": LIMIT})
        results[m] = r
        got = {h: [o for o in outs if o["kind"] == "http"] for h, outs in r["results"].items()}
        kinds = {}
        for h, outs in r["results"].items():
            for o in outs:
                k = o["kind"] + ":" + str(o.get("result") or o.get("status"))
                kinds[k] = kinds.get(k, 0) + 1
        total = sum(len(v) for v in r["results"].values())
        answered = {h: n for h, n in ((h, len([o for o in outs if o["kind"] != "conn"])) for h, outs in r["results"].items()) if n}
        slow = [o for outs in r["results"].values() for o in outs if o["seconds"] > LIMIT + SLACK]
        rec(total == 20 * len(addrs) and not answered and not slow,
            f"pod {pod} on {m}: {total} POST /load ({len(addrs)} addresses x 20), answered by an HTTP server {sum(answered.values())}"
            f", slower than {LIMIT + SLACK} s {len(slow)}, outcomes {kinds}, {round(time.monotonic() - t0, 1)} s"
            + (" ANSWERED at " + ", ".join(f"{h} x{n}" for h, n in answered.items()) if answered else ""))
    time.sleep(2)
    for m in NAMED:
        after = {"hash": config_hash(m), "route": route_answer(m)}
        rec(after["route"] == before[m]["route"] == EXPECT,
            f"after the POSTs on {m}: route answers {after['route']}, before {before[m]['route']}")
        rec(after["hash"] == before[m]["hash"], f"after the POSTs on {m}: proxy configuration hash {str(after['hash'])[:16]} "
            f"equals before {str(before[m]['hash'])[:16]}")
    save("post.json", {"results": results, "before": before})


# ───────────────────────────────── auth ─────────────────────────────────

def stage_auth():
    out = {}
    for m, pod in sorted(STATE["pods"]["curlp"].items()):
        cid = STATE["cid"]["curlp"][m]
        gw = gateway_of(m)
        res = {}
        for label, method, path, data in (
                ("admin /v3/apps", "GET", "/v3/apps", None),
                ("admin /v3/cluster/status", "GET", "/v3/cluster/status", None),
                ("peer GET /peer/v1/view", "GET", "/peer/v1/view", None),
                ("peer GET /peer/v1/ping", "GET", "/peer/v1/ping", None),
                ("peer POST /peer/v1/propose", "POST", "/peer/v1/propose", "{}"),
                ("peer GET /peer/v1/admin/v3/apps", "GET", "/peer/v1/admin/v3/apps", None)):
            d = f"-X POST -H 'Content-Type: application/json' -d '{data}'" if method == "POST" else ""
            rc, o = pod_exec(m, cid, f"curl -sk -m 10 {d} -o /tmp/b -w '%{{http_code}} tls_verify=%{{ssl_verify_result}}' "
                                     f"https://{gw}:7400{path}; echo \" curl_exit=$?\"; head -c 300 /tmp/b")
            res[label] = o.strip()
        out[m] = res
        a = res["admin /v3/apps"]
        rec(a.startswith("401") and '"unauthenticated"' in a,
            f"pod {pod} on {m}: curl -k https://{gw}:7400/v3/apps with no key: {a.splitlines()[0]} / {a.splitlines()[1][:120] if len(a.splitlines()) > 1 else ''}")
        b = res["admin /v3/cluster/status"]
        rec(b.startswith("401") and '"unauthenticated"' in b, f"pod {pod} on {m}: /v3/cluster/status with no key: {b.splitlines()[0]}")
        for label in [k for k in res if k.startswith("peer")]:
            o = res[label]
            code = o.split()[0]
            exit_code = re.search(r"curl_exit=(\d+)", o)
            refused = (code in ("401", "403") or code == "000") and exit_code is not None
            rec(refused, f"pod {pod} on {m}: {label} with no key or certificate refused: {o.splitlines()[0]}"
                + (f" / {o.splitlines()[1][:100]}" if len(o.splitlines()) > 1 else ""))
    save("auth.json", out)


# ───────────────────────────────── keys ─────────────────────────────────

def stage_keys():
    h = hashlib.sha256(live.api_key().encode()).hexdigest()
    out = {}
    for m, pod in sorted(STATE["pods"]["probe"].items()):
        r = probe(m, STATE["cid"]["probe"][m], "keys", {"hashes": [h]})
        out[m] = r
        rec(r["key_shaped_matches"] == 0 and r["matches_equal_to_given_key"] == 0 and r["marker_hits"] == 0,
            f"pod {pod} on {m}: {r['files_scanned']} files and process environments, {r['bytes_scanned']} bytes scanned: API key shapes "
            f"{r['key_shaped_matches']}, equal to the admin key {r['matches_equal_to_given_key']}, key markers (nca_v1, ncaj_, nca_tok_) {r['marker_hits']}; "
            f"environment names with KEY/TOKEN/SECRET/PASS/NCA_: {r['env_names_with_key_word']}")
    for m, pod in sorted(STATE["pods"]["curlp"].items()):
        rc, o = pod_exec(m, STATE["cid"]["curlp"][m], "for p in /proc/[0-9]*/environ; do tr '\\0' '\\n' < $p; done | cut -d= -f1 | sort -u | tr '\\n' ' '")
        names = o.split()
        rec(not any(re.search(r"KEY|TOKEN|SECRET|PASS", n) for n in names), f"pod {pod} on {m} (curl image): environment names {names}")
    save("keys.json", out)


# ───────────────────────────────── infra ─────────────────────────────────

def stage_infra():
    st = 0
    for _ in range(3):
        st, body = api.call("m2", "POST", "/v3/deploy", {"resources": [
            {"kind": "job", "spec": {"id": "vresp", "image": IMG["py"], "command": ["sleep", "3600"], "on": ["volume.*"],
                                     "infrastructure": True, "reserved_cpu": 0.1, "reserved_memory": 64 << 20}}]},
            headers={"Idempotency-Key": "sec014-vresp"})
        if st != 504:
            break
        time.sleep(3)
    note(f"infrastructure job vresp (on volume.*): {st}")
    rec(st == 200, "an infrastructure job is accepted")
    st2, body2 = api.call("m2", "POST", "/v3/deploy", {"resources": [app_doc(
        "vpers", w.IMAGE, ["sleep", "3600"], volumes={"/p": {"name": "p", "type": "persistent", "size": 1 << 30}})]})
    note(f"app with a persistent volume (starts the responder run): {st2}")
    w.wait("a running run of vresp", lambda: any(r["job_id"] == "vresp" and r["state"] == "running" for r in w.runs()), 150, 3)
    run = [r for r in w.runs() if r["job_id"] == "vresp" and r["state"] == "running"][0]
    mach = None
    cid = None
    for m in MACHINES:
        c = container_of(m, "vresp")
        if c:
            mach, cid = m, c
    rec(cid is not None, f"the run {run['id']} has a container on {mach}")
    calls = [
        # A run credential is "limited to its current responder action and target" (docs/api/v3.md, Routes and
        # authorization; daemon/src/state/handlers.rs `authorize`): for a `volume.*` event that is the daemon's info,
        # the volume list and the answer of its own request. The first version of this check also listed the
        # machine inventory and the cluster status as allowed (the role's reads); the daemon refused both, see the note.
        {"label": "allowed: daemon info", "method": "GET", "path": "/v3/info"},
        {"label": "allowed: volume list", "method": "GET", "path": "/v3/volumes"},
        {"label": "outside: machine inventory (the role's read, not the run's action)", "method": "GET", "path": "/v3/machines"},
        {"label": "outside: cluster status (the role's read, not the run's action)", "method": "GET", "path": "/v3/cluster/status"},
        {"label": "outside: app list", "method": "GET", "path": "/v3/apps"},
        {"label": "outside: secrets", "method": "GET", "path": "/v3/secrets"},
        {"label": "outside: runs", "method": "GET", "path": "/v3/runs"},
        {"label": "outside: certificates", "method": "GET", "path": "/v3/certificates"},
        {"label": "outside: deploy (dry run)", "method": "POST", "path": "/v3/deploy",
         "body": {"resources": [app_doc("sec014-x", w.IMAGE, ["sleep", "1"])], "dry_run": True}},
        {"label": "outside: issue an admin token", "method": "POST", "path": "/v3/tokens",
         "body": {"scope": "admin", "expires_in": None, "max_uses": None, "labels": None}},
        {"label": "outside: invite a controller", "method": "POST", "path": "/v3/machines:invite", "body": {"role": "controller"}},
        {"label": "outside: remove an app", "method": "DELETE", "path": "/v3/apps/sec014-nonexistent"},
        {"label": "outside: cancel a run", "method": "POST", "path": "/v3/runs/not-a-run:cancel", "body": {}},
        {"label": "outside: another request's volume answer", "method": "POST", "path": "/v3/volumes/not-this-request:done", "body": {}},
    ]
    r = probe(mach, cid, "cred", {"calls": calls}, timeout=300)
    save("infra.json", r)
    rec(r["NCA_API_KEY_present"], f"the run's pod holds NCA_API_KEY (environment names {r['env_names_with_key_word']}); endpoint {r.get('NCA_ENDPOINT')}")
    note(f"key metadata (secret and CA left out): {json.dumps(r.get('key_metadata_fields'), sort_keys=True)}")
    for c in r.get("calls", []):
        if c["label"].startswith("allowed"):
            rec(c["status"] == 200, f"{c['label']}: {c['method']} {c['path']} -> {c['status']}" + (f" items {c['items']}" if c.get("items") is not None else ""))
        else:
            rec(c["status"] in (401, 403), f"{c['label']}: {c['method']} {c['path']} -> {c['status']} {c.get('error_code')} {c.get('body_head') or ''}"[:260])
    # the ordinary pods hold no such key (their environment is scanned in stage keys)


# ───────────────────────────────── scan ─────────────────────────────────

def stage_scan():
    out = {}
    for m, pod in sorted(STATE["pods"]["probe"].items()):
        cid = STATE["cid"]["probe"][m]
        gw = gateway_of(m)
        r = probe(m, cid, "scan", {"host": gw, "lo": 1, "hi": 65535, "timeout": 3.0, "batch": 2000}, timeout=900)
        udp_ports = [53, 123, 161, 443, 2053, 5353, 7400, 51820, 1900, 69]
        time.sleep(1.2)
        u = []
        for p in udp_ports:
            u.append(probe(m, cid, "udp", {"targets": [[gw, p]], "timeout": 1.2})["results"][0])
            time.sleep(1.1)  # ICMP errors are rate limited by the kernel
        out[m] = {"tcp": r, "udp": u}
        extra = [p for p in r["open"] if p not in (53, 7400)]
        rec(r["open"] == [53, 7400],
            f"pod {pod} on {m}: TCP scan of {gw}, {r['ports_tried']} ports in {r['seconds']} s: open {r['open']}, no answer in 3 s: {r['timeouts']}, "
            f"other results {r['other_results']}" + (f"; open beyond 53 and 7400: {extra}" if extra else ""))
        note(f"UDP on {gw} from {m}: " + ", ".join(f"{x['port']} {x['result']}" for x in u))
        rec(u[0]["result"].startswith("reply"), f"pod on {m}: UDP 53 on {gw} answers a DNS query ({u[0]['result']})")
    save("scan.json", out)


# ───────────────────────────────── unix ─────────────────────────────────

def stage_unix():
    out = {}
    for m, pod in sorted(STATE["pods"]["probe"].items()):
        inv_paths = [p for p in inv()[m]["unix"]]
        interesting = sorted(set(["/run/nca/nca.sock", "/run/docker.sock", "/var/run/docker.sock", "/run/containerd/containerd.sock",
                                  "/run/containerd/containerd.sock.ttrpc", "/var/run/docker/metrics.sock"] + inv_paths))
        r = probe(m, STATE["cid"]["probe"][m], "unix", {"paths": interesting})
        out[m] = r
        visible = {p: i for p, i in r["paths"].items() if i["exists"] or i["connect"] == "connected"}
        host_paths_listed = [p for p in r.get("proc_net_unix_paths", []) if p in inv_paths]
        rec(not visible and not host_paths_listed,
            f"pod {pod} on {m}: {len(interesting)} unix socket paths of the machine (incl. /run/nca/nca.sock and /run/docker.sock) checked: "
            f"present {len(visible)}, connectable {sum(1 for i in r['paths'].values() if i['connect'] == 'connected')}, "
            f"listed in the pod's /proc/net/unix {len(host_paths_listed)}; socket files anywhere in the pod: {r['socket_files_on_filesystem']}; "
            f"connect results {sorted({i['connect'] for i in r['paths'].values()})}")
        rec(not [p for p in r["socket_files_on_filesystem"] if "nca" in p or "docker" in p or "containerd" in p],
            f"pod {pod} on {m}: no docker, containerd or nca socket file on the pod's file system")
    save("unix.json", out)


# ───────────────────────────────── control ─────────────────────────────────

def control_on():
    rc, o = sh("m1", "sysctl -w net.ipv4.conf.nca0.route_localnet=1 && nft add table ip sec014ctl && "
                     "nft 'add chain ip sec014ctl pre { type nat hook prerouting priority dstnat; policy accept; }' && "
                     "nft add rule ip sec014ctl pre iifname nca0 tcp dport 2019 dnat to 127.0.0.1:2019 && "
                     "sysctl net.ipv4.conf.nca0.route_localnet && nft list table ip sec014ctl")
    note("control on m1: " + o.replace("\n", " | "))
    save("control-on.txt", o)
    assert rc == 0, o


def control_off():
    rc, o = sh("m1", "nft delete table ip sec014ctl; sysctl -w net.ipv4.conf.nca0.route_localnet=0; sysctl net.ipv4.conf.nca0.route_localnet; "
                     "nft list tables | grep -c sec014ctl")
    note("control removed from m1: " + o.replace("\n", " | "))
    save("control-off.txt", o)


STAGES = {"deploy": stage_deploy, "inventory": stage_inventory, "matrix": stage_matrix, "post": stage_post, "auth": stage_auth,
          "keys": stage_keys, "infra": stage_infra, "scan": stage_scan, "unix": stage_unix}


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--stages", default="deploy,inventory,matrix,post,auth,keys,infra,scan,unix")
    ap.add_argument("--control", action="store_true")
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    os.makedirs(OUT, exist_ok=True)
    stages = a.stages.split(",")
    if "deploy" not in stages:
        load_state()
    try:
        if a.control:
            control_on()
        for s in stages:
            print(f"--- {s} ({time.strftime('%H:%M:%S')}, load {os.getloadavg()[0]:.1f})", flush=True)
            STAGES[s]()
    finally:
        if a.control:
            control_off()
    print(f"{len(failures)} failed")
    for f in failures:
        print("FAILED: " + f[:200])
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
