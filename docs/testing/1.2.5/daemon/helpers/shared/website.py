#!/usr/bin/env python3
"""The test website of the 1.2.5 link records: the one route a cluster calls (plans/1.2.5, section 3).

It records and injects faults. It decides nothing. Standard library only, Python 3.11 or newer.

  website.py serve --state DIR --certs DIR --url https://platform.test/link
                   [--listen 0.0.0.0:443] [--control 0.0.0.0:8080] [--mode at_once|hold] [--name acme-prod]
  website.py pki DIR [--name DNS ...] [--ip ADDR ...]      a test CA and the server certificates
  website.py ctl CONTROL_URL OP [key=value ...]            one control operation, JSON on stdout

A check drives a running website through the control API (plain HTTP, `POST /` with
`{"op": ..., ...}`), with the class `Website` here:

    from website import Website
    web = Website("http://198.18.249.10:8080")
    token = web.token("a", scope="admin")            # give it to `nca setup`; never print it
    answer = web.request("a", "GET", "/v3/info")     # queue it and wait for the cluster's answer
    web.set(status=500)                              # a fault; web.set(status=None) ends it

Every operation is a method of `Site` below with the same name. The control API has no key: the
firewall of the fixture keeps the cluster away from it. Calls are logged to STATE/calls.jsonl, one
line per call, written when the call ends (`t` is the arrival). The log holds the key's SHA-256,
never a key or a code. The codes, keys and tokens themselves are in STATE/secrets/ (0600), for the
searches a record asks for.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import select
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
SECRET_TEXT = re.compile(r"(nca_v1\.[A-Za-z0-9_.\-=]+|ncaj_[A-Za-z0-9_\-=]+|nca_tok_[A-Za-z0-9_\-]+|ncal_[A-Za-z0-9_\-]+)")
KEY_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
LOG_BODY = 2000
SETTLED_MS = 500

# The switches and their value at the start. `set` changes them for every link, or with `label` for one.
SWITCHES = {
    "mode": "at_once",        # "at_once" answers every call at once; "hold" holds it up to `wait`
    "hold_max_ms": 30000,     # the longest hold, whatever `wait` says
    "status": None,           # every call is answered with this status (500, 401, 413, 302, 404, ...)
    "refuse_code": False,     # 401 to a check call and to a call that would bind a code to a key
    "refuse_key": False,      # 401 to every call that carries a key
    "close": False,           # the call is read, then the connection is closed without an answer
    "stall_ms": 0,            # every answer is sent this much later (past the cluster's limit: 45000)
    "transit_ms": 0,          # the same, but waited after `now` was written: the answer is old on arrival
    "check_delay_ms": 0,      # only the answer to a check call is sent this much later
    "max_call_bytes": None,   # 413 to a call whose body is larger
    "pad_bytes": 0,           # this many bytes of filler in every 200 answer (its read limit: 8 MiB)
    "garbage": None,          # 200 with this text as the whole body
    "name": "acme-prod",      # the website's name for the cluster; None: no name field
    "extra": None,            # an object merged into every answer, e.g. {"scope": "admin"}
    "clock_offset_ms": 0,     # added to the website's clock in `now` and in `before`
    "give_running": False,    # give unanswered requests again even while `running` lists them
}
# The faults `arm` applies to the next `count` calls they fit.
ARMED = {
    "drop_requests": "an answer that carries requests is not sent: the connection is closed",
    "half_response": "an answer that carries requests is cut in the middle",
    "drop_answers": "a call that carries answers is closed without 200; the answers are not recorded",
    "lose_ack": "a call that carries answers is recorded, then closed without 200",
    "too_large": "a call that carries answers is answered 413; the answers are not recorded",
    "status":"the next call is answered with status `value`; its answers are not recorded",
    "close": "the next call is closed without an answer",
    "stall": "the answer to the next call is sent `value` ms later",
}


def now_ms():
    return int(time.time() * 1000)


def mono_ms():
    return round(time.monotonic() * 1000, 1)


def b64url(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def request_id():
    return "01J" + "".join(secrets.choice(CROCKFORD) for _ in range(23))


def scrub(value):
    """A value for the log: credentials replaced."""
    if isinstance(value, str):
        return SECRET_TEXT.sub("<redacted>", value)
    if isinstance(value, dict):
        return {k: ("<redacted>" if k.lower() == "authorization" else scrub(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def write_secret(path, text):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(text)


class Link:
    def __init__(self, label, code, scope, workloads, token):
        self.label, self.code, self.scope, self.workloads, self.token = label, code, scope, workloads, token
        self.key = None             # the key the code is bound to
        self.revoked = False
        self.calls = 0
        self.checks = 0
        self.inflight = 0
        self.last_call = None
        self.last_peer = None       # of the last call that was no check and carried the link's key
        self.first_ok_ms = None     # arrival of the first call with the key whose 200 the cluster can read
        self.order = []             # request ids in queue order
        self.feed = None


class Fault(Exception):
    pass


class Site:
    """The website's state and its operations."""

    def __init__(self, state_dir, certs, url, listen, mode="at_once", name="acme-prod"):
        self.dir, self.certs, self.url, self.listen = state_dir, certs, url, listen
        self.path = "/" + url.split("://", 1)[1].split("/", 1)[1] if "/" in url.split("://", 1)[1] else "/"
        os.makedirs(os.path.join(state_dir, "secrets"), mode=0o700, exist_ok=True)
        self.log_file = open(os.path.join(state_dir, "calls.jsonl"), "a")
        self.cv = threading.Condition()
        self.links, self.requests = {}, {}
        self.global_switches = dict(SWITCHES, mode=mode, name=name)
        self.link_switches = {}
        self.armed = []             # [kind, label or None, count, value]
        self.hits = []              # every armed fault applied
        self.violations = []
        self.seq = 0
        self.cert_name = "good"
        self.listener = None
        self.open = set()
        self.current = {}           # seq -> the log entry of a call in flight
        self.probing = None

    # ── tokens and switches ──
    def token(self, label, scope="admin", workloads=None, url=None, code=None):
        """A token for a new link `label`. Returns the `ncal_` text."""
        code = code or secrets.token_urlsafe(24)
        body = {"url": url or self.url, "code": code, "scope": scope}
        if workloads:
            body["workloads"] = workloads
        token = "ncal_" + b64url(json.dumps(body, separators=(",", ":")).encode())
        with self.cv:
            if label in self.links:
                raise ValueError(f"link {label} exists")
            self.links[label] = Link(label, code, scope, workloads, token)
        base = os.path.join(self.dir, "secrets", label)
        write_secret(base + ".code", code)
        write_secret(base + ".token", token)
        return token

    def switches(self, label=None):
        value = dict(self.global_switches)
        value.update(self.link_switches.get(label, {}))
        return value

    def set(self, label=None, **changes):
        """Set switches, globally or for one link. None for a switch of one link gives it back the global value."""
        unknown = set(changes) - set(SWITCHES)
        if unknown:
            raise ValueError(f"unknown switch {sorted(unknown)}; known: {sorted(SWITCHES)}")
        with self.cv:
            if label is None:
                self.global_switches.update(changes)
            else:
                mine = self.link_switches.setdefault(label, {})
                for key, value in changes.items():
                    if value is None and key != "name":
                        mine.pop(key, None)
                    else:
                        mine[key] = value
            self.cv.notify_all()
        return self.switches(label)

    def reset(self):
        """Every switch back to its start value, no armed fault, certificate good, listening."""
        with self.cv:
            keep = {"mode": self.global_switches["mode"], "name": self.global_switches["name"]}
            self.global_switches = dict(SWITCHES, **keep)
            self.link_switches, self.armed, self.cert_name = {}, [], "good"
            for link in self.links.values():
                link.revoked, link.feed = False, None
            self.cv.notify_all()
        self.start()

    def arm(self, kind, count=1, value=None, label=None):
        """Apply fault `kind` (see ARMED) to the next `count` calls it fits."""
        if kind not in ARMED:
            raise ValueError(f"unknown fault {kind}; known: {sorted(ARMED)}")
        with self.cv:
            self.armed.append([kind, label, count, value])
            self.cv.notify_all()

    def disarm(self):
        with self.cv:
            left, self.armed = self.armed, []
        return left

    def cert(self, which):
        """The certificate of the next connections: good, wrong_host (another host's, from the same CA)
        or untrusted (the right host, from a CA no machine has)."""
        if which not in ("good", "wrong_host", "untrusted"):
            raise ValueError("good, wrong_host or untrusted")
        self.cert_name = which

    def revoke(self, label, on=True):
        """The key and the code of this link are refused with 401 from now on."""
        with self.cv:
            self.links[label].revoked = on
            self.cv.notify_all()

    # ── requests ──
    def queue_many(self, label, items):
        """Queue requests so that one answer carries all of them. Each item: method, path, and
        optionally body (JSON value, or text to send as it is), headers, left_ms (300000), id.
        Returns the ids."""
        with self.cv:
            link = self.links[label]
            ids = []
            site_now = now_ms() + self.switches(label)["clock_offset_ms"]
            for item in items:
                rid = item.get("id") or request_id()
                entry = {
                    "id": rid, "label": label, "method": item["method"], "path": item["path"],
                    "headers": item.get("headers") or {}, "body": item.get("body"),
                    "before": site_now + int(item.get("left_ms", 300000)),
                    "queued_t": now_ms(), "queued_mono": mono_ms(), "given": [], "again": 0, "answer": None,
                }
                self.requests[rid] = entry
                link.order.append(rid)
                ids.append(rid)
            self.cv.notify_all()
            return ids

    def queue(self, label, method, path, body=None, headers=None, left_ms=300000, id=None):
        return self.queue_many(label, [{"method": method, "path": path, "body": body, "headers": headers,
                                        "left_ms": left_ms, "id": id}])[0]

    def again(self, id):
        """Give this request once more, whether it is answered or running or not. An answered one goes
        out in the answer to a call that comes SETTLED_MS or more after its answer (see `_due`); a
        held call is ended for it."""
        with self.cv:
            self.requests[id]["again"] += 1
            self.cv.notify_all()

    def withdraw(self, id):
        """Take an unanswered request out of the queue: it is not given again."""
        with self.cv:
            entry = self.requests.pop(id, None)
            if entry:
                self.links[entry["label"]].order.remove(id)

    def result(self, id):
        with self.cv:
            entry = self.requests[id]
            answer = entry["answer"]
            out = {k: entry[k] for k in ("id", "label", "method", "path", "before", "queued_t", "queued_mono")}
            out["given"] = len(entry["given"])
            out["first_given_ms"] = round(entry["given"][0] - entry["queued_mono"], 1) if entry["given"] else None
            out["answered"] = answer is not None
            if answer:
                out.update({k: answer[k] for k in ("status", "headers", "body", "t", "count", "differs")})
                out["latency_ms"] = round(answer["mono"] - entry["queued_mono"], 1)
            return out

    def wait(self, id, timeout=60):
        """The result of a request once it is answered, or after `timeout` seconds with answered=false."""
        end = time.monotonic() + float(timeout)
        with self.cv:
            while self.requests[id]["answer"] is None and time.monotonic() < end:
                self.cv.wait(min(0.5, max(0.0, end - time.monotonic())))
        return self.result(id)

    def results(self, label=None, bodies=False, since_mono=0):
        with self.cv:
            ids = [i for i, e in self.requests.items()
                   if (label is None or e["label"] == label) and e["queued_mono"] >= since_mono]
        out = [self.result(i) for i in ids]
        if not bodies:
            for entry in out:
                entry.pop("body", None)
                entry.pop("headers", None)
        return out

    def feed(self, label, templates, left_ms=300000, pause_ms=0):
        """Always have one request waiting: when a fed request is answered, queue the next template
        (they are cycled). With pause_ms 0 it goes out in the answer to the call that brought the
        answer, so requests follow each other as fast as answers come back."""
        with self.cv:
            self.links[label].feed = {"templates": templates, "n": 0, "left_ms": left_ms,
                                      "pause_ms": pause_ms, "current": None, "ids": []}
        self._feed_next(label)

    def feed_stop(self, label):
        """Stop feeding; the ids fed so far. The one that is waiting stays queued."""
        with self.cv:
            feed, self.links[label].feed = self.links[label].feed, None
        return feed["ids"] if feed else []

    def _feed_next(self, label):
        with self.cv:
            feed = self.links[label].feed
            if not feed:
                return
            item = dict(feed["templates"][feed["n"] % len(feed["templates"])], left_ms=feed["left_ms"])
            item.pop("id", None)
            feed["n"] += 1
            feed["current"] = self.queue_many(label, [item])[0]
            feed["ids"].append(feed["current"])

    # ── what happened ──
    def state(self):
        with self.cv:
            links = {}
            for label, link in self.links.items():
                pending = [i for i in link.order if self.requests[i]["answer"] is None]
                links[label] = {
                    "scope": link.scope, "bound": link.key is not None, "revoked": link.revoked,
                    "key_sha256": sha(link.key) if link.key else None, "calls": link.calls, "checks": link.checks,
                    "last_call": link.last_call, "last_peer": link.last_peer, "first_ok_ms": link.first_ok_ms,
                    "inflight": link.inflight, "pending": pending, "queued": len(link.order),
                    "feeding": link.feed is not None,
                }
            return {"links": links, "listening": self.listener is not None, "cert": self.cert_name,
                    "switches": self.global_switches, "link_switches": self.link_switches,
                    "armed": self.armed, "hits": self.hits, "violations": self.violations,
                    "now_ms": now_ms(), "mono_ms": mono_ms(), "url": self.url}

    def calls(self, since=0, label=None, last=None):
        """Log entries with seq > since (of one link), in order of arrival; `last` keeps only the newest
        ones. A call that has not ended (a held or a stalled one) is in it too, with `open`: true and
        what is known of it so far."""
        entries = {}
        with self.cv:               # no call moves from "in flight" to the log meanwhile
            self.log_file.flush()
            with open(os.path.join(self.dir, "calls.jsonl")) as file:
                for line in file:
                    entry = json.loads(line)
                    entries[entry["seq"]] = entry
            for seq, call in self.current.items():
                entries[seq] = dict(call.copy(), open=True)
                entries[seq].pop("_counted", None)
        out = [e for seq, e in sorted(entries.items()) if seq > since and (label is None or e.get("link") == label)]
        return out[-int(last):] if last else out

    def mark(self):
        """A position in the log: `calls(since=mark)` gives what arrived after it."""
        with self.cv:
            return {"seq": self.seq, "t": now_ms(), "mono_ms": mono_ms()}

    # ── the platform host ──
    def probe_start(self, targets, interval=1.0, timeout=1.0):
        """From this host, try a TCP connection to every "ip:port" again and again."""
        self.probe_stop()
        stop, seen = threading.Event(), {}

        def run(target, entry):
            host, port = target.rsplit(":", 1)
            while not stop.is_set():
                try:
                    socket.create_connection((host, int(port)), timeout=timeout).close()
                    entry["connected"] += 1
                except ConnectionRefusedError:
                    entry["refused"] += 1
                except TimeoutError:
                    entry["timeout"] += 1
                except OSError as error:
                    entry["other"][str(error)] = entry["other"].get(str(error), 0) + 1
                stop.wait(interval)

        threads = []
        for target in targets:      # one thread each: a dropped one must not slow the others
            seen[target] = {"connected": 0, "refused": 0, "timeout": 0, "other": {}}
            threads.append(threading.Thread(target=run, args=(target, seen[target]), daemon=True))
            threads[-1].start()
        self.probing = (stop, threads, seen, now_ms())

    def probe_stop(self):
        if not self.probing:
            return None
        stop, threads, seen, started = self.probing
        stop.set()
        for thread in threads:
            thread.join(30)
        self.probing = None
        return {"from_ms": started, "to_ms": now_ms(), "targets": seen}

    # ── the listener ──
    def start(self):
        """Listen (again). Nothing is forgotten by `stop`."""
        with self.cv:
            if self.listener:
                return
            host, port = self.listen.rsplit(":", 1)
            listener = socket.create_server((host, int(port)), backlog=256)
            self.listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def stop(self):
        """A stopped website: connections are refused, open ones are closed."""
        with self.cv:
            listener, self.listener = self.listener, None
            open_now = list(self.open)
            self.cv.notify_all()
        if listener:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            listener.close()
        for raw in open_now:
            try:
                raw.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self, listener):
        while self.listener is listener:
            try:
                ready, _, _ = select.select([listener], [], [], 0.2)
                if not ready:
                    continue
                raw, peer = listener.accept()
            except (OSError, ValueError):
                continue
            threading.Thread(target=self._connection, args=(raw, peer[0]), daemon=True).start()

    def _context(self):
        stem = {"good": "server", "wrong_host": "wrong", "untrusted": "untrusted"}[self.cert_name]
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(os.path.join(self.certs, stem + ".crt"), os.path.join(self.certs, stem + ".key"))
        context.set_alpn_protocols(["http/1.1"])
        return context

    def _log(self, entry):
        with self.cv:
            self.log_file.write(json.dumps(entry) + "\n")
            self.log_file.flush()

    def _take_armed(self, label, kinds, call):
        with self.cv:
            for item in self.armed:
                kind, only, count, value = item
                if kind in kinds and count > 0 and (only is None or only == label):
                    item[2] -= 1
                    if item[2] <= 0:
                        self.armed.remove(item)
                    hit = {"kind": kind, "value": value, "seq": call["seq"], "link": label, "t": now_ms(),
                           "answers": [a.get("id") for a in call.get("answers", [])]}
                    self.hits.append(hit)
                    call["fault"].append(kind)
                    return kind, value, hit
        return None, None, None

    def _connection(self, raw, peer):
        with self.cv:
            self.seq += 1
            seq = self.seq
            self.open.add(raw)
        call = {"seq": seq, "t": now_ms(), "mono_ms": mono_ms(), "peer": peer, "kind": "unreadable", "link": None,
                "fault": [], "sent": None}
        with self.cv:
            self.current[seq] = call
        conn = None
        cert = self.cert_name
        try:
            raw.settimeout(60)
            conn = self._context().wrap_socket(raw, server_side=True)
            self._serve(conn, call)
        except Fault:
            pass
        except (ssl.SSLError, OSError, ValueError) as error:
            call["error"] = f"{type(error).__name__}: {error}"
            if conn is None:
                call["kind"], call["cert"] = "tls_failed", cert
        except Exception as error:  # a fault of the website itself: show it
            call["error"] = f"website bug: {type(error).__name__}: {error}"
            self.violations.append(call["error"])
        finally:
            for sock in (conn, raw):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            with self.cv:
                self.open.discard(raw)
                label = call.pop("_counted", None)
                if label:
                    self.links[label].inflight -= 1
                call["end_t"] = now_ms()
                del self.current[seq]
                self._log(call)

    def _serve(self, conn, call):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(65536)
            if not chunk or len(head) > 1 << 16:
                call["error"] = "the connection ended before the request head"
                return
            head += chunk
        head, body = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        method, path = lines[0].split(" ")[:2]
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0"))
        while len(body) < length:
            chunk = conn.recv(1 << 16)
            if not chunk:
                call["error"] = "the connection ended in the body"
                return
            body += chunk
        call.update(method=method, path=path, user_agent=headers.get("user-agent"),
                    daemon_version=headers.get("x-nca-daemon-version"),
                    content_type=headers.get("content-type"), header_names=sorted(headers), bytes_in=len(body))
        if method != "POST" or path != self.path:
            call["kind"] = "other_route"
            return self._reply(conn, call, 404, b"{}")
        try:
            data = json.loads(body)
            assert isinstance(data, dict)
        except (ValueError, AssertionError):
            call["kind"] = "not_json"
            return self._reply(conn, call, 400, b"{}")

        key = None
        authorization = headers.get("authorization")
        if authorization is not None:
            scheme, _, key = authorization.partition(" ")
            call["key_sha256"], call["key_len"] = sha(key), len(key)
            if scheme != "Bearer" or not KEY_FORMAT.fullmatch(key):
                self.violations.append(f"call {call['seq']}: Authorization is not `Bearer <43 base64url>`")
        code = data.get("code")
        check = data.get("check") is True
        call["kind"] = "check" if check else "link"
        call["has_code"] = code is not None
        call["fields"] = sorted(data)
        for name in ("cluster_id", "version", "wait", "running"):
            if name in data:
                call[name] = data[name]
        answers = data.get("answers") or []
        call["answers"] = [self._answer_log(a) for a in answers]

        with self.cv:
            by_code = next((l for l in self.links.values() if code is not None and l.code == code), None)
            by_key = next((l for l in self.links.values() if key and l.key == key), None)
            link = by_code if check or by_key is None else by_key
            if link:
                call["link"] = link.label
                link.calls += 1
                link.checks += check
                link.inflight += 1
                call["_counted"] = link.label
                call["concurrent"] = link.inflight
                link.last_call = call["t"]
                # Not by a check, and not by another caller's key: `cluster.sh caller` names a machine.
                if not check and key and link.key in (None, key):
                    link.last_peer = call["peer"]
            # Whether any token or code of the website appears anywhere in the call but the code field.
            rest = json.dumps({k: v for k, v in data.items() if k != "code"}) + json.dumps(headers)
            call["mentions_token"] = any(l.token in rest or l.token in body.decode("utf-8", "replace")
                                         for l in self.links.values())
            call["mentions_code_elsewhere"] = any(l.code in rest for l in self.links.values())
        label = link.label if link else None
        switches = self.switches(label)

        # Faults that come before the call is taken.
        _, value, _ = self._take_armed(label, {"status"}, call)
        if value is not None:
            return self._reply(conn, call, int(value), b'{"error":"armed"}')
        if self._take_armed(label, {"close"}, call)[0]:
            raise Fault()
        if switches["close"]:
            call["fault"].append("close")
            raise Fault()
        if answers and self._take_armed(label, {"drop_answers"}, call)[0]:
            raise Fault()
        if answers and self._take_armed(label, {"too_large"}, call)[0]:
            return self._reply(conn, call, 413, b'{"error":"too large"}')
        if switches["max_call_bytes"] is not None and len(body) > switches["max_call_bytes"]:
            call["fault"].append("max_call_bytes")
            return self._reply(conn, call, 413, b'{"error":"too large"}')
        if switches["status"] is not None:
            call["fault"].append("status")
            return self._reply(conn, call, int(switches["status"]), b'{"error":"switch"}')

        # Who is calling.
        refused = None
        with self.cv:
            if check:
                if key is not None:
                    self.violations.append(f"call {call['seq']}: a check call carries a key")
                if link is None:
                    refused = "unknown code"
                elif link.revoked or switches["refuse_code"]:
                    refused = "refused code"
                elif link.key is not None:
                    refused = "used code"
            elif key is None:
                refused = "no key"
            elif switches["refuse_key"]:
                refused = "refused key"
            elif by_key is not None:
                if by_key.revoked:
                    refused = "revoked key"
                elif code is not None and code != by_key.code:
                    refused = "a code of another link"
            elif link is None:
                refused = "unknown key and no known code"
            elif link.key is not None:
                refused = "used code with another key"
            elif link.revoked or switches["refuse_code"]:
                refused = "refused code"
            else:
                link.key = key
                call["bound"] = True
                write_secret(os.path.join(self.dir, "secrets", link.label + ".key"), key)
        if refused:
            call["refused"] = refused
            return self._reply(conn, call, 401, b'{"error":"refused"}')

        if check:
            self._sleep(switches["check_delay_ms"])
            return self._respond(conn, call, label, [], switches)

        if answers:
            lose = self._take_armed(label, {"lose_ack"}, call)[0]
            self._record(link, answers, call)
            if lose:
                raise Fault()

        running = set(data.get("running") or [])
        wait = data.get("wait", 0)
        began = time.monotonic()
        with self.cv:
            while True:
                switches = self.switches(label)
                due = self._due(link, running, switches, call["mono_ms"])
                if due or switches["mode"] != "hold" or not wait:
                    break
                if self._repeat_waits(link):
                    break
                left = began + min(wait, switches["hold_max_ms"]) / 1000 - time.monotonic()
                if left <= 0 or link.revoked:
                    break
                self.cv.wait(min(0.25, left))
                if self.listener is None:   # stopped: a held call gets no answer
                    raise Fault()
                if self._gone(conn):
                    call["client_gone"] = True
                    call["held_ms"] = round((time.monotonic() - began) * 1000, 1)
                    raise Fault()
                changed = self.switches(label)
                if changed["close"]:
                    call["fault"].append("close")
                    raise Fault()
                if changed["status"] is not None or changed["refuse_key"]:
                    break
        call["held_ms"] = round((time.monotonic() - began) * 1000, 1)
        if link.revoked or switches["refuse_key"] or self.switches(label)["refuse_key"]:
            call["refused"] = "refused while held"
            return self._reply(conn, call, 401, b'{"error":"refused"}')
        status = self.switches(label)["status"]
        if status is not None:
            call["fault"].append("status")
            return self._reply(conn, call, int(status), b'{"error":"switch"}')
        self._respond(conn, call, label, due, switches)
        # Only now: an answer that was dropped, cut, no JSON or over the cluster's 8 MiB is none to
        # the cluster, which brings the code again.
        if not call["sent"].get("cut") and switches["garbage"] is None and call["sent"]["bytes"] <= 8 << 20:
            with self.cv:
                if link.first_ok_ms is None:
                    link.first_ok_ms = call["t"]

    def _due(self, link, running, switches, arrived):
        """The unanswered requests that are not running, and those `again` asked for. `arrived` is the
        call's. A repeat of an answered request goes only to a call that came SETTLED_MS after the
        answer: the cluster drops one in a call it made before it had the 200 (two calls that
        crossed), and nobody would see the repeat."""
        due = []
        for rid in link.order:
            entry = self.requests[rid]
            answer = entry["answer"]
            if answer is None:
                if entry["again"] > 0 or switches["give_running"] or rid not in running:
                    due.append(entry)
            elif entry["again"] > 0 and arrived >= answer["mono"] + SETTLED_MS:
                due.append(entry)
        return due

    def _repeat_waits(self, link):
        """Whether a held call is to end, so that the next one can bring a repeat."""
        now = mono_ms()
        return any(e["again"] > 0 and e["answer"] is not None and now >= e["answer"]["mono"] + SETTLED_MS
                   for e in (self.requests[rid] for rid in link.order))

    def _respond(self, conn, call, label, due, switches):
        stall = switches["stall_ms"]
        _, value, _ = self._take_armed(label, {"stall"}, call)
        stall += int(value or 0)
        if stall:
            call["stalled_ms"] = stall
            self._sleep(stall, conn, call)
        answer = {}
        if switches["name"] is not None:
            answer["name"] = switches["name"]
        answer["now"] = now_ms() + switches["clock_offset_ms"]
        answer["requests"] = [
            {"id": e["id"], "before": e["before"], "method": e["method"], "path": e["path"],
             "headers": e["headers"], **({} if e["body"] is None else {"body": e["body"]})}
            for e in due]
        answer.update(switches["extra"] or {})
        if switches["pad_bytes"]:
            answer["padding"] = "x" * int(switches["pad_bytes"])
            call["fault"].append("pad_bytes")
        payload = json.dumps(answer).encode()
        if switches["garbage"] is not None:
            payload = str(switches["garbage"]).encode()
            call["fault"].append("garbage")
        cut = None
        if due:
            cut = self._take_armed(label, {"drop_requests", "half_response"}, call)[0]
        if cut == "drop_requests":
            call["sent"] = {"status": None, "requests": [e["id"] for e in due], "lost": True}
            raise Fault()
        if switches["transit_ms"]:      # `now` is written: the answer is this long on its way
            call["transit_ms"] = switches["transit_ms"]
            self._sleep(switches["transit_ms"], conn, call)
        with self.cv:
            sent_mono = mono_ms()
            for entry in due:
                entry["given"].append(sent_mono)
                entry["again"] = max(0, entry["again"] - 1)
        sent = {"status": 200, "requests": [e["id"] for e in due], "now": answer["now"],
                "before": [e["before"] for e in due], "bytes": len(payload), "t": now_ms()}
        if switches["extra"]:
            sent["extra"] = switches["extra"]
        if switches["name"] is not None:
            sent["name"] = switches["name"]
        self._reply(conn, call, 200, payload, sent, half=cut == "half_response")

    def _reply(self, conn, call, status, payload, sent=None, half=False):
        head = (f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
                + ("Location: /elsewhere\r\n" if 300 <= status < 400 else "") + "Connection: close\r\n\r\n").encode()
        call["sent"] = sent or {"status": status, "t": now_ms()}
        if half:
            conn.sendall(head + payload[: len(payload) // 2])
            call["sent"]["cut"] = True
            return
        conn.sendall(head + payload)

    def _sleep(self, ms, conn=None, call=None):
        end = time.monotonic() + ms / 1000
        while time.monotonic() < end:
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))
            if self.listener is None:
                raise Fault()
            if conn is not None and self._gone(conn):
                call["client_gone"] = True
                raise Fault()

    def _gone(self, conn):
        """Whether the cluster closed this connection (it sends nothing after its request)."""
        try:
            conn.settimeout(0.0)
            return conn.recv(1) == b""
        except (ssl.SSLWantReadError, BlockingIOError):
            return False
        except (OSError, ssl.SSLError):
            return True
        finally:
            try:
                conn.settimeout(60)
            except OSError:
                pass

    def _answer_log(self, answer):
        body = answer.get("body")
        text = body if isinstance(body, str) else json.dumps(body)
        entry = {"id": answer.get("id"), "status": answer.get("status"), "headers": scrub(answer.get("headers")),
                 "body": scrub(text[:LOG_BODY]) if text else text, "body_len": len(text or ""),
                 "body_sha256": sha(text or "")}
        if not isinstance(body, str):
            entry["body_not_text"] = True
        return entry

    def _record(self, link, answers, call):
        fed = None
        with self.cv:
            arrived = mono_ms()
            for answer in answers:
                entry = self.requests.get(answer.get("id"))
                if entry is None or entry["label"] != link.label:
                    self.violations.append(f"call {call['seq']}: an answer to an id this link was not given: "
                                           f"{answer.get('id')}")
                    continue
                new = {"status": answer.get("status"), "headers": answer.get("headers"), "body": answer.get("body")}
                if entry["answer"] is None:
                    entry["answer"] = dict(new, t=now_ms(), mono=arrived, count=1, differs=False)
                    if link.feed and link.feed["current"] == entry["id"]:
                        fed = link.feed
                else:
                    entry["answer"]["count"] += 1
                    if any(entry["answer"][k] != new[k] for k in ("status", "body")):
                        entry["answer"]["differs"] = True
            self.cv.notify_all()
        if fed:
            if fed["pause_ms"]:
                threading.Timer(fed["pause_ms"] / 1000, self._feed_next, (link.label,)).start()
            else:
                self._feed_next(link.label)


