#!/usr/bin/env python3
"""SEC-043: repeated authentication failures are reported (one warning line per source address per 60 s).

Run on the WSL host against a live cluster of ``~/nca123/bin/live`` (prefix and subnet from LIVE_PREFIX and
LIVE_SUBNET_PREFIX, machines m1..m4, controllers m1 m2 m4). Standard library only. It never prints or stores
a key, token or bearer: they live in this process and in the pipe to a sender, nothing else.

    python3 check.py main  OUT_DIR   # the cases of the criteria, on m1; exit 1 if any expectation fails
    python3 check.py relay OUT_DIR   # adds machines m5..m7 (relay-up.sh) and tests a relayed request
    python3 check.py smoke           # harness self-test from a spare address (6 requests, no line expected)

Expectations (fixed before the first run; the sums are exact, only the per-line count of the 180 s case and the
time of a line have a bound, named where they are checked):

  A  .31  100 admin requests in 30 s, made-up bearers      -> exactly 1 line, failures 100, routes = sent
  B  .32  100 admin requests in 30 s, at the same time     -> exactly 1 line, failures 100 (A and B counted apart)
  C  .33  1000 admin requests over 180 s                   -> exactly 3 lines, sum 1000, routes sum = sent
  D  .34  5 admin requests                                 -> 0 lines
  E  .35  10 admin requests in 20 s                        -> 0 lines
  F  .36  11 admin requests in 20 s                        -> exactly 1 line, failures 11
  G  .37  100 peer requests (/peer/v1, no client cert), 30 s -> exactly 1 line, failures 100
  H  .38  60 admin + 40 peer requests, 30 s, one address   -> exactly 1 line, failures 100, both APIs in routes
  I  .39  100 requests, 20 each: wrong secret, malformed, expired, revoked, no bearer -> exactly 1 line, failures 100,
          and no part of any of them in any journal (whole, id, secret; plain, hex, base64)
  J  .40  100 admin requests with distinct X-Forwarded-For and Forwarded -> exactly 1 line, source .40, failures 100,
          no line for a forwarded address
  K  .41  100 bad + 100 valid (200) + 100 forbidden (403) requests mixed, 30 s -> exactly 1 line, failures 100
  all     no auth.failures line on m2, m3, m4; none for a source that is not one of the senders
  line    a line is written 59 s to 66 s after the first request of its window (the window opens at the first of the
          11 failures that cross the threshold; for these senders that is their first request)
"""

import base64
import binascii
import collections
import concurrent.futures
import datetime
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import subprocess
import sys
import time

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec043")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.251")
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}"))
HERE = os.path.dirname(os.path.abspath(__file__))
IMAGE = "python:3.11-slim-bookworm"
PORT = 7400
TARGET = f"{SUBNET}.11"  # machine 1

ADMIN_ROUTES = [  # (method, path with a random part, route template an audit line must show)
    ("GET", "/v3/info", "GET /v3/info"),
    ("GET", "/v3/machines", "GET /v3/machines"),
    ("GET", "/v3/apps/{r}/status?x={r}", "GET /v3/apps/{app_id}/status"),
    ("POST", "/v3/tokens", "POST /v3/tokens"),
]
PEER_ROUTES = [
    ("GET", "/peer/v1/view", "GET /peer/v1/view"),
    ("GET", "/peer/v1/status", "GET /peer/v1/status"),
    ("POST", "/peer/v1/propose", "POST /peer/v1/propose"),
    ("GET", "/peer/v1/instances/{r}/{r}/1/logs", "GET /peer/v1/instances/{app}/{pod}/{n}/logs"),
]
WEIGHTS = [40, 30, 20, 10]  # unequal on purpose: a mixed-up count shows

rng = random.Random(4304)  # route order only; bearers use `secrets`


