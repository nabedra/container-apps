"""VBOX-020. Run only inside the private network namespace created by run.sh."""
import base64
import functools
import http.client
import http.server
import io
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess as sp
import sys
import tarfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path
from urllib.parse import quote

here = Path(__file__).resolve().parent
sys.path[:0] = [str(here.parent / "VBOX-023"),
                str(here.parents[3] / "1.2.5/daemon/helpers/shared")]
from fixture import HOME, Local, api
from website import Site


class QuietSite(Site):
    def _log(self, entry):
        # Private addresses can appear in the URL answers.
        pass


boxes = "/v3/sandboxes"
snaps = "/v3/sandbox-snapshots"
size = dict(cpu=1, memory=1 << 30, disk=2 << 30, sleep_after=None)
labels = {"suite": "twins"}
stream_headers = {"Connection": "Upgrade", "Upgrade": "tcp"}
faults = []
history = {}
outcomes = {}


def check(condition, label):
    if not condition:
        faults.append(label)
        print("mismatch", label)


def until(f, seconds=100):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := f():
            return result
        time.sleep(.12)
    raise TimeoutError()


def report(where, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print(where, type(exc).__name__, [(Path(f.filename).name, f.lineno) for f in frames[-6:]])


def direct(method, path, body=None, home=HOME):
    with closing(Local("localhost", timeout=90)) as conn:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(90)
        conn.sock.connect(str(home / "nca.sock"))
        headers = {"X-NCA-API-Version": "3"}
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        if "/connect?" in path:
            headers.update(stream_headers)
        conn.request(method, path, body, headers)
        r = conn.getresponse()
        if r.status == 101:
            conn.sock.sendall(b"hello\n")
            return 101, r.fp.readline(40)
        return r.status, r.read()


def status(home):
    return json.loads(direct("GET", "/v3/local/status", home=home)[1])


@contextmanager
def process(home):
    env = os.environ.copy()
    if home != HOME:
        # Without the temporary mkfs.xfs, these two voters cannot receive a guest.
        env["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
        (home / "data").mkdir(parents=True)
    p = sp.Popen(["./host", home], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env)
    try:
        assert p.stdout.readline() == b"started\n"
        yield p
    finally:
        try:
            p.communicate(input=b"\n", timeout=45)
        except sp.TimeoutExpired:
            p.kill()
            p.wait()
            raise


def send(p, line):
    p.stdin.write(line + b"\n")
    p.stdin.flush()
    return p.stdout.readline().decode().strip()


@contextmanager
def fixture():
    with ExitStack() as stack:
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="good")
        server = stack.enter_context(http.server.ThreadingHTTPServer(("10.90.24.1", 8443), handler))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        first = stack.enter_context(process(HOME))
        machine = "machines/0000000000000001"

        def ready(fact):
            try:
                row = api(machine, polling=True)
                return row.get("state") == "active" and row.get("sandboxes") == fact
            except (OSError, http.client.HTTPException):
                return False

        until(lambda: ready("install xfsprogs for mkfs.xfs"))
        api("deploy", {"resources": [
            {"kind": "updates", "spec": {"automatic": False, "source": "https://10.90.24.1:8443"}},
            {"kind": "sandboxes", "spec": {"domain": "box.test"}},
        ]})
        Path("bin/mkfs.xfs").symlink_to(Path.cwd() / "formatter")
        assert send(first, b"") == "started"
        until(lambda: ready("ready"), 600)
        print("guest host ready")
        controllers = {HOME: first}

        def voting():
            votes = [status(h) for h in controllers]
            return (all(s["role"] == "voter" and s["leader"] for s in votes)
                    and len({s["leader"] for s in votes}) == 1)

        try:
            for name in ("second", "third"):
                home = Path.cwd() / name
                controllers[home] = stack.enter_context(process(home))
                until(lambda: status(home).get("leader"))
                print(name, "joined")
            until(voting, 180)
            print("three voters", status(HOME)["leader"])
        except Exception as exc:
            # Keep the independent route observations if the quorum fixture fails.
            report("joining voters", exc)
            controllers.clear()
            faults.append("voter fixture")
        site = QuietSite("site", ".", "https://10.90.24.1:8444/link", "10.90.24.1:8444", "hold")
        site.start()
        stack.callback(site.stop)
        link = api("links", {"token": site.token("test")})
        assert link["scope"] == "admin"
        until(lambda: site.state()["links"]["test"]["bound"])
        print("link bound")
        yield controllers, site


def linked(method, path, body=None):
    if isinstance(body, bytes):
        body = {"base64": base64.b64encode(body).decode()}
    headers = stream_headers if "/connect?" in path else {}
    row = site.wait(site.queue("test", method, path, body, headers), 110)
    assert row["answered"]
    raw = row["body"].encode()
    if row["headers"].get("content-transfer-encoding") == "base64":
        raw = base64.b64decode(raw)
    return row["status"], raw


def decode(raw):
    if not raw:
        return None
    return json.loads(raw)


def call(conn, method, path, body=None, expected=200, mode="json"):
    status_code, raw = conn(method, path, body)
    error = decode(raw)["error"] if status_code >= 400 else {}
    safe_path = path.split("&page_token=")[0]
    print(conn.__name__, method, safe_path, status_code, error.get("code", ""))
    check(status_code == expected, method + " " + safe_path)
    if error:
        return error
    if mode == "raw":
        return raw
    if mode == "lines":
        return [json.loads(line) for line in raw.splitlines() if line.strip()]
    return decode(raw)


def observe(row):
    fields = ("id", "state", "machine", "labels", "cpu", "memory", "disk")
    data = {k: row[k] for k in fields}
    print("observed", row["name"], data, "reason", bool(row["reason"]))
    check(re.fullmatch("sb_[0-9a-f]{12}", row["id"]), "ID format")
    history.setdefault(row["id"], []).append(data)
    return row


def main_box(conn, name):
    path = boxes + "/" + name
    body = dict(size, name=name, labels=labels, setup="sleep 2")
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, conn, "POST", boxes, body, 201)
        seen = None
        while not future.done():
            code, raw = direct("GET", path)
            if code == 200 and (row := decode(raw))["state"] != seen:
                seen = observe(row)["state"]
            time.sleep(.08)
        created = future.result()
        if "id" not in created:
            print("create error", created.get("code"))
            return
    row = observe(call(conn, "GET", path))
    check(row["id"] == created["id"] and row["state"] == "running" and row["machine"]
          and row["labels"] == labels and row["name"] == name, "created and running")
    return row


