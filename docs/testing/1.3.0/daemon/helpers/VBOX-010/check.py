"""VBOX-010 Linux. Run only inside the private controller namespace."""
from contextlib import ExitStack, closing, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd() / "bin"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller, api
from nabedra_container_apps._key import ApiKey

CLI = "./good/nca-linux-amd64"
OWNER = [CLI, "--context", "owner"]
CONFIG = Path.home() / ".ssh/config"
ENDPOINT = "10.90.23.1:7400"
LABEL = "team=laptop"
PORT = 18210
CLOCK = time.monotonic
FAILED = []
SERVER = f"""exec python3 -u - <<'PY'
import socketserver
class Echo(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            self.wfile.write(line)
with socketserver.ThreadingTCPServer(("127.0.0.1", {PORT}), Echo) as server:
    print("ready")
    server.serve_forever()
PY"""


def check(case, ok, **metrics):
    print(json.dumps(dict(case=case, ok=bool(ok), **metrics)), flush=True)
    if not ok:
        FAILED.append(case)


def attempt(case, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        check(case, False, error=type(exc).__name__, lines=[f.lineno for f in frames[-5:]])


def run(*args, data=b"", expect=0):
    p = sp.run(args, input=data, capture_output=True, timeout=610)
    if expect is not None and p.returncode != expect:
        reasons = (b"unauthenticated", b"forbidden", b"not_found", b"unavailable",
                   b"Permission denied", b"Connection closed", b"Host key verification failed",
                   b"did not start", b"not finish", b"not found", b"invalid")
        print("unexpected exit", p.returncode, [s.decode() for s in reasons
                                                if s in p.stderr + p.stdout])
        raise RuntimeError()
    return p


def cli(*args, data=b""):
    return json.loads(run(CLI, "--json", *args, data=data).stdout)


def select_context(name, key):
    cli("context", "add", name, "--endpoint", ENDPOINT, "--api-key-stdin", data=key.encode())
    check("context " + name, cli("context", "use", name)["current"] == name)


def issue(name, *extra):
    token = cli("--context", "owner", "token", "create", "--scope", "sandbox",
                "--label", LABEL, *extra)
    check("sandbox scope " + name, token["scope"] == "sandbox" and bool(token["value"]))
    select_context(name, token["value"])
    return token


def quota():
    cli("quota", "set", LABEL, "--cpu", "3", "--memory", "5Gi", "--pods", "3")
    q = cli("quota", "get", LABEL)
    actual = [q[k] for k in ("cpu_milli", "memory_bytes", "pods")]
    check("quota", actual == [3000, 5 << 30, 3], limits=actual)


def mcp():
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
           "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}
    reply = run(CLI, "mcp", data=(json.dumps(msg) + "\n").encode())
    tools = json.loads(reply.stdout)["result"]["tools"]
    check("MCP tools/list", tools and all(t["name"] for t in tools), count=len(tools))


def configure():
    CONFIG.parent.mkdir(exist_ok=True)
    unrelated = "Host unrelated\n  HostName unrelated.invalid\n  Port 2222\n"
    CONFIG.write_text(unrelated)
    run(CLI, "box", "ssh-config")
    first = CONFIG.read_text()
    run(CLI, "box", "ssh-config")
    second = CONFIG.read_text()
    count = second.splitlines().count("Host *.box")
    other = run("ssh", "-F", CONFIG, "-G", "unrelated").stdout.splitlines()
    preserved = second.endswith(unrelated) and b"port 2222" in other and b"hostname unrelated.invalid" in other
    check("ssh-config twice", first == second and count == 1 and preserved,
          identical=first == second, box_entries=count, unrelated=preserved)


def create(name, *extra):
    # The controller can return while the initial image is still being
    # converted. Observe that single creation for up to ten minutes.
    start = CLOCK()
    created = run(CLI, "--json", "sandbox", "new", name, "--label", LABEL, "--cpu", "1",
                  "--memory", "2Gi", "--disk", "6Gi", "--no-internet", *extra, expect=None)
    check("sandbox new " + name, created.returncode == 0, exit=created.returncode)
    while True:
        box = api("sandboxes/" + name, polling=True)
        if box.get("state") in ("running", "failed", "asleep") or CLOCK() - start > 600:
            break
        if not box and created.returncode:
            break
        time.sleep(1)
    check("ready " + name, box.get("state") == "running", state=box.get("state"),
          seconds=round(CLOCK() - start, 2))
    if name == "laptop":
        rows = cli("box", "list")["items"]
        check("box list", len(rows) == 1 and rows[0]["id"] == box.get("id"), count=len(rows))
    return box.get("state") == "running"


def ssh(name, script):
    bundled = run(CLI, "box", "ssh", name, script, expect=None)
    plain = run("ssh", "-vvv", "-F", CONFIG, name + ".box", script, expect=None)
    for label, p in [("nca box ssh", bundled), ("ssh", plain)]:
        check(label + " " + name, p.returncode == 0 and p.stdout.strip() == b"ok", exit=p.returncode)
    return plain.stderr


def transfer(log):
    source = Path("sample")
    source.write_bytes(bytes(range(256)) * 4096)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    sent = run("scp", "-vvv", "-F", CONFIG, source, "laptop.box:/tmp/sample")
    remote = run(CLI, "box", "run", "laptop", "--", "sha256sum /tmp/sample").stdout.split()[0].decode()
    check("scp", remote == digest, size=source.stat().st_size, source=digest, guest=remote)
    run("rsync", "-e", f"ssh -F {CONFIG}", "laptop.box:/tmp/sample", "returned")
    returned = Path("returned").read_bytes()
    check("rsync", digest == hashlib.sha256(returned).hexdigest(),
          size=len(returned), local=hashlib.sha256(returned).hexdigest())
    # Parse OpenSSH's diagnostics in memory. Never print identities or logs.
    logs = [log, sent.stderr]
    keys = [re.search(rb"sign_and_send_pubkey: signing using \S+ (SHA256:\S+)", s) for s in logs]
    hosts = [re.search(rb"Server host key: ssh-ed25519 (SHA256:\S+)", s) for s in logs]
    matches = sum(b"is known and matches the ED25519 host key" in s for s in logs)
    strict = "StrictHostKeyChecking yes" in CONFIG.read_text()
    check("distinct SSH session identities", all(keys) and keys[0][1] != keys[1][1],
          observed=sum(bool(x) for x in keys))
    check("verified same SSH host", all(hosts) and hosts[0][1] == hosts[1][1] and matches == 2 and strict,
          matches=matches, strict=strict)


@contextmanager
def process(*args):
    p = sp.Popen(args, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE)
    try:
        yield p
    finally:
        if p.poll() is None:
            p.terminate()
        p.wait(timeout=10)


def line(p):
    if not select.select([p.stdout], [], [], 35)[0]:
        raise TimeoutError()
    return p.stdout.readline().strip()


def private(port):
    rows = run("ss", "-Hltn").stdout.decode().splitlines()
    listeners = [r.split()[3] for r in rows if int(r.split()[3].rsplit(":", 1)[1]) in (22, PORT, port)]
    script = f"""python3 - <<'PY'
import json
listeners = []
for table in ("tcp", "tcp6"):
    for row in open('/proc/net/' + table).readlines()[1:]:
        addr, port = row.split()[1].split(':')
        if row.split()[3] == '0A' and int(port, 16) in (22, {PORT}):
            listeners.append([addr == '0100007F', int(port, 16)])
print(json.dumps(listeners))
PY"""
    guest = json.loads(run(*OWNER, "box", "run", "laptop", "--", script).stdout)
    local = listeners == [f"127.0.0.1:{port}"]
    check("private listeners", local and guest == [[True, PORT]],
          host_forward_only_loopback=local, guest_loopback_and_port=guest)


def resume(token, cmd):
    key = ApiKey.parse(token["value"])
    with closing(http.client.HTTPSConnection(ENDPOINT, context=key.tls_context(), timeout=8)) as c:
        c.request("GET", f"/v3/sandboxes/laptop/commands/{cmd}/output?follow=true",
                  headers={"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3"})
        return c.getresponse().status


def closed(sock):
    try:
        return sock.recv(1) == b""
    except (BrokenPipeError, ConnectionResetError):
        return True


def control(kind, token):
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    if kind == "expire":
        token = issue(kind, "--expires-in", "30s")
    print(kind, "load", os.getloadavg()[0])
    with ExitStack() as stack:
        start = lambda *args: stack.enter_context(process(*args))
        keep = "echo ready; sleep 100"
        ssh_client = start(CLI, "box", "ssh", "laptop", keep)
        assert line(ssh_client) == b"ready"
        follow = start(CLI, "--json", "box", "run", "laptop", "--", keep)
        frame = json.loads(line(follow))
        assert frame["op"] == "chunk" and frame["data"]
        forward = start(CLI, "box", "forward", "laptop", str(PORT), "--local", "0")
        addr = line(forward).decode().split()[0]
        ip, port = addr.split(":")
        assert ip == "127.0.0.1"
        target = (ip, int(port))
        sock = stack.enter_context(socket.create_connection(target, timeout=8))
        if kind == "revoke":
            attempt("private listeners", private, int(port))
        else:
            time.sleep(max(0, token["expires_at"]/1000 - time.time() - .5))
        data = b"private bytes\n"
        sock.sendall(data)
        echoed = sock.recv(len(data), socket.MSG_WAITALL)
        live = ssh_client.poll() is None and follow.poll() is None and echoed == data
        check(kind + " live", live, echoed=len(echoed))
        if not live:
            return

        # Use the beginning of the revoke request as a conservative bound.
        # The controller and clients share the same kernel clock.
        zero = CLOCK()
        if kind == "revoke":
            result = cli("--context", "owner", "token", "revoke", token["id"])
            assert result.get("revoked") is True
        else:
            zero += token["expires_at"]/1000 - time.time()
            assert zero > CLOCK()
        ended = {}
        while len(ended) < 3 and CLOCK() - zero < 6:
            for channel, p in [("ssh", ssh_client), ("output", follow)]:
                if channel not in ended and p.poll() is not None:
                    ended[channel] = CLOCK() - zero
            if "forward" not in ended and select.select([sock], [], [], 0)[0] and closed(sock):
                ended["forward"] = CLOCK() - zero
            time.sleep(.005)
        check(kind + " disconnect", len(ended) == 3 and all(0 <= t <= 5 for t in ended.values())
              and ssh_client.poll() not in (0, None) and follow.poll() not in (0, None),
              seconds={k: round(v, 4) for k, v in ended.items()},
              ssh_exit=ssh_client.poll(), output_exit=follow.poll())

        denied = run(CLI, "box", "ssh", "laptop", "echo connected", expect=None)
        try:
            with socket.create_connection(target, timeout=5) as new:
                new.sendall(data)
                blocked = closed(new)
        except (BrokenPipeError, ConnectionResetError, ConnectionRefusedError):
            blocked = True
        status = resume(token, frame["id"])
        check(kind + " reconnect", denied.returncode and not denied.stdout and blocked and status in (401, 403),
              ssh_exit=denied.returncode, forward_blocked=blocked, output_http=status)


def controls(token):
    with process(*OWNER, "box", "run", "laptop", "--", SERVER) as server:
        assert line(server) == b"ready"
        for kind in ("revoke", "expire"):
            attempt(kind, control, kind, token)
            check(kind + " server still live", server.poll() is None)


def minimal():
    image = Path("repository").read_text().strip() + ":default"
    if create("minimal", "--image", image):
        ssh("minimal", "/bin/busybox true && test ! -x /usr/sbin/sshd && "
            "test ! -x /usr/bin/sshd && ! command -v sshd && echo ok")
    run(*OWNER, "box", "remove", "minimal")


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    print(run("ssh", "-V").stderr.decode().strip())
    print(run("rsync", "--version").stdout.decode().splitlines()[0])
    with controller() as key:
        select_context("owner", key)
        attempt("quota", quota)
        token = issue("revoke")
        attempt("mcp", mcp)
        attempt("configure", configure)
        if attempt("create", create, "laptop"):
            rc = run(CLI, "box", "run", "laptop", "--", "exit 37", expect=None).returncode
            check("run exit 37", rc == 37, exit=rc)
            log = attempt("ssh", ssh, "laptop", "echo ok")
            attempt("transfer", transfer, log or b"")
            attempt("controls", controls, token)
            run(*OWNER, "box", "remove", "laptop")
        cli("context", "use", "owner")
        attempt("minimal", minimal)


if __name__ == "__main__":
    attempt("fixture", main)
    print("Linux incomplete cases", FAILED)
    sys.exit(bool(FAILED))