OPS = {"token", "switches", "set", "reset", "arm", "disarm", "cert", "revoke", "queue", "queue_many", "again",
       "withdraw", "result", "wait", "results", "feed", "feed_stop", "state", "calls", "mark", "probe_start",
       "probe_stop", "start", "stop"}


def serve_control(site, address):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                data = json.loads(self.rfile.read(int(self.headers["content-length"])))
                op = data.pop("op")
                if op not in OPS:
                    raise ValueError(f"unknown op {op}; known: {sorted(OPS)}")
                status, out = 200, {"ok": getattr(site, op)(**data)}
            except Exception as error:
                status, out = 400, {"error": f"{type(error).__name__}: {error}"}
            payload = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    host, port = address.rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), Control)
    server.daemon_threads = True
    server.serve_forever()


class Website:
    """The control API of a running website. Every `Site` operation is a method here."""

    def __init__(self, control):
        self.control = control
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    def _call(self, op, _timeout=60, **args):
        data = json.dumps(dict(args, op=op)).encode()
        request = urllib.request.Request(self.control, data=data, headers={"content-type": "application/json"})
        try:
            with self._open(request, timeout=_timeout) as response:
                return json.load(response)["ok"]
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"website {op}: {json.load(error).get('error')}") from None

    def __getattr__(self, op):
        if op not in OPS:
            raise AttributeError(op)
        names = {"token": ("label", "scope", "workloads"), "set": ("label",), "arm": ("kind", "count", "value"),
                 "cert": ("which",), "revoke": ("label", "on"), "queue": ("label", "method", "path", "body"),
                 "queue_many": ("label", "items"), "again": ("id",), "withdraw": ("id",), "result": ("id",),
                 "feed": ("label", "templates"), "feed_stop": ("label",), "probe_start": ("targets",),
                 "results": ("label",), "switches": ("label",)}.get(op, ())

        def method(*args, **kwargs):
            kwargs.update(zip(names, args))
            return self._call(op, **kwargs)

        return method

    def wait(self, id, timeout=60):
        return self._call("wait", _timeout=timeout + 30, id=id, timeout=timeout)

    def request(self, label, method, path, body=None, headers=None, left_ms=300000, timeout=60):
        """Queue one request and wait for the cluster's answer: status, headers, body, latency_ms."""
        return self.wait(self.queue(label, method, path, body=body, headers=headers, left_ms=left_ms), timeout)


