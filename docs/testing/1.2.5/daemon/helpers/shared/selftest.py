#!/usr/bin/env python3
"""Plays the cluster's part of plans/1.2.5 section 3 against the test website and uses every switch
and fault once. It tests the fixture, not the product: `ok` says the website did what the README says.

  python3 -I selftest.py                                   its own website on loopback (needs openssl)
  python3 -I selftest.py --control http://198.18.249.10:8080 --connect 198.18.249.10:443 --ca $WORK/pki/ca.crt
                                                           a running website (it is reset at the end)

Exit 0 when every line is `ok`.
"""
import argparse
import base64
import http.client
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from website import Website, cluster_call, make_pki, now_ms, sha  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append(bool(condition))
    print(("ok  " if condition else "BAD ") + name + ("" if condition else f": {detail}"), flush=True)


def outcome(function):
    """("answer", status, body) or ("error", type name)."""
    try:
        status, body = function()
        return ("answer", status, body)
    except (OSError, ssl.SSLError, http.client.HTTPException) as error:
        return ("error", type(error).__name__, str(error))


class FakeCluster:
    def __init__(self, web, label, url, connect, cafile, scope="admin", workloads=None):
        self.web, self.label, self.connect, self.cafile, self.url = web, label, connect, cafile, url
        self.token = web.token(label, scope=scope, workloads=workloads)
        raw = self.token[len("ncal_"):]
        self.fields = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        self.code = self.fields["code"]
        self.key = secrets.token_urlsafe(32)

    def post(self, body, key=None, timeout=45):
        return cluster_call(self.fields["url"], body, key=key, connect=self.connect, cafile=self.cafile,
                            timeout=timeout)

    def checking(self):
        return outcome(lambda: self.post({"check": True, "code": self.code}))

    def call(self, running=(), answers=(), wait=0, code=False, key=None, timeout=45):
        body = {"cluster_id": "3f0c7a52-0000-0000-0000-000000000000", "version": "1.2.5", "wait": wait,
                "running": list(running), "answers": list(answers)}
        if code:
            body = dict(code=self.code, **body)
        got = outcome(lambda: self.post(body, key=key or self.key, timeout=timeout))
        if got[0] == "answer" and got[1] == 200:
            try:
                return ("answer", 200, json.loads(got[2]))
            except ValueError:
                return got
        return got

    def requests(self, **kwargs):
        got = self.call(**kwargs)
        assert got[0] == "answer" and got[1] == 200, got[:2]
        return got[2]["requests"]


def answer(rid, status=200, body=None):
    return {"id": rid, "status": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body if body is not None else {"items": []})}


def ids(requests):
    return [r["id"] for r in requests]


def timed(function):
    start = time.monotonic()
    value = function()
    return value, time.monotonic() - start


