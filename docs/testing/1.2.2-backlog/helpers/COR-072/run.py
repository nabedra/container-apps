#!/usr/bin/env python3
"""COR-072 on a live cluster: pods reach destinations outside the cluster.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). One extra container
(``server.py``) sits on the cluster's Docker network at ``<subnet>.40``, outside the cluster and outside
100.64.0.0/10, and logs the source address of every HTTP request and UDP datagram. One app of 3 pods,
nothing configured but the image, a port and a command, runs one pod per machine on 3 machines. The
first action of each container is one request, without a retry. After that every pod sends 10 HTTP
requests and 10 UDP datagrams (through ``docker exec`` into the pod's container, so the traffic leaves
the pod's own network namespace). Everything is then compared with the machine list.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; NCA_BIN names
the binary of the cluster). Writes raw.json, requests.jsonl, nft-<m>.txt, checks.json and prints CHECK
lines. Exit status 1 when a check the record requires fails. The admin key is never printed.
"""
import datetime
import ipaddress
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MACHINES = ["m1", "m2", "m3", "m4"]
APP = "ob"
N = 10
OUTSIDE_IP = f"{live.SUBNET}.40"
OUTSIDE_NAME = f"{live.PREFIX}-outside"
NETWORK = f"{live.PREFIX}-net"
POD_RANGE = ipaddress.ip_network("100.64.0.0/10")
RAW = {"events": []}
CHECKS = []
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def event(name, **data):
    RAW["events"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:400]}")


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    CHECKS.append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(CHECKS[-1], sort_keys=True, default=str), flush=True)


