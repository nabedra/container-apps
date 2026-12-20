#!/usr/bin/env python3
"""PYCOR-001: any reachable trusted controller serves every call (Python SDK 1.2.2, admin API v3).

The calls of one entry are 0.8 s apart (GAP): the first run had none, so the capture window of a call (to 0.5 s after it)
contained the next call and the raw checks, and part A5 failed for that reason (evidence note, "Reruns").

    python3 check.py [--out DIR] [--parts A,B,C] [--capture FILE]

Cluster: ~/nca123/bin/live (LIVE_PREFIX, LIVE_SUBNET_PREFIX), 3 controllers (m1, m2, m4) and 1 worker (m3).
``A``  for each controller in turn (the leader, then the two followers): a fresh ``Cluster`` built from that controller's URL
       runs status, deploy, apps.get, secrets.set, apps.list and apps.remove behind four counting TCP proxies (one per machine
       address; the SDK's ``getaddrinfo`` maps the address it dials to its proxy, TLS passes through and is verified against
       the address the SDK dials). Revisions are read through the other controllers with raw HTTPS. ``--capture`` is a
       tcpdump text capture of the cluster bridge, judged window by window (what a forwarded write looks like on the wire).
``B``  the worker as the endpoint (recorded).
``C``  two of three controllers stopped (docker stop), the SDK attached to the survivor; then they are started again.
Expectations: expectations.md, written before the first run. $NCA_SDK_SRC selects the SDK under test.
Nothing here prints, logs or writes the API key or a secret value.
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import gzip
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402
import live  # noqa: E402

nca = E.use_sdk()
from nabedra_container_apps import _transport as T  # noqa: E402

TAG = os.environ.get("TAG", "a")
PAD = 20000
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
FAILS: list[str] = []
NEXP = [0]
TL = threading.local()


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond: bool, what: str, detail: str = "") -> bool:
    NEXP[0] += 1
    if not cond:
        FAILS.append(what)
        say(f"FAIL {what}" + (f" ({detail})" if detail else ""))
    else:
        say(f"ok   {what}" + (f" ({detail})" if detail else ""))
    return bool(cond)


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


@contextlib.contextmanager
def direct():
    """Everything inside bypasses the redirect and the counters: setup, cleanup and raw reads are not the SDK under test."""
    old = getattr(TL, "direct", False)
    TL.direct = True
    try:
        yield
    finally:
        TL.direct = old


# -- the redirect, the lookups and the connects of the SDK under test --------------------------------------------------
REAL_GAI = socket.getaddrinfo
ORIG_CONNECT = socket.socket.connect          # the proxies connect with this one, never counted
ORIG_CONNECT_EX = socket.socket.connect_ex    # the SDK connects with this one
ROUTES: dict[tuple[str, int], int] = {}
LOOKUPS: list[dict] = []
CONNECTS: list[dict] = []
SENT: list[dict] = []


def _fake_gai(host, port, *args, **kwargs):
    if getattr(TL, "direct", False):
        return REAL_GAI(host, port, *args, **kwargs)
    LOOKUPS.append({"t": time.time(), "host": host, "port": port, "mapped": (host, port) in ROUTES})
    if (host, port) in ROUTES:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", ROUTES[(host, port)]))]
    return REAL_GAI(host, port, *args, **kwargs)


def _counting_connect_ex(self, address):
    if not getattr(TL, "direct", False):
        CONNECTS.append({"t": time.time(), "address": address})
    return ORIG_CONNECT_EX(self, address)


_orig_send_all = T._Conn.send_all


def _counting_send_all(self, head, body, deadline):
    first = bytes(head).split(b"\r\n", 1)[0].decode("latin-1")
    method, target, _ = first.split(" ", 2)
    try:
        port = self.sock.getpeername()[1]
    except OSError:
        port = None
    SENT.append({"t": time.time(), "method": method, "path": urlsplit(target).path, "port": port,
                 "direct": getattr(TL, "direct", False)})
    return _orig_send_all(self, head, body, deadline)


T._Conn.send_all = _counting_send_all
socket.getaddrinfo = _fake_gai
socket.socket.connect_ex = _counting_connect_ex


class CountingProxy:
    """A raw TCP proxy to one machine: counts connections and bytes in each direction. TLS passes through."""

    def __init__(self, name: str, host: str, port: int):
        self.name, self.upstream = name, (host, port)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.lock = threading.Lock()
        self.conns = self.up = self.down = 0
        self.log: list[dict] = []
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stopped:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                self.conns += 1
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        # connected directly on the numeric address: ``create_connection`` would resolve it through the redirect and
        # connect the proxy to itself
        up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        up.settimeout(10)
        opened = time.time()
        try:
            ORIG_CONNECT(up, self.upstream)
        except OSError:
            up.close()
            client.close()
            with self.lock:
                self.log.append({"t": opened, "upstream_failed": True})
            return
        up.settimeout(None)
        count = {"up": 0, "down": 0}

        def pump(src, dst, direction):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    with self.lock:
                        if direction == "up":
                            self.up += len(data)
                        else:
                            self.down += len(data)
                    count[direction] += len(data)
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for s in (src, dst):
                    with contextlib.suppress(OSError):
                        s.shutdown(socket.SHUT_RDWR)

        thread = threading.Thread(target=pump, args=(up, client, "down"), daemon=True)
        thread.start()
        pump(client, up, "up")
        thread.join(5)
        client.close()
        up.close()
        with self.lock:
            self.log.append({"t": opened, "closed": time.time(), "up": count["up"], "down": count["down"]})

    def snap(self) -> tuple[int, int, int]:
        with self.lock:
            return (self.conns, self.up, self.down)

    def stop(self):
        self.stopped = True
        with contextlib.suppress(OSError):
            self.sock.close()


class Raw:
    """The admin API read with http.client and the admin key: no SDK code, never through a proxy."""

    def __init__(self, key: str, ca_pem: str):
        self.key = key
        self.ctx = ssl.create_default_context(cadata=ca_pem)

    def get(self, ip: str, target: str, timeout: float = 30):
        with direct():
            conn = http.client.HTTPSConnection(ip, 7400, context=self.ctx, timeout=timeout)
            try:
                conn.request("GET", target, headers={"Authorization": "Bearer " + self.key, "Accept": "application/json",
                                                     "X-NCA-API-Version": "3"})
                r = conn.getresponse()
                body = r.read()
                return r.status, (json.loads(body) if body else None)
            finally:
                conn.close()

    def status(self, ip: str) -> dict:
        code, body = self.get(ip, "/v3/cluster/status")
        if code != 200:
            raise RuntimeError(f"status of {ip} answered {code}")
        return body

    def machines(self, ip: str) -> list[dict]:
        code, body = self.get(ip, "/v3/machines")
        if code != 200:
            raise RuntimeError(f"machines of {ip} answered {code}")
        return body["items"]

    def app_ids(self, ip: str) -> list[str]:
        code, body = self.get(ip, "/v3/apps")
        if code != 200:
            raise RuntimeError(f"apps of {ip} answered {code}")
        return sorted(item["id"] for item in body["items"])


def ip_name(ip: str) -> str:
    return "m" + ip.rsplit(".", 1)[1][1:]


def app_of(app_id: str, **kw):
    return nca.App(app_id, image=IMAGE, port=8080, command=["sh", "-c", "true"], scale=0, **kw)


# -- the capture ------------------------------------------------------------------------------------------------------
CAP_LINE = re.compile(r"(\d+\.\d+) IP (\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.(\d+): tcp (\d+)")
BACKGROUND = (420, 624)   # the two sizes of the periodic follower to leader traffic, measured idle before the run


def read_capture(path: Path) -> list[tuple]:
    rows = []
    with path.open(errors="replace") as f:
        for line in f:
            m = CAP_LINE.match(line)
            if m:
                rows.append((float(m[1]), m[2], int(m[3]), m[4], int(m[5]), int(m[6])))
    return rows


def bytes_between(rows, a, b, srcs, dst, dport=None, sport_not=None):
    """Sum of payloads of packets in [a, b] from any address of srcs to dst (port dport), excluding the background sizes."""
    total = n = 0
    for t, src, sp, dip, dp, size in rows:
        if t < a or t > b:
            continue
        if size == 0 or size in BACKGROUND or src not in srcs or dip != dst:
            continue
        if dport is not None and dp != dport:
            continue
        total += size
        n += 1
    return total, n


# -- part A -----------------------------------------------------------------------------------------------------------
WINDOWS: list[dict] = []
PROXIES: dict[str, CountingProxy] = {}
RESULTS: dict[str, dict] = {}
PHASE_ROWS: list[dict] = []
JOURNAL_ROWS: list[dict] = []
REV_ROWS: list[dict] = []


GAP = 0.8   # seconds of silence after each call: the capture window of a call ends 0.5 s after it, so windows never overlap


def timed(entry: str, call: str, fn, after=None):
    t0 = time.time()
    res = exc = None
    try:
        res = fn()
    except Exception as e:  # noqa: BLE001 - the class is what is observed
        exc = e
    t1 = time.time()
    WINDOWS.append({"entry": entry, "call": call, "t0": t0, "t1": t1, "ok": exc is None, "error": cname(exc)})
    if after is not None:
        after(res, exc)   # reads that must be the first after the call returned (they send nothing between controllers)
    time.sleep(GAP)
    return res, exc, t1 - t0


FWD_MSG = "committed a write another controller forwarded"   # daemon/src/raft/mod.rs (9aa443fe) handle_forward, tracing::debug!
FWD_TS = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)Z\s+DEBUG\b.*" + re.escape(FWD_MSG))
# the daemons run at NCA_LOG=debug (about 1,000 lines a second each): the journal is cut inside the machine, keeping every line that
# is not a debug line and every forwarded-write line; the count of all lines is the last line of the output
JOURNAL_CUT = ("journalctl -u nca --no-pager -o short-iso-precise --since -%ds | "
               "awk 'BEGIN{n=0}{n++; if (index($0,\" DEBUG \")==0 || index($0,\"" + FWD_MSG + "\")>0) print} END{print \"##TOTAL \" n}'")
FWD: dict[tuple, dict] = {}       # (machine, line) -> {"machine", "t", "line"}: every forwarded-write line seen, deduplicated
DIRECT_WRITES: list[dict] = []    # writes of the setup and cleanup client (not the SDK under test)


def journal(machine: str, since_s: int) -> tuple[list[str], int]:
    """The lines kept from the machine's journal of the last ``since_s`` seconds, and the number of lines it held."""
    out = live.mx(machine, "sh", "-c", JOURNAL_CUT % since_s, check=False)
    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("-- ")]
    total = 0
    if lines and lines[-1].startswith("##TOTAL "):
        total = int(lines.pop().split()[1])
    return lines, total


