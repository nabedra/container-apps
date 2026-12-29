"""Run once, through run.sh. Only the MCP clients touch sandboxes."""
from base64 import b64decode
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import struct
import subprocess as sp
import sys
import time
import traceback
from urllib.parse import parse_qs, urlsplit
import zlib

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parent / "VBOX-019")]
from fixture import controller, api
import check as edge  # VBOX-019 ingress, private DNS and HTTPS client

ORIGINAL, COPY = "shop", "branch"
MARK = "/marker"
TOOLS = "create fork remove run python read write edit screen url".split()
FAILED = []


def observe(label, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)[-5:]
        print(label, type(exc).__name__, getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in frames])
        FAILED.append(label)


class Client:
    def __init__(self, process):
        self.p = process
        self.seq = 0

    def rpc(self, method, params, notify=False):
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            self.seq += 1
            msg["id"] = self.seq
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if not notify:
            reply = json.loads(self.p.stdout.readline())
            assert reply["id"] == self.seq and reply["jsonrpc"] == "2.0"
            return reply

    def raw(self, tool, **args):
        return self.rpc("tools/call", {"name": tool, "arguments": args})

    def call(self, tool, *, failed=False, **args):
        reply = self.raw(tool, **args)
        result = reply.get("result", {})
        if "error" in reply or result.get("isError", False) != failed:
            reasons = ("not_found", "unavailable", "invalid", "conflict", "forbidden",
                       "setup failed", "sandbox network unavailable", "sandbox did not start",
                       "no machine has room", "timed out", "could not save programs",
                       "sandbox assignment ended", "desktop command failed")
            print("unexpected reply", tool, reply.get("error", {}).get("code"),
                  [s for s in reasons if s in str(reply)])
            raise AssertionError
        return result["content"] if tool == "screen" else result["structuredContent"]


@contextmanager
def session(bound=False):
    args = ["./nca", "--context", "agent", "mcp"]
    if bound:
        args += ["--box", ORIGINAL]
    p = sp.Popen(args, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL, text=True,
                 env=dict(os.environ, NCA_SOCKET="/unavailable.sock"))
    try:
        m = Client(p)
        version = "2025-11-25"
        hello = m.rpc("initialize", dict(protocolVersion=version, capabilities={},
                                         clientInfo={"name": "fixture", "version": "1"}))
        assert hello["result"]["protocolVersion"] == version
        m.rpc("notifications/initialized", {}, notify=True)
        tools = m.rpc("tools/list", {})["result"]
        names = [t["name"] for t in tools["tools"]]
        print("bound" if bound else "fresh", version, "tools", len(names), *names)
        assert not tools.get("nextCursor")
        assert sorted(names) == sorted(TOOLS[2:] if bound else TOOLS)
        yield m
    finally:
        p.stdin.close()
        assert p.wait(timeout=15) == 0


def repair(m):
    tests = "cd /shop && test -d .git && test -f node_modules/receipt/index.js && " \
            "/usr/local/bin/node --test --test-reporter=tap shop.test.js"
    for before in (True, False):
        result = m.call("run", name=ORIGINAL, command=tests, failed=before)
        lines = result["output"].splitlines()
        summary = [line for line in lines if line.startswith(("# tests ", "# pass ", "# fail "))]
        print("cloned dependency present", "# tests 2" in summary,
              "tests exit", result["exit_code"], *summary)
        assert not result["timed_out"] and result["exit_code"] == int(before)
        assert summary == ["# tests 2", "# pass 0" if before else "# pass 2",
                           "# fail 2" if before else "# fail 0"]
        for index, name in enumerate(("basket", "empty"), start=1):
            assert ("not " if before else "") + f"ok {index} - {name}" in lines
        if before:
            path = "/shop/app.js"
            old, new = "price + count", "price * count"
            source = m.call("read", name=ORIGINAL, path=path)["content"]
            assert source.count(old) == 1
            assert m.call("edit", name=ORIGINAL, path=path, old=old, new=new)["edited"]
            print("read app.js, one match, edited", old, "to", new)


def page(m):
    m.call("run", name=ORIGINAL, command="exec /usr/local/bin/node /shop/app.js", background=True)
    ready = m.call("run", name=ORIGINAL, command="until test -s /listening; do sleep .1; done",
                   timeout="30s")
    assert ready["exit_code"] == 0
    link = urlsplit(m.call("url", name=ORIGINAL, port=8111)["url"])
    host = ORIGINAL + "-8111.links.test"
    assert link.scheme == "https" and link.netloc == host and link.path == "/"
    assert list(parse_qs(link.query)) == ["nca"] and not link.fragment
    cert = edge.x509.load_pem_x509_certificate(Path("web.crt").read_bytes())
    edge.wait_cert(host, cert)
    edge.private(host, link.query, b"<h1>Total 42</h1>", cert)
    status, _, _ = edge.request(host, cert)
    print("fresh visitor without link", status)
    assert status == 404