def names():
    before = api("sandboxes")
    for bad, code in [("Bad_Name", 400), ("z" * 41, 400), ("a", 409)]:
        results = []
        for conn in (direct, linked):
            err = call(conn, "POST", boxes, dict(size, name=bad), code)
            results.append({k: err.get(k) for k in ("code", "message", "path")})
            unchanged = api("sandboxes") == before
            print("rejected length", len(bad), "unchanged", unchanged)
            check(unchanged, "invalid mutation")
        check(results[0] == results[1], "rejection parity")
    paths = [boxes + "?label=suite%3Dtwins", boxes + "?label=suite%3Dabsent"]
    for path, want in zip(paths, [2, 0]):
        results = [call(c, "GET", path) for c in (direct, linked)]
        print("filtered", [len(r["items"]) for r in results])
        check(results[0] == results[1] and len(results[0]["items"]) == want, "filter parity")


def files(conn, path):
    raw = b"\xff\x01test"
    f = path + "/files?path=/tmp/sample"
    call(conn, "PUT", f, raw, 204)
    single = call(conn, "GET", f, mode="raw")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        item = tarfile.TarInfo("one")
        item.size = len(raw)
        tar.addfile(item, io.BytesIO(raw))
    folder = path + "/files?path=/tmp/archive&tar=true"
    call(conn, "PUT", folder, archive.getvalue(), 204)
    tar_bytes = call(conn, "GET", folder, mode="raw")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        data = [tar.extractfile(m).read() for m in tar if m.isfile()]
    print("binary round trips", single == raw, data == [raw])
    check(single == raw and data == [raw], "file and folder")


service = """exec python3 -u - <<'PY'
import socket, threading
s = socket.create_server(('127.0.0.1', 8167))
def serve():
    c, _ = s.accept()
    with c:
        c.sendall(b'echo-' + c.recv(20))
threading.Thread(target=serve,daemon=True).start()
print('ready')
threading.Event().wait(120)
PY"""