def collect_forwards(machine: str, lines: list[str]) -> None:
    for ln in lines:
        m = FWD_TS.search(ln)
        if m:
            t = calendar.timegm(time.strptime(m[1].split(".")[0], "%Y-%m-%dT%H:%M:%S"))  # the daemon logs UTC
            t += float("0." + m[1].split(".")[1])
            FWD.setdefault((machine, ln), {"machine": machine, "t": t, "line": ln})


def part_a(out: Path, key: str, raw: Raw, controllers: list[str]) -> dict:
    say(f"== A: every controller in turn == load {load()}")
    machines = raw.machines(live.ip_of("m1"))
    ip_to_machine = {m["address"].split(":")[0]: m for m in machines}
    status0 = raw.status(live.ip_of("m1"))
    leader_ip = next(ip for ip, m in ip_to_machine.items() if m["id"] == status0["leader_id"])
    followers = sorted((ip for ip in (live.ip_of(c) for c in controllers) if ip != leader_ip),
                       key=lambda ip: ip_to_machine[ip]["id"])
    order = [leader_ip, *followers]
    say(f"leader {ip_name(leader_ip)} ({status0['leader_id']}), followers {[ip_name(i) for i in followers]}; entry order {[ip_name(i) for i in order]}")
    t_base0 = time.time()
    with direct():
        admin = nca.Cluster(f"https://{live.ip_of('m1')}:7400", api_key=key)
        base = admin.deploy(app_of(f"p001{TAG}-base"))
    DIRECT_WRITES.append({"what": "setup deploy of the base app", "via": live.ip_of("m1"), "leader": leader_ip, "t0": t_base0, "t1": time.time()})
    for m in ("m1", "m2", "m4"):
        collect_forwards(m, journal(m, int(time.time() - t_base0) + 3)[0])
    expect(base.action in ("created", "unchanged"), f"P0 the base app is deployed ({base.action})")
    expected_ids = [f"p001{TAG}-base"]
    base_status = {k: status0[k] for k in ("id", "name", "voter_ids", "leader_id", "quorum_available", "machine_count", "pod_count")}
    expect(len(machines) == 4 and all(m["state"] == "active" for m in machines), "P0 4 machines active")
    expect(len(status0["voter_ids"]) == 3 and status0["quorum_available"] and status0["leader_id"], "P0 3 voters, a leader, quorum")
    time.sleep(1.5)
    for ip in order:
        run_entry(out, key, raw, ip, order, leader_ip, ip_to_machine, base_status, admin)
    return {"order": order, "leader_ip": leader_ip, "ip_to_machine": ip_to_machine}


