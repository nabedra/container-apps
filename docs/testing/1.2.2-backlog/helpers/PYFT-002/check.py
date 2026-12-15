#!/usr/bin/env python3
"""PYFT-002: every call ends within its timeout (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--workers 8] [--watchdog 310] [--timeouts 5s,120s,default] [--faults a,b]

SDK under test: $NCA_SDK_SRC, default sdk/python/src. Expectations come from the record (PYFT-002; PYFT-011 for
the class), not from the SDK source. Needs a blackholed address in $NCA_BLACKHOLE (an IPv4 address of the
loopback network on which an nftables rule drops every packet; run.sh sets it up and removes it).

Cases: 6 faults x 4 calls x 2 timeouts ("5s" and "120s") = 48, plus `status` with the default timeout (30 s) for
each of the 6 faults = 6 more. 8 at a time. The calls (1.1 name -> 1.2.2 name by the reading table of the README):
status = cluster.status(), apps.list = cluster.apps.list(), apps.deploy = cluster.deploy(App) (a repeatable
write), crons.runs.trigger = cluster.jobs.run("nightly") (the non-repeatable write).

Faults:
  silent-listener         a TCP listener that accepts and never answers a byte (no TLS reply)
  stalled-handshake       a listener that reads the ClientHello and sends the first 40 bytes of its ServerHello, then nothing
  headers-then-silence    TLS completes, the request is read, the response head is sent, then silence
  body-1-byte-per-5s      the head, then the body 1 byte every 5 s (a body far longer than any timeout allows)
  half-body-then-silence  the head and the first half of the body, then silence
  blackhole               connect to an address whose SYN packets are dropped (nftables), nothing ever answers

Expected class (the record, with PYFT-011 for what the record does not spell out): TransportError except for a
fault after the request was fully sent (headers-then-silence, body-1-byte-per-5s, half-body-then-silence) on the
non-repeatable write crons.runs.trigger, which gives UnknownOutcomeError. Never the builtin TimeoutError.

Per case it checks: the call raised (never returned), within the bound (5 x timeout + 2 s for 5 s; 300 + 2 s for
120 s, the 5 minute cap; 5 x 30 + 2 s for the default), before the watchdog, with the expected class and not the
builtin TimeoutError, with at most 5 connection attempts, that the fault was really played (the endpoint saw the
request, the listener accepted a connection, the blackhole dropped the SYN: the call did not end before one
timeout), and that the start of each attempt follows the back-off of the record (0.5, 1, 2, 4 s plus 0-20 %).
For the default 30 s `status` it also checks that the second attempt starts within 32 s of the call's start
(the first attempt ended within 32 s).
"""

import argparse
import concurrent.futures
import json
import os
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, raw, stall, trickle, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

FAULTS = ("silent-listener", "stalled-handshake", "headers-then-silence", "body-1-byte-per-5s",
          "half-body-then-silence", "blackhole")
CALLS = ("status", "apps.list", "apps.deploy", "crons.runs.trigger")
SENT_FULLY = ("headers-then-silence", "body-1-byte-per-5s", "half-body-then-silence")
BACKOFF = (0.5, 1.0, 2.0, 4.0)
SLACK = 0.3  # seconds of scheduling slack on the start of an attempt
ROUTES = {"status": ("GET", "/v3/cluster/status"), "apps.list": ("GET", "/v3/apps"),
          "apps.deploy": ("POST", "/v3/deploy"), "crons.runs.trigger": ("POST", "/v3/jobs/nightly/runs")}
STATUS_DOC = {"id": "cluster-1", "name": "prod-eu", "revision": 41, "leader_id": "m1", "voter_ids": ["m1", "m2", "m4"],
              "quorum_available": True, "machine_count": 4, "app_count": 6, "pod_count": 11}

CONNECTS: dict = {}  # thread id -> [(monotonic time, address)] of every connect_ex of the SDK
_real_connect_ex = socket.socket.connect_ex


def _connect_ex(self, address):
    log = CONNECTS.get(threading.get_ident())
    if log is not None:
        log.append((time.monotonic(), address))
    return _real_connect_ex(self, address)


socket.socket.connect_ex = _connect_ex


class Listener:
    """A raw TCP listener for the two faults before any HTTP: it accepts and either stays silent or sends
    the first bytes of a TLS ServerHello and stalls."""

    def __init__(self, mode: str, tls_context: ssl.SSLContext):
        self.mode, self.ctx = mode, tls_context
        self.accepted: list[float] = []
        self.sent: list[int] = []
        self._socks: list = []
        self._stop = threading.Event()
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(128)
        self.server.settimeout(0.2)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted.append(time.time())
            self._socks.append(conn)
            if self.mode == "stalled-handshake":
                threading.Thread(target=self._half_hello, args=(conn,), daemon=True).start()

    def _half_hello(self, conn):
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = self.ctx.wrap_bio(incoming, outgoing, server_side=True)
        try:
            conn.settimeout(10)
            hello = conn.recv(16384)
            incoming.write(hello)
            try:
                tls.do_handshake()
            except ssl.SSLWantReadError:
                pass
            flight = outgoing.read()
            conn.sendall(flight[:40])  # a part of the ServerHello record, then nothing
            self.sent.append(min(40, len(flight)))
            conn.settimeout(None)
        except OSError:
            pass

    def stop(self):
        self._stop.set()
        self.server.close()
        for conn in self._socks:
            try:
                conn.close()
            except OSError:
                pass