def commands(conn, path):
    cmds = path + "/commands"
    cmd = call(conn, "POST", cmds, {"command": "echo ready; while read line; do echo got-$line; done",
                                    "background": True})["id"]
    current = cmds + "/" + cmd
    call(conn, "POST", current + "/input", b"sample\n", 204)

    def has_output(command, minimum):
        status_code, raw = direct("GET", cmds)
        if status_code == 200:
            return any(r["id"] == command and r["next"] >= minimum
                       for r in map(json.loads, raw.splitlines()))

    until(lambda: has_output(cmd, 17), 15)
    records = call(conn, "GET", cmds, mode="lines")
    frames = call(conn, "GET", current + "/output?from=6&follow=false", mode="lines")
    output = "".join(f.get("text", "") for f in frames)
    print("live command", len(records), "from 6", repr(output))
    check(any(r["id"] == cmd and r["background"] and r["exit_code"] is None for r in records)
          and output == "got-sample\n", "command list and input")
    if conn is linked:
        control("follow", lambda: follow(current))
    call(conn, "DELETE", current, expected=204)


def follow(current):
    path = current + "/output?follow=true"
    error = call(linked, "GET", path, expected=400)
    with closing(Local("localhost", timeout=12)) as conn:
        conn.request("GET", path, headers={"X-NCA-API-Version": "3"})
        response = conn.getresponse()
        line = json.loads(response.readline())
        print("direct follow", response.status, "first", repr(line["text"]))
        check(error["code"] == "invalid" and "stream" in error["message"]
              and response.status == 200 and line["text"].startswith("ready"), "follow refusal")


def connect(path):
    cmds = path + "/commands"
    server = call(direct, "POST", cmds, {"command": service, "background": True})["id"]

    def listening():
        code, raw = direct("GET", cmds)
        return code == 200 and any(r["id"] == server and r["next"] >= 6
                                   for r in map(json.loads, raw.splitlines()))

    until(listening, 30)
    endpoint = path + "/connect?port=8167"
    error = call(linked, "GET", endpoint, expected=400)
    answer = call(direct, "GET", endpoint, expected=101, mode="raw")
    print("direct tunnel echo", answer == b"echo-hello\n")
    check(error["code"] == "invalid" and "tunnel" in error["message"]
          and answer == b"echo-hello\n", "connect refusal")
    call(direct, "DELETE", cmds + "/" + server, expected=204)


def control(label, operation):
    try:
        return operation()
    except Exception as exc:
        faults.append(label)
        report(label, exc)


def remove(conn, name):
    check(call(conn, "DELETE", boxes + "/" + name) == {"removed": True}, "removed " + name)


def queued():
    body = dict(size, name="queued", memory=1 << 40)
    row = observe(call(direct, "POST", boxes, body, 202))
    check(row["state"] == "pending" and row["reason"], "pending reason")
    print("capacity reason", row["reason"] if re.fullmatch(r"[a-zA-Z0-9 ,.:()_-]+", row["reason"]) else "present")
    remove(direct, "queued")


def rejected_setup():
    body = dict(size, name="bad-setup", setup="exit 19")
    error = call(linked, "POST", boxes, body, 409)
    row = observe(call(linked, "GET", boxes + "/bad-setup"))
    check(row["state"] == "failed" and row["reason"] and "setup" in row["reason"].lower()
          and row["id"] == error["details"]["id"], "failed setup reason")
    print("failed reason contains setup", "setup" in row["reason"].lower())
    remove(linked, "bad-setup")


def save(conn, path):
    name = "saved-" + conn.__name__
    row = call(conn, "POST", path + ":save", {"name": name})
    listing = call(conn, "GET", snaps)
    check(listing["items"] == [row] and row["size"] > 0 and row["labels"] == labels, "snapshot")
    print("saved bytes", row["size"], "stored", row["stored"])
    outcomes[conn]["snapshot"] = (row["size"], row["stored"], row["labels"])
    check(call(conn, "DELETE", snaps + "/" + name) == {"removed": True}, "snapshot deletion")


def fork(conn, path):
    name = "copy-" + conn.__name__
    row = observe(call(conn, "POST", path + ":fork", {"name": name}, 201))
    check(row["state"] == "running" and row["name"] == name, "forked child")
    outcomes[conn]["fork"] = stable(row)
    remove(conn, name)


def stable(row):
    return {k: row[k] for k in ("cpu", "memory", "disk", "machine", "labels", "state",
                               "sleep_after", "remove_after", "reason")}


def resize(conn, path):
    row = observe(call(conn, "POST", path + ":resize", {"disk": 3 << 30}))
    check(row["disk"] == 3 << 30 and row["state"] == "running", "resize")
    outcomes[conn]["resize"] = stable(row)


def url(conn, path):
    name = path.split("/")[-1]
    result = call(conn, "POST", path + "/urls", {"port": 3000, "public": False})
    expected = "https://" + name + "-3000.box.test/?nca="
    ok = result["url"].startswith(expected) and len(result["url"]) > len(expected)
    check(ok, "private URL")
    print("private URL matches host and port", ok)