def run_entry(out, key, raw, ip, order, leader_ip, ip_to_machine, base_status, admin):
    name = ip_name(ip)
    others = [o for o in order if o != ip]
    leader_now = next(i for i, m in ip_to_machine.items() if m["id"] == raw.status(ip)["leader_id"])
    role = "leader" if ip == leader_now else "follower"
    say(f"-- entry {name} ({role}) load {load()}")
    app_id, secret = f"p001{TAG}-{name}-app", f"p001{TAG}-{name}-sec"
    declared = app_of(app_id, env={"PAD": "x" * PAD})
    snap0 = {n: p.snap() for n, p in PROXIES.items()}
    l0, c0, s0 = len(LOOKUPS), len(CONNECTS), len(SENT)
    t_entry = time.time()
    cluster = nca.Cluster(f"https://{ip}:7400", api_key=key)
    res: dict[str, object] = {}

    st, exc, sec = timed(name, "status", cluster.status)
    expect(exc is None, f"A1 {name}: status() returns", cname(exc))
    if st is not None:
        got = {"id": st.id, "name": st.name, "voter_ids": st.voter_ids, "leader_id": st.leader_id,
               "quorum_available": st.quorum_available, "machine_count": st.machine_count, "pod_count": st.pod_count}
        res["status"] = got
        expect(got == base_status, f"A2 {name}: status() fields equal the preflight values", str(got))
        expect(st.app_count == len(raw.app_ids(leader_now)), f"A2 {name}: status().app_count equals the raw list",
               f"{st.app_count} vs {len(raw.app_ids(leader_now))}")

    rev_before = raw.status(leader_now)["revision"]
    reads: list[dict] = []

    def read_revisions(dep, exc):
        if dep is None:
            return
        t_ret = time.time()
        for target in [*others, ip]:
            t_read = time.time()
            first = raw.status(target)["revision"]
            lag = 0.0
            if first != dep.revision:
                end = time.time() + 5
                while time.time() < end and raw.status(target)["revision"] != dep.revision:
                    time.sleep(0.02)
                lag = time.time() - t_read
            reads.append({"target": target, "first": first, "lag": lag, "since": t_read - t_ret})

    dep, exc, sec = timed(name, "deploy", lambda: cluster.deploy(declared), after=read_revisions)
    expect(exc is None, f"A1 {name}: cluster.deploy(new app) returns", cname(exc))
    if dep is not None:
        res["deploy"] = {"action": dep.action, "changes": [(c.kind, c.action) for c in dep.changes]}
        expect(dep.action == "created" and [(c.kind, c.action) for c in dep.changes] == [("app", "create")],
               f"A2 {name}: deploy is action created with the one change (app, create)", str(res["deploy"]))
        expect(dep.revision == rev_before + 1, f"A2 {name}: deploy revision is the revision before + 1",
               f"{dep.revision} vs {rev_before}+1")
        for r in reads:
            target, first, lag = r["target"], r["first"], r["lag"]
            same = first == dep.revision
            REV_ROWS.append({"entry": name, "read_through": ip_name(target), "deploy_revision": dep.revision, "first_read": first,
                             "equal_at_first_read": same, "lag_s": round(lag, 3), "since_return_s": round(r["since"], 4)})
            who = "itself" if target == ip else f"{ip_name(target)}"
            expect(same, f"A3 {name}: status().revision through {who} right after the deploy equals the deploy's revision",
                   f"{first} vs {dep.revision}" + ("" if same else f", equal after {lag:.3f} s"))

    got, exc, sec = timed(name, "apps.get", lambda: cluster.apps.get(app_id))
    expect(exc is None, f"A1 {name}: apps.get returns", cname(exc))
    if got is not None:
        res["get"] = got.to_dict() == declared.to_dict()
        expect(res["get"], f"A2 {name}: apps.get equals the declared app")

    sinfo, exc, sec = timed(name, "secrets.set", lambda: cluster.secrets.set(secret, "v" * PAD))
    expect(exc is None, f"A1 {name}: secrets.set returns", cname(exc))
    if sinfo is not None:
        res["secret"] = (sinfo.id == secret, sinfo.version)
        expect(res["secret"] == (True, 1), f"A2 {name}: secrets.set returns the new secret at version 1", str(res["secret"]))

    lst, exc, sec = timed(name, "apps.list", cluster.apps.list)
    expect(exc is None, f"A1 {name}: apps.list returns", cname(exc))
    if lst is not None:
        ids = sorted(a.id for a in lst)
        res["list"] = ids.count(app_id) == 1
        expect(res["list"], f"A2 {name}: apps.list holds the new app exactly once", str(ids))

    rem, exc, sec = timed(name, "apps.remove", lambda: cluster.apps.remove(app_id))
    expect(exc is None, f"A1 {name}: apps.remove returns", cname(exc))
    if rem is not None:
        res["remove"] = type(rem) is list
        gone = [raw.get(i, f"/v3/apps/{app_id}")[0] for i in [leader_now, *others]]
        expect(res["remove"] and gone.count(404) == 3, f"A2 {name}: apps.remove returns a list and the app answers 404 on all 3 controllers",
               f"{type(rem).__name__}, {gone}")
    t_end = time.time()
    cluster.close()
    t_rm0 = time.time()
    with direct():
        admin.secrets.remove(secret)
    DIRECT_WRITES.append({"what": f"cleanup of the secret of entry {name}", "via": live.ip_of("m1"), "leader": leader_now, "t0": t_rm0, "t1": time.time()})
    time.sleep(GAP)
    RESULTS[name] = res
    leader_after = next(i for i, m in ip_to_machine.items() if m["id"] == raw.status(ip)["leader_id"])
    if leader_after != leader_now:
        say(f"NOTE: the leader changed during entry {name}: {ip_name(leader_now)} -> {ip_name(leader_after)}")

    # the proxies and the client-side witnesses of this entry
    snap1 = {n: p.snap() for n, p in PROXIES.items()}
    mine = f"m{ip.rsplit('.', 1)[1][1:]}"
    for n in PROXIES:
        conns = snap1[n][0] - snap0[n][0]
        PHASE_ROWS.append({"entry": name, "role": role, "proxy": n, "connections": conns,
                           "up_bytes": snap1[n][1] - snap0[n][1], "down_bytes": snap1[n][2] - snap0[n][2]})
        if n == mine:
            expect(conns >= 1, f"A4 {name}: the proxy of the entry saw connections", str(conns))
        else:
            expect(conns == 0, f"A4 {name}: the proxy of {n} saw 0 connections", str(conns))
    lk = LOOKUPS[l0:]
    expect(lk and all((x["host"], x["port"]) == (ip, 7400) for x in lk),
           f"A4 {name}: the SDK looked up only {ip}:7400 ({len(lk)} lookups)", str(sorted({(x['host'], x['port']) for x in lk})))
    cn = CONNECTS[c0:]
    expect(cn and all(x["address"] == ("127.0.0.1", PROXIES[mine].port) for x in cn),
           f"A4 {name}: every connect of the SDK went to the proxy of the entry ({len(cn)} connects)",
           str(sorted({x['address'] for x in cn})))
    sent = [s for s in SENT[s0:] if not s["direct"]]
    say(f"     {name}: {len(sent)} requests sent by the SDK: {[s['method'] + ' ' + s['path'] for s in sent]}")

    # what the daemons logged during the entry
    since = int(time.time() - t_entry) + 3
    audits, other_lines = {}, {}
    for m in ("m1", "m2", "m4"):
        lines, total_lines = journal(m, since)
        collect_forwards(m, lines)
        audits[m] = [ln for ln in lines if "audit action=" in ln]
        other_lines[m] = [ln for ln in lines if "audit action=" not in ln and FWD_MSG not in ln and " DEBUG " not in ln]
        JOURNAL_ROWS.append({"entry": name, "machine": m, "audit": False, "line": f"## the journal of the window held {total_lines} lines; the lines below are those that are not debug lines, and the forwarded-write lines"})
        for ln in lines:
            JOURNAL_ROWS.append({"entry": name, "machine": m, "audit": "audit action=" in ln, "line": ln})
    mine_secret = {m: [ln for ln in audits[m] if f'subject="secret/{secret}"' in ln and 'action="secret.set"' in ln] for m in audits}
    total = sum(len(v) for v in mine_secret.values())
    where = [m for m, v in mine_secret.items() if v]
    expect(total == 1 and where == [ip_name(ip)],
           f"A5 {name}: one audit line secret.set, on the journal of the entry controller only",
           f"{total} lines, on {where}; other info lines in the window: " + str({m: len(v) for m, v in other_lines.items()}))
    WINDOWS.append({"entry": name, "call": "ENTRY", "t0": t_entry, "t1": t_end, "role": role, "leader_ip": leader_now, "ip": ip,
                    "leader_after": leader_after, "followers": [o for o in order if o != leader_now]})


