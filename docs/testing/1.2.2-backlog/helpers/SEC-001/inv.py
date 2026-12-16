#!/usr/bin/env python3
"""SEC-001: the socket inventory of a machine and its comparison with the documented listeners.

    inv.py compare --state STATE --machine m2 [--ingress] [--control] FILE...   (one FILE per machine)

The inventory files are made by inventory.sh (run inside the machine container, which sees every
process and so every network namespace of the machine). This module holds the EXPECTED TABLE, which was
written down before the first run, from the record and from `docs/api/v3.md`, `README.md` and
`docs/guarantees.md` of 1.2.2, and from the daemon source at d93679da.

Expected listeners. Scope `root` is the machine's own network namespace (the underlay is its eth0);
doc is where the listener is named: D = a 1.2.2 document (README "Requirements and limits, Network",
docs/api/v3.md "Request-woken apps"), R = the text of the record SEC-001 only, N = not documented
anywhere (reported as such), F = fixture only (the machine is itself a Docker container; a real host
has none).

  scope proto addr          port   process    machines     states        doc
  root  tcp   wildcard      7400   nca        all          enrolled+     D  API and calls between machines (TLS)
  root  udp   wildcard      7400   nca        all          enrolled+     D  membership (gossip)
  root  udp   wildcard      51820  (kernel)   all          enrolled+     D  WireGuard
  root  tcp   gateway       53     nca        all          enrolled+     R  DNS on the bridge gateway (nca0, 100.64.x.1)
  root  udp   gateway       53     nca        all          enrolled+     R
  root  tcp   wildcard      80     caddy      ingress      enrolled+     D  ingress proxy
  root  tcp   wildcard      443    caddy      ingress      with a route  D  the record: "80/tcp, 443/tcp and 443/udp according to configured routes"
  root  udp   wildcard      443    caddy      ingress      with a route  R  optional (HTTP/3; the README names TCP 80 and 443 only)
  root  tcp   127.0.0.1     2019   caddy      ingress      enrolled+     R  proxy admin endpoint
  root  tcp   127.0.0.1     2054   nca        ingress      enrolled+     D  wake listener (api/v3.md: "plain HTTP ... not reachable from other hosts")
  root  tcp   127.0.0.1     2053   coredns    ingress      enrolled+     N  resolver for the proxy's upstream names
  root  udp   127.0.0.1     2053   coredns    ingress      enrolled+     N
  root  tcp   127.0.0.1     eph    containerd all          always        N  containerd's loopback port (an ephemeral port)
  root  tcp   127.0.0.11    eph    (none)     all          always        F  Docker's embedded DNS of the machine container
  root  udp   127.0.0.11    eph    (none)     all          always        F
  pod ns of a `web` container: tcp wildcard 8080 (httpd); every pod ns may also hold Docker's embedded
  DNS 127.0.0.11 (tcp, udp, ephemeral). Nothing else in any pod namespace.

`always` = also before the product is installed and between install and enrolment. "Installed, not
enrolled": no listener of nca. No raw socket (ss -w) anywhere. No VXLAN: no UDP 4789 or 8472 listener in
any namespace and no vxlan link. Ephemeral = port >= 32768 (the port itself is not compared).
The underlay (what another host can reach) is a listener of the root namespace bound to a wildcard or
to the machine's eth0 address: it must be exactly TCP 7400 (+80, 443 on an ingress machine) and UDP
7400, 51820 (+443 on an ingress machine). Loopback and gateway listeners are judged apart.
"Exact agreement" means: no listener missing, none extra, the process as named, in every state.
"""
import argparse
import re
import sys
from collections import Counter, defaultdict

PROD = {"enrolled", "workload", "daemons", "machine", "removed", "control"}
ROUTES = {"workload", "daemons", "machine"}   # states with an https route configured: only then does 443 listen
ALL = PROD | {"fixture", "installed"}
EPH = 32768
FAIL = []


