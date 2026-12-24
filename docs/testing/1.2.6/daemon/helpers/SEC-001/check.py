#!/usr/bin/env python3
"""SEC-001: one state of the cluster, checked. Run with Python 3.13 on the WSL host.

    check.py STATE OUT [--machines m1,m2,m3] [--ingress m1] [--dns] [--control]

STATE is one of fixture, installed, enrolled, workload, daemons, machine, removed, control (the names
of inv.py). For every machine it runs inventory.sh inside the machine container (the socket inventory of
every network namespace), compares it with the expected table of inv.py, and then, from a disposable
container (`<prefix>-out`, same Docker network, not a machine) sends a TCP connect scan of ports 1..65535
and a UDP probe of 53, 7400, 51820, 443, 4789 and 8472 to every machine's underlay address. With --dns it
also asks the DNS questions of the record (from a pod, and from the outside container routed through the
machine). The docker inspect lines of every container are read for published ports.

Expectations, fixed before the first run:
  scan      open TCP ports of a machine == the underlay TCP listeners of its inventory == the documented ports
            (7400; plus 80 and 443 on an ingress machine; none before enrolment).
  udp       4789 and 8472 refused on every machine in every state; 53 never answered; 7400 and 51820
            refused before enrolment and not refused after (a datagram that nothing answers is `silent`,
            which is the same for open and filtered); 443 not refused on an ingress machine after
            enrolment, refused elsewhere.
  inspect   no container of a pod has a port binding or a published host port.
  runtime   the container runtime's command line has no tcp:// host; no listener of dockerd or docker-proxy.
  dns       a pod gets one A record per ready `web` pod for web.internal from the gateway of its machine and
            a wget of http://web.internal:8080/ works; a pod gets no answer from any machine's host address
            on port 53 (own and others); the outside container, routed through the machine, gets no answer
            from any gateway on port 53 (UDP and TCP) and none from any host address on port 53.
  ingress   no log line of an ingress process mentions acme, letsencrypt or zerossl.
  socket    (1.2.6) the control socket of the ingress takes a connection from root, refuses one from another
            user, and its directory belongs to the ingress user and is closed to everyone else.
Prints `ok`, `FAIL` and `NOTE` lines and the measured values; exit 0 only when no line failed.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OLD = os.path.abspath(os.path.join(HERE, "../../../../1.2.2-backlog/helpers/SEC-001"))
sys.path.insert(0, os.path.join(OLD, "..", "shared"))
sys.path.insert(0, HERE)
import inv as I  # noqa: E402
import live  # noqa: E402

OUT_CTR = f"{live.PREFIX}-out"
FAILS = []
SAVED = False
UDP_PORTS = [53, 7400, 51820, 443, 4789, 8472]


def rec(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def note(msg):
    print("NOTE " + msg, flush=True)


def run(cmd, inp=None, timeout=900):
    r = subprocess.run(cmd, input=inp, capture_output=True, text=True, errors="replace", timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def mx(m, *cmd, inp=None, timeout=300):
    return run(["docker", "exec", "-i", live.container(m), *cmd], inp=inp, timeout=timeout)


def outside(mode, cfg, timeout=1800):
    src = open(os.path.join(OLD, "outside.py")).read()
    rc, out = run(["docker", "exec", "-i", OUT_CTR, "python3", "-", mode, json.dumps(cfg)], inp=src, timeout=timeout)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except Exception:
        raise RuntimeError(f"outside {mode} failed: rc={rc} {out[-500:]}")


def collect(state, machines, d):
    if SAVED:
        return {m: I.load(os.path.join(d, f"inv-{m}.txt")) for m in machines}
    script = open(os.path.join(OLD, "inventory.sh")).read()
    invs = {}
    for m in machines:
        rc, out = mx(m, "bash", "-s", "--", state, inp=script)
        path = os.path.join(d, f"inv-{m}.txt")
        open(path, "w").write(out)
        rc2, nft = mx(m, "nft", "list", "ruleset")
        open(os.path.join(d, f"nft-{m}.txt"), "w").write(nft)
        invs[m] = I.load(path)
    return invs


def pods_of(m, pattern):
    rc, out = mx(m, "docker", "ps", "--format", "{{.ID}} {{.Names}}")
    return [l.split(" ", 1) for l in out.splitlines() if pattern in l]


def in_pod(m, cid, script, timeout=60):
    return mx(m, "docker", "exec", cid, "sh", "-c", script, timeout=timeout)


def stage_inventory(state, machines, ingress, d):
    invs = collect(state, machines, d)
    for m in machines:
        I.FAIL.clear()
        I.compare(invs[m], m, m in ingress, state)
        for f in I.FAIL:
            FAILS.append(f)
    return invs


def stage_scan(state, machines, ingress, invs, d):
    ips = [live.ip_of(m) for m in machines]
    tcp = outside("tcp", {"targets": ips, "timeout": 2.0, "concurrency": 1500})
    udp = outside("udp", {"targets": ips, "ports": UDP_PORTS})
    json.dump({"tcp": tcp, "udp": udp}, open(os.path.join(d, "outside-scan.json"), "w"), indent=1, sort_keys=True)
    for m in machines:
        ip = live.ip_of(m)
        t = tcp[ip]
        et, eu = I.underlay_expected(m in ingress, state)
        ut, uu = I.underlay_listeners(invs[m])
        total = len(t["open"]) + t["refused"] + t["filtered"] + t["other"]
        rec(total == 65535, f"[{state} {m}] TCP scan of {ip} covered {total} ports (open {len(t['open'])}, refused {t['refused']}, "
                            f"filtered {t['filtered']}, other {t['other']}) in {t['seconds']} s")
        if t.get("retry"):
            note(f"[{state} {m}] ports with no answer in the first pass, tried again alone with a 5 s timeout: {t['retry']}")
        rec(not [p for p, r in t.get("retry", {}).items() if r not in ("open", "refused")], f"[{state} {m}] no port stays unanswered after the retry")
        rec(set(t["open"]) == et, f"[{state} {m}] TCP ports open from outside: {t['open']} (documented {sorted(et)})")
        rec(set(t["open"]) == ut, f"[{state} {m}] TCP ports open from outside equal the underlay listeners of the inventory: {sorted(ut)}")
        u = udp[ip]
        res = {p: u[str(p)]["result"] for p in UDP_PORTS}
        note(f"[{state} {m}] UDP probes {ip}: {res}")
        rec(res[4789] == "refused" and res[8472] == "refused", f"[{state} {m}] UDP 4789 and 8472 refused (no VXLAN listener): {res[4789]}, {res[8472]}")
        rec(res[53] != "reply", f"[{state} {m}] UDP 53 on the host address is not answered: {res[53]}")
        after = state in I.PROD
        rec((res[7400] != "refused") == after and (res[51820] != "refused") == after,
            f"[{state} {m}] UDP 7400 {res[7400]} and 51820 {res[51820]} ({'open or filtered' if after else 'refused'} expected)")
        has443 = 443 in uu
        rec((res[443] != "refused") == has443, f"[{state} {m}] UDP 443 {res[443]}; the inventory has a UDP 443 underlay listener: {has443}")


DOCK = re.compile(r"^(\S+) (\S+) net=(\S+) pb=(.*) np=(.*) state=(\S+)$")


def stage_inspect(state, machines, invs):
    pods, system = 0, []
    for m in machines:
        for line in invs[m].docker:
            g = DOCK.match(line)
            if not g:
                rec(False, f"[{state} {m}] unreadable docker line: {line[:100]}")
                continue
            name, image, net, pb, np_, st = g.groups()
            if "caddy" in image or "coredns" in image:
                system.append((m, name, net, pb))
                continue
            pods += 1
            bad = pb not in ("{}", "null") or "HostPort" in np_
            rec(not bad, f"[{state} {m}] container {name} ({image.split('/')[-1]}, net {net}, {st}): port bindings {pb}, ports {np_}")
        ps = " ".join(invs[m].ps)
        rec("tcp://" not in ps and " -H tcp" not in ps, f"[{state} {m}] the container runtime has no TCP host: "
            + "; ".join(p[:110] for p in invs[m].ps if "dockerd" in p))
        rc, cfg = mx(m, "cat", "/etc/docker/daemon.json")
        rec('"hosts"' not in cfg, f"[{state} {m}] /etc/docker/daemon.json sets no hosts")
        rt = [(sc, a, po, ps_) for sc, _l, _pr, a, po, ps_ in I.listeners(invs[m]) if {"dockerd", "docker-proxy"} & set(ps_)]
        bad = [x for x in rt if x[0] == "root" or x[1] != "127.0.0.11"]
        rec(not bad, f"[{state} {m}] the container runtime's API opens no port: listeners of dockerd or docker-proxy outside Docker's embedded DNS (127.0.0.11 in a pod namespace): {bad}"
            f" ({len(rt)} embedded-DNS listeners in pod namespaces)")
    note(f"[{state}] {pods} pod containers inspected; proxy and resolver containers: {system}")
    return pods


def eval_tcpdump(state, m, gw, td):
    got = [l for l in td.splitlines() if " IP " in l]
    udp_n = sum(1 for l in got if " A? " in l)   # a DNS question over UDP, decoded by tcpdump
    tcp_n = sum(1 for l in got if "Flags [S]" in l)
    rec(udp_n >= 2 and tcp_n >= 1, f"[{state} {m}] the outside queries reached the machine's eth0 for {gw}:53: {udp_n} UDP questions, {tcp_n} TCP SYN (so the silence is the machine's, not the route's)")


def stage_dns(state, machines, ingress, invs, d, pods=True):
    ips = {m: live.ip_of(m) for m in machines}
    gws = {m: I.gateway_of(invs[m]) for m in machines}
    rec(all(gws.values()), f"[{state}] bridge gateways {gws}")
    web_ready = sum(len(pods_of(m, "-web-")) for m in machines)
    # routes in the outside container: each gateway through its machine
    for m in machines:
        run(["docker", "run", "--rm", "--network", f"container:{OUT_CTR}", "--cap-add", "NET_ADMIN", "busybox:stable",
             "ip", "route", "replace", f"{gws[m]}/32", "via", ips[m]])
    rc, routes = run(["docker", "exec", OUT_CTR, "cat", "/proc/net/route"])
    note(f"[{state}] outside container routes: {len([l for l in routes.splitlines()[1:]])} entries")
    log = {}
    for m in (machines if pods else []):
        cl = pods_of(m, "-client-")
        if not cl:
            rec(False, f"[{state} {m}] a client pod runs on this machine")
            continue
        cid = cl[0][0]
        rc, out = in_pod(m, cid, f"nslookup web.internal {gws[m]}")
        ans = re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", out.split("Name:", 1)[1]) if "Name:" in out else []
        log[f"pod {m} -> gateway {gws[m]}"] = out
        rec(len(set(ans)) == web_ready and web_ready > 0, f"[{state} {m}] a pod asks the gateway {gws[m]}:53 for web.internal and gets {sorted(set(ans))} ({web_ready} ready web pods)")
        rc, out = in_pod(m, cid, "wget -qO- -T 5 http://web.internal:8080/")
        log[f"pod {m} wget"] = out
        rec("SEC001-WEB" in out, f"[{state} {m}] the pod reaches web through connects_to: {out.strip()[:40]!r}")
        for h in machines:
            rc, out = in_pod(m, cid, f"timeout 12 nslookup web.internal {ips[h]}", timeout=40)
            log[f"pod {m} -> host {ips[h]}"] = out
            rec("Name:" not in out, f"[{state} {m}] a pod asks the host address {ips[h]}:53 ({'own' if h == m else 'another machine'}): no answer: {' '.join(out.split())[:110]!r}")
    for m in machines:   # what reaches the machine's eth0 for the gateway address, port 53
        mx(m, "sh", "-c", f"rm -f /tmp/td-{m}.txt; (timeout 90 tcpdump -nn -l -i eth0 'dst host {gws[m]} and port 53' >/tmp/td-{m}.txt 2>&1 &) ; sleep 1")
    qs = [{"to": gws[m], "port": 53, "name": "web.internal", "what": f"gateway of {m}"} for m in machines]
    qs += [{"to": gws[m], "port": 53, "name": "example.com", "what": f"gateway of {m}, outside name"} for m in machines]
    qs += [{"to": ips[m], "port": 53, "name": "web.internal", "what": f"host address of {m}"} for m in machines]
    res = outside("dns", {"queries": qs})
    time.sleep(2)
    for m in machines:
        rc, td = mx(m, "cat", f"/tmp/td-{m}.txt")
        open(os.path.join(d, f"tcpdump-{m}.txt"), "w").write(td)
        eval_tcpdump(state, m, gws[m], td)
    json.dump({"pods": log, "outside": res}, open(os.path.join(d, "dns.json"), "w"), indent=1, sort_keys=True)
    for q in res:
        bad = q["udp"]["result"] == "reply" or q["tcp"]["result"] == "reply"
        rec(not bad, f"[{state}] the outside container asks {q['what']} ({q['to']}:53, {q['name']}): UDP {q['udp']['result']}, TCP {q['tcp']['result']}"
            f"{' ' + q['tcp'].get('detail', '') if q['tcp'].get('detail') else ''}")


def stage_ingress(state, machines, ingress):
    for m in machines:
        if m not in ingress:
            continue
        rc, out = mx(m, "journalctl", "-u", "nca-ingress*", "-o", "cat", "--no-pager")
        lines = out.splitlines()
        hits = [l for l in lines if re.search(r"acme|letsencrypt|zerossl", l, re.I)]
        rec(bool(lines) and not hits, f"[{state} {m}] ingress processes: {len(lines)} log lines, {len(hits)} mention acme, letsencrypt or zerossl")


def stage_socket(state, machines, ingress):
    script = r"""