def judge_capture(path: Path, order, ip_to_machine) -> None:
    say(f"== A5: the capture of the peer connections ({path.name}) ==")
    rows = read_capture(path)
    expect(len(rows) > 100, f"A5 the capture holds packets ({len(rows)})")
    out_rows = []
    entries = {w["entry"]: w for w in WINDOWS if w["call"] == "ENTRY"}
    for w in WINDOWS:
        if w["call"] == "ENTRY":
            continue
        e = entries[w["entry"]]
        a, b = w["t0"], w["t1"] + 0.5
        leader, followers = e["leader_ip"], e["followers"]
        srcs = [e["ip"]] if e["role"] == "follower" else followers
        fl, fln = bytes_between(rows, a, b, srcs, leader, dport=7400)
        lf = lfn = 0
        for f in followers:
            x, n = bytes_between(rows, a, b, [leader], f, dport=7400)
            lf, lfn = lf + x, lfn + n
        out_rows.append({"entry": w["entry"], "role": e["role"], "call": w["call"], "seconds": round(w["t1"] - w["t0"], 4),
                         "follower_to_leader_bytes": fl, "follower_to_leader_packets": fln, "leader_to_followers_bytes": lf})
        label = f"{w['entry']} ({e['role']}) {w['call']}"
        if w["call"] in ("deploy", "secrets.set"):
            expect(lf >= PAD, f"A5 {label}: the leader sent at least {PAD} bytes to the followers (replication)", str(lf))
            if e["role"] == "follower":
                expect(fl >= PAD, f"A5 {label}: the follower sent at least {PAD} bytes to the leader (the forwarded write)", str(fl))
            else:
                expect(fl == 0, f"A5 {label}: no follower sent a byte to the leader", str(fl))
        elif w["call"] == "apps.remove":
            if e["role"] == "follower":
                expect(fl > 0, f"A5 {label}: the follower sent bytes to the leader (the forwarded write)", str(fl))
            else:
                expect(fl == 0, f"A5 {label}: no follower sent a byte to the leader", str(fl))
        else:
            expect(fl == 0, f"A5 {label}: nothing from the follower to the leader (a read is served where it lands)", str(fl))
    return out_rows