def exp_rows():
    r = []

    def add(proto, addr, port, procs, roles, states, doc, text, opt=False):
        r.append(dict(proto=proto, addr=addr, port=port, procs=set(procs), roles=roles, states=states, doc=doc, text=text, opt=opt))

    add("tcp", "127.0.0.11", "eph", {""}, "all", ALL, "F", "Docker's embedded DNS of the machine container")
    add("udp", "127.0.0.11", "eph", {""}, "all", ALL, "F", "Docker's embedded DNS of the machine container")
    add("tcp", "127.0.0.1", "eph", {"containerd"}, "all", ALL, "N", "containerd's loopback port")
    add("tcp", "wildcard", 7400, {"nca"}, "all", PROD, "D", "API and calls between machines")
    add("udp", "wildcard", 7400, {"nca"}, "all", PROD, "D", "membership")
    add("udp", "wildcard", 51820, {""}, "all", PROD, "D", "WireGuard (kernel socket)")
    add("tcp", "gateway", 53, {"nca"}, "all", PROD, "R", "DNS on the bridge gateway")
    add("udp", "gateway", 53, {"nca"}, "all", PROD, "R", "DNS on the bridge gateway")
    add("tcp", "wildcard", 80, {"caddy"}, "ingress", PROD, "D", "ingress proxy")
    add("tcp", "wildcard", 443, {"caddy"}, "ingress", ROUTES, "D", "ingress proxy, with an https route")
    add("udp", "wildcard", 443, {"caddy"}, "ingress", ROUTES, "R", "ingress proxy HTTP/3, with an https route", opt=True)
    add("tcp", "127.0.0.1", 2019, {"caddy"}, "ingress", PROD, "R", "proxy admin endpoint")
    add("tcp", "127.0.0.1", 2054, {"nca"}, "ingress", PROD, "D", "wake listener")
    add("tcp", "127.0.0.1", 2053, {"coredns"}, "ingress", PROD, "N", "proxy upstream resolver")
    add("udp", "127.0.0.1", 2053, {"coredns"}, "ingress", PROD, "N", "proxy upstream resolver")
    return r


EXPECTED = exp_rows()
# Documented underlay exposure (what another host can reach), per role.
UNDERLAY_TCP = {"all": {7400}, "ingress": {80, 443}}
UNDERLAY_UDP = {"all": {7400, 51820}, "ingress": {443}}


def underlay_expected(ingress, state):
    if state not in PROD:
        return set(), set()
    t, u = set(UNDERLAY_TCP["all"]), set(UNDERLAY_UDP["all"])
    if ingress:
        t |= {80} | ({443} if state in ROUTES else set())
    return t, u


class Inv:
    pass


def norm_addr(a):
    a = a.split("%")[0].strip("[]")
    if a in ("*", "0.0.0.0", "::"):
        return "wildcard"
    return a


def parse_ss(line):
    t = line.split()
    if len(t) < 6:
        return None
    host, _, port = t[4].rpartition(":")
    if not port.isdigit():
        return None
    users = re.findall(r'\("([^"]*)",pid=(\d+)', t[6]) if len(t) > 6 else []
    return dict(netid=t[0], state=t[1], addr=norm_addr(host), port=int(port), procs=sorted({u[0] for u in users}), raw=line.strip())


def load(path):
    inv = Inv()
    inv.path = path
    inv.meta = {}
    inv.ns = {}      # ino -> label
    inv.ssa = defaultdict(list)
    inv.ssu = defaultdict(list)
    inv.ssw = defaultdict(list)
    inv.ssp = defaultdict(list)
    inv.addr = []    # (iface, cidr)
    inv.links = []
    inv.wg = []
    inv.docker = []
    inv.ps = []
    inv.errors = []
    inv.hostnet = []
    for line in open(path, errors="replace"):
        line = line.rstrip("\n")
        k, _, rest = line.partition(" ")
        if k == "META":
            inv.meta.update(dict(p.split("=", 1) for p in rest.split() if "=" in p))
        elif k == "NS":
            ino, label, _pid = rest.split(" ", 2)
            inv.ns[ino] = label
        elif k in ("SSA", "SSU", "SSW", "SSP"):
            ino, _, body = rest.partition(" ")
            if body.startswith(("Cannot", "Error", "ss:", "nsenter")):
                inv.errors.append(line)
                continue
            if k == "SSU":
                body = "udp " + body  # with -u alone, ss prints no Netid column
            row = {"raw": body.strip()} if k == "SSP" else parse_ss(body)
            if row:
                getattr(inv, k.lower())[ino].append(row)
        elif k == "ADDR":
            iface, cidr = rest.split()
            inv.addr.append((iface, cidr))
        elif k == "LINK":
            inv.links.append(rest)
        elif k == "WG":
            inv.wg.append(rest)
        elif k == "DOCKER":
            inv.docker.append(rest)
        elif k == "PS":
            inv.ps.append(rest)
        elif k == "HOSTNET":
            inv.hostnet.append(rest)
        elif k == "ERR":
            inv.errors.append(rest)
    inv.root = next((i for i, l in inv.ns.items() if l == "root"), None)
    return inv