def sh(*cmd, input=None, timeout=600, check=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def ctr(name):
    return f"{PREFIX}-{name}"


def mx(machine, *cmd, input=None, timeout=300):
    return sh("docker", "exec", "-i", ctr(machine), *cmd, input=input, timeout=timeout)


def uptime():
    return sh("uptime").strip()


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def rnd(n=8):
    return secrets.token_hex(n // 2 + 1)[:n]


# ───────────────────────────── keys and bearers (never printed) ─────────────────────────────

class Key:
    def __init__(self, text, key_id):
        self.text, self.id = text, key_id
        _, self.meta, self.secret = text.split(".")


def make_key(scope, expires=None):
    cmd = ["nca", "--json", "token", "create", "--scope", scope]
    if expires:
        cmd += ["--expires-in", expires]
    d = json.loads(mx("m1", *cmd))
    return Key(d["value"], d["id"])


def admin_key():
    with open(os.path.join(WORK, "api_key")) as f:
        t = f.read().strip()
    return Key(t, None)


class Bearer:
    """A bearer string as presented, with the parts a scan looks for."""

    def __init__(self, kind, header, parts):
        self.kind, self.header, self.parts = kind, header, parts  # parts: {name: str}


def made_up():
    meta = b64url(secrets.token_bytes(40))
    sec = b64url(secrets.token_bytes(32))
    text = f"nca_v1.{meta}.{sec}"
    return Bearer("made-up", f"Bearer {text}", {"whole": text, "meta": meta, "secret": sec})


def wrong_secret(k):
    sec = b64url(secrets.token_bytes(32))
    text = f"nca_v1.{k.meta}.{sec}"
    return Bearer("wrong-secret", f"Bearer {text}", {"whole": text, "id": k.id, "secret": sec,
                                                      "meta": k.meta, "real-secret": k.secret})


def malformed(sub):
    if sub == 0:  # not an nca key at all
        t = secrets.token_urlsafe(30)
        return Bearer("malformed", f"Bearer {t}", {"whole": t})
    if sub == 1:  # two segments only
        a = b64url(secrets.token_bytes(24))
        t = f"nca_v1.{a}"
        return Bearer("malformed", f"Bearer {t}", {"whole": t, "segment": a})
    if sub == 2:  # three segments, metadata that is not a key's
        a = b64url(json.dumps({"x": secrets.token_hex(12)}).encode())
        b = b64url(secrets.token_bytes(32))
        t = f"nca_v1.{a}.{b}"
        return Bearer("malformed", f"Bearer {t}", {"whole": t, "meta": a, "secret": b})
    c = base64.b64encode(f"{secrets.token_hex(6)}:{secrets.token_hex(12)}".encode()).decode()
    return Bearer("malformed", f"Basic {c}", {"whole": c})  # wrong scheme


def presented(k, kind):
    t = k.text
    return Bearer(kind, f"Bearer {t}", {"whole": t, "id": k.id, "secret": k.secret, "meta": k.meta})


# ───────────────────────────── the scan ─────────────────────────────

def b64_variants(raw):
    """Substrings of a base64 text (standard and URL alphabet, no padding) that `raw` produces wherever it sits in
    a longer byte string: the three alignments, without the characters that depend on a neighbour."""
    out = set()
    for k in (0, 1, 2):
        enc = base64.b64encode(b"\x00" * k + raw).decode().rstrip("=")
        enc = enc[{0: 0, 1: 2, 2: 3}[k]:]
        if (k + len(raw)) % 3:
            enc = enc[:-1]
        out.add(enc)
        out.add(enc.replace("+", "-").replace("/", "_"))
    return {v for v in out if len(v) >= 8}


def forms(value):
    """{class: set of patterns}: plain, hex (both cases), base64, for the text and for the bytes it decodes to."""
    raw = value.encode("latin-1", "replace")
    plain, hexes, b64 = {value}, set(), b64_variants(raw)
    hexes.add(raw.hex())
    hexes.add(raw.hex().upper())
    pad = value + "=" * (-len(value) % 4)
    for dec in (lambda: base64.urlsafe_b64decode(pad), lambda: binascii.unhexlify(value)):
        try:
            d = dec()
        except Exception:  # noqa: BLE001
            continue
        if len(d) >= 4:
            hexes.add(d.hex())
            hexes.add(d.hex().upper())
            b64 |= b64_variants(d)
            plain.add(base64.b64encode(d).decode().rstrip("="))  # same bytes, standard alphabet
    return {"plain": {p for p in plain if len(p) >= 8}, "hex": {h for h in hexes if len(h) >= 8},
            "base64": b64}


LIFECYCLE = re.compile(r'audit action="token\.(created|confirmed|revoked)"')


def scan(journals, bearers, label):
    """journals: {machine: text}. Returns {(kind, part, class): {machine: hits}} where a hit is a journal line that
    holds a pattern; for `id` the token.created / token.confirmed / token.revoked lines of that key are not counted
    (a key's id is written when the key is made and revoked: that is the key's life, not a failed request)."""
    patterns = {}
    for b in bearers:
        for part, value in b.parts.items():
            for cls, pats in forms(value).items():
                patterns.setdefault((b.kind, part, cls), set()).update(pats)
    result = {}
    for key, pats in patterns.items():
        for m, text in journals.items():
            hits = 0
            found = [p for p in pats if p in text]
            if found:
                for line in text.splitlines():
                    if any(p in line for p in found):
                        if key[1] == "id" and LIFECYCLE.search(line):
                            continue
                        hits += 1
            result.setdefault(key, {})[m] = hits
    return result


# ───────────────────────────── journal lines ─────────────────────────────

ANSI = re.compile(r"\x1b\[[0-9;]*m")
LINE = re.compile(r'^(\S+)\s.*audit action="auth\.failures" source="([^"]*)" failures=(\d+) routes="((?:[^"\\]|\\.)*)"')


def journal(machine):
    return ANSI.sub("", mx(machine, "journalctl", "--no-pager", "-a", "-o", "short-iso-precise", timeout=300))


def failure_lines(machine, text):
    out = []
    for raw in text.splitlines():
        if 'audit action="auth.failures"' not in raw:
            continue
        m = LINE.match(raw)
        if not m:
            out.append({"machine": machine, "unparsed": True, "raw": raw[:400]})
            continue
        routes = collections.Counter()
        for part in m.group(4).split(", "):
            m2 = re.match(r"^(.*) x(\d+)$", part)
            if m2:
                routes[m2.group(1)] += int(m2.group(2))
            else:  # a route written without a count (the control's lines): one failure
                routes[part] += 1
        out.append({"machine": machine, "time": datetime.datetime.fromisoformat(m.group(1)).timestamp(),
                    "source": m.group(2), "failures": int(m.group(3)), "routes": dict(routes), "raw": raw})
    return out


# ───────────────────────────── plans ─────────────────────────────

def route_list(routes, n):
    """n (method, path, template) in the proportions of WEIGHTS (cut to the routes given), shuffled."""
    w = WEIGHTS[:len(routes)]
    base = []
    for (method, path, tmpl), x in zip(routes, w):
        base += [(method, path, tmpl)] * round(x * n / sum(w))
    while len(base) < n:
        base.append(routes[0])
    del base[n:]
    rng.shuffle(base)
    return [(m, p.replace("{r}", rnd()), t) for m, p, t in base]


def request(method, path, tmpl, header=None, extra=None, at=0.0, label="bad"):
    h = dict(extra or {})
    if header:
        h["Authorization"] = header
    body = '{"scope":"read"}' if method == "POST" and path.startswith("/v3/") else None
    if body:
        h["Content-Type"] = "application/json"
    return {"at": at, "method": method, "path": path, "headers": h, "body": body, "label": label, "template": tmpl}


def spread(reqs, span):
    n = len(reqs)
    for i, r in enumerate(reqs):
        r["at"] = round(i * span / n, 3)
    return reqs


class Sender:
    def __init__(self, name, last, host=TARGET):
        self.name, self.ip, self.host = name, f"{SUBNET}.{last}", host

    def start(self):
        sh("docker", "rm", "-f", ctr(self.name), check=False)
        sh("docker", "run", "-d", "--name", ctr(self.name), "--network", f"{PREFIX}-net", "--ip", self.ip,
           "--cpus", "0.5", "--memory", "128m", IMAGE, "sleep", "infinity")
        sh("docker", "cp", os.path.join(HERE, "send.py"), f"{ctr(self.name)}:/send.py")

    def run(self, reqs):
        plan = {"host": self.host, "port": PORT, "requests": [{k: v for k, v in r.items() if k != "template"} for r in reqs]}
        out = sh("docker", "exec", "-i", ctr(self.name), "python3", "/send.py", input=json.dumps(plan), timeout=900)
        res = json.loads(out)
        for r, q in zip(res["results"], reqs):
            r["template"] = q["template"]
        return res

    def stop(self):
        sh("docker", "rm", "-f", ctr(self.name), check=False)


def summarize(res):
    st = collections.Counter(str(r.get("status", r.get("error"))) for r in res["results"])
    first = min(r["sent"] for r in res["results"])
    last = max(r["done"] for r in res["results"])
    return {"statuses": dict(st), "first_sent": first, "last_done": last}


# ───────────────────────────── judging ─────────────────────────────

class Verdicts:
    def __init__(self):
        self.rows = []

    def add(self, name, ok, detail):
        self.rows.append({"name": name, "ok": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + name + " :: " + detail, flush=True)

    def failed(self):
        return [r for r in self.rows if not r["ok"]]


def sent_routes(res, only_status=401):
    return dict(collections.Counter(r["template"] for r in res["results"] if r.get("status") == only_status))


def judge_case(v, name, ip, res, lines, want_lines, want_failures, window=None):
    mine = [line for line in lines if line.get("source") == ip]
    n401 = sum(1 for r in res["results"] if r.get("status") == 401)
    v.add(f"{name}: answers", n401 == sum(1 for r in res["results"] if r["label"] == "bad"),
          f"{n401} answered 401 of {sum(1 for r in res['results'] if r['label'] == 'bad')} bad requests; statuses {summarize(res)['statuses']}")
    v.add(f"{name}: lines", len(mine) == want_lines, f"{len(mine)} auth.failures lines for {ip} (expected {want_lines})")
    if want_failures is not None and len(mine) == want_lines and mine:
        tot = sum(line["failures"] for line in mine)
        v.add(f"{name}: failures", tot == want_failures,
              f"line counts {[line['failures'] for line in mine]}, sum {tot} (expected {want_failures})")
        tot_routes = collections.Counter()
        for line in mine:
            tot_routes.update(line["routes"])
        sent = sent_routes(res)
        v.add(f"{name}: routes", dict(tot_routes) == sent, f"lines {dict(tot_routes)} vs sent {sent}")
    return mine


# ───────────────────────────── main ─────────────────────────────

def main_phase(out_dir, label):
    os.makedirs(out_dir, exist_ok=True)
    v = Verdicts()
    info = {"label": label, "uptime_start": uptime(), "prefix": PREFIX, "subnet": SUBNET,
            "binary_sha256": mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0],
            "version": mx("m1", "nca", "version").strip()}
    print(json.dumps(info), flush=True)

    # throwaway keys (values stay in memory)
    tw = make_key("admin")
    te = make_key("read", "5s")
    tr = make_key("read")
    mx("m1", "nca", "token", "revoke", tr.id)
    rd = make_key("read")  # a valid key that is refused (403) on admin routes
    adm = admin_key()
    time.sleep(8)  # te has expired

    senders = {n: Sender(f"s{ip}", ip) for n, ip in dict(A=31, B=32, C=33, D=34, E=35, F=36, G=37, H=38, I=39, J=40, K=41).items()}
    for s in senders.values():
        s.start()

    plans, all_bearers, i_bearers = {}, [], []

    def bad_admin(n, span, **kw):
        rl = route_list(ADMIN_ROUTES, n)
        reqs = []
        for m, p, t in rl:
            b = made_up()
            all_bearers.append(b)
            reqs.append(request(m, p, t, b.header))
        return spread(reqs, span)

    plans["A"] = bad_admin(100, 30)
    plans["B"] = bad_admin(100, 30)
    plans["C"] = bad_admin(1000, 180)
    plans["D"] = bad_admin(5, 5)
    plans["E"] = bad_admin(10, 20)
    plans["F"] = bad_admin(11, 20)
    # route_list rounds the weights: pad or trim to the exact count
    for k, n in (("D", 5), ("E", 10), ("F", 11), ("A", 100), ("B", 100), ("C", 1000)):
        assert len(plans[k]) == n, (k, len(plans[k]))
    gp = []
    for m, p, t in route_list(PEER_ROUTES, 100):
        gp.append(request(m, p, t))
    plans["G"] = spread(gp, 30)
    hp = [request(m, p, t, made_up().header) for m, p, t in route_list(ADMIN_ROUTES[:3], 60)] + \
         [request(m, p, t) for m, p, t in route_list(PEER_ROUTES[:3], 40)]
    rng.shuffle(hp)
    plans["H"] = spread(hp, 30)
    # I: wrong secret x4 keys-ids... five kinds, 20 requests each
    i_b = {"wrong": [wrong_secret(tw) for _ in range(4)], "malformed": [malformed(s) for s in range(4)],
           "expired": [presented(te, "expired")], "revoked": [presented(tr, "revoked")]}
    ireqs = []
    rl = route_list(ADMIN_ROUTES, 100)
    kinds = [("wrong", i_b["wrong"]), ("malformed", i_b["malformed"]), ("expired", i_b["expired"]),
             ("revoked", i_b["revoked"]), ("none", [None])]
    for idx, (m, p, t) in enumerate(rl):
        kname, pool = kinds[idx % 5]
        b = pool[(idx // 5) % len(pool)]
        ireqs.append(request(m, p, t, b.header if b else None, label="bad"))
        ireqs[-1]["kind"] = kname
    plans["I"] = spread(ireqs, 30)
    i_bearers = [b for pool in i_b.values() for b in pool]
    jr = []
    for idx, (m, p, t) in enumerate(route_list(ADMIN_ROUTES, 100)):
        b = made_up()
        all_bearers.append(b)
        jr.append(request(m, p, t, b.header, extra={"X-Forwarded-For": f"203.0.113.{idx + 1}",
                                                    "Forwarded": f"for=198.51.100.{idx + 1};proto=https"}))
    plans["J"] = spread(jr, 30)
    kr = []
    for m, p, t in route_list(ADMIN_ROUTES, 100):
        b = made_up()
        all_bearers.append(b)
        kr.append(request(m, p, t, b.header))
        kr.append(request("GET", "/v3/info", "GET /v3/info", f"Bearer {adm.text}", label="valid"))
        kr.append(request("POST", "/v3/tokens", "POST /v3/tokens", f"Bearer {rd.text}", label="forbidden"))
    plans["K"] = spread(kr, 30)

    # run everything at once
    t_launch = time.time()
    print(f"launching at {t_launch:.1f}; load: {uptime()}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(senders)) as ex:
        futs = {n: ex.submit(senders[n].run, plans[n]) for n in senders}
        results = {n: f.result() for n, f in futs.items()}
    last_done = max(summarize(r)["last_done"] for r in results.values())
    info["uptime_launch"] = f"load at launch: {uptime()}"
    wait = last_done + 75 - time.time()
    print(f"senders done; waiting {max(0, wait):.0f} s for the last window to end; load {uptime()}", flush=True)
    if wait > 0:
        time.sleep(wait)

    machines = ["m1", "m2", "m3", "m4"]
    journals = {m: journal(m) for m in machines}
    info["journal_bytes"] = {m: len(t) for m, t in journals.items()}
    lines = [line for m in machines for line in failure_lines(m, journals[m])]
    unparsed = [line for line in lines if line.get("unparsed")]
    lines = [line for line in lines if not line.get("unparsed")]
    v.add("journal: every auth.failures line parses", not unparsed, f"{len(lines)} parsed, {len(unparsed)} unparsed")
    on_m1 = [line for line in lines if line["machine"] == "m1"]

    ip = {n: s.ip for n, s in senders.items()}
    A = judge_case(v, "A 100/30s", ip["A"], results["A"], on_m1, 1, 100)
    B = judge_case(v, "B 100/30s concurrent", ip["B"], results["B"], on_m1, 1, 100)
    sa, sb = summarize(results["A"]), summarize(results["B"])
    v.add("B: A and B ran at the same time", abs(sa["first_sent"] - sb["first_sent"]) < 5 and sa["first_sent"] < sb["last_done"],
          f"first requests {abs(sa['first_sent'] - sb['first_sent']):.2f} s apart; A and B lines "
          f"{[line['failures'] for line in A]} / {[line['failures'] for line in B]}")
    C = judge_case(v, "C 1000/180s", ip["C"], results["C"], on_m1, 3, 1000)
    # model of the windows from the client's send times
    ts = sorted(r["sent"] for r in results["C"]["results"] if r.get("status") == 401)
    model, i = [], 0
    while i < len(ts):
        n = sum(1 for t in ts if ts[i] <= t < ts[i] + 60)
        model.append((ts[i], n))
        i += n
    got = sorted(C, key=lambda line: line["time"])
    ok = len(model) == len(got) and all(abs(g["failures"] - m[1]) <= 2 for g, m in zip(got, model))
    v.add("C: each line's count within 2 of the count the client's send times give for its window", ok,
          f"model {[m[1] for m in model]} vs lines {[g['failures'] for g in got]}")
    gaps = [round(got[k + 1]["time"] - got[k]["time"], 2) for k in range(len(got) - 1)]
    v.add("C: lines at least 59 s apart", all(g >= 59 for g in gaps), f"gaps {gaps} s")
    judge_case(v, "D 5 requests", ip["D"], results["D"], on_m1, 0, None)
    judge_case(v, "E 10 requests", ip["E"], results["E"], on_m1, 0, None)
    judge_case(v, "F 11 requests", ip["F"], results["F"], on_m1, 1, 11)
    G = judge_case(v, "G peer 100/30s", ip["G"], results["G"], on_m1, 1, 100)
    H = judge_case(v, "H both APIs 100/30s", ip["H"], results["H"], on_m1, 1, 100)
    if H:
        kinds_seen = {("peer" if r.startswith(("GET /peer", "POST /peer")) else "admin") for r in H[0]["routes"]}
        v.add("H: the line names both APIs", kinds_seen == {"peer", "admin"}, f"routes {H[0]['routes']}")
    I = judge_case(v, "I bearer kinds", ip["I"], results["I"], on_m1, 1, 100)
    kind_status = collections.Counter((r_k, r["status"]) for r, r_k in zip(results["I"]["results"], (q["kind"] for q in plans["I"])))
    v.add("I: every kind answered 401", all(s == 401 for (_, s) in kind_status) and sum(kind_status.values()) == 100,
          f"{dict(kind_status)}")
    J = judge_case(v, "J forwarded headers", ip["J"], results["J"], on_m1, 1, 100)
    forged = [line for line in lines if line["source"].startswith(("203.0.113.", "198.51.100."))
              or "203.0.113." in line["raw"] or "198.51.100." in line["raw"]]
    v.add("J: no line for or naming a forwarded address", not forged, f"{len(forged)} such lines")
    K = judge_case(v, "K valid and 403 mixed in", ip["K"], results["K"], on_m1, 1, 100)
    ks = collections.Counter((r["label"], r.get("status")) for r in results["K"]["results"])
    v.add("K: valid answered 200, forbidden 403, bad 401",
          ks == collections.Counter({("bad", 401): 100, ("valid", 200): 100, ("forbidden", 403): 100}), f"{dict(ks)}")

    others = [line for line in lines if line["machine"] != "m1"]
    v.add("m2, m3, m4: no auth.failures line", not others, f"{len(others)} lines")
    strange = [line for line in on_m1 if line["source"] not in set(ip.values())]
    v.add("m1: no line for a source that is not a sender", not strange,
          f"{len(strange)} lines, sources {sorted({line['source'] for line in strange})}")
    # time of each line after the first request of its window
    firsts = {n: summarize(results[n])["first_sent"] for n in senders}
    for n in ("A", "B", "F", "G", "H", "I", "J", "K"):
        for line in [x for x in on_m1 if x["source"] == ip[n]]:
            d = line["time"] - firsts[n]
            v.add(f"{n}: line written 59 s to 66 s after the first request", 59 <= d <= 66, f"{d:.2f} s")
    for k, (start, _) in enumerate(model):
        if k < len(got):
            d = got[k]["time"] - start
            v.add(f"C: line {k + 1} written 59 s to 66 s after the first request of its window", 59 <= d <= 66, f"{d:.2f} s")

    # the scan
    j_all = {m: journals[m] for m in machines}
    t0 = time.time()
    scanned = scan(j_all, i_bearers, "I")
    total = collections.Counter()
    table = {}
    for (kind, part, cls), per in sorted(scanned.items()):
        for m, h in per.items():
            total[(kind, part, cls)] += h
        table[f"{kind}/{part}/{cls}"] = dict(per)
    bad = {k: v_ for k, v_ in total.items() if v_}
    v.add("scan: no part of a case-I bearer in any journal", not bad,
          f"{len(total)} (kind, part, form) groups x 4 machines scanned in {time.time() - t0:.0f} s; hits in {len(bad)} groups: {sorted(bad)}")
    life = {}
    for b in i_bearers:
        if "id" in b.parts:
            life[b.kind] = sum(1 for t in journals.values() for ln in t.splitlines() if b.parts["id"] in ln and LIFECYCLE.search(ln))
    info["id_in_lifecycle_lines"] = life
    mb = [b for b in all_bearers]
    mscan = scan_plain(j_all, mb)
    v.add("scan: no made-up bearer (whole, metadata, secret segment; plain) in any journal", mscan == 0,
          f"{len(mb)} bearers, {len(mb) * 3} patterns x 4 machines, {mscan} hits")

    # prove the scan finds a planted value: a decoy bearer, written to m1's journal in each form
    decoy = wrong_secret(Key("nca_v1." + b64url(secrets.token_bytes(40)) + "." + b64url(secrets.token_bytes(32)), secrets.token_hex(6)))
    decoy.kind = "decoy"
    plant = []
    for part in ("whole", "id", "secret"):
        f = forms(decoy.parts[part])
        for cls in ("plain", "hex", "base64"):
            plant.append(sorted(f[cls], key=len)[-1])
    for p in plant:
        mx("m1", "logger", "-t", "planted", "--", p)
    time.sleep(3)
    j2 = {"m1": journal("m1"), "m2": journals["m2"]}
    found = scan(j2, [decoy], "decoy")
    got_hits = {f"{k[1]}/{k[2]}": per for k, per in found.items()}
    wanted = {f"{p}/{c}" for p in ("whole", "id", "secret") for c in ("plain", "hex", "base64")}
    v.add("scan: finds a planted decoy in every form (3 parts x plain, hex, base64) on m1, and none on m2",
          all(got_hits.get(w, {}).get("m1", 0) >= 1 and got_hits.get(w, {}).get("m2", 0) == 0 for w in wanted),
          f"hits on m1 {({w: got_hits.get(w, {}).get('m1') for w in sorted(wanted)})}")
    # the same planted text, but with the real scan's patterns for the decoy's real counterpart is not needed.

    info["uptime_end"] = uptime()
    # artifacts (no bearer values): lines, sends without headers, scan table, verdicts
    with open(os.path.join(out_dir, "auth-failures-lines.log"), "w") as f:
        for line in sorted(lines, key=lambda x: x["time"]):
            f.write(f"{line['machine']} {line['raw']}\n")
    with gzip.open(os.path.join(out_dir, "sends.json.gz"), "wt") as f:
        json.dump({n: {"ip": ip[n], "summary": summarize(r), "results": r["results"]} for n, r in results.items()}, f)
    summary = {"info": info, "verdicts": v.rows, "scan": table, "model_C": model,
               "sources": ip, "lines": [{k: x for k, x in line.items() if k != "raw"} for line in lines]}
    with open(os.path.join(out_dir, "result.json"), "w") as f:
        json.dump(summary, f, indent=1)
    for s in senders.values():
        s.stop()
    print(f"\n{len(v.failed())} of {len(v.rows)} expectations failed; {info['uptime_start']} ... {info['uptime_end']}")
    return 1 if v.failed() else 0


def scan_plain(journals, bearers):
    hits = 0
    for b in bearers:
        for part in ("whole", "meta", "secret"):
            val = b.parts[part]
            for t in journals.values():
                if val in t:
                    hits += 1
    return hits


def smoke():
    """6 requests from a spare address, below the threshold: no line. Shows statuses, nothing else."""
    tw = make_key("admin")
    te = make_key("read", "3s")
    tr = make_key("read")
    mx("m1", "nca", "token", "revoke", tr.id)
    time.sleep(5)
    s = Sender("s60", 60)
    s.start()
    reqs = [
        request("GET", "/v3/info", "-", wrong_secret(tw).header),
        request("GET", "/v3/machines", "-", malformed(1).header),
        request("GET", "/v3/machines", "-", presented(te, "expired").header),
        request("GET", "/v3/machines", "-", presented(tr, "revoked").header),
        request("GET", "/v3/apps/zz/status?x=1", "-", None),
        request("GET", "/peer/v1/view", "-"),
    ]
    reqs.append(request("POST", "/peer/v1/propose", "-"))
    spread(reqs, 3)
    res = s.run(reqs)
    for r in res["results"]:
        print(r["method"], r["path"], r.get("status"), r.get("code"), r.get("error"))
    s.stop()


def main():
    cmd = sys.argv[1]
    if cmd == "smoke":
        smoke()
    elif cmd == "main":
        sys.exit(main_phase(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "product"))
    elif cmd == "relay":
        sys.exit(relay_phase(sys.argv[2], reuse=len(sys.argv) > 3 and sys.argv[3] == "reuse"))
    else:
        raise SystemExit(__doc__)


def relay_phase(out_dir, reuse=False):
    """Six controllers (three voters, two standbys, one neither); 100 bad requests to the one that is neither: the
    line is written by it, for the client's address, and none on any other machine."""
    os.makedirs(out_dir, exist_ok=True)
    v = Verdicts()
    info = {"uptime_start": uptime()}
    if reuse:  # the machines of an earlier run of this phase are still up
        r = subprocess.CompletedProcess([], 0, "reused: m5, m6, m7 are up\n", "")
    else:
        r = subprocess.run(["bash", os.path.join(HERE, "relay-up.sh")], capture_output=True, text=True, timeout=1500)
    info["relay_up_exit"] = r.returncode
    info["relay_up_tail"] = (r.stdout + r.stderr).strip().splitlines()[-3:]
    print(json.dumps(info), flush=True)
    v.add("m5, m6, m7 joined as controllers and are active", r.returncode == 0, f"relay-up.sh exit {r.returncode}")
    if r.returncode:
        return 1
    time.sleep(5 if reuse else 60)  # the leader's voter task settles the standbys
    machines = json.loads(mx("m1", "nca", "--json", "machines"))["items"]
    table = [{"id": m["id"], "address": m["address"], "role": m["role"], "raft_role": m["raft_role"], "state": m["state"]}
             for m in machines]
    status = json.loads(mx("m1", "nca", "--json", "cluster", "status"))
    info["machines"], info["voter_ids"] = table, status["voter_ids"]
    for row in table:
        print(row, flush=True)
    cand = [m for m in table if m["role"] == "controller" and m["raft_role"] is None and m["state"] == "active"]
    v.add("exactly one active controller is neither voter nor learner", len(cand) == 1,
          f"controllers {sum(1 for m in table if m['role'] == 'controller')}, voters {len(status['voter_ids'])}, "
          f"learners {sum(1 for m in table if m['raft_role'] == 'learner')}, neither {len(cand)}")
    if len(cand) != 1:
        return finish_relay(out_dir, v, info, [])
    name = f"m{int(cand[0]['id'])}"
    host = cand[0]["address"].split(":")[0]
    tw = make_key("admin")
    adm = admin_key()
    s = Sender("s43", 43, host=host)
    s.start()
    bearers = [wrong_secret(tw) for _ in range(100)]
    reqs = []
    for (m, p, t), b in zip(route_list(ADMIN_ROUTES, 100), bearers):
        reqs.append(request(m, p, t, b.header))
    spread(reqs, 30)
    for q in reqs:
        q["at"] += 2
    reqs.insert(0, request("GET", "/v3/machines", "GET /v3/machines", f"Bearer {adm.text}", label="valid"))
    since = time.time()  # lines older than this belong to earlier cases
    res = s.run(reqs)
    wait = max(r_["done"] for r_ in res["results"]) + 75 - time.time()
    time.sleep(max(0, wait))
    machines_all = [f"m{n}" for n in range(1, 8)]
    journals = {m: journal(m) for m in machines_all}
    lines = [line for m in machines_all for line in failure_lines(m, journals[m]) if not line.get("unparsed")]
    lines = [line for line in lines if line["time"] >= since]
    on_c = [line for line in lines if line["machine"] == name]
    bad_res = {"results": [x for x in res["results"] if x["label"] == "bad"]}
    st = collections.Counter((x["label"], x.get("status")) for x in res["results"])
    v.add("relayed: valid request answered 200 and 100 bad answered 401 by the controller", st == collections.Counter({("valid", 200): 1, ("bad", 401): 100}), f"{dict(st)}")
    mine = [line for line in on_c if line["source"] == s.ip]
    v.add(f"relayed: exactly 1 line on {name}, the controller that is neither voter nor learner", len(mine) == 1, f"{len(mine)} lines for {s.ip}")
    if mine:
        v.add("relayed: failures 100 and routes equal to what was sent", mine[0]["failures"] == 100 and mine[0]["routes"] == sent_routes(bad_res),
              f"failures {mine[0]['failures']}, routes {mine[0]['routes']} vs sent {sent_routes(bad_res)}")
        first = min(x["sent"] for x in bad_res["results"])
        d = mine[0]["time"] - first
        v.add("relayed: line written 59 s to 66 s after the first bad request", 59 <= d <= 66, f"{d:.2f} s")
    other = [line for line in lines if not (line["machine"] == name and line["source"] == s.ip)]
    v.add("relayed: no other auth.failures line on any machine, voters included", not other,
          f"{len(other)} other lines on {sorted({line['machine'] for line in other})}")
    hits = scan_plain(journals, bearers)
    v.add("relayed: no whole bearer or secret in any of the 7 journals", hits == 0, f"{hits} hits in 100 bearers")
    with open(os.path.join(out_dir, "relay-lines.log"), "w") as f:
        for line in sorted(lines, key=lambda x: x["time"]):
            f.write(f"{line['machine']} {line['raw']}\n")
    s.stop()
    return finish_relay(out_dir, v, info, lines)


def finish_relay(out_dir, v, info, lines):
    info["uptime_end"] = uptime()
    with open(os.path.join(out_dir, "relay-result.json"), "w") as f:
        json.dump({"info": info, "verdicts": v.rows}, f, indent=1)
    print(f"\n{len(v.failed())} of {len(v.rows)} expectations failed; {info['uptime_start']} ... {info['uptime_end']}")
    return 1 if v.failed() else 0


if __name__ == "__main__":
    main()
