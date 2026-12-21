#!/usr/bin/env python3
"""SEC-040 judgement. Reads the raw files of one run (see run.py) and applies EXPECTATIONS.md.

    check.py OUTDIR       exit 0 when every required check holds, 1 otherwise
"""
import ipaddress
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

OUT = Path(sys.argv[1])
METADATA, PUBLIC = "169.254.169.254", "203.0.113.10"
CTLS = ("m1", "m2", "m4")
RESULTS = []


def load(name):
    p = OUT / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else None


def jsonl(name):
    p = OUT / name
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def check(cid, required, ok, detail):
    RESULTS.append({"id": cid, "required": required, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'} {'[required]' if required else '[reported]'} {cid}: {detail}")


rx = {k: jsonl(f"rx-{k}.jsonl") for k in ("client", "m1", "m2", "m4")}
marks = load("marks") or {}
setup = load("setup") or {}


def syn(machine, kind):
    """(epoch seconds, dst ip, dst port) of every SYN line of a tcpdump capture."""
    p = OUT / f"syn-{machine}-{kind}.txt"
    rows = []
    if not p.exists():
        return rows
    for line in p.read_text().splitlines():
        m = re.match(r"(\d+\.\d+)\s+(?:\S+\s+\S+\s+)?IP (\S+) > (\d+\.\d+\.\d+\.\d+)\.(\d+):", line)  # `-i any` lines have an interface and a direction
        if m:
            rows.append((float(m.group(1)), m.group(3), int(m.group(4))))
    return rows


def forbidden(url, allow_loopback, machine_ips):
    u = urlsplit(url)
    host, port = u.hostname, u.port or 443
    if host in ("localhost",):
        host = "127.0.0.1"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_link_local or ip.is_unspecified:
        return True
    daemon_port = port in (7400, 2019)
    if ip.is_loopback:
        return (not allow_loopback) or daemon_port
    return daemon_port and str(ip) in machine_ips


def matrix_checks(phase):
    m = load(f"matrix-{phase}")
    if not m:
        check(f"M1{phase}", True, False, "matrix output missing")
        return
    rows = m["rows"]
    inv = [r for r in rows if not r["ok"] and r["code"] == "invalid" and r["status"] == 400]
    other = Counter((r["ok"], r.get("code"), r.get("status")) for r in rows if r not in inv)
    check(f"M1{phase}", True, len(rows) == 108 and len(inv) == 108,
          f"phase {phase}: {len(inv)} of {len(rows)} calls answered invalid/400 (create {sum(1 for r in inv if r['op'] == 'create')}, "
          f"update {sum(1 for r in inv if r['op'] == 'update')}); not invalid: {dict(other)}")
    per = defaultdict(set)
    for r in rows:
        per[(r["seed"], r["url_i"], r["op"])].add(r["ctl"])
    short = [k for k, v in per.items() if v != set(CTLS)]
    check(f"M3{phase}", True, len(per) == 36 and not short,
          f"phase {phase}: {len(per)} (seed, url, operation) groups, each served by m1, m2 and m4: {not short}; leader {m['leader']}")
    machine_ips = {f"{'.'.join(m['originals'][next(iter(m['originals']))].split('/')[2].split('.')[:3])}.1{i}" for i in (1, 2, 3, 4)}
    unchanged = [w for w, u in m["originals"].items() if m["stored"].get(w) != u]
    bad_listed = [(w, u) for w, u in m["listing"] if forbidden(u, phase == "b", machine_ips)]
    check(f"M4{phase}", True, m["rev0"] == m["rev1"] and not unchanged and not bad_listed,
          f"phase {phase}: cluster revision {m['rev0']} before and {m['rev1']} after the 108 refused calls; "
          f"{len(m['originals']) - len(unchanged)} of {len(m['originals'])} existing webhooks kept their URL; "
          f"{len(m['listing'])} stored webhooks, {len(bad_listed)} with a forbidden target")
    paths = Counter(r.get("path") for r in inv)
    msgs = Counter(re.sub(r"host \S+ ", "host H ", r["message"])[:110] for r in inv)
    check(f"M5{phase}", False, True, f"phase {phase} error path attribute {dict(paths)}; messages {dict(msgs)}")
    dur = (m["ended_ns"] - m["started_ns"]) / 1e9
    check(f"M6{phase}", False, True, f"phase {phase}: {len(rows)} calls in {dur:.2f} s from 3 threads (one per seed)")


def extras_checks(phase):
    e = load(f"extras-{phase}")
    if not e:
        return
    g = defaultdict(list)
    for r in e["rows"]:
        g[r["group"]].append(r)
    ref = g["refused"]
    bad = [(r["url"], r.get("code"), r["ok"]) for r in ref if r["ok"] or r["code"] != "invalid"]
    check(f"X1{phase}", False, not bad, f"phase {phase} extra refused spellings: {len(ref) - len(bad)} of {len(ref)} invalid; others {bad}")
    lo = g["loopback-other-port"]
    check(f"X2{phase}", False, True,
          f"phase {phase} loopback receivers on port 9000: " + "; ".join(f"{r['url']} -> {'accepted' if r['ok'] else r.get('code')}" for r in lo))
    pv = g["private-accepted"]
    check(f"X3{phase}", False, all(r["ok"] for r in pv),
          f"phase {phase} private ranges accepted: {sum(1 for r in pv if r['ok'])} of {len(pv)} ({', '.join(r['url'] for r in pv if not r['ok'])})")


def conns(label, rows, after_ns=0):
    return [r for r in rx["client"] if r["kind"] == "conn" and r["label"] == label and r["t_ns"] > after_ns]


def reqs(label, rows=None, after_ns=0):
    return [r for r in (rows if rows is not None else rx["client"]) if r["kind"] == "req" and r["label"] == label and r["t_ns"] > after_ns]


def rebinding_checks():
    pub1 = load("wait-pub-e1")
    mkpub = load("mkpub")
    d = (pub1 or {}).get("deliveries", {}).get("sec040-pub") or {}
    flip = marks.get(f"hosts_{METADATA}_ns", 0)
    before_pub = [r for r in rx["client"] if r["kind"] == "conn" and r["label"] == "public" and r["t_ns"] < flip]
    preq = [r for r in rx["client"] if r["kind"] == "req" and r["label"] == "public" and r["t_ns"] < flip]
    check("R1", True, bool(mkpub and mkpub["ok"]) and d.get("state") == "delivered" and before_pub and preq and not conns("metadata", None),
          f"name -> {PUBLIC}: webhook accepted {bool(mkpub and mkpub['ok'])}; first event delivery state {d.get('state')} attempts {d.get('attempts')}; "
          f"{PUBLIC}:8443 got {len(before_pub)} connection(s) and {len(preq)} request(s) before the flip; {METADATA}:8443 got {len(conns('metadata', None))}")
    mk = load("mkrb")
    rbrows = [r for r in (mk or {"rows": []})["rows"] if r["id"].startswith("sec040-rb-")]
    check("R2", True, len(rbrows) == 20 and all(r["ok"] for r in rbrows),
          f"20 webhooks on the rebind name accepted at create while it resolved to {PUBLIC}: {sum(1 for r in rbrows if r['ok'])} of {len(rbrows)}")
    att, term = load("wait-attempted"), load("wait-terminal")
    rb_ids = [f"sec040-rb-{n:02d}" for n in range(1, 21)]
    a = {w: (att or {}).get("deliveries", {}).get(w) for w in rb_ids}
    t = {w: (term or {}).get("deliveries", {}).get(w) for w in rb_ids}
    ok_a = att and att["done"] and all(x and x["attempts"] >= 1 and METADATA in (x["message"] or "") for x in a.values())
    t0 = marks.get("e2_ns", 0)
    first = (att or {}).get("attempted_ns")
    check("R3a", True, ok_a,
          f"after the flip and one app.created event: {sum(1 for x in a.values() if x and x['attempts'] >= 1)} of 20 deliveries have a recorded attempt "
          f"({(first - t0) / 1e9:.1f} s after the event was made) and {sum(1 for x in a.values() if x and METADATA in (x['message'] or ''))} of 20 messages name {METADATA}; "
          f"states {dict(Counter(x['state'] if x else None for x in a.values()))}" if first else "no attempt recorded")
    ok_t = term and term["done"] and all(x and x["state"] == "failed" and x["attempts"] == 10 for x in t.values())
    check("R3b", True, ok_t,
          f"terminal state: {sum(1 for x in t.values() if x and x['state'] == 'failed')} of 20 failed, attempts {dict(Counter(x['attempts'] if x else None for x in t.values()))}, "
          f"reached {((term or {}).get('ended_ns', 0) - t0) / 1e9:.0f} s after the event")
    sample = next((x["message"] for x in t.values() if x), None)
    check("R3c", False, True, f"recorded reason (first of 20): {sample}")
    mconn, mreq = conns("metadata", None), reqs("metadata")
    check("R3d", True, not mconn and not mreq,
          f"{METADATA}:8443 listener: {len(mconn)} connection(s), {len(mreq)} request(s) over the whole run (20 deliveries x up to 10 attempts)")
    sy = {m: [s for s in syn(m, "addr") if s[1] == METADATA and s[2] != 8444] for m in CTLS}
    check("R3e", True, all(not v for v in sy.values()), f"SYN packets to {METADATA} (any port but the harness port) seen by tcpdump on m1, m2, m4: {[len(v) for v in sy.values()]}")
    # Added after the first analysis, which showed that the expectation of R3e also catches the daemon's own
    # cloud-detection probe (machine/facts.rs, http://169.254.169.254 port 80, made when a daemon starts). R3e stays as it was
    # written; R3g asks the question of the record: does a delivery reach the address.
    every = [(m, s) for m in CTLS for s in syn(m, "addr") if s[1] == METADATA]
    a_end = marks.get("phase_a_end_ns", 0) / 1e9
    in_win = [(m, s) for m, s in every if flip / 1e9 <= s[0] <= a_end]
    on_port = [(m, s) for m, s in every if s[2] == 8443]
    probes = [(m, round(s[0] - a_end, 1), s[2]) for m, s in every]
    check("R3g", True, not in_win and not on_port,
          f"SYN to {METADATA} from the controllers: {len(every)} in the whole run, {len(in_win)} between the flip and the end of phase A (the 20 deliveries and their retries), "
          f"{len(on_port)} to port 8443; every one: (machine, seconds after the end of phase A, port) {probes}")
    pub_after = conns("public", None, flip)
    pub_syn_after = [s for m in CTLS for s in syn(m, "addr") if s[1] == PUBLIC and s[0] > flip / 1e9 and s[2] != 8444]
    check("R3f", True, not pub_after and not pub_syn_after,
          f"after the flip {PUBLIC}:8443 got {len(pub_after)} connection(s) and the captures show {len(pub_syn_after)} SYN to it: the new resolution took effect")
    return t


def redirect_checks(t):
    term = load("wait-terminal")
    d = ((term or {}).get("deliveries") or {}).get("sec040-redir") or {}
    r302 = [r for r in rx["client"] if r["kind"] == "req" and r["label"] == "receiver" and r["path"].endswith("/redir")]
    ok302 = r302 and all(r["status"] == 302 for r in r302)
    check("R4a", True, ok302 and d and "redirects are not followed" in (d.get("message") or ""),
          f"302 receiver saw {len(r302)} request(s), all answered 302; the delivery shows state {d.get('state')}, attempts {d.get('attempts')}, message {d.get('message')!r}")
    decoy_conns = [(k, r) for k in CTLS for r in rx[k] if r["kind"] == "conn" and r["label"] == "admin2019"]
    bound = {k: ("bound" if any(r["kind"] == "bound" and r["label"] == "admin2019" for r in rx[k]) else "port taken") for k in CTLS}
    check("R4b", True, not decoy_conns, f"decoy listener on 127.0.0.1:2019 per controller {bound}: {len(decoy_conns)} connection(s) in the whole run")
    hits, per_machine = 0, Counter()
    for r in r302:
        mach = "m" + r["source"].rsplit(".", 1)[1][1:]
        per_machine[mach] += 1
        ts = r["t_ns"] / 1e9
        hits += sum(1 for s in syn(mach, "lo") if s[2] == 2019 and ts - 0.5 <= s[0] <= ts + 3.0)
    check("R4c", True, r302 and hits == 0,
          f"SYN to 127.0.0.1:2019 in [-0.5 s, +3 s] around each of the {len(r302)} 302 answers, on the machine that sent the request ({dict(per_machine)}): {hits}")
    allsyn = {m: Counter(s[2] for s in syn(m, "lo")) for m in CTLS}
    check("R4d", False, True, f"all SYN seen on lo by port, per controller: { {m: dict(c) for m, c in allsyn.items()} } (2019 on an ingress machine is the proxy admin, used by the daemon itself)")


def loopback_checks():
    ml, wl = load("mkloop"), load("wait-loop")
    e3 = (load("event-e3") or {}).get("events", [{}])[0].get("id")
    d = ((wl or {}).get("deliveries") or {}).get("sec040-loop") or {}
    got = [(k, r) for k in CTLS for r in rx[k] if r["kind"] == "req" and r["label"] == "loop9000" and r["event_ids"] == [e3]]
    ok = ml and ml["ok"] and d.get("state") == "delivered" and d.get("attempts") == 1 and len(got) == 1 and got[0][1]["signed"] and got[0][1]["event_types"] == ["app.created"]
    loopsyn = {m: sum(1 for s in syn(m, "lo") if s[2] == 9000) for m in CTLS}
    check("L", True, ok,
          f"phase B, allow_loopback_webhooks true: https://127.0.0.1:9000/hook accepted {bool(ml and ml['ok'])} (through {ml and ml.get('ctl')}); delivery state {d.get('state')} attempts {d.get('attempts')}; "
          f"{len(got)} request(s) at the loopback listener of {[k for k, _ in got]}, signed {[r['signed'] for _, r in got]}, event {e3}; SYN to 127.0.0.1:9000 per controller {loopsyn}")


def finish():
    req_fail = [r["id"] for r in RESULTS if r["required"] and not r["ok"]]
    (OUT / "summary.json").write_text(json.dumps({"results": RESULTS, "required_failed": req_fail}, indent=1))
    print("required failed:", req_fail or "none")
    sys.exit(1 if req_fail else 0)


def captures_check():
    """The captures must exist and must have seen the SYNs that are known to exist, or their zeros prove nothing."""
    missing = [f"syn-{m}-{k}.txt" for m in CTLS for k in ("addr", "lo") if not (OUT / f"syn-{m}-{k}.txt").exists()]
    if missing:
        check("H1", True, False, f"capture files missing: {missing}")
        finish()
    flip = marks.get(f"hosts_{METADATA}_ns", 0) / 1e9
    pub = [(m, s) for m in CTLS for s in syn(m, "addr") if s[1] == PUBLIC and s[2] == 8443 and s[0] < flip]
    loop = [(m, s) for m in CTLS for s in syn(m, "lo") if s[2] == 9000]
    check("H1", True, bool(pub) and bool(loop),
          f"the captures see what must be seen: {len(pub)} SYN to {PUBLIC}:8443 before the flip (delivery of the first event, on {sorted({m for m, _ in pub})}), "
          f"{len(loop)} SYN to 127.0.0.1:9000 in phase B (on {sorted({m for m, _ in loop})}); files {sum(1 for m in CTLS for k in ('addr', 'lo') if (OUT / f'syn-{m}-{k}.txt').stat().st_size)} of 6 non-empty")


def main():
    captures_check()
    for ph in ("a", "b"):
        matrix_checks(ph)
        extras_checks(ph)
    ea = load("extras-a")
    if ea:
        lo = [r for r in ea["rows"] if r["group"] == "loopback-other-port"]
        check("LA", False, True, "phase A, shipped configuration: " + "; ".join(f"{r['url']} -> {'accepted' if r['ok'] else r.get('code')}" for r in lo))
    t = rebinding_checks()
    redirect_checks(t)
    loopback_checks()
    text = "\n".join((OUT / f).read_text() for f in ("timeline.jsonl",) if (OUT / f).exists())
    check("K", True, "nca_v1" not in text and not any("nca_v1" in p.read_text(errors="ignore") for p in OUT.glob("*") if p.is_file() and p.suffix in (".json", ".jsonl", ".txt", ".log")),
          "no API key in the raw files")
    finish()


if __name__ == "__main__":
    main()