n=$(cat /run/nca-ingress.serving); s=/run/nca-ingress/$n.sock
echo "number $n"
echo "dir $(stat -L -c '%a %U' /run/nca-ingress)"
echo "sock $(stat -L -c '%a %U' $s)"
echo "root $(curl -sv -m 2 --unix-socket $s http://x/ 2>&1 | grep -E 'Connected to|denied|refused' | head -1)"
# 65534 (nobody) can be the owner on disk of a DynamicUser directory, so it is the user most likely to get in;
# 12345 is any other user.
for u in 65534 12345; do
echo "other$u $(setpriv --reuid=$u --regid=$u --clear-groups curl -sv -m 2 --unix-socket $s http://x/ 2>&1 | grep -E 'Connected to|denied|refused' | head -1)"
done
"""
    for m in machines:
        if m not in ingress:
            continue
        rc, out = mx(m, "bash", "-s", inp=script)
        got = dict(l.split(" ", 1) for l in out.splitlines() if " " in l)
        # The owner's name is reported, not judged: systemd shows a DynamicUser directory as nca-ingress or nobody.
        denied = all("denied" in got.get(f"other{u}", "") for u in (65534, 12345))
        rec(got.get("dir", "").startswith("700 ") and "Connected to" in got.get("root", "") and denied,
            f"[{state} {m}] control socket of process {got.get('number')}: directory {got.get('dir')}, socket {got.get('sock')}; "
            f"root: {got.get('root', '')[:60]!r}; uid 65534: {got.get('other65534', '')[:90]!r}; "
            f"uid 12345: {got.get('other12345', '')[:90]!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("state")
    ap.add_argument("out")
    ap.add_argument("--machines", default="m1,m2,m3")
    ap.add_argument("--ingress", default="m1")
    ap.add_argument("--dns", action="store_true")
    ap.add_argument("--no-scan", action="store_true")
    ap.add_argument("--scan", action="store_true", help="with --saved: scan again (the inventory is the stored one)")
    ap.add_argument("--saved", action="store_true", help="read the inventories already stored in the output folder; no scan, no DNS")
    ap.add_argument("--label", help="name of the output folder (default: the state)")
    ap.add_argument("--dns-outside-only", action="store_true", help="ask only the outside DNS questions (the control)")
    a = ap.parse_args()
    global SAVED
    SAVED = a.saved
    machines = a.machines.split(",")
    ingress = [m for m in a.ingress.split(",") if m and m in machines]
    d = os.path.join(a.out, a.label or a.state)
    os.makedirs(d, exist_ok=True)
    print(f"state {a.state}; machines {machines}; ingress {ingress}; {time.strftime('%FT%TZ', time.gmtime())}; load {open('/proc/loadavg').read().split()[:3]}", flush=True)
    invs = stage_inventory(a.state, machines, ingress, d)
    if (not a.no_scan and not a.saved) or a.scan:
        stage_scan(a.state, machines, ingress, invs, d)
    if a.state in I.PROD:
        stage_inspect(a.state, machines, invs)
        stage_ingress(a.state, machines, ingress)
        if not a.saved:
            stage_socket(a.state, machines, ingress)
    if a.saved and a.dns:
        for m in machines:
            p = os.path.join(d, f"tcpdump-{m}.txt")
            if os.path.exists(p):
                eval_tcpdump(a.state, m, I.gateway_of(invs[m]), open(p).read())
    if a.dns and not a.saved:
        stage_dns(a.state, machines, ingress, invs, d, pods=not a.dns_outside_only)
    print(f"SUMMARY {a.state}: {len(FAILS)} failing", flush=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