def sleep(conn, path):
    row = observe(call(conn, "POST", path + ":sleep", {}))
    check(row["state"] == "asleep", "sleep")
    outcomes[conn]["sleep"] = stable(row)


def handoff(controllers):
    old = status(HOME)["leader"]
    leader = next(p for h, p in controllers.items() if status(h)["machine"] == old)
    before = api("sandboxes")["items"]
    print("old leader", old, send(leader, b"transfer"))

    def changed():
        votes = {status(h)["leader"] for h in controllers}
        if len(votes) == 1 and old not in votes and None not in votes:
            return votes.pop()

    new = until(changed)
    print("new leader", new)
    after = call(linked, "GET", boxes)["items"]
    print("persisted", [(s["id"], s["state"], s["labels"]) for s in after])
    check(after == before and len(before) == 2, "leader state and labels")


def evidence():
    visible = []
    path = "/v3/events?limit=1000"
    while True:
        page = call(direct, "GET", path)
        visible.extend(page["items"])
        token = page.get("next_page_token")
        if not token:
            break
        path = "/v3/events?limit=1000&page_token=" + quote(token, safe="")
    public = [(r["type"], r["data"]) for r in visible if r["type"].startswith("sandbox.")]
    print("all public events", len(visible), "sandbox events", len(public))
    with closing(sqlite3.connect("file:ready/data/state.db?mode=ro", uri=True)) as db:
        events = [(kind, json.loads(data)) for kind, data in db.execute(
            "select type,data from event where type like 'sandbox.%' order by seq")]
    for kind, data in events:
        print(kind, data.get("id"), data.get("state"), data.get("machine"))
    print("stored sandbox events", len(events), "visible", len(public))
    check(events and public == events, "public lifecycle events")
    for identity, rows in history.items():
        own = [(k, d) for k, d in events if d.get("id") == identity]
        kinds = [k.split(".")[1] for k, _ in own]
        print(identity, "ordered", kinds)
        check(kinds and kinds[0] == "created" and kinds[-1] == "removed", "event bounds")
        for r in rows:
            check(any(all(data.get(k) == v for k, v in r.items()) for _, data in own),
                  "event state " + identity)
        for state in {r["state"] for r in rows}:
            expected = "waiting" if state == "pending" and rows[-1]["state"] == "pending" else state
            if expected != "pending":
                check(expected in kinds, "event " + expected)


def run(controllers):
    fixtures = {direct: "a", linked: "b" * 40}
    control("capacity", queued)
    control("setup", rejected_setup)
    originals = {}
    for conn, name in fixtures.items():
        row = control("create " + name, lambda: main_box(conn, name))
        if row:
            originals[conn] = row["id"]
            outcomes[conn] = {"created": stable(row)}
    check(any(row["state"] == "starting" for rows in history.values() for row in rows), "starting")
    control("name checks", names)
    for conn, name in fixtures.items():
        path = boxes + "/" + name
        if conn is linked:
            control("connect", lambda: connect(path))
        for op in (files, commands, url, resize, save, fork, sleep):
            control(conn.__name__ + " " + op.__name__, lambda: op(conn, path))
    check(outcomes.get(direct) == outcomes.get(linked) and direct in outcomes, "equivalent results")
    print("compared fields", sorted(outcomes.get(direct, {})))
    if controllers:
        control("handoff", lambda: handoff(controllers))
    for conn, name in fixtures.items():
        control("remove", lambda: remove(conn, name))
    errors = [call(c, "GET", boxes + "/a", expected=404) for c in fixtures]
    check(errors[0]["code"] == errors[1]["code"] == "not_found"
          and errors[0]["message"] == errors[1]["message"], "missing resource")
    new = observe(call(linked, "POST", boxes, dict(size, name="a", labels=labels), 201))
    print("reuse", originals.get(direct), new["id"])
    check(originals.get(direct) and new["id"] != originals[direct], "name reuse")
    remove(linked, "a")
    check(not api("sandboxes")["items"] and not api("sandbox-snapshots")["items"], "empty")


if __name__ == "__main__":
    try:
        with fixture() as (controllers, site):
            control("operations", lambda: run(controllers))
            control("events", evidence)
    except Exception as exc:
        report("fixture", exc)
        sys.exit(2)
    print("VBOX-020", "mismatches" if faults else "complete", faults)
    sys.exit(bool(faults))
