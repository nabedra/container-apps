#!/usr/bin/env python3
"""FT-025 client pod: every second, probes each target the controller on the host names for this client, over TCP and
UDP, on a fixed 1 s grid. Standard library only. One JSON line per probe on stdout:

  t    planned send time (epoch s, the grid)       ts / te   actual send and end time
  c    client name        p   target label        k   kind: tcp-new, udp-new, tcp-est, udp-est
  ip   target address     app expected server name    ok  the echo came back from the expected server
  ms   latency            e   error text            got the server name that answered, when another did
  new  (est kinds) true when this probe opened the connection/socket, false when it reused one
  gen  generation of the target map in use

Targets come from `GET <url>?c=<name>` every 2 s ({"gen": N, "targets": {label: {"ip", "app", "expect"}}}); an
unreachable controller keeps the last map. An `allow` target is probed with all four kinds, a `deny` target with
tcp-new and udp-new only. A probe that is still running when its next tick comes is not started again (`skipped`).
"""
import json
import socket
import sys
import threading
import time
import urllib.request

NAME = sys.argv[1]
URL = sys.argv[2]
PORT = 9000
TIMEOUT = 0.9

LOCK = threading.Lock()
STATE = {"gen": None, "targets": {}}
EST = {}          # (label, kind) -> {"sock": socket or None, "lock": Lock, "seq": int}


def emit(rec):
    with LOCK:
        print(json.dumps(rec, separators=(",", ":")), flush=True)


def poll():
    fails = 0
    while True:
        try:
            with urllib.request.urlopen(f"{URL}?c={NAME}", timeout=2) as r:
                d = json.loads(r.read())
            fails = 0
            if d["gen"] != STATE["gen"]:
                STATE["gen"], STATE["targets"] = d["gen"], d["targets"]
                emit({"ev": "targets", "t": time.time(), "c": NAME, "gen": d["gen"], "targets": d["targets"]})
        except Exception as e:  # noqa: BLE001
            fails += 1
            if fails in (1, 10, 100):
                emit({"ev": "poll-failed", "t": time.time(), "c": NAME, "n": fails, "e": f"{type(e).__name__}: {e}"[:120]})
        time.sleep(2)


def read_line(s, deadline):
    buf = b""
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout("timed out")
        s.settimeout(left)
        data = s.recv(4096)
        if not data:
            raise ConnectionError("closed by peer")
        buf += data
    return buf.split(b"\n", 1)[0].decode(errors="replace")


def check(reply, payload, app):
    want = payload + "|" + app
    if reply == want:
        return True, None, None
    if reply.startswith(payload + "|"):
        return False, "wrong-server", reply.split("|", 1)[1]
    return False, "mismatch", reply[:60]


def one(label, kind, tgt, tick, gen):
    ip, app = tgt["ip"], tgt["app"]
    key = (label, kind)
    ts = time.time()
    t0 = time.monotonic()
    deadline = t0 + TIMEOUT
    payload = f"{NAME}:{label}:{kind}:{int(tick)}"
    rec = {"t": tick, "c": NAME, "p": label, "k": kind, "ip": ip, "app": app, "gen": gen}
    ok, err, got, new = False, None, None, None
    est = None
    try:
        if kind.endswith("-est"):
            est = EST.setdefault(key, {"sock": None, "lock": threading.Lock(), "ip": ip})
            if not est["lock"].acquire(blocking=False):
                rec.update(ts=ts, te=time.time(), skipped=True, ok=False, e="skipped: previous probe still running")
                emit(rec)
                return
        try:
            if kind == "tcp-new":
                s = socket.socket()
                s.settimeout(TIMEOUT)
                try:
                    s.connect((ip, PORT))
                    s.sendall(payload.encode() + b"\n")
                    ok, err, got = check(read_line(s, deadline), payload, app)
                finally:
                    s.close()
            elif kind == "udp-new":
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    s.connect((ip, PORT))
                    s.send(payload.encode())
                    while True:
                        s.settimeout(max(0.001, deadline - time.monotonic()))
                        r = s.recv(4096).decode(errors="replace").rstrip("\n")
                        ok, err, got = check(r, payload, app)
                        if ok or err == "wrong-server":
                            break
                finally:
                    s.close()
            elif kind == "tcp-est":
                if est["sock"] is not None and est["ip"] != ip:
                    est["sock"].close()
                    est["sock"] = None
                new = est["sock"] is None
                try:
                    if new:
                        s = socket.socket()
                        s.settimeout(TIMEOUT)
                        s.connect((ip, PORT))
                        est["sock"], est["ip"] = s, ip
                    s = est["sock"]
                    s.sendall(payload.encode() + b"\n")
                    ok, err, got = check(read_line(s, deadline), payload, app)
                    if not ok:
                        raise ConnectionError(err)
                except BaseException:
                    if est["sock"] is not None:
                        est["sock"].close()
                    est["sock"] = None
                    raise
            elif kind == "udp-est":
                if est["sock"] is not None and est["ip"] != ip:
                    est["sock"].close()
                    est["sock"] = None
                new = est["sock"] is None
                if new:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.connect((ip, PORT))
                    est["sock"], est["ip"] = s, ip
                s = est["sock"]
                s.send(payload.encode())
                while True:
                    s.settimeout(max(0.001, deadline - time.monotonic()))
                    r = s.recv(4096).decode(errors="replace").rstrip("\n")
                    if not r.startswith(f"{NAME}:{label}:{kind}:"):
                        continue
                    if not r.startswith(payload + "|"):
                        continue            # a late reply to an earlier probe of this socket
                    ok, err, got = check(r, payload, app)
                    break
        finally:
            if est is not None and "lock" in est and est["lock"].locked():
                est["lock"].release()
    except Exception as e:  # noqa: BLE001
        ok = False
        err = err or f"{type(e).__name__}: {e}"[:100]
    rec.update(ts=round(ts, 3), te=round(time.time(), 3), ms=round((time.monotonic() - t0) * 1000, 1), ok=ok)
    if err:
        rec["e"] = err
    if got:
        rec["got"] = got
    if new is not None:
        rec["new"] = new
    emit(rec)


def main():
    emit({"ev": "start", "t": time.time(), "c": NAME, "host": socket.gethostname(),
          "addr": [a for a in (socket.gethostbyname_ex(socket.gethostname())[2])]})
    threading.Thread(target=poll, daemon=True).start()
    start = time.time()
    n = 0
    while True:
        tick = start + n
        n += 1
        d = tick - time.time()
        if d > 0:
            time.sleep(d)
        gen, targets = STATE["gen"], dict(STATE["targets"])
        for label, tgt in targets.items():
            kinds = ["tcp-new", "udp-new"]
            if tgt["expect"] == "allow":
                kinds += ["tcp-est", "udp-est"]
            for k in kinds:
                threading.Thread(target=one, args=(label, k, tgt, tick, gen), daemon=True).start()


main()
