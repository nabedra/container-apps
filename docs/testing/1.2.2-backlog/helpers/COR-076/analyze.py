#!/usr/bin/env python3
"""COR-076: judge OUT_DIR/raw.json (run.py) and OUT_DIR/server.log (the test server's log).

Usage: analyze.py OUT_DIR [--control]      exit 1 when a check fails (both for the product and for the control;
``--control`` only changes the title). The definitions below were fixed before the first run.

EQUAL.  Two answers are equal when they have the same response code and the same SET of records in the answer
        section, a record being (owner name, type, class, data). The TTL is not part of it, and neither are the
        authority and additional sections, the flags and the id; they are reported as extra numbers (TTLs equal,
        message equal byte for byte apart from the 2 id bytes). The answer that counts is the final one: for
        a query whose UDP answer has TC, the answer over TCP. "The host's answer" is the answer of the same
        query, asked with the same tool (dnsq.py) from the machine itself (host network, first nameserver of
        its /etc/resolv.conf, the test server).
ZONE.   Besides equal-to-host, every answer is compared to what the zone file says (mkzone.EXPECTED): response
        code and answer records, so that two equal wrong answers cannot pass.
The 21 are the 7 queries of the record from one pod of ``q`` on each of 3 machines. Sets 2 to 4 are extra.
"""
import collections
import gzip
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mkzone  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
CONTROL = "--control" in sys.argv[2:]
RAW = json.load(open(os.path.join(OUT, "raw.json")))
SUBNET = RAW["dns_ip"].rsplit(".", 1)[0]
CHECKS = []
LOG_RE = re.compile(r'^(\S+) \[INFO\] (\d+\.\d+\.\d+\.\d+):(\d+) - (\d+) "(\S+) (\S+) (\S+) (\S+) (\d+) (\S+) (\S+)" (\S+) (\S+) (\d+) (\S+)$')


def check(name, ok, detail):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")


def machine_ip(m):
    return f"{SUBNET}.1{int(m[1:])}"


def final(r):
    return r[r["final"]] if r.get("final") else None


def rrset(a, sec="an"):
    return {(x["name"], x["type"], x["class"], x["data"]) for x in a[sec]}


def equal(a, b):
    return a is not None and b is not None and a["rcode"] == b["rcode"] and rrset(a) == rrset(b)


def zone_ok(r, qtype, name):
    a = final(r)
    if a is None:
        return False
    rcode, records = mkzone.EXPECTED[(qtype, name)]
    return a["rcode"] == rcode and sorted((x["type"], x["data"]) for x in a["an"]) == sorted(records)


def bytes_apart_from_id(a, b):
    return a is not None and b is not None and a["raw"][4:] == b["raw"][4:]


def addresses(a):
    return sorted(x["data"] for x in a["an"] if x["type"] == "A") if a else None


# ---------------------------------------------------------------- the server's log
log = collections.defaultdict(list)
all_log = []
with open(os.path.join(OUT, "server.log")) as f:
    for line in f:
        m = LOG_RE.match(line.strip())
        if m:
            e = {"ts": m.group(1), "ip": m.group(2), "port": int(m.group(3)), "id": int(m.group(4)), "type": m.group(5),
                 "name": m.group(7), "proto": m.group(8), "size": int(m.group(9)), "rcode": m.group(12),
                 "flags": m.group(13), "rsize": int(m.group(14)), "line": line.strip()}
            log[e["id"]].append(e)
            all_log.append(e)
print(f"server log: {len(all_log)} query lines")


def log_from(machine, qid, proto):
    return [e for e in log.get(qid, []) if e["proto"] == proto and e["ip"] == machine_ip(machine)]


# ---------------------------------------------------------------- setup
print(f"\n== COR-076 {'CONTROL' if CONTROL else 'run'}: {RAW['version']}")
machines = [m["address"] for m in RAW["machines"]]
check("setup: 4 machines active", len(RAW["machines"]) == 4 and all(m["state"] == "active" for m in RAW["machines"]),
      f"{len(RAW['machines'])} machines")
for tag in ("before", "after"):
    want = f"nameserver {RAW['dns_ip']}"
    got = {m: v.strip() for m, v in RAW[tag]["resolv_conf"].items()}
    check(f"setup: /etc/resolv.conf of every machine is the test server alone ({tag})", all(v == want for v in got.values()),
          json.dumps(got))
check("setup: every daemon started with one upstream resolver",
      all("upstreams = 1" in v or "upstreams=1" in v for v in RAW["before"]["daemon_dns_log"].values()),
      json.dumps({m: v.strip()[-120:] for m, v in RAW["before"]["daemon_dns_log"].items()}))