def cluster_call(url, body, key=None, connect=None, cafile=None, timeout=45):
    """One call as a cluster makes it, for the self-test and for "the same token with another key".
    `connect` is (address, port) when the host name of `url` does not resolve here. Returns
    (status, body bytes); raises OSError or ssl.SSLError when no answer arrives."""
    import http.client
    rest = url.split("://", 1)[1]
    authority, _, path = rest.partition("/")
    host, _, port = authority.partition(":")
    port = int(port or 443)
    context = ssl.create_default_context(cafile=cafile)
    raw = socket.create_connection(connect or (host, port), timeout=timeout)
    with context.wrap_socket(raw, server_hostname=host) as conn:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        head = f"POST /{path} HTTP/1.1\r\nHost: {authority}\r\nContent-Type: application/json\r\n" \
               f"User-Agent: selftest\r\nContent-Length: {len(payload)}\r\n"
        if key:
            head += f"Authorization: Bearer {key}\r\n"
        conn.sendall(head.encode() + b"\r\n" + payload)
        response = http.client.HTTPResponse(conn)
        response.begin()
        return response.status, response.read()


def make_pki(directory, names, ips):
    """ca.crt; server (the website's hosts), wrong (another host, same CA), untrusted (right hosts,
    another CA)."""
    os.makedirs(directory, exist_ok=True)

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)

    def authority(stem, common):
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout",
                stem + ".key", "-out", stem + ".crt", "-days", "30", "-subj", "/CN=" + common,
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")

    def leaf(stem, ca, san):
        with open(os.path.join(directory, stem + ".ext"), "w") as ext:
            ext.write(f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
                      "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                      "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout",
                stem + ".key", "-out", stem + ".csr", "-subj", "/CN=" + stem)
        openssl("x509", "-req", "-in", stem + ".csr", "-CA", ca + ".crt", "-CAkey", ca + ".key", "-CAcreateserial",
                "-out", stem + ".crt", "-days", "30", "-extfile", stem + ".ext")

    san = ",".join([f"DNS:{n}" for n in names] + [f"IP:{i}" for i in ips])
    authority("ca", "nca-fixture-ca")
    authority("other-ca", "nca-fixture-other-ca")
    leaf("server", "ca", san)
    leaf("wrong", "ca", "DNS:wrong-host.test")
    leaf("untrusted", "other-ca", san)