def python(m):
    result = m.call("python", name=ORIGINAL, code="7 * 6")
    assert result["exit_code"] == 0 and result["value"] == 42
    print("python value", result["value"])


def screenshot(m):
    # Wait for the desktop to accept connections before the single capture.
    m.call("run", name=ORIGINAL, command="until DISPLAY=:0 xdpyinfo >/dev/null 2>&1; "
           "do sleep .1; done", timeout="40s")
    item, = m.call("screen", name=ORIGINAL, action="screenshot")
    assert item["type"] == "image" and item["mimeType"] == "image/png"
    data = b64decode(item["data"], validate=True)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    pos, stream = 8, bytearray()
    while pos < len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + size
        assert zlib.crc32(data[pos + 4:end]) == struct.unpack_from(">I", data, end)[0]
        if kind == b"IDAT":
            stream.extend(data[pos + 8:end])
        pos = end + 4
    width, height = struct.unpack_from(">II", data, 16)
    assert width and height and data[12:16] == b"IHDR" and kind == b"IEND"
    assert zlib.decompress(stream)
    print("PNG", width, height, len(data), "bytes SHA-256", sha256(data).hexdigest())


def control(m):
    assert m.call("write", name=COPY, path=MARK, content="second")["written"]
    with session(bound=True) as restricted:
        result = restricted.call("run", command="cat /marker")
        assert result["exit_code"] == 0 and result["output"] == "original"
        print("bound run read original marker")
        for tool, args in (
            ("create", dict(name="third")),
            ("fork", dict(name=ORIGINAL, target="fourth")),
            ("read", dict(name=COPY, path=MARK)),
            ("write", dict(name=COPY, path=MARK, content="changed")),
            ("remove", dict(name=COPY)),
        ):
            reply = restricted.raw(tool, **args)
            if tool in ("create", "fork"):
                denied = reply.get("error") == {"code": -32602, "message": "Unknown or unavailable tool"}
            else:
                result = reply.get("result", {})
                denied = result.get("isError") and "invalid name for this tool" in str(result["content"])
            print("bound", tool, "unavailable" if tool in ("create", "fork") else "invalid name",
                  "denial matched", bool(denied))
            if not denied:
                FAILED.append("bound " + tool)
    assert m.call("read", name=COPY, path=MARK)["content"] == "second"
    print("second sandbox still present and unchanged")


def fork(m, source):
    assert m.call("write", name=ORIGINAL, path=MARK, content="original")["written"]
    assert m.call("read", name=ORIGINAL, path=MARK)["content"] == "original"
    print("original marker written and read")
    copy = m.call("fork", name=ORIGINAL, target=COPY)
    assert copy["name"] == COPY and copy["id"] != source["id"]
    assert m.call("read", name=COPY, path=MARK)["content"] == "original"
    print("distinct fork inherited marker")
    observe("control", control, m)
    assert m.call("remove", name=COPY)["removed"]
    result = m.raw("read", name=COPY, path=MARK)["result"]
    assert result["isError"] and "not_found: sandbox" in result["content"][0]["text"]
    print("fork removed, read returned not_found")


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0], "logical CPUs", os.cpu_count())
    with edge.servers(), controller() as key:
        with edge.Cluster("10.90.23.1:7400", api_key=key, timeout="90s") as admin:
            admin.certificates.add("web.crt", "web-root.crt", "web.key")
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": "links.test"}}]})
        for command in (["add", "agent", "--endpoint", "10.90.23.1:7400", "--api-key-stdin"],
                        ["use", "local"]):
            sp.run(["./nca", "context", *command], check=True, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                   input=key.encode() if command[0] == "add" else b"")
        print("web chain installed, named TLS context selected over unavailable local socket")
        with session() as m:
            source = m.call("create", name=ORIGINAL, setup=(HERE / "setup.sh").read_text(),
                            cpu=1, memory="2Gi", disk="8Gi", sleep_after="never")
            assert source["name"] == ORIGINAL
            print("created", source["state"], source["cpu"], source["memory"], source["disk"])
            for check in (repair, page, python, screenshot):
                observe(check.__name__, check, m)
            observe("fork", fork, m, source)
            assert m.call("remove", name=ORIGINAL)["removed"]


if __name__ == "__main__":
    observe("fixture", main)
    print("VBOX-011", FAILED or "PASS")
    sys.exit(bool(FAILED))