def judge_logs(order, ip_to_machine) -> list[dict]:
    """A5 by the daemon logs: the leader logs (debug) each write another controller forwarded to it."""
    say(f"== A5: the daemon logs, \"{FWD_MSG}\" ==")
    entries = {w["entry"]: w for w in WINDOWS if w["call"] == "ENTRY"}
    rows: list[dict] = []
    windows: list[tuple] = []   # (a, b) of every write that was sent to a follower: the lines must lie in them

    def lines_in(a, b):
        return [f for f in FWD.values() if a <= f["t"] <= b]

    def judge(label, a, b, write, via, leader, leader2):
        """One call. ``via`` is the controller the call was sent to, ``leader``/``leader2`` the leader before and after."""
        hits = lines_in(a, b)
        on = sorted({h["machine"] for h in hits})
        leader_names = sorted({ip_name(leader), ip_name(leader2)})
        n_leader = sum(1 for h in hits if h["machine"] in leader_names)
        n_other = len(hits) - n_leader
        forwarded = write and via not in (leader, leader2)
        rows.append({"call": label, "write": write, "sent_to": ip_name(via), "leader": "/".join(leader_names),
                     "lines": len(hits), "on_leader": n_leader, "on_other": n_other, "machines": ",".join(on)})
        if forwarded:
            windows.append((a, b))
            expect(n_leader >= 1, f"A5 {label}: the leader logs the write sent to a follower (at least 1 line)", f"{n_leader} lines on {on}")
            expect(n_other == 0, f"A5 {label}: no other controller logs it", f"{n_other} lines on {on}")
        else:
            expect(len(hits) == 0, f"A5 {label}: nothing is logged as forwarded ({'a write sent to the leader' if write else 'a read'})",
                   f"{len(hits)} lines on {on}")

    for w in WINDOWS:
        if w["call"] == "ENTRY":
            continue
        e = entries[w["entry"]]
        judge(f"{w['entry']} ({e['role']}) {w['call']}", w["t0"], w["t1"] + 0.5, w["call"] in ("deploy", "secrets.set", "apps.remove"),
              e["ip"], e["leader_ip"], e["leader_after"])
    for d in DIRECT_WRITES:
        judge(f"setup/cleanup client: {d['what']}", d["t0"], d["t1"] + 0.5, True, d["via"], d["leader"], d["leader"])
    stray = [f for f in FWD.values() if not any(a <= f["t"] <= b for a, b in windows)]
    expect(not stray, "A5 every forwarded-write line of part A lies in the window of a write that was sent to a follower (0 stray lines)",
           f"{len(stray)} stray of {len(FWD)}")
    for f in stray:
        say(f"     stray: {f['machine']} {f['line'][:200]}")
    say(f"     {len(FWD)} forwarded-write lines in all, {sum(1 for r in rows if r['write'])} writes, "
        f"{sum(1 for r in rows if r['write'] and r['sent_to'] not in r['leader'].split('/'))} of them sent to a follower")
    return rows