def backoff_problems(starts: list, timeout: float) -> list:
    out = []
    for i, (a, b) in enumerate(zip(starts, starts[1:])):
        wait = (b - a) - timeout
        base = BACKOFF[min(i, len(BACKOFF) - 1)]
        if not base - SLACK <= wait <= base * 1.2 + SLACK:
            out.append(f"wait {i + 1} was {wait:.2f} s, expected {base} to {base * 1.2:.2f} s")
    return out


def run_case(fault: str, call: str, tlabel: str, blackhole: str, watchdog: float) -> dict:
    timeout = None if tlabel == "default" else float(tlabel.rstrip("s"))
    effective = 30.0 if timeout is None else timeout
    cap = min(5 * effective, 300.0)
    bound = cap + 2
    method, path = ROUTES[call]
    row = {"fault": fault, "call": call, "timeout": tlabel, "outcome": "", "elapsed": 0.0, "attempts": 0,
           "starts": [], "requests": 0, "problems": [], "hang": False, "cls": ""}
    ep = Endpoint()
    ep.start()
    listener = None
    try:
        url, api_key = ep.url, ep.api_key
        if fault in ("silent-listener", "stalled-handshake"):
            listener = Listener(fault, ep._ctx)
            url = f"https://127.0.0.1:{listener.port}"
        elif fault == "blackhole":
            url = f"https://{blackhole}:9"
        else:
            doc = ok(STATUS_DOC)
            wire = ep._wire(doc)
            body_at = wire.index(b"\r\n\r\n") + 4
            if fault == "headers-then-silence":
                answer = stall(1000, raw(wire), after=body_at)
            elif fault == "half-body-then-silence":
                answer = stall(1000, raw(wire), after=body_at + (len(wire) - body_at) // 2)
            else:  # body-1-byte-per-5s: the declared length is much more than 5 minutes of bytes allow
                big = json.dumps(STATUS_DOC).encode() + b" " * 4000
                head = (f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(big)}\r\n"
                        f"X-NCA-Cluster-Id: {ep.cluster_id}\r\nX-Request-Id: req_trickle\r\n\r\n").encode()
                answer = trickle(raw(head + big), gap=5.0, step=1, after=len(head))
            ep.on("*", "/v3/*", answer)
        kwargs = {} if timeout is None else {"timeout": f"{tlabel}"}
        cluster = nca.Cluster(url, api_key=api_key, **kwargs)
        box: dict = {}

        def work():
            CONNECTS[threading.get_ident()] = box["connects"] = []
            t0 = box["t0"] = time.monotonic()
            try:
                if call == "status":
                    box["value"] = cluster.status()
                elif call == "apps.list":
                    box["value"] = cluster.apps.list()
                elif call == "apps.deploy":
                    box["value"] = cluster.deploy(nca.App(id="web-1", image="nginx:1.27", port=80))
                else:
                    box["value"] = cluster.jobs.run("nightly")
            except BaseException as exc:  # noqa: BLE001
                box["exc"] = exc
            box["elapsed"] = time.monotonic() - t0

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(watchdog)
        problems = row["problems"]
        if thread.is_alive():
            row.update(hang=True, outcome="HANG", elapsed=watchdog)
            problems.append(f"still running after the {watchdog:.0f} s watchdog")
            row["attempts"] = len(box.get("connects", []))
            row["requests"] = len([r for r in ep.log if r.path != "/v3/info"])
            return row
        exc = box.get("exc")
        row["elapsed"] = box["elapsed"]
        row["cls"] = type(exc).__name__ if exc else "returned"
        row["outcome"] = row["cls"]
        starts = [t - box["t0"] for t, _ in box["connects"]]
        row["starts"] = [round(s, 2) for s in starts]
        row["attempts"] = len(starts)
        row["requests"] = len([r for r in ep.log if r.path != "/v3/info"])
        if exc is None:
            problems.append("the call returned a value")
        else:
            expected = ("UnknownOutcomeError" if call == "crons.runs.trigger" and fault in SENT_FULLY
                        else "TransportError")
            if type(exc).__name__ != expected:
                problems.append(f"raised {type(exc).__name__}, expected {expected}")
            if isinstance(exc, TimeoutError):
                problems.append("raised a TimeoutError")
        if row["elapsed"] > bound:
            problems.append(f"took {row['elapsed']:.1f} s, bound {bound:.0f} s")
        if row["attempts"] > 5:
            problems.append(f"{row['attempts']} connection attempts, at most 5")
        if row["attempts"] < 1:
            problems.append("no connection attempt seen")
        # the fault was played
        if row["elapsed"] < effective:
            problems.append(f"ended after {row['elapsed']:.2f} s, before one timeout ({effective:.0f} s): the fault was not what ended it")
        if fault in SENT_FULLY and not row["requests"]:
            problems.append("the endpoint never saw the request")
        if listener is not None and not listener.accepted:
            problems.append("the listener accepted no connection")
        if fault == "stalled-handshake" and not listener.sent:
            problems.append("no ServerHello bytes were sent")
        problems.extend(backoff_problems(starts, effective))
        if timeout is None:
            if len(starts) < 2:
                problems.append("no second attempt seen for the default timeout")
            elif starts[1] > 32:
                problems.append(f"the second attempt started at {starts[1]:.2f} s, after 32 s")
        return row
    finally:
        if listener is not None:
            listener.stop()
        ep.stop()