q_pods, bare_pods = RAW["chosen"]["q"], RAW["chosen"]["bare"]
check("setup: q has one pod on each of 3 machines, bare too",
      len({p["machine"] for p in q_pods}) == 3 and len({p["machine"] for p in bare_pods}) == 3,
      f"q {[p['machine'] for p in q_pods]}, bare {[p['machine'] for p in bare_pods]}")
dq, db = RAW["before"]["declarations"]["q"], RAW["before"]["declarations"]["bare"]
check("setup: declarations as intended",
      "peer" in json.dumps(dq.get("connects_to")) and dq.get("port") == 8080 and not db.get("connects_to") and db.get("port") is None
      and not db.get("routes"), f"q connects_to={dq.get('connects_to')} port={dq.get('port')}; bare connects_to={db.get('connects_to')} port={db.get('port')} routes={db.get('routes')}")
print("pod resolv.conf:", {k: v.strip() for k, v in RAW["pod_resolv"].items()})


# ---------------------------------------------------------------- the 7 queries
def main_set(name, label, counted):
    s = RAW["sets"][name]
    pods = {r["machine"]: r for r in s["pod_runs"]}
    hosts = {r["machine"]: r for r in s["host_runs"]}
    ms = sorted(pods)
    print(f"\n== {label}: pods on {ms}")
    errs = [(r["machine"], x["name"], x["error"]) for r in s["pod_runs"] + s["host_runs"] for x in r["data"]["results"] if x["error"]]
    check(f"{name}: every query got an answer (no timeout or error)", not errs, f"{len(errs)} errors {errs[:3]}")
    eq = tc_eq = ttl_eq = same_bytes = zone_pod = zone_host = 0
    rows = []
    for m in ms:
        for i, text in enumerate(RAW["main_queries"]):
            qtype, qname = text.split(":", 1)
            p, h = pods[m]["data"]["results"][i], hosts[m]["data"]["results"][i]
            pa, ha = final(p), final(h)
            e = equal(pa, ha)
            eq += e
            zone_pod += zone_ok(p, qtype, qname)
            zone_host += zone_ok(h, qtype, qname)
            if e:
                ttl_eq += sorted(x["ttl"] for x in pa["an"]) == sorted(x["ttl"] for x in ha["an"])
                same_bytes += bytes_apart_from_id(pa, ha)
            rows.append((m, text, e, pa and pa["rcode"], pa and len(pa["an"]), ha and ha["rcode"], ha and len(ha["an"])))
    for r in rows:
        print(f"  {r[0]} {r[1]:28} equal={r[2]!s:5} pod rcode={r[3]} answers={r[4]}  host rcode={r[5]} answers={r[6]}")
    total = len(ms) * len(RAW["main_queries"])
    check(f"{name}: pod answer equals the host's answer of the same query ({counted})", eq == total, f"{eq} of {total}")
    check(f"{name}: pod answers equal the zone ({counted})", zone_pod == total, f"{zone_pod} of {total}")
    check(f"{name}: host answers equal the zone", zone_host == total, f"{zone_host} of {total}")
    print(f"  extra: TTLs equal {ttl_eq} of {eq}; whole message equal apart from the id {same_bytes} of {eq}")
    # truncation
    big = RAW["main_queries"].index("TXT:big.example.test")
    tc_ok = 0
    for m in ms:
        p, h = pods[m]["data"]["results"][big], hosts[m]["data"]["results"][big]
        u, t = p["udp"], p["tcp"]
        strings = t["an"][0]["data"].split("|") if t and t["an"] else []
        complete = (p["final"] == "tcp" and u and u["tc"] and u["size"] <= 512 and not u["an"] and t["rcode"] == 0 and not t["tc"]
                    and len(t["an"]) == 1 and strings == mkzone.BIG_STRINGS and sum(map(len, strings)) == 2040)
        hostside = bool(h["udp"] and h["udp"]["tc"] and h["tcp"] and not h["tcp"]["tc"])
        tc_ok += bool(complete and hostside)
        print(f"  {m} big TXT: pod UDP size={u and u['size']} TC={u and u['tc']} answers={u and len(u['an'])}; TCP size={t and t['size']} TC={t and t['tc']} "
              f"strings={len(strings)} bytes={sum(map(len, strings))}; host UDP size={h['udp'] and h['udp']['size']} TC={h['udp'] and h['udp']['tc']} TCP size={h['tcp'] and h['tcp']['size']}")
    check(f"{name}: the large TXT: UDP answer has TC (<=512 bytes, no record), TCP answer complete (8 strings, 2040 bytes, as in the zone), on pod and host",
          tc_ok == len(ms), f"{tc_ok} of {len(ms)} machines")
    miss = RAW["main_queries"].index("A:missing.example.test")
    nx = sum(final(pods[m]["data"]["results"][miss])["rcode"] == 3 and final(hosts[m]["data"]["results"][miss])["rcode"] == 3 for m in ms)
    check(f"{name}: the missing name is NXDOMAIN for pod and host", nx == len(ms), f"{nx} of {len(ms)}")
    # server log: right machine
    seen = seen_tcp = once = wrong = 0
    for origin, runs in (("pod", s["pod_runs"]), ("host", s["host_runs"])):
        for r in runs:
            for i, text in enumerate(RAW["main_queries"]):
                qid = r["id_base"] + i
                right = log_from(r["machine"], qid, "udp")
                others = [e for e in log.get(qid, []) if e["ip"] != machine_ip(r["machine"])]
                wrong += len(others)
                if right:
                    seen += 1
                once += len(right) == 1
                if text == "TXT:big.example.test":
                    seen_tcp += len(log_from(r["machine"], qid, "tcp")) == 1
    total_q = len(s["pod_runs"] + s["host_runs"]) * len(RAW["main_queries"])
    check(f"{name}: every query (pod and host) is in the server's log, once over UDP, from the address of its machine", seen == total_q and once == total_q and wrong == 0,
          f"{seen} of {total_q} present, {once} exactly once, {wrong} lines with these ids from another address")
    check(f"{name}: the large TXT came again over TCP from the same machine (pod and host)", seen_tcp == len(ms) * 2, f"{seen_tcp} of {len(ms) * 2}")
    pod_seen = sum(1 for r in s["pod_runs"] for i in range(len(RAW["main_queries"])) if log_from(r["machine"], r["id_base"] + i, "udp"))
    check(f"{name}: of the pod queries, arrived at the server from the right machine", pod_seen == len(s["pod_runs"]) * len(RAW["main_queries"]),
          f"{pod_seen} of {len(s['pod_runs']) * len(RAW['main_queries'])}")
    big_lines = []
    for r in s["pod_runs"]:
        qid = r["id_base"] + big
        big_lines += [e["line"] for e in log.get(qid, [])]
    print("  server log, pod's large TXT:\n    " + "\n    ".join(big_lines))
    return s