# -- part B -----------------------------------------------------------------------------------------------------------
def part_b(out: Path, key: str, raw: Raw, ca: str) -> dict:
    say(f"== B: the worker as the endpoint == load {load()}")
    ip = live.ip_of("m3")
    proxy = PROXIES["m3"]
    result: dict = {"calls": []}
    calls = [("status", lambda c: c.status()), ("apps.list", lambda c: c.apps.list()),
             ("cluster.deploy", lambda c: c.deploy(app_of(f"p001{TAG}-worker"))),
             ("secrets.set", lambda c: c.secrets.set(f"p001{TAG}-wsec", "v"))]
    for label, fn in calls:
        s0, p0 = len(SENT), proxy.snap()
        cluster = nca.Cluster(f"https://{ip}:7400", api_key=key)
        t0 = time.time()
        try:
            r, exc = fn(cluster), None
        except Exception as e:  # noqa: BLE001
            r, exc = None, e
        sec = time.time() - t0
        p1 = proxy.snap()
        sent = [s for s in SENT[s0:] if not s["direct"]]
        row = {"call": label, "returned": exc is None, "class": cname(exc), "code": getattr(exc, "code", None),
               "message": (str(getattr(exc, "message", exc)) if exc else None), "seconds": round(sec, 3),
               "requests_sent": [s["method"] + " " + s["path"] for s in sent], "proxy_connections": p1[0] - p0[0],
               "proxy_up_bytes": p1[1] - p0[1], "proxy_down_bytes": p1[2] - p0[2]}
        result["calls"].append(row)
        say(f"     {label}: {row['class']} code={row['code']} {row['seconds']} s, requests {row['requests_sent']}, "
            f"proxy {row['proxy_connections']} conn, up {row['proxy_up_bytes']} down {row['proxy_down_bytes']}; {row['message']}")
        cluster.close()
    expect(all(not r["returned"] for r in result["calls"]), "B none of the 4 calls to the worker returns a result",
           str([r["class"] for r in result["calls"]]))
    expect(all(not r["requests_sent"] for r in result["calls"]), "B the SDK sent no request line to the worker (the key never left)",
           str([r["requests_sent"] for r in result["calls"]]))
    # a raw probe, no key, verification off: what the worker answers
    probe: dict = {}
    with direct():
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        for path in ("/v3/info", "/v3/cluster/status"):
            conn = http.client.HTTPSConnection(ip, 7400, context=ctx, timeout=10)
            try:
                conn.request("GET", path, headers={"X-NCA-API-Version": "3", "Accept": "application/json"})
                resp = conn.getresponse()
                body = resp.read()
                der = conn.sock.getpeercert(binary_form=True)
                try:
                    err = json.loads(body).get("error", {})
                except ValueError:
                    err = {"raw": body[:120].decode("latin-1")}
                probe[path] = {"status": resp.status, "error_code": err.get("code"), "message": err.get("message")}
                if der and "issuer" not in probe:
                    pem = ssl.DER_cert_to_PEM_cert(der)
                    o = subprocess.run(["openssl", "x509", "-noout", "-issuer", "-subject"], input=pem, capture_output=True, text=True)
                    probe["issuer_subject"] = o.stdout.strip().replace("\n", " | ")
            except (OSError, ssl.SSLError) as e:
                probe[path] = {"error": f"{type(e).__name__}: {e}"}
            finally:
                conn.close()
        for ctx2, label in ((ssl.create_default_context(cadata=ca), "verify against the cluster CA"),):
            conn = http.client.HTTPSConnection(ip, 7400, context=ctx2, timeout=10)
            try:
                conn.request("GET", "/v3/info")
                conn.getresponse()
                probe[label] = "verified"
            except (OSError, ssl.SSLError) as e:
                probe[label] = f"{type(e).__name__}: {getattr(e, 'verify_message', None) or e}"
            finally:
                conn.close()
    say(f"     raw probe of the worker (no key, no verification): {json.dumps(probe)}")
    result["probe"] = probe
    return result