def gateway_of(inv):
    for iface, cidr in inv.addr:
        if iface == "nca0":
            return cidr.split("/")[0]
    return None


def underlay_addr(inv, machine_ip):
    return machine_ip


def listeners(inv, kind="ssa"):
    """[(scope, label, proto, addr, port, procs)] of every listening socket in every namespace."""
    out = []
    gw = gateway_of(inv)
    for ino, rows in getattr(inv, kind).items():
        label = inv.ns.get(ino, "ns" + ino)
        for r in rows:
            if r["netid"] not in ("tcp", "udp"):
                continue
            addr = "gateway" if (gw and r["addr"] == gw) else r["addr"]
            out.append(("root" if ino == inv.root else "pod", label, r["netid"], addr, r["port"], r["procs"]))
    return out


KNOWN = {53, 80, 443, 2019, 2053, 2054, 4789, 7400, 8080, 8472, 51820}


def key(port):
    return "eph" if port >= EPH and port not in KNOWN else port


def underlay_listeners(inv):
    """TCP and UDP ports of the root namespace bound to a wildcard or to the eth0 address."""
    eth = {c.split("/")[0] for i, c in inv.addr if i == "eth0"}
    t, u = set(), set()
    for scope, _l, proto, addr, port, _p in listeners(inv):
        if scope == "root" and (addr == "wildcard" or addr in eth):
            (t if proto == "tcp" else u).add(port)
    return t, u