def sh(*cmd, input=None, timeout=300, check_rc=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def machine_id(m):
    return f"{int(m[1:]):016d}"


def m_of(mid):
    return "m" + str(int(mid))


# What every container does first: one request, no retry (busybox wget makes one attempt), its exit
# status and body kept in /tmp, then the web server that makes the pod ready.
FIRST = (f'mkdir -p /www; echo up > /www/index.html; '
         f'wget -q -T 5 -O /tmp/first.out "http://{OUTSIDE_IP}:8080/?phase=first&app={APP}&slot=$NCA_SLOT&host=$(hostname)" '
         f'2>/tmp/first.err; echo $? > /tmp/first.rc; date +%s > /tmp/first.at; '
         f'exec httpd -f -p 8080 -h /www')


def start_outside():
    sh("docker", "rm", "-f", OUTSIDE_NAME, check_rc=False)
    srv = os.path.join(OUT, "srv")
    os.makedirs(os.path.join(srv, "log"), exist_ok=True)
    os.chmod(os.path.join(srv, "log"), 0o777)
    sh("cp", os.path.join(HERE, "server.py"), srv)
    sh("docker", "run", "-d", "--name", OUTSIDE_NAME, "--network", NETWORK, "--ip", OUTSIDE_IP,
       "-v", f"{srv}:/srv", "python:3.11-slim-bookworm", "python", "/srv/server.py")
    live.wait_until("outside server", lambda: "echo" in sh(
        "docker", "exec", OUTSIDE_NAME, "python", "-c",
        "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8080/?phase=probe', timeout=3).read().decode())"), 60, every=2)
    # the probe above came from the server itself, not a pod: drop it from the log so only pod traffic counts
    sh("docker", "exec", OUTSIDE_NAME, "sh", "-c", ": > /srv/log/requests.jsonl")
    return os.path.join(srv, "log", "requests.jsonl")


def container_of(m, slot):
    ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc").split()
    for c in json.loads(live.mx(m, "docker", "inspect", *ids)) if ids else []:
        parts = c["Config"]["Labels"].get("nca.alloc", "").split("/")
        if parts[0] == APP and parts[-1] == str(slot):
            return c["Id"]
    return None


EXEC = r'''
OUT=%(out)s
H=$(hostname); S=$NCA_SLOT
echo "ENV slot=$S host=$H"
echo "ADDR $(ip -4 -o addr show scope global | awk '{print $2, $4}' | tr '\n' ' ')"
echo "ROUTE $(ip route | tr '\n' ';')"
echo "RESOLV $(grep nameserver /etc/resolv.conf | tr '\n' ' ')"
echo "FIRST rc=$(cat /tmp/first.rc 2>/dev/null) at=$(cat /tmp/first.at 2>/dev/null) body=[$(cat /tmp/first.out 2>/dev/null)] err=[$(cat /tmp/first.err 2>/dev/null)]"
i=1; while [ $i -le %(n)d ]; do
  q="phase=run&app=%(app)s&slot=$S&host=$H&i=$i"
  body=$(wget -q -T 5 -O - "http://$OUT:8080/?$q" 2>/dev/null); rc=$?
  echo "HTTP $i rc=$rc body=[$body] want=[echo $q]"
  i=$((i+1))
done
i=1; while [ $i -le %(n)d ]; do
  msg="phase=run app=%(app)s slot=$S host=$H i=$i"
  rep=$(printf '%%s' "$msg" | nc -u -w 2 $OUT 9999 2>/dev/null); rc=$?
  echo "UDP $i rc=$rc got=[$rep] want=[$msg]"
  i=$((i+1))
done
echo "DNS $(nslookup %(app)s.internal 2>&1 | tr '\n' ';')"
'''


def parse_exec(text):
    res = {"http": [], "udp": [], "env": None, "first": None, "dns": None, "addr": None, "route": None,
           "resolv": None, "lines": text.splitlines()}
    for line in text.splitlines():
        m = re.match(r"HTTP (\d+) rc=(\d+) body=\[(.*)\] want=\[(.*)\]$", line)
        if m:
            res["http"].append({"i": int(m[1]), "rc": int(m[2]), "ok": m[2] == "0" and m[3] == m[4]})
            continue
        m = re.match(r"UDP (\d+) rc=(\d+) got=\[(.*)\] want=\[(.*)\]$", line)
        if m:
            res["udp"].append({"i": int(m[1]), "rc": int(m[2]), "ok": m[3] == m[4] and m[4] != ""})
            continue
        for key in ("ENV", "ADDR", "ROUTE", "RESOLV", "FIRST", "DNS"):
            if line.startswith(key + " "):
                res[key.lower()] = line[len(key) + 1:]
    return res


def masquerade_lines(ruleset):
    """Every masquerade rule of a ruleset listing, with the table and chain it sits in."""
    table = chain = None
    rows = []
    for line in ruleset.splitlines():
        s = line.strip()
        if s.startswith("table "):
            table = s.split("{")[0].strip()
        elif s.startswith("chain "):
            chain = s.split("{")[0].strip()
        elif "masquerade" in s:
            rows.append(f"{table} / {chain}: {s}")
    return rows


def main():
    os.makedirs(OUT, exist_ok=True)
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "subnet": live.SUBNET, "outside": OUTSIDE_IP,
                   "nca_bin": os.environ.get("NCA_BIN", ""), "load": open("/proc/loadavg").read().strip()}
    logfile = start_outside()
    event("outside server up", address=OUTSIDE_IP, in_pod_range=ipaddress.ip_address(OUTSIDE_IP) in POD_RANGE)

    machines = {m.id: m for m in cluster.machines.list()}
    addr = {mid: m.address.split(":")[0] for mid, m in machines.items()}
    RAW["machines"] = {mid: {"address": m.address, "role": m.role, "ingress": m.ingress, "state": m.state}
                       for mid, m in machines.items()}
    event("machines", machines=RAW["machines"])

    app = App(APP, image=f"{live.SUBNET}.29:5000/live/busybox:stable", port=8080, health="/", scale=3,
              command=["sh", "-c", FIRST], reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
    cluster.deploy(app).wait_ready(timeout="180s")
    live.wait_until("3 ready pods", lambda: len([p for p in cluster.apps.pods(APP) if p.ready]) == 3, 120, every=2)
    time.sleep(10)
    pods = sorted(cluster.apps.pods(APP), key=lambda p: p.slot)
    RAW["pods_before"] = [{"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "state": p.state,
                           "ready": p.ready, "addresses": p.addresses, "generation": p.generation} for p in pods]
    event("pods", pods=RAW["pods_before"])
    used = [p.machine_id for p in pods]
    check("3 pods on 3 different machines", len(pods) == 3 and len(set(used)) == 3, used=used)
    check("at least one pod on a machine that is not an ingress machine",
          any(not machines[mid].ingress for mid in used), ingress={mid: machines[mid].ingress for mid in used})
    check("every pod address is inside 100.64.0.0/10 and the outside server is not",
          all(ipaddress.ip_address(a) in POD_RANGE for p in pods for a in p.addresses)
          and ipaddress.ip_address(OUTSIDE_IP) not in POD_RANGE, pod_addresses=[p.addresses for p in pods])
    check("app has no connects_to and no other configuration", not app.connects_to and not app.requires
          and not app.labels and not app.env, connects_to=list(app.connects_to))

    # the rulesets, before any traffic
    for m in MACHINES:
        text = live.mx(m, "nft", "list", "ruleset")
        with open(os.path.join(OUT, f"nft-{m}.txt"), "w") as f:
            f.write(text)
        RAW.setdefault("masquerade", {})[m] = masquerade_lines(text)
        post = live.mx(m, "nft", "list", "chain", "inet", "nca", "postrouting", check=False)
        RAW.setdefault("nca_postrouting", {})[m] = post
    event("masquerade rules per machine", rules=RAW["masquerade"])

    per_pod = {}
    for p in pods:
        m = m_of(p.machine_id)
        cid = container_of(m, p.slot)
        event("exec in pod", pod=p.id, machine=m, container=cid[:12] if cid else None, uptime=open("/proc/loadavg").read().strip())
        text = live.mx(m, "docker", "exec", "-i", cid, "sh", "-s",
                       input=EXEC % {"out": OUTSIDE_IP, "n": N, "app": APP}, timeout=420)
        res = parse_exec(text)
        res.update({"pod": p.id, "slot": p.slot, "machine": m, "machine_id": p.machine_id, "container": cid})
        per_pod[p.id] = res
        event("pod done", pod=p.id, http_ok=sum(x["ok"] for x in res["http"]), udp_ok=sum(x["ok"] for x in res["udp"]),
              first=res["first"])
    RAW["per_pod"] = per_pod
    time.sleep(2)
    pods_after = sorted(cluster.apps.pods(APP), key=lambda p: p.slot)
    RAW["pods_after"] = [{"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "state": p.state,
                          "ready": p.ready, "generation": p.generation} for p in pods_after]
    RAW["status_after"] = {"state": cluster.apps.status(APP).state, "ready_pods": cluster.apps.status(APP).ready_pods}
    text = sh("docker", "exec", OUTSIDE_NAME, "cat", "/srv/log/requests.jsonl")
    open(os.path.join(OUT, "requests.jsonl"), "w").write(text)
    log = [json.loads(line) for line in text.splitlines() if line.strip()]
    RAW["server_log_rows"] = len(log)
    save()

    # ---- analysis
    by_slot = {p.slot: p for p in pods}
    ident = lambda row: dict(kv.split("=", 1) for kv in re.split(r"[& ]", row["payload"]) if "=" in kv)
    rows = []
    for r in log:
        d = ident(r)
        slot = int(d["slot"]) if d.get("slot", "").isdigit() else None
        pod = by_slot.get(slot)
        rows.append({**r, "phase": d.get("phase"), "slot": slot, "i": int(d["i"]) if d.get("i", "").isdigit() else None,
                     "pod": pod.id if pod else None, "expected": addr[pod.machine_id] if pod else None})
    RAW["rows"] = rows

    http_ok = sum(x["ok"] for r in per_pod.values() for x in r["http"])
    udp_ok = sum(x["ok"] for r in per_pod.values() for x in r["udp"])
    check("30 of 30 HTTP requests answered 200 with the right body", http_ok == 3 * N, got=http_ok, of=3 * N)
    check("30 of 30 UDP datagrams echoed", udp_ok == 3 * N, got=udp_ok, of=3 * N)

    run_rows = [r for r in rows if r["phase"] == "run"]
    for proto in ("http", "udp"):
        pr = [r for r in run_rows if r["proto"] == proto]
        right = [r for r in pr if r["pod"] and r["src"] == r["expected"]]
        check(f"{proto}: 30 of 30 logged with the machine address as source",
              len(pr) == 3 * N and len(right) == 3 * N, logged=len(pr), source_equals_host=len(right), of=3 * N,
              per_pod={pid: sum(1 for r in pr if r["pod"] == pid) for pid in per_pod})
    pod_range_rows = [r for r in rows if ipaddress.ip_address(r["src"]) in POD_RANGE]
    check("no logged source is in 100.64.0.0/10", not pod_range_rows, count=len(pod_range_rows),
          sources=sorted({r["src"] for r in rows}))
    check("60 of 60 run cases: logged source equals the host address of the pod's machine",
          sum(1 for r in run_rows if r["pod"] and r["src"] == r["expected"]) == 6 * N,
          got=sum(1 for r in run_rows if r["pod"] and r["src"] == r["expected"]), of=6 * N)
    for pid, res in per_pod.items():
        fr = [r for r in rows if r["phase"] == "first" and r["pod"] == pid]
        first_ok = res["first"] is not None and res["first"].startswith("rc=0 ")
        check(f"first action of {pid} on {res['machine']}: one request with no retry succeeded", first_ok,
              required=False, first=res["first"], logged_first_requests=len(fr),
              first_source=[r["src"] for r in fr], expected=addr[res["machine_id"]])
    check("every pod ready before and after", all(p["ready"] and p["state"] == "ready" for p in RAW["pods_before"] + RAW["pods_after"]),
          required=False, after=RAW["pods_after"])
    gw = {pid: (res["dns"] or "")[:200] for pid, res in per_pod.items()}
    check("each pod resolves the app name at the gateway (the pod-CIDR path still works)",
          all(p["addresses"] and any(a in (res["dns"] or "") for a in p["addresses"])
              for p, res in ((p, per_pod[p["id"]]) for p in RAW["pods_before"])), required=False, dns=gw)
    nca_masq = {m: [x for x in rules if x.startswith("table inet nca /")] for m, rules in RAW["masquerade"].items()}
    check("the nca table holds a masquerade rule on every machine",
          all(len(v) == 1 for v in nca_masq.values()), required=False, rules=nca_masq)
    save()
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1, sort_keys=True, default=str)
    failed = [c["check"] for c in CHECKS if c["required"] and not c["ok"]]
    print(f"REQUIRED FAILED {len(failed)}: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        save()
    sys.exit(code)
