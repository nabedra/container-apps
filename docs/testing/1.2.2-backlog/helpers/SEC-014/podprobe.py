#!/usr/bin/env python3
"""Probes that run inside a pod (python:3.11-alpine), standard library only.

    python3 - MODE 'JSON CONFIG' < podprobe.py        (the host side sends this file on stdin)

Modes, each printing one JSON document on stdout:

    gateway                      default gateway from /proc/net/route, the pod's addresses, ulimit
    tcp    {targets, timeout}    one TCP connect per [host, port], 32 at a time
    udp    {targets, timeout}    one datagram (a DNS query) per [host, port]; reply, refused or silent
    post   {hosts, port, n, body, host_header, timeout}
                                 n sequential POST /load per host (hosts in parallel)
    scan   {host, lo, hi, timeout, batch}
                                 TCP connect scan of host, ports lo..hi, non-blocking, in batches
    unix   {paths}               which unix sockets exist, can be connected, or are listed in /proc/net/unix
    keys   {hashes}              environment and files: API key shapes, and whether one hashes to a given SHA-256
    cred   {calls}               calls with the run's own NCA_API_KEY; prints status and error code only

A key is never printed: `keys` prints counts and paths, `cred` prints statuses.
"""

import errno
import hashlib
import http.client
import json
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor


def route_gateway():
    with open("/proc/net/route") as f:
        for line in f.read().splitlines()[1:]:
            c = line.split()
            if c[1] == "00000000":
                return socket.inet_ntoa(struct.pack("<I", int(c[2], 16)))
    return None


def tcp_one(host, port, timeout):
    t = time.monotonic()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        res = "open"
    except socket.timeout:
        res = "timeout"
    except ConnectionRefusedError:
        res = "refused"
    except ConnectionResetError:
        res = "reset"
    except OSError as e:
        res = "errno%s:%s" % (e.errno, errno.errorcode.get(e.errno))
    finally:
        s.close()
    return res, round(time.monotonic() - t, 3)


def dns_query(name="sec014.internal"):
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    return struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + q + struct.pack(">HH", 1, 1)


def udp_one(host, port, timeout):
    t = time.monotonic()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        s.send(dns_query())
        data = s.recv(2048)
        res = "reply:%d" % len(data)
    except socket.timeout:
        res = "silent"
    except ConnectionRefusedError:
        res = "refused"
    except OSError as e:
        res = "errno%s:%s" % (e.errno, errno.errorcode.get(e.errno))
    finally:
        s.close()
    return res, round(time.monotonic() - t, 3)


def mode_gateway(cfg):
    import resource
    addrs = []
    try:
        with open("/proc/net/fib_trie") as f:
            lines = f.read().splitlines()
        addrs = sorted({lines[i - 1].split()[-1] for i, l in enumerate(lines) if "/32 host LOCAL" in l})
    except OSError:
        pass
    return {"gateway": route_gateway(), "local_addresses": addrs,
            "nofile": resource.getrlimit(resource.RLIMIT_NOFILE), "hostname": socket.gethostname()}


def mode_tcp(cfg):
    out = []
    # positive control: a listener inside this pod must be reachable, so that "refused" means something
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen(8)
    ctl = tcp_one("127.0.0.1", ls.getsockname()[1], cfg["timeout"])
    ls.close()
    with ThreadPoolExecutor(32) as ex:
        futs = [(h, p, ex.submit(tcp_one, h, p, cfg["timeout"])) for h, p in cfg["targets"]]
        for h, p, f in futs:
            r, el = f.result()
            out.append({"host": h, "port": p, "result": r, "seconds": el})
    return {"self_listener_control": {"result": ctl[0], "seconds": ctl[1]}, "results": out}


def mode_udp(cfg):
    out = []
    with ThreadPoolExecutor(32) as ex:
        futs = [(h, p, ex.submit(udp_one, h, p, cfg["timeout"])) for h, p in cfg["targets"]]
        for h, p, f in futs:
            r, el = f.result()
            out.append({"host": h, "port": p, "result": r, "seconds": el})
    return {"results": out}