def ok(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAIL.append(msg)
    return cond


def note(msg):
    print("NOTE " + msg, flush=True)


def compare(inv, machine, ingress, state):
    tag = f"[{state} {machine}{' ingress' if ingress else ''}]"
    roleset = {"all", "ingress"} if ingress else {"all"}
    rows = [e for e in EXPECTED if e["roles"] in roleset and state in e["states"]]
    allow = Counter(((e["proto"], e["addr"], e["port"]) for e in rows if e["opt"]))
    rows = [e for e in rows if not e["opt"]]
    want = Counter()
    procs = defaultdict(set)
    doc = {}
    for e in rows:
        k = (e["proto"], e["addr"], e["port"])
        want[k] += 1
        procs[k] |= e["procs"]
        doc[k] = e["doc"]
    got = Counter()
    gotp = defaultdict(set)
    pods = defaultdict(list)
    seen_root = set()
    for scope, label, proto, addr, port, p in listeners(inv):
        if scope == "root":
            k = (proto, addr, key(port))
            if addr == "wildcard" and key(port) != "eph":
                if (k, tuple(p)) in seen_root:
                    continue  # the IPv4 and the IPv6 socket of one wildcard listener count once
                seen_root.add((k, tuple(p)))
            got[k] += 1
            gotp[k] |= set(p) or {""}
        else:
            pods[label].append((proto, addr, port, p))
    # root namespace: no listener missing, none extra, the process as named
    missing = want - got
    extra = got - want - allow
    for e in EXPECTED:
        if e["opt"] and state in e["states"] and (e["proto"], e["addr"], e["port"]) in got:
            doc[(e["proto"], e["addr"], e["port"])] = e["doc"]
            note(f"{tag} optional listener present: {e['proto']} {e['addr']}:{e['port']} ({e['text']})")
    ok(not missing, f"{tag} every expected listener of the root namespace is there"
       + ("" if not missing else "; MISSING " + ", ".join(f"{k[0]} {k[1]}:{k[2]} ({doc[k]})" for k in sorted(missing, key=str))))
    ok(not extra, f"{tag} no listener beyond the table in the root namespace"
       + ("" if not extra else "; EXTRA " + ", ".join(f"{k[0]} {k[1]}:{k[2]} by {sorted(gotp[k])}" for k in sorted(extra, key=str))))
    bad = [(k, sorted(gotp[k]), sorted(procs[k])) for k in want if k in got and not (gotp[k] <= procs[k])]
    ok(not bad, f"{tag} the process of each expected listener is the one named"
       + ("" if not bad else "; DIFFERENT " + ", ".join(f"{k[0]} {k[1]}:{k[2]} by {g} not {w}" for k, g, w in bad)))
    n_opt = sum(got[k] for k in allow if k in got)
    ok(sum(got.values()) - n_opt == sum(want.values()) and not missing and not extra,
       f"{tag} exact agreement: {sum(got.values())} listeners in the root namespace ({n_opt} optional), {sum(want.values())} required")
    # pod and other namespaces
    badpod = []
    webs = 0
    for label, rs in pods.items():
        allowed = {("tcp", "127.0.0.11"), ("udp", "127.0.0.11")}
        web = label.startswith("container:") and "-web-" in label
        for proto, addr, port, p in rs:
            if (proto, addr) in allowed and key(port) == "eph":
                continue
            if web and proto == "tcp" and addr == "wildcard" and port == 8080:
                continue
            badpod.append(f"{label} {proto} {addr}:{port} {p}")
        if web:
            webs += 1
            if not any(r[0] == "tcp" and r[2] == 8080 for r in rs):
                badpod.append(f"{label}: the web app's port 8080 does not listen")
    ok(not badpod, f"{tag} other namespaces ({len(inv.ns) - 1}: {sorted(inv.ns.values())}): only a web pod's 8080 and Docker's embedded DNS"
       + ("" if not badpod else "; " + "; ".join(badpod)))
    # namespaces with no listener row at all but a label web (the listener is mandatory) is covered above
    # the UDP rows of `ss -lnup` are the UDP rows of `ss -lntup`
    a = {(i, r["addr"], r["port"]) for i, rs in inv.ssa.items() for r in rs if r["netid"] == "udp"}
    b = {(i, r["addr"], r["port"]) for i, rs in inv.ssu.items() for r in rs if r["netid"] == "udp"}
    ok(a == b, f"{tag} `ss -lnup` and the UDP rows of `ss -lntup` list the same {len(a)} sockets")
    # raw sockets
    raw = [(inv.ns.get(i), r["raw"]) for i, rs in inv.ssw.items() for r in rs]
    ok(not raw, f"{tag} no raw socket in any namespace" + ("" if not raw else f": {raw}"))
    pk = [(inv.ns.get(i), r["raw"][:80]) for i, rs in inv.ssp.items() for r in rs]
    note(f"{tag} packet sockets: {len(pk)}" + (f" {pk[:4]}" if pk else ""))
    # VXLAN
    udp_all = {port for _s, _l, proto, _a, port, _p in listeners(inv) if proto == "udp"}
    ok(not ({4789, 8472} & udp_all), f"{tag} no UDP VXLAN listener (4789, 8472) in any namespace")
    vx = [l for l in inv.links if "vxlan" in l]
    ok(not vx, f"{tag} no vxlan link" + ("" if not vx else f": {vx}"))
    # WireGuard
    wgp = [l for l in inv.wg if l.split()[-1:] == ["51820"] or " 51820" in l]
    if state in PROD:
        ok(bool(wgp), f"{tag} `wg show all listen-port` says 51820: {inv.wg}")
    else:
        ok(not inv.wg or all(l.strip() == "" for l in inv.wg), f"{tag} no WireGuard interface before enrolment: {inv.wg}")
    # underlay
    ut, uu = underlay_listeners(inv)
    et, eu = underlay_expected(ingress, state)
    ok(ut == et, f"{tag} underlay TCP (wildcard or eth0 address): {sorted(ut)} (documented {sorted(et)})")
    opt = {443} if ingress and state in ROUTES else set()   # HTTP/3 may listen, with a route
    ok(eu <= uu <= (eu | opt), f"{tag} underlay UDP (wildcard or eth0 address): {sorted(uu)} (documented {sorted(eu)}{', 443 optional' if opt else ''})")
    ok(not inv.errors, f"{tag} every `ss` ran without error" + ("" if not inv.errors else f": {inv.errors[:3]}"))
    nd = sorted({f"{k[0]} {k[1]}:{k[2]}" for k in want if doc[k] == "N"})
    if nd:
        note(f"{tag} listeners in the table that no 1.2.2 document names: {nd}")
    return ut, uu


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--state", required=True)
    c.add_argument("--ingress", action="append", default=[], help="machine names that are ingress")
    c.add_argument("files", nargs="+", help="name=path")
    a = ap.parse_args()
    for spec in a.files:
        m, _, path = spec.partition("=")
        compare(load(path), m, m in a.ingress, a.state)
    print(f"SUMMARY inventory {a.state}: {len(FAIL)} failing")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