def run(web, url, connect, cafile, local_dir):
    suffix = secrets.token_hex(3)
    web.reset()
    web.set(mode="at_once")
    first = web.mark()
    c = FakeCluster(web, "s1-" + suffix, url, connect, cafile)

    # the token, the check call, binding the code to a key
    check("token carries url, code, scope", sorted(c.fields) == ["code", "scope", "url"] and c.fields["url"] == url)
    d = FakeCluster(web, "s2-" + suffix, url, connect, cafile, scope="deploy", workloads=["app/web"])
    check("deploy token carries workloads", d.fields.get("workloads") == ["app/web"])
    got = c.checking()
    body = json.loads(got[2]) if got[:2] == ("answer", 200) else {}
    check("check call: 200 with name, now, no requests",
          body.get("name") == "acme-prod" and abs(body.get("now", 0) - now_ms()) < 5000 and body.get("requests") == [],
          got)
    check("check call again: 200 (uses up nothing)", c.checking()[:2] == ("answer", 200))
    web.set(refuse_code=True)
    check("refuse_code: check 401", c.checking()[:2] == ("answer", 401))
    check("refuse_code: first key call 401", c.call(code=True)[:2] == ("answer", 401))
    web.set(refuse_code=False)
    check("key without a code before binding: 401", c.call()[:2] == ("answer", 401))
    got = c.call(code=True)
    check("first call with code and key: 200, code bound", got[:2] == ("answer", 200)
          and web.state()["links"][c.label]["key_sha256"] == sha(c.key), got)
    check("check of a used code: 401", c.checking()[:2] == ("answer", 401))
    check("the same code with another key: 401",
          c.call(code=True, key=secrets.token_urlsafe(32))[:2] == ("answer", 401))
    check("an unknown key: 401", c.call(key=secrets.token_urlsafe(32))[:2] == ("answer", 401))
    check("the bound key without the code: 200", c.call()[:2] == ("answer", 200))
    check("the bound key with its code again: 200 (lost answer)", c.call(code=True)[:2] == ("answer", 200))

    # requests, running, answers
    rid = web.queue(c.label, "GET", "/v3/apps", headers={"x-test": "1"}, left_ms=60000)
    got = c.requests()
    now = now_ms()
    one = got[0] if got else {}
    check("a queued request is given with id, before, method, path, headers",
          ids(got) == [rid] and one["method"] == "GET" and one["path"] == "/v3/apps" and one["headers"] == {"x-test": "1"}
          and "body" not in one and 55000 < one["before"] - now <= 60000, got)
    check("listed in running: not given", c.requests(running=[rid]) == [])
    again = c.requests()
    check("not running and unanswered: given again, same before", ids(again) == [rid]
          and again[0]["before"] == one["before"], again)
    check("answered: not given again", c.requests(answers=[answer(rid)]) == [])
    result = web.result(rid)
    check("result: status, body, latency, given", result["answered"] and result["status"] == 200
          and json.loads(result["body"]) == {"items": []} and result["latency_ms"] >= 0 and result["given"] == 2
          and result["count"] == 1, result)
    c.requests(answers=[answer(rid)])
    check("repeated answer counted, not differing", web.result(rid)["count"] == 2 and not web.result(rid)["differs"])
    c.requests(answers=[answer(rid, 409)])
    check("a different repeated answer is marked", web.result(rid)["differs"] and web.result(rid)["status"] == 200)
    web.again(rid)
    check("again: not to a call right after the answer", c.requests() == [])
    time.sleep(0.6)
    check("again: an answered request is given once more", ids(c.requests()) == [rid] and c.requests() == [])
    batch = web.queue_many(c.label, [{"method": "POST", "path": "/v3/deploy", "body": {"resources": []}},
                                     {"method": "GET", "path": "/v3/info"},
                                     {"method": "GET", "path": "/v3/machines"}])
    got = c.requests()
    check("queue_many: one answer carries all, in order, body as JSON",
          ids(got) == batch and got[0]["body"] == {"resources": []}, got)
    web.set(give_running=True)
    check("give_running: given although listed in running", ids(c.requests(running=batch)) == batch)
    web.set(give_running=False)
    got = c.requests(answers=[answer(i) for i in batch])
    check("three answers in one call", got == [] and all(web.result(i)["answered"] for i in batch))
    past = web.queue(c.label, "POST", "/v3/deploy", {"resources": []}, left_ms=-1000)
    got = c.call()[2]
    check("a request whose before has passed is still given",
          ids(got["requests"]) == [past] and got["requests"][0]["before"] < got["now"], got)
    c.requests(answers=[answer(past, 503)])
    web.set(clock_offset_ms=3600000)
    skew = web.queue(c.label, "GET", "/v3/info", left_ms=30000)
    got = c.call()[2]
    check("clock_offset_ms: now and before an hour ahead",
          abs(got["now"] - now_ms() - 3600000) < 5000 and 25000 < got["requests"][0]["before"] - got["now"] <= 30000, got)
    c.requests(answers=[answer(skew)])
    web.set(clock_offset_ms=0)
    web.set(extra={"scope": "admin"}, name="other-name")
    got = c.call()[2]
    check("extra and name appear in the answer", got.get("scope") == "admin" and got.get("name") == "other-name", got)
    web.set(extra=None, name=None)
    check("name None: no name field", "name" not in c.call()[2])
    web.set(name="acme-prod")

    # the two kinds of website
    got, seconds = timed(lambda: c.requests(wait=30000))
    check("at_once: wait is ignored", got == [] and seconds < 1, seconds)
    web.set(mode="hold")
    got, seconds = timed(lambda: c.requests(wait=2000))
    check("hold: nothing to give, held for wait", got == [] and 1.9 < seconds < 3, seconds)
    got, seconds = timed(lambda: c.requests(wait=0))
    check("hold: wait 0 answers at once", seconds < 1, seconds)
    late = []
    threading.Timer(0.5, lambda: late.append(web.queue(c.label, "GET", "/v3/info"))).start()
    got, seconds = timed(lambda: c.requests(wait=30000))
    check("hold: a queued request ends the hold", late and ids(got) == late and 0.4 < seconds < 1.5, (got, seconds))
    held = []
    thread = threading.Thread(target=lambda: held.append(c.call(wait=3000, running=late)))
    thread.start()
    time.sleep(0.5)
    mark = web.mark()["seq"]
    c.requests(answers=[answer(late[0])])
    check("two calls at once are counted", web.calls(since=mark)[-1].get("concurrent") == 2, web.calls(since=mark))
    thread.join(10)
    for change, status in (({"status": 500}, 500), ({"refuse_key": True}, 401)):
        held = []
        thread = threading.Thread(target=lambda: held.append(c.call(wait=30000)))
        thread.start()
        time.sleep(0.5)
        web.set(**change)
        thread.join(5)
        check(f"a held call gets the {status} switched on while it waits", held and held[0][:2] == ("answer", status),
              held)
        web.set(status=None, refuse_key=False)
    web.set(hold_max_ms=1000)
    got, seconds = timed(lambda: c.requests(wait=30000))
    check("hold_max_ms caps the hold", 0.9 < seconds < 2, seconds)
    web.set(hold_max_ms=30000)
    mark = web.mark()["seq"]
    got = c.call(wait=30000, timeout=1)
    time.sleep(1.5)
    entry = [e for e in web.calls(since=mark) if e.get("held_ms") is not None]
    check("the cluster drops a held call: logged as client_gone", got[0] == "error" and entry
          and entry[-1].get("client_gone"), (got, entry))
    web.set(give_running=False)
    r = web.queue(c.label, "GET", "/v3/info")
    c.requests()
    held = []
    mark = web.mark()["seq"]
    thread = threading.Thread(target=lambda: held.append(c.call(wait=30000, running=[r])))
    thread.start()
    time.sleep(0.3)
    now = web.calls(since=mark)
    check("calls() shows a call that is still held", len(now) == 1 and now[0].get("open") and now[0].get("wait") == 30000
          and "end_t" not in now[0], now)
    c.requests(answers=[answer(r)])
    web.again(r)
    _, seconds = timed(lambda: thread.join(5))
    check("again: a held call ends for it, without it", held and held[0][2]["requests"] == [] and 0.2 < seconds < 2,
          (held, seconds))
    check("again: the next call brings it", ids(c.requests(wait=30000)) == [r])
    done = web.calls(since=mark)
    check("an ended call has end_t and is not open", all("end_t" in e and "open" not in e for e in done), done)
    held = []
    thread = threading.Thread(target=lambda: held.append(c.call(wait=30000)))
    thread.start()
    time.sleep(0.5)
    web.set(close=True)
    thread.join(5)
    check("close ends a held call without an answer", held and held[0][0] == "error", held)
    web.set(close=False)
    web.set(mode="at_once")

    # feed
    web.feed(c.label, [{"method": "GET", "path": "/v3/apps"}, {"method": "GET", "path": "/v3/info"}])
    got = c.requests()
    for _ in range(3):
        previous = got
        got = c.requests(answers=[answer(previous[0]["id"])])
    fed = web.feed_stop(c.label)
    check("feed: the next one goes out in the answer to the answer, cycling",
          len(fed) == 4 and got[0]["path"] == "/v3/info" and previous[0]["path"] == "/v3/apps", (fed, got))
    check("feed_stop: nothing new after it", c.requests(answers=[answer(got[0]["id"])]) == [])

    # switches that fail calls
    for status in (500, 401, 413, 302):
        web.set(status=status)
        check(f"status={status}: every call", c.call()[:2] == ("answer", status)
              and c.checking()[:2] == ("answer", status))
    web.set(status=None)
    check("status off", c.call()[:2] == ("answer", 200))
    big = web.queue(c.label, "GET", "/v3/apps")
    c.requests()
    web.set(max_call_bytes=5000)
    got = c.call(answers=[answer(big, body={"x": "y" * 20000})])
    check("max_call_bytes: a large call is 413, not recorded", got[:2] == ("answer", 413)
          and not web.result(big)["answered"], got[:2])
    got = c.call(answers=[answer(big, 413, {"error": {"message": "ask for less"}})])
    check("max_call_bytes: a small call passes", got[:2] == ("answer", 200) and web.result(big)["status"] == 413)
    web.set(max_call_bytes=None)
    web.set(close=True)
    check("close: no answer", c.call()[0] == "error")
    web.set(close=False)
    web.set(stall_ms=1500)
    got, seconds = timed(lambda: c.call())
    check("stall_ms: answered late", got[:2] == ("answer", 200) and 1.4 < seconds < 3, seconds)
    age = now_ms() - got[2]["now"] if got[:2] == ("answer", 200) else None
    check("stall_ms: `now` is written after the wait", age is not None and age < 1000, age)
    got, seconds = timed(lambda: c.call(timeout=0.5))
    check("stall_ms past the caller's limit: no answer", got[0] == "error", got)
    web.set(stall_ms=0)
    slow = web.queue(c.label, "GET", "/v3/apps")
    web.set(transit_ms=1500)
    got, seconds = timed(lambda: c.call())
    age = now_ms() - got[2]["now"] if got[:2] == ("answer", 200) else None
    check("transit_ms: `now` is written first, the answer arrives that much later",
          age is not None and age >= 1400 and seconds > 1.4 and ids(got[2]["requests"]) == [slow]
          and web.result(slow)["given"] == 1, (seconds, age, got[:2]))
    gone = web.queue(c.label, "GET", "/v3/apps")
    web.set(transit_ms=3000)
    got = c.call(running=[slow], timeout=1)
    time.sleep(1.5)
    entry = web.calls(last=1)[-1]
    check("transit_ms past the caller's limit: no answer, the request does not count as given",
          got[0] == "error" and entry.get("client_gone") and entry.get("transit_ms") == 3000
          and web.result(gone)["given"] == 0, (got[:2], entry, web.result(gone)))
    web.set(transit_ms=0)
    check("transit_ms off: given at once", ids(c.requests(running=[slow])) == [gone])
    c.requests(answers=[answer(slow), answer(gone)])
    web.set(check_delay_ms=1200)
    fresh = FakeCluster(web, "s3-" + suffix, url, connect, cafile)
    got, seconds = timed(fresh.checking)
    other, quick = timed(lambda: c.call())
    check("check_delay_ms: only check calls are late", got[:2] == ("answer", 200) and seconds > 1.1 and quick < 1,
          (seconds, quick))
    web.set(check_delay_ms=0)
    web.set(pad_bytes=9 * 1024 * 1024)
    got = c.call()
    check("pad_bytes: an answer over 8 MiB", got[:2] == ("answer", 200) and len(got[2].get("padding", "")) == 9 << 20)
    web.set(pad_bytes=0)
    web.set(garbage="<html>no</html>")
    got = c.call()
    check("garbage: 200 that is no JSON", got[:2] == ("answer", 200) and got[2] == b"<html>no</html>", got)
    web.set(garbage=None)
    web.set(refuse_key=True)
    check("refuse_key: key calls 401, check calls not", c.call()[:2] == ("answer", 401)
          and fresh.checking()[:2] == ("answer", 200))
    web.set(refuse_key=False)
    web.revoke(c.label)
    check("revoke: this link 401, another not", c.call()[:2] == ("answer", 401)
          and fresh.call(code=True)[:2] == ("answer", 200))
    web.revoke(c.label, False)
    web.set(c.label, status=500)
    check("a switch for one link only", c.call()[:2] == ("answer", 500) and fresh.call()[:2] == ("answer", 200))
    web.set(c.label, status=None)

    # armed faults
    r = web.queue(c.label, "GET", "/v3/apps")
    web.arm("drop_requests")
    got = c.call()
    check("drop_requests: closed without the requests, then given", got[0] == "error" and ids(c.requests()) == [r], got)
    web.arm("half_response")
    got = c.call()
    check("half_response: the answer is cut", got[0] == "error" and got[1] == "IncompleteRead", got)
    web.arm("drop_answers")
    check("drop_answers: no 200, not recorded", c.call(answers=[answer(r)])[0] == "error"
          and not web.result(r)["answered"])
    web.arm("lose_ack")
    check("lose_ack: no 200, recorded", c.call(answers=[answer(r)])[0] == "error" and web.result(r)["answered"])
    c.requests(answers=[answer(r)])
    check("lose_ack: the repeat is counted", web.result(r)["count"] == 2)
    web.arm("status", value=413)
    check("arm status: once", c.call()[:2] == ("answer", 413) and c.call()[:2] == ("answer", 200))
    web.arm("close", count=2)
    check("arm close: count calls", [c.call()[0] for _ in range(3)] == ["error", "error", "answer"])
    web.arm("stall", value=1200)
    got, seconds = timed(lambda: c.call())
    check("arm stall: once", seconds > 1.1 and timed(lambda: c.call())[1] < 1, seconds)
    check("every armed fault is listed in hits", [h["kind"] for h in web.state()["hits"]][-8:] ==
          ["drop_requests", "half_response", "drop_answers", "lose_ack", "status", "close", "close", "stall"],
          web.state()["hits"])
    web.arm("close")
    check("disarm", len(web.disarm()) == 1 and c.call()[:2] == ("answer", 200))
    late = web.queue(c.label, "GET", "/v3/apps")
    c.requests()
    web.arm("too_large")
    empty = c.call(running=[late])
    got = c.call(answers=[answer(late)])
    check("too_large: only a call with answers, 413, not recorded", empty[:2] == ("answer", 200)
          and got[:2] == ("answer", 413) and not web.result(late)["answered"]
          and web.state()["hits"][-1]["answers"] == [late], (empty[:2], got[:2]))
    c.requests(answers=[answer(late)])

    # what a call sets for the link
    e = FakeCluster(web, "s4-" + suffix, url, connect, cafile)
    e.checking()
    e.call(code=False)
    check("a check call and a refused call set no last_peer", web.state()["links"][e.label]["last_peer"] is None)
    web.queue(e.label, "GET", "/v3/apps")
    web.arm("drop_requests", label=e.label)
    e.call(code=True)
    dropped = web.state()["links"][e.label]["first_ok_ms"]
    web.arm("half_response", label=e.label)
    e.call(code=True)
    cut = web.state()["links"][e.label]["first_ok_ms"]
    web.set(e.label, garbage="no")
    e.call(code=True)
    unreadable = web.state()["links"][e.label]["first_ok_ms"]
    web.set(e.label, garbage=None)
    before_ok = now_ms()
    e.call(code=True)
    time.sleep(0.2)
    link = web.state()["links"][e.label]
    check("first_ok_ms: not by a dropped, cut or unreadable answer", dropped is None and cut is None
          and unreadable is None and link["first_ok_ms"] >= before_ok and link["last_peer"], (dropped, cut, unreadable))
    peer = link["last_peer"]
    e.call(key=secrets.token_urlsafe(32), code=True)
    check("another key's call leaves last_peer", web.state()["links"][e.label]["last_peer"] == peer)

    # certificates, stop and start
    mark = web.mark()["seq"]
    web.cert("wrong_host")
    got = c.call()
    check("cert wrong_host: the handshake fails on the name", got[1] == "SSLCertVerificationError"
          and "mismatch" in got[2].lower(), got)
    web.cert("untrusted")
    got = c.call()
    check("cert untrusted: the handshake fails on the issuer", got[1] == "SSLCertVerificationError", got)
    web.cert("good")
    check("cert good again", c.call()[:2] == ("answer", 200))
    time.sleep(0.3)
    check("failed handshakes are logged", [e.get("cert") for e in web.calls(since=mark) if e["kind"] == "tls_failed"]
          == ["wrong_host", "untrusted"], web.calls(since=mark))
    web.stop()
    got = c.call()
    check("stop: connections refused", got[:2] == ("error", "ConnectionRefusedError"), got)
    web.start()
    check("start: listening again, link still bound", c.call()[:2] == ("answer", 200))
    web.set(mode="hold")
    held = []
    thread = threading.Thread(target=lambda: held.append(c.call(wait=30000)))
    thread.start()
    time.sleep(0.5)
    web.stop()
    thread.join(5)
    check("stop ends a held call", held and held[0][0] == "error", held)
    web.start()
    web.set(mode="at_once")

    # the platform host's probe: its own listener answers, a closed port refuses
    web.probe_start(["127.0.0.1:443" if local_dir is None else f"{connect[0]}:{connect[1]}", "127.0.0.1:1"], 0.2)
    time.sleep(1)
    probe = list(web.probe_stop()["targets"].values())
    check("probe: connected and refused counted", probe[0]["connected"] > 0 and probe[1]["refused"] > 0, probe)

    # what is written down
    log = json.dumps(web.calls(since=first["seq"]))
    secret_texts = [c.key, c.code, c.token, d.code, fresh.key, fresh.code]
    check("the log holds no key, code or token", not any(s in log for s in secret_texts))
    r = web.queue(c.label, "POST", "/v3/machines:invite", {"role": "worker"},
                  headers={"Authorization": "Bearer nca_v1.abc.def"})
    c.requests()
    c.requests(answers=[answer(r, body={"value": "ncaj_" + "s" * 40})])
    log = json.dumps(web.calls(since=first["seq"]))
    check("credentials in answers are redacted in the log, whole in the result",
          "ncaj_ssss" not in log and "nca_v1.abc" not in log and "ncaj_ssss" in web.result(r)["body"])
    entries = web.calls(since=first["seq"], label=c.label)
    sample = [e for e in entries if e["kind"] == "link" and e.get("answers")]
    check("a call's entry has arrival, key hash, running, answers, what was sent",
          sample and {"t", "key_sha256", "running", "answers", "sent", "wait", "version", "cluster_id"} <= set(sample[0]),
          sample[:1])
    check("has_code tells which calls carried the code",
          any(e["has_code"] for e in entries) and any(not e["has_code"] for e in entries))
    mark = web.mark()["seq"]
    c.call(running=[c.code])
    c.post({"cluster_id": "x", "note": c.token}, key=c.key)
    leak = web.calls(since=mark)
    check("a code or token outside the code field is noticed",
          leak[0]["mentions_code_elsewhere"] and leak[1]["mentions_token"], leak)
    if local_dir:
        modes = {oct(os.stat(os.path.join(local_dir, "secrets", f)).st_mode & 0o777)
                 for f in os.listdir(os.path.join(local_dir, "secrets"))}
        check("secrets files are 0600", modes == {"0o600"}, modes)
    check("no protocol violation was recorded except the planted header",
          all("Authorization" not in v for v in web.state()["violations"]), web.state()["violations"])
    web.reset()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--control")
    parser.add_argument("--connect", help="address:port of the website's route when --control is given")
    parser.add_argument("--ca")
    args = parser.parse_args()
    server, temp = None, None
    try:
        if args.control:
            web = Website(args.control)
            host, port = args.connect.rsplit(":", 1)
            run(web, web.state()["url"], (host, int(port)), args.ca, None)
        else:
            temp = tempfile.mkdtemp(prefix="nca-selftest-")
            make_pki(temp + "/pki", ["platform.test", "localhost"], ["127.0.0.1"])
            port, control = free_port(), free_port()
            url = f"https://localhost:{port}/link"
            server = subprocess.Popen(
                [sys.executable, "-I", os.path.join(HERE, "website.py"), "serve", "--state", temp + "/state",
                 "--certs", temp + "/pki", "--url", url, "--listen", f"127.0.0.1:{port}", "--control",
                 f"127.0.0.1:{control}"], stdout=subprocess.PIPE, text=True)
            server.stdout.readline()
            web = Website(f"http://127.0.0.1:{control}")
            for _ in range(100):
                try:
                    web.state()
                    break
                except OSError:
                    time.sleep(0.05)
            run(web, url, ("127.0.0.1", port), temp + "/pki/ca.crt", temp + "/state")
    finally:
        if server:
            server.terminate()
            server.wait(10)
        if temp:
            shutil.rmtree(temp, ignore_errors=True)
    print(f"{sum(RESULTS)} ok, {len(RESULTS) - sum(RESULTS)} BAD")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