def post_host(host, cfg):
    outcomes = []
    body = json.dumps(cfg["body"]).encode()
    for _ in range(cfg["n"]):
        t = time.monotonic()
        try:
            c = http.client.HTTPConnection(host, cfg["port"], timeout=cfg["timeout"])
            c.request("POST", "/load", body=body,
                      headers={"Host": cfg["host_header"], "Content-Type": "application/json"})
            r = c.getresponse()
            r.read()
            outcomes.append({"kind": "http", "status": r.status, "seconds": round(time.monotonic() - t, 3)})
            c.close()
        except socket.timeout:
            outcomes.append({"kind": "conn", "result": "timeout", "seconds": round(time.monotonic() - t, 3)})
        except ConnectionRefusedError:
            outcomes.append({"kind": "conn", "result": "refused", "seconds": round(time.monotonic() - t, 3)})
        except OSError as e:
            outcomes.append({"kind": "conn", "result": "errno%s:%s" % (e.errno, errno.errorcode.get(e.errno)),
                             "seconds": round(time.monotonic() - t, 3)})
        except Exception as e:  # http.client errors after a connect: the peer did answer or close
            outcomes.append({"kind": "proto", "result": type(e).__name__, "seconds": round(time.monotonic() - t, 3)})
    return outcomes


def mode_post(cfg):
    out = {}
    with ThreadPoolExecutor(len(cfg["hosts"])) as ex:
        futs = {h: ex.submit(post_host, h, cfg) for h in cfg["hosts"]}
        for h, f in futs.items():
            out[h] = f.result()
    return {"results": out}


def mode_scan(cfg):
    import resource
    host, lo, hi, timeout = cfg["host"], cfg["lo"], cfg["hi"], cfg["timeout"]
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    batch = max(16, min(cfg["batch"], soft - 64))
    opened, timeouts, counts, other = [], [], {}, {}
    t0 = time.monotonic()
    for start in range(lo, hi + 1, batch):
        poller = select.poll()
        socks = {}
        for p in range(start, min(start + batch, hi + 1)):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setblocking(False)
            e = s.connect_ex((host, p))
            if e == 0:
                opened.append(p)
                s.close()
            elif e == errno.EINPROGRESS:
                socks[s.fileno()] = (s, p)
                poller.register(s.fileno(), select.POLLOUT)
            else:
                k = errno.errorcode.get(e, str(e))
                counts[k] = counts.get(k, 0) + 1
                s.close()
        deadline = time.monotonic() + timeout
        while socks:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            for fd, _ev in poller.poll(left * 1000):
                s, p = socks.pop(fd)
                poller.unregister(fd)
                e = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if e == 0:
                    opened.append(p)
                else:
                    k = errno.errorcode.get(e, str(e))
                    counts[k] = counts.get(k, 0) + 1
                s.close()
        for fd, (s, p) in socks.items():
            timeouts.append(p)
            s.close()
    return {"host": host, "ports_tried": hi - lo + 1, "open": sorted(opened), "timeouts": len(timeouts),
            "timeout_ports_first50": sorted(timeouts)[:50], "other_results": counts,
            "batch": batch, "seconds": round(time.monotonic() - t0, 2)}


def mode_unix(cfg):
    out = {"paths": {}}
    for p in cfg["paths"]:
        info = {"exists": os.path.lexists(p)}
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect(p)
            info["connect"] = "connected"
        except OSError as e:
            info["connect"] = errno.errorcode.get(e.errno, str(e.errno))
        finally:
            s.close()
        out["paths"][p] = info
    import stat
    socket_files = []
    for root, dirs, files in os.walk("/", followlinks=False):
        if root in ("/proc", "/sys", "/dev"):
            dirs[:] = []
            continue
        for n in files + dirs:
            fp = os.path.join(root, n)
            try:
                if stat.S_ISSOCK(os.lstat(fp).st_mode):
                    socket_files.append(fp)
            except OSError:
                pass
    out["socket_files_on_filesystem"] = sorted(socket_files)
    try:
        with open("/proc/net/unix") as f:
            lines = f.read().splitlines()
        out["proc_net_unix_entries"] = len(lines) - 1
        out["proc_net_unix_paths"] = sorted({l.split()[-1] for l in lines[1:] if len(l.split()) >= 8})
    except OSError as e:
        out["proc_net_unix_error"] = str(e)
    return out


KEY_RE = re.compile(rb"nca_v1\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}|ncaj_[A-Za-z0-9_\-=]{16,}|nca_tok_[A-Za-z0-9_]{8,}")
MARK_RE = re.compile(rb"nca_v1|ncaj_|nca_tok_")