s1 = main_set("main-q", "set 1: 21 queries from q", "the 21")
s2 = main_set("main-bare", "set 2: bare (extra)", "extra")

# ---------------------------------------------------------------- the daemon's two limits
sizes, formerr, qd = [], 0, set()
for s in RAW["sets"].values():
    for r in s["pod_runs"] + s["host_runs"]:
        for x in r["data"]["results"]:
            for k in ("udp", "tcp"):
                if x[k]:
                    sizes.append(x[k]["size"])
                    formerr += x[k]["rcode"] == 1
            qd.add(int(x["query"][8:12], 16))
check("limits: largest answer any query got is under the 8,192 bytes of the daemon's UDP forwarding buffer; no FORMERR; every query has exactly one question",
      max(sizes) < 8192 and formerr == 0 and qd == {1}, f"largest {max(sizes)} bytes, FORMERR {formerr}, QDCOUNT values {sorted(qd)}")

# ---------------------------------------------------------------- .internal
print("\n== .internal names")
before_pods = RAW["before"]["pods"]
all_pod_addr = {a for app in before_pods.values() for p in app for a in p["addresses"]}
other_addr = sorted(a for p in before_pods["other"] for a in p["addresses"])
q_addr = sorted(a for p in before_pods["q"] if p["ready"] for a in p["addresses"])
peer_addr = sorted(a for p in before_pods["peer"] for a in p["addresses"])
bare_addr = sorted(a for p in before_pods["bare"] if p["ready"] for a in p["addresses"])
print(f"  pod addresses: other {other_addr}, peer {peer_addr}, q {q_addr}, bare {bare_addr}")
check("internal: pod addresses stable between the snapshots before and after", RAW["before"]["pods"] == RAW["after"]["pods"] or
      {a: sorted(p["id"] for p in v) for a, v in RAW["before"]["pods"].items()} == {a: sorted(p["id"] for p in v) for a, v in RAW["after"]["pods"].items()},
      "same pod ids")