def preflight(blackhole: str):
    """The address must drop packets: a connect neither succeeds nor is refused within 2 s."""
    s = socket.socket()
    s.settimeout(2.0)
    t0 = time.monotonic()
    try:
        s.connect((blackhole, 9))
    except socket.timeout:
        print(f"blackhole {blackhole}: a connect waited the full 2.0 s with no answer and no refusal")
        return
    except OSError as exc:
        raise SystemExit(f"{blackhole} is not blackholed: connect ended after {time.monotonic() - t0:.2f} s with {exc}")
    finally:
        s.close()
    raise SystemExit(f"{blackhole} is not blackholed: the connect succeeded")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-002"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--watchdog", type=float, default=310.0)
    parser.add_argument("--timeouts", default="120s,default,5s")
    parser.add_argument("--faults", default=",".join(FAULTS))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    blackhole = os.environ.get("NCA_BLACKHOLE")
    faults = [f for f in args.faults.split(",") if f]
    if "blackhole" in faults:
        if not blackhole:
            raise SystemExit("NCA_BLACKHOLE is not set")
        preflight(blackhole)
    import hashlib
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    print(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}")
    jobs = []
    for tl in args.timeouts.split(","):
        for fault in faults:
            for call in (CALLS if tl != "default" else ("status",)):
                jobs.append((fault, call, tl))
    print(f"{len(jobs)} cases, {args.workers} at a time, watchdog {args.watchdog:.0f} s")
    print(f"uptime at the start: {os.popen('uptime').read().strip()}", flush=True)
    rows, lock = [], threading.Lock()

    def runner(job):
        row = run_case(*job, blackhole, args.watchdog)
        with lock:
            rows.append(row)
            tag = "FAIL" if row["problems"] else "ok  "
            print(f"{tag} {row['fault']}/{row['call']}/{row['timeout']}: {row['outcome']} after {row['elapsed']:.2f} s, "
                  f"{row['attempts']} attempts at {row['starts']}, {row['requests']} requests"
                  + (f" -- {'; '.join(row['problems'])}" if row["problems"] else ""), flush=True)

    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(runner, jobs))
    wall = time.monotonic() - t0
    print(f"uptime at the end: {os.popen('uptime').read().strip()}")
    order = lambda r: (("120s", "default", "5s").index(r["timeout"]) if r["timeout"] in ("120s", "default", "5s") else 9,
                       FAULTS.index(r["fault"]), CALLS.index(r["call"]))
    rows.sort(key=order)
    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("fault\tcall\ttimeout\tclass\telapsed_s\tattempts\tattempt_starts_s\trequests_seen\tproblems\n")
        for r in rows:
            handle.write("\t".join(str(x) for x in (r["fault"], r["call"], r["timeout"], r["outcome"], f"{r['elapsed']:.2f}",
                                                  r["attempts"], r["starts"], r["requests"], "; ".join(r["problems"]))) + "\n")
    print(f"{len(rows)} cases in {wall:.0f} s wall")
    for tl in ("5s", "120s", "default"):
        sel = [r for r in rows if r["timeout"] == tl]
        if sel:
            print(f"timeout {tl}: {len(sel)} cases, slowest {max(r['elapsed'] for r in sel):.2f} s, "
                  f"fastest {min(r['elapsed'] for r in sel):.2f} s, hangs {sum(r['hang'] for r in sel)}")
    for fault in faults:
        for tl in ("5s", "120s"):
            sel = [r for r in rows if r["fault"] == fault and r["timeout"] == tl]
            if sel:
                print(f"  {fault:24s} {tl:5s} " + ", ".join(f"{r['call']}={r['outcome']}/{r['elapsed']:.1f}s" for r in sel))
    failed = [r for r in rows if r["problems"]]
    print(f"{'PASS' if not failed else 'FAIL'}: {len(failed)} of {len(rows)} cases failed; hangs {sum(r['hang'] for r in rows)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