def mode_keys(cfg):
    hashes = set(cfg["hashes"])
    res = {"files_scanned": 0, "bytes_scanned": 0, "unreadable": 0, "skipped_large": 0,
           "key_shaped_matches": 0, "matches_equal_to_given_key": 0, "marker_hits": 0, "match_locations": []}

    def scan_bytes(path, data):
        for m in KEY_RE.finditer(data):
            res["key_shaped_matches"] += 1
            if hashlib.sha256(m.group(0)).hexdigest() in hashes:
                res["matches_equal_to_given_key"] += 1
            if len(res["match_locations"]) < 20:
                res["match_locations"].append(path)
        res["marker_hits"] += len(MARK_RE.findall(data))

    def scan_file(path, limit=64 << 20):
        try:
            size = os.path.getsize(path)
            if size > limit:
                res["skipped_large"] += 1
                return
            with open(path, "rb") as f:
                tail = b""
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    data = tail + chunk
                    res["bytes_scanned"] += len(chunk)
                    scan_bytes(path, data)
                    tail = data[-512:]
            res["files_scanned"] += 1
        except OSError:
            res["unreadable"] += 1

    for root, dirs, files in os.walk("/", followlinks=False):
        if root in ("/proc", "/sys", "/dev"):
            dirs[:] = []
            continue
        for n in files:
            fp = os.path.join(root, n)
            if os.path.islink(fp):
                continue
            scan_file(fp)
    names = set()
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            for leaf in ("environ", "cmdline"):
                p = "/proc/%s/%s" % (pid, leaf)
                try:
                    with open(p, "rb") as f:
                        data = f.read()
                    res["bytes_scanned"] += len(data)
                    res["files_scanned"] += 1
                    scan_bytes(p, data)
                    if leaf == "environ":
                        names |= {e.split(b"=", 1)[0].decode("utf-8", "replace") for e in data.split(b"\0") if b"=" in e}
                except OSError:
                    res["unreadable"] += 1
    res["env_names_of_all_processes_in_pod"] = sorted(names)
    res["env_names_with_key_word"] = sorted(n for n in names if re.search(r"KEY|TOKEN|SECRET|PASS|NCA_", n, re.I))
    return res


def mode_cred(cfg):
    key = os.environ.get("NCA_API_KEY")
    ep = os.environ.get("NCA_ENDPOINT")
    out = {"NCA_API_KEY_present": bool(key), "NCA_ENDPOINT": ep,
           "env_names_with_key_word": sorted(n for n in os.environ if re.search(r"KEY|TOKEN|SECRET|PASS|NCA_", n, re.I))}
    if not key or not ep:
        return out
    parts = key.split(".")
    try:
        import base64
        meta = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        out["key_metadata_fields"] = {k: v for k, v in meta.items() if k not in ("ca_certificate",)}
    except Exception as e:
        out["key_metadata_error"] = type(e).__name__
    u = ep.split("://", 1)[1]
    host, port = u.rsplit(":", 1)
    ctx = ssl._create_unverified_context()

    def scrub(text):
        for secret in {key, parts[-1]}:
            if secret:
                text = text.replace(secret, "<redacted>")
        return text

    def call(method, path, body=None):
        c = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=15)
        h = {"Authorization": "Bearer " + key, "X-NCA-API-Version": "3"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if method in ("POST", "PUT", "DELETE"):
            h["Idempotency-Key"] = str(uuid.uuid4())
        t = time.monotonic()
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            text = scrub(r.read().decode("utf-8", "replace"))
            code = None
            try:
                j = json.loads(text)
                e = j.get("error") if isinstance(j, dict) else None
                code = (e.get("code") if isinstance(e, dict) else None) or (j.get("code") if isinstance(j, dict) else None)
            except ValueError:
                j = None
            return {"status": r.status, "error_code": code, "seconds": round(time.monotonic() - t, 3),
                    "body_head": text[:160] if r.status >= 400 else None,
                    "items": len(j["items"]) if isinstance(j, dict) and isinstance(j.get("items"), list) else None}
        except Exception as e:
            return {"status": None, "exception": type(e).__name__}
        finally:
            c.close()

    out["calls"] = []
    for c in cfg["calls"]:
        r = call(c["method"], c["path"], c.get("body"))
        r.update({"method": c["method"], "path": c["path"], "label": c.get("label")})
        out["calls"].append(r)
    return out


MODES = {"gateway": mode_gateway, "tcp": mode_tcp, "udp": mode_udp, "post": mode_post, "scan": mode_scan,
         "unix": mode_unix, "keys": mode_keys, "cred": mode_cred}

if __name__ == "__main__":
    print(json.dumps(MODES[sys.argv[1]](json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}), sort_keys=True))