s3 = RAW["sets"]["internal-q"]
s4 = RAW["sets"]["internal-bare"]
hosts3 = {r["machine"]: r for r in s3["host_runs"]}
idx = {t: i for i, t in enumerate(RAW["internal_q"])}
results = collections.defaultdict(list)
for r in s3["pod_runs"]:
    m = r["machine"]
    for text, i in idx.items():
        x = r["data"]["results"][i]
        a = final(x)
        in_log = bool(log_from(m, r["id_base"] + i, "udp"))
        hostx = hosts3[m]["data"]["results"][i] if i < 2 else None
        results[text].append({"machine": m, "rcode": a and a["rcode"], "addr": addresses(a), "in_log": in_log,
                              "equal_host": equal(a, final(hostx)) if hostx else None, "line": [e["line"] for e in log.get(r["id_base"] + i, [])]})
for text in RAW["internal_q"]:
    for row in results[text]:
        print(f"  q pod on {row['machine']}: {text:20} rcode={row['rcode']} addresses={row['addr']} at server={row['in_log']} equal to host={row['equal_host']}")
oth, mark, own, peer = (results[t] for t in RAW["internal_q"])
check("internal: other.internal (app with no connection) from 3 q pods: reached the host resolver, NXDOMAIN, no address, no pod address, equal to the host's answer",
      all(r["in_log"] and r["rcode"] == 3 and not r["addr"] and r["equal_host"] for r in oth) and len(oth) == 3, json.dumps([(r["machine"], r["rcode"], r["addr"], r["in_log"]) for r in oth]))
check("internal: marker.internal (no such app): the test server's answer 203.0.113.76 arrives unchanged, equal to the host's answer, 3 pods",
      all(r["in_log"] and r["rcode"] == 0 and r["addr"] == [mkzone.INTERNAL_MARKER] and r["equal_host"] for r in mark) and len(mark) == 3, json.dumps([(r["machine"], r["addr"]) for r in mark]))
check("internal: q.internal (own app) is answered by the daemon with the ready pods of q, and never reaches the host resolver",
      all(not r["in_log"] and r["rcode"] == 0 and r["addr"] == q_addr for r in own) and len(own) == 3, json.dumps([(r["machine"], r["addr"], r["in_log"]) for r in own]) + f" want {q_addr}")
check("internal: peer.internal (connected app) is answered by the daemon with the pod of peer, and never reaches the host resolver",
      all(not r["in_log"] and r["rcode"] == 0 and r["addr"] == peer_addr for r in peer) and len(peer) == 3, json.dumps([(r["machine"], r["addr"], r["in_log"]) for r in peer]) + f" want {peer_addr}")
check("internal: no answer to any .internal query holds an address of the pod of other",
      all(not (set(r["addr"] or []) & set(other_addr)) for t in results for r in results[t]), f"other {other_addr}")
bres = collections.defaultdict(list)
for r in s4["pod_runs"]:
    for i, text in enumerate(RAW["internal_bare"]):
        a = final(r["data"]["results"][i])
        row = {"machine": r["machine"], "rcode": a and a["rcode"], "addr": addresses(a), "in_log": bool(log_from(r["machine"], r["id_base"] + i, "udp"))}
        bres[text].append(row)
        print(f"  bare pod on {r['machine']}: {text:20} rcode={row['rcode']} addresses={row['addr']} at server={row['in_log']}")
check("internal: from bare pods (no connection at all) other.internal and peer.internal are forwarded and NXDOMAIN",
      all(r["in_log"] and r["rcode"] == 3 and not r["addr"] for t in ("A:other.internal", "A:peer.internal") for r in bres[t]) and len(bres["A:other.internal"]) == 3, "")
check("internal: bare.internal (own app, nothing declared) is answered by the daemon with the ready pods of bare, never forwarded",
      all(not r["in_log"] and r["rcode"] == 0 and r["addr"] == bare_addr for r in bres["A:bare.internal"]) and len(bres["A:bare.internal"]) == 3, f"want {bare_addr}")

# ---------------------------------------------------------------- the log as a whole
mine = set()
for s in RAW["sets"].values():
    for r in s["pod_runs"] + s["host_runs"]:
        mine |= {r["id_base"] + i for i in range(len(r["queries"]))}
other_lines = [e["line"] for e in all_log if e["id"] not in mine]
print(f"\nserver log lines not made by this check: {len(other_lines)}" + ("".join("\n  " + l for l in other_lines[:10])))
print(f"query lines of this check: {sum(len(log[i]) for i in mine)} (UDP {sum(1 for i in mine for e in log[i] if e['proto'] == 'udp')}, TCP {sum(1 for i in mine for e in log[i] if e['proto'] == 'tcp')})")

failed = [c for c in CHECKS if not c["ok"]]
print(f"\n{len(CHECKS) - len(failed)} of {len(CHECKS)} checks pass; failed: {[c['name'] for c in failed]}")
with open(os.path.join(OUT, "checks.json"), "w") as f:
    json.dump(CHECKS, f, indent=1)
sys.exit(1 if failed else 0)