def parse(value):
    try:
        return json.loads(value)
    except ValueError:
        return value


def main(argv):
    if argv[:1] == ["ctl"]:
        control, op, *pairs = argv[1:]
        args = {k: parse(v) for k, v in (p.split("=", 1) for p in pairs)}
        print(json.dumps(Website(control)._call(op, _timeout=int(args.get("timeout", 60)) + 30, **args), indent=1))
        return 0
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--state", required=True)
    serve.add_argument("--certs", required=True)
    serve.add_argument("--url", required=True)
    serve.add_argument("--listen", default="0.0.0.0:443")
    serve.add_argument("--control", default="0.0.0.0:8080")
    serve.add_argument("--mode", choices=["at_once", "hold"], default="at_once")
    serve.add_argument("--name", default="acme-prod")
    pki = sub.add_parser("pki")
    pki.add_argument("dir")
    pki.add_argument("--name", action="append")
    pki.add_argument("--ip", action="append")
    args = parser.parse_args(argv)
    if args.command == "pki":
        make_pki(args.dir, args.name or ["platform.test", "localhost"], args.ip or ["127.0.0.1"])
        return 0
    site = Site(args.state, args.certs, args.url, args.listen, args.mode, args.name)
    site.start()
    print(json.dumps({"listening": args.listen, "control": args.control, "url": args.url, "mode": args.mode}),
          flush=True)
    serve_control(site, args.control)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