# -- part C -----------------------------------------------------------------------------------------------------------
def part_c(out: Path, key: str, raw: Raw, info: dict) -> dict:
    say(f"== C: two of three controllers stopped == load {load()} uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    result: dict = {}
    ip_to_machine, order = info["ip_to_machine"], info["order"]
    survivor = order[-1]
    stopped = order[:2]
    s_name = ip_name(survivor)
    say(f"survivor {s_name}; stopped {[ip_name(i) for i in stopped]}")
    base_id = f"p001{TAG}-base"
    pre = nca.Cluster(f"https://{survivor}:7400", api_key=key)
    before = [a.to_dict() for a in pre.apps.list()]
    pre.close()
    rev_before = raw.status(survivor)["revision"]
    expect([a["id"] for a in before] == [base_id], "C0 apps.list() before the outage holds only the base app", str([a["id"] for a in before]))
    result["revision_before"] = rev_before
    snap0 = {n: p.snap() for n, p in PROXIES.items()}

    t_stop = time.time()
    for ip in stopped:
        t = time.time()
        subprocess.run(["docker", "stop", "-t", "30", live.container(ip_name(ip))], capture_output=True, check=True)
        say(f"     stopped {ip_name(ip)} in {time.time() - t:.1f} s")
    detect = None
    while time.time() - t_stop < 60:
        try:
            st = raw.status(survivor)
            if not st["quorum_available"] or st["leader_id"] is None:
                detect = time.time() - t_stop
                result["survivor_status_at_detection"] = {"quorum_available": st["quorum_available"], "leader_id": st["leader_id"]}
                break
        except Exception as e:  # noqa: BLE001
            detect = time.time() - t_stop
            result["survivor_status_at_detection"] = f"{type(e).__name__}"
            break
        time.sleep(1)
    result["seconds_from_stop_to_survivor_without_quorum"] = None if detect is None else round(detect, 1)
    say(f"     the survivor reports no quorum or no leader after {detect} s from the first stop: {result.get('survivor_status_at_detection')}")

    proxy = PROXIES[s_name]
    cluster = nca.Cluster(f"https://{survivor}:7400", api_key=key)
    s0, p0, l0 = len(SENT), proxy.snap(), len(LOOKUPS)
    load0, up0 = load(), subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    t0 = time.time()
    try:
        r, exc = cluster.deploy(app_of(f"p001{TAG}-out")), None
    except Exception as e:  # noqa: BLE001
        r, exc = None, e
    sec = time.time() - t0
    p1 = proxy.snap()
    sent = [s for s in SENT[s0:] if not s["direct"]]
    posts = [s for s in sent if s["method"] == "POST" and s["path"] == "/v3/deploy"]
    result["deploy"] = {"class": cname(exc), "code": getattr(exc, "code", None), "message": str(getattr(exc, "message", exc)) if exc else None,
                        "seconds": round(sec, 3), "post_deploy_requests": len(posts),
                        "all_requests": [s["method"] + " " + s["path"] for s in sent], "proxy_connections": p1[0] - p0[0],
                        "proxy_up_bytes": p1[1] - p0[1], "proxy_down_bytes": p1[2] - p0[2], "load_at_call": load0, "uptime_at_call": up0}
    say(f"     deploy on the survivor: {cname(exc)} code={getattr(exc, 'code', None)} after {sec:.2f} s; "
        f"{len(posts)} POST /v3/deploy, requests {result['deploy']['all_requests']}; proxy {p1[0] - p0[0]} conn up {p1[1] - p0[1]} down {p1[2] - p0[2]}")
    expect(type(exc) is nca.UnavailableError, "C1 apps.deploy on the survivor raises exactly UnavailableError", cname(exc))
    expect(len(posts) == 5, "C2 the SDK sent POST /v3/deploy exactly 5 times", str(len(posts)))
    expect(7.5 <= sec <= 300, "C3 the call took between 7.5 s and 300 s", f"{sec:.2f} s")
    cluster.close()

    during: dict = {}
    for label, fn in (("secrets.set", lambda c: c.secrets.set(f"p001{TAG}-osec", "v")), ("status", lambda c: c.status()),
                      ("apps.list", lambda c: c.apps.list()), ("apps.get", lambda c: c.apps.get(base_id))):
        c = nca.Cluster(f"https://{survivor}:7400", api_key=key)
        t = time.time()
        try:
            r2, e2 = fn(c), None
        except Exception as e:  # noqa: BLE001
            r2, e2 = None, e
        during[label] = {"class": cname(e2), "code": getattr(e2, "code", None), "seconds": round(time.time() - t, 3),
                         "returned": e2 is None, "message": (str(getattr(e2, "message", e2)) if e2 else None)}
        if label == "apps.list" and r2 is not None:
            during[label]["same_as_before"] = [a.to_dict() for a in r2] == before
        say(f"     {label} on the survivor during the outage: {during[label]}")
        c.close()
    result["during_outage"] = during
    expect(not during["secrets.set"]["returned"], "C4 secrets.set on the survivor raises", during["secrets.set"]["class"])
    snap1 = {n: p.snap() for n, p in PROXIES.items()}
    lookups = {(x["host"], x["port"]) for x in LOOKUPS[l0:]}
    for n in PROXIES:
        if n != s_name:
            expect(snap1[n][0] == snap0[n][0], f"C5 the proxy of {n} saw 0 connections during the outage", str(snap1[n][0] - snap0[n][0]))
    expect(lookups == {(survivor, 7400)}, "C5 the SDK looked up only the survivor", str(sorted(lookups)))
    result["outage_proxy_connections"] = {n: snap1[n][0] - snap0[n][0] for n in PROXIES}

    t_start = time.time()
    for ip in stopped:
        subprocess.run(["docker", "start", live.container(ip_name(ip))], capture_output=True, check=True)
    healthy = None
    while time.time() - t_start < 240:
        try:
            ok = True
            for ip in order:
                st = raw.status(ip)
                ok = ok and st["quorum_available"] and st["leader_id"] is not None
            ms = raw.machines(survivor)
            ok = ok and len(ms) == 4 and all(m["state"] == "active" for m in ms)
            if ok:
                healthy = time.time() - t_start
                break
        except Exception:  # noqa: BLE001 - still coming up
            pass
        time.sleep(2)
    result["seconds_to_healthy_after_start"] = None if healthy is None else round(healthy, 1)
    say(f"     the cluster is whole again {healthy} s after the start")
    expect(healthy is not None, "C6 the cluster is whole again within 240 s", str(healthy))
    if healthy is not None:
        time.sleep(3)
        revisions = {}
        for ip in order:
            c = nca.Cluster(f"https://{ip}:7400", api_key=key)
            after = [a.to_dict() for a in c.apps.list()]
            expect(after == before, f"C6 apps.list() through {ip_name(ip)} after the restart equals the list before the outage",
                   str([a["id"] for a in after]))
            try:
                c.apps.get(f"p001{TAG}-out")
                absent = False
            except nca.NotFoundError:
                absent = True
            expect(absent, f"C6 the app of the failed deploy is absent through {ip_name(ip)} (NotFoundError)")
            revisions[ip_name(ip)] = c.status().revision
            c.close()
        result["revisions_after"] = revisions
        say(f"     revision before the outage {rev_before}, after: {revisions} (reported)")
    with direct():
        pass
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-001"))
    ap.add_argument("--parts", default="A,B,C")
    ap.add_argument("--capture", default=None)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    parts = args.parts.split(",")
    key, ca = live.api_key(), live.ca_pem()
    raw = Raw(key, ca)
    say(f"PYCOR-001 tag {TAG} sdk {os.environ.get('NCA_SDK_SRC', 'sdk/python/src')} load {load()}")
    controllers = ["m1", "m2", "m4"]
    for m in ("m1", "m2", "m4", "m3"):
        p = CountingProxy(m, live.ip_of(m), 7400)
        PROXIES[m] = p
        ROUTES[(live.ip_of(m), 7400)] = p.port
    info: dict = {}
    summary: dict = {}
    rows = []
    log_rows: list[dict] = []
    if "A" in parts:
        info = part_a(out, key, raw, controllers)
        time.sleep(1.5)
        if args.capture:
            rows = judge_capture(Path(args.capture), info["order"], info["ip_to_machine"])
        log_rows = judge_logs(info["order"], info["ip_to_machine"])
        total = {n: p.snap() for n, p in PROXIES.items()}
        say(f"proxy totals after A (connections, up, down): {total}")
        expect(len(RESULTS) == 3, "A2 three entries ran", str(len(RESULTS)))
        ref = RESULTS[ip_name(info["order"][0])]
        for e, res in RESULTS.items():
            expect(res == ref, f"A2 the normalised results of entry {e} equal those of the leader entry", str(res))
    if "B" in parts:
        summary["B"] = part_b(out, key, raw, ca)
    if "C" in parts:
        summary["C"] = part_c(out, key, raw, info)
    # cleanup of what the run made
    with direct():
        admin = nca.Cluster(f"https://{live.ip_of('m1')}:7400", api_key=key)
        for app_id in (f"p001{TAG}-base",):
            with contextlib.suppress(Exception):
                admin.apps.remove(app_id)
        admin.close()
    # evidence
    def tsv(name, items):
        if not items:
            return
        keys = list(items[0].keys())
        with (out / name).open("w") as f:
            f.write("\t".join(keys) + "\n")
            for it in items:
                f.write("\t".join(str(it.get(k, "")) for k in keys) + "\n")
    tsv("proxies_by_entry.tsv", PHASE_ROWS)
    tsv("revision_reads.tsv", REV_ROWS)
    tsv("capture_windows.tsv", rows or [])
    tsv("journal_lines.tsv", JOURNAL_ROWS)
    tsv("log_windows.tsv", log_rows)
    tsv("forwarded_write_lines.tsv", [{"machine": f["machine"], "t": round(f["t"], 3), "line": f["line"]}
                                      for f in sorted(FWD.values(), key=lambda f: f["t"])])
    tsv("calls.tsv", [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in w.items() if k in ("entry", "call", "t0", "t1", "ok", "error", "role")}
                      for w in WINDOWS])
    with gzip.open(out / "sdk_lookups_connects_requests.json.gz", "wt") as f:
        json.dump({"lookups": LOOKUPS, "connects": CONNECTS, "sent": SENT, "proxy_connections": {n: p.log for n, p in PROXIES.items()}}, f)
    (out / "parts_bc.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    say(f"load {load()}")
    if FAILS:
        say(f"FAIL: {len(FAILS)} failures of {NEXP[0]} expectations")
        return 1
    say(f"PASS: 0 failures of {NEXP[0]} expectations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
