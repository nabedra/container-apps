"""hostctl.py PREFIX BIND_ADDRESS PORT: the host-side control server of the SDK live harness.

The live tests run in the client container, which has no Docker. This server runs on the host,
bound to the gateway address of the test network only, and does the three things the tests need
from outside the cluster, for the containers named ``PREFIX-m<N>`` and nothing else:

  POST /fault   {"action": A, "target": T}   A is one of
        stop | start              ``nca stop`` / ``nca start`` inside the machine (the daemon only)
        kill9                     SIGKILL the daemon (systemd restarts it)
        pause | unpause           ``docker pause`` / ``docker unpause`` the machine container
        container-stop | container-start    ``docker stop`` / ``docker start`` the machine container
        firewall-drop | firewall-undo       drop / accept inbound TCP to port 7400 in the machine
      T is m1.., an IP or ``host:port`` or an https URL of that machine. The answer comes when the
      action is done (``start`` and ``container-start`` wait until the daemon answers).
  GET /logs?machine=m1[&since=SECONDS_AGO]    the daemon's journal of that machine (text)
  GET /nca?machine=m1&args=a,b,c              ``nca --json a b c`` in that machine (stdout, text)
  GET /ping                                  ``ok``

Standard library and the docker CLI only.
"""

import http.server
import json
import re
import subprocess
import sys
import urllib.parse

PREFIX, BIND, PORT = sys.argv[1], sys.argv[2], int(sys.argv[3])
SUBNET = sys.argv[4] if len(sys.argv) > 4 else None  # e.g. 172.31.246 (machines are .11 .12 ...)
NFT_DROP = (
    "table inet w2drop {\n chain input {\n  type filter hook input priority -100; policy accept;\n"
    "  tcp dport 7400 drop\n }\n}\n"
)
NCA_ALLOWED = {"version", "status", "cluster", "machines", "machine", "apps", "app", "events", "usage", "token", "registry"}


def machine_of(target: str) -> str:
    target = re.sub(r"^https?://", "", target).split(":")[0]
    if re.fullmatch(r"m[1-9]", target):
        return target
    match = re.fullmatch(r"(\d+\.\d+\.\d+)\.(\d+)", target)
    if match and (SUBNET is None or match.group(1) == SUBNET) and 11 <= int(match.group(2)) <= 19:
        return f"m{int(match.group(2)) - 10}"
    raise ValueError(f"no machine of this harness is called {target!r}")


def run(args: list[str], timeout: int = 120, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)


def wait_daemon(container: str, seconds: int = 90) -> None:
    import time

    end = time.time() + seconds
    while time.time() < end:
        if run(["docker", "exec", container, "timeout", "5", "nca", "--json", "status"], 10).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError(f"the daemon of {container} did not answer within {seconds} s")


def fault(action: str, target: str) -> str:
    machine = machine_of(target)
    container = f"{PREFIX}-{machine}"
    if action == "stop":
        done = run(["docker", "exec", container, "nca", "stop"])
    elif action == "start":
        done = run(["docker", "exec", container, "nca", "start"])
        if done.returncode == 0:
            wait_daemon(container)
    elif action == "kill9":
        done = run(["docker", "exec", container, "systemctl", "kill", "-s", "SIGKILL", "nca"])
    elif action in ("pause", "unpause"):
        done = run(["docker", action, container])
    elif action == "container-stop":
        done = run(["docker", "stop", "-t", "20", container], 60)
    elif action == "container-start":
        done = run(["docker", "start", container])
        if done.returncode == 0:
            import time

            end = time.time() + 120
            while time.time() < end and run(["docker", "exec", container, "systemctl", "is-active", "--quiet", "multi-user.target"]).returncode:
                time.sleep(2)
            wait_daemon(container, 150)
    elif action == "firewall-drop":
        done = run(["docker", "exec", "-i", container, "nft", "-f", "-"], stdin=NFT_DROP)
    elif action == "firewall-undo":
        done = run(["docker", "exec", container, "nft", "delete", "table", "inet", "w2drop"])
    else:
        raise ValueError(f"unknown action {action!r}")
    if done.returncode and action == "unpause" and "is not paused" in (done.stderr or done.stdout):
        return f"{action} {machine} ok (was not paused)"
    if done.returncode:
        raise RuntimeError(f"{action} {machine}: {(done.stderr or done.stdout).strip()[-300:]}")
    return f"{action} {machine} ok"


class Handler(http.server.BaseHTTPRequestHandler):
    def _reply(self, status: int, text: str) -> None:
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            if self.path != "/fault":
                return self._reply(404, "not found")
            self._reply(200, fault(body["action"], body["target"]))
        except Exception as error:  # noqa: BLE001
            self._reply(500, f"{type(error).__name__}: {error}")

    def do_GET(self) -> None:  # noqa: N802
        try:
            url = urllib.parse.urlsplit(self.path)
            query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            if url.path == "/ping":
                return self._reply(200, "ok")
            container = f"{PREFIX}-{machine_of(query['machine'])}"
            if url.path == "/logs":
                since = f"{int(float(query.get('since', '600')))} seconds ago"
                done = run(["docker", "exec", container, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", since])
                return self._reply(200, done.stdout)
            if url.path == "/nca":
                args = [a for a in query["args"].split(",") if a]
                if not args or args[0] not in NCA_ALLOWED:
                    return self._reply(403, "that nca command is not allowed here")
                done = run(["docker", "exec", container, "nca", "--json", *args])
                return self._reply(200 if done.returncode == 0 else 500, done.stdout + done.stderr[-300:])
            self._reply(404, "not found")
        except Exception as error:  # noqa: BLE001
            self._reply(500, f"{type(error).__name__}: {error}")

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


http.server.ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
