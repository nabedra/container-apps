"""PYBOX-001. One pass over plan sections 1–6, via the real v3 server. Started by run.sh."""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import http.client
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess as sp
import sys
import time
import traceback
from urllib.request import urlopen
from urllib.parse import urlsplit, parse_qs

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
DAEMON = HERE.parents[3] / "daemon/helpers"
sys.path[:0] = [str(DAEMON / "VBOX-023"), str(HERE.parents[6] / "sdk/python/src")]
from fixture import controller, api
from nabedra_container_apps import (
    App, Cluster, MachineScale, Sandbox, Sandboxes, Secret, aws, ForbiddenError,
    NotFoundError, ValidationError,
)

ENDPOINT = "10.90.23.1:7400"
EDGE = "10.90.23.1"
DOMAIN = "box.example.com"
LABELS = {"team": "ml"}
OTHER = {"team": "other"}
PNG = b"\x89PNG\r\n\x1a\n"
FAILURES = []
# The plan's example shop is a local Git fixture with no dependencies.
# One fresh nonce inside setup distinguishes reuse from running it again.
SHOP = r"""set -eu
mkdir -p /sample
cd /sample
cat >package.json <<'EOF'
{"name":"shop","version":"1.0.0","scripts":{"test":"node cart.js","build":"mkdir -p dist && echo building && echo done >dist/proof && echo built","dev":"node dev.js"}}
EOF
echo '{"name":"shop","version":"1.0.0","lockfileVersion":3,"packages":{"":{"name":"shop","version":"1.0.0"}}}' >package-lock.json
cat >cart.js <<'EOF'
const qty = 2;
console.log("checking cart");
setTimeout(() => {
  if ((qty - 1) !== 2) { console.error("2 failed"); process.exit(1); }
}, 150);
EOF
cat >dev.js <<'EOF'
process.stdin.setEncoding("utf8");
process.stdin.on("data", text => console.log("ack-" + text.trim()));
console.log("listening");
EOF
printf 'month,total\n1,10\n1,12\n2,20\n' >sales.csv
git init -q
git add .
git -c user.name=fixture -c user.email=fixture.invalid commit -qm initial
cd /
git clone /sample /app && cd /app && npm ci --offline --no-audit
cat /proc/sys/kernel/random/uuid > /app/nonce
"""
OPTIONS = dict(labels=LABELS, setup=SHOP, env={"MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1"})
# Browser and forks share a live web server separate from the stopped npm CLI.
SITE = """<title>shop</title><body style="height:4000px">
<input style="position:fixed;inset:0;width:98vw;height:80vh" id="search">
<script>
window.clicks=0; window.enters=0; window.wheels=0;
addEventListener('click',()=>clicks++);
addEventListener('keydown',e=>{if(e.key=='Enter')enters++});
addEventListener('wheel',()=>wheels++);
</script>"""
AGENT = r"""set -eu
mkdir -p /sample
cd /sample
echo '{"name":"fixture-agent","version":"1.0.0","bin":{"claude":"claude"}}' > package.json
cat > claude <<'EOF'
#!/bin/bash
set -eu
test "$1" = -p && test "$2" = "write the release notes"
test -f /app/change
[[ $ANTHROPIC_API_KEY == nca-secret-* ]]
answer=$(curl -fsS --max-time 15 --http1.1 --resolve api.anthropic.com:443:11.55.0.1 \
    -H "Authorization: Bearer $ANTHROPIC_API_KEY" https://api.anthropic.com/notes)
test "$answer" = notes
echo "$answer: $(cat /app/change)"
EOF
chmod +x claude
npm install -g --offline --no-audit /sample
"""


def attempt(label, call, *args):
    print("begin", label)
    try:
        result = call(*args)
        print("ok", label)
        return result
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        text = re.sub(r"nca=[^&\s]+", "nca=...", str(exc))[:500]
        print("error", label, type(exc).__name__, getattr(exc, "status", None), getattr(exc, "path", None),
              repr(text), [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
        FAILURES.append(label)
        return None


def wait(predicate):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.15)
    raise TimeoutError()


def client(key):
    return Cluster(ENDPOINT, api_key=key, timeout="100s")


def deploy(configured):
    with Cluster.from_env() as cluster:
        options = [Sandboxes(domain=DOMAIN, store=aws.Bucket("acme-sandboxes"))] if configured else []
        receipt = cluster.deploy(MachineScale(min=1, max=20),
                                 aws.Machines(["m8i.large", "m8i.2xlarge"]), *options)
        kinds = sorted(c.kind for c in receipt.changes)
        print("receipt", receipt.action, "revision", receipt.revision, "changes", kinds)
        if configured:
            assert kinds == ["sandboxes"]
            diff = next(c.diff for c in receipt.changes if c.kind == "sandboxes")
            print("sandboxes", diff)
            assert "acme-sandboxes" in str(diff) and DOMAIN in str(diff)
        else:
            assert kinds == ["job", "machine_scale"]
            asked(cluster)


def isolated():
    """min=1 asks for a worker as long as the only machine is a controller. Nothing here can start one."""
    for host in ("169.254.169.254", "54.239.28.85"):
        try:
            socket.create_connection((host, 443 if host[0] == "5" else 80), 3).close()
        except OSError as exc:
            print("no way to", "the instance metadata" if host[0] == "1" else "AWS", type(exc).__name__, exc.errno)
        else:
            raise AssertionError("this network reaches AWS")


def asked(cluster):
    """What the declaration makes NCA ask for, and with which image. The runtime double runs no container."""
    runs = []
    deadline = time.monotonic() + 30
    while not runs and time.monotonic() < deadline:
        runs = cluster.jobs.runs.list("aws-machines")
        time.sleep(.5)
    scale = cluster.machine_scale.get()
    print("scale", scale.min, scale.max, "workers", scale.workers, "joining", scale.joining, "problem", scale.problem)
    expected = Path("aws-image").read_text().strip()
    resolved = api("jobs/aws-machines").get("resolved_image")
    machines = len(cluster.machines.list())
    print("requests for a machine", len(runs), [(r.trigger, r.state, r.image == expected) for r in runs],
          "helper image of this commit", resolved == expected, "machines", machines)
    assert (scale.min, scale.max, scale.workers, scale.joining) == (1, 20, 0, 0)
    assert resolved == expected and machines == 1


def metadata(box, labels, generated=False):
    box.refresh()
    wire = api("sandboxes/" + box.name)
    attributes = ["id", "name", "machine", "state", "labels", "cpu", "memory", "disk"]
    times = ["created_at", "used_at", "restarted_at", "copied_at"]
    print("v3", {k: wire.get(k) for k in [*attributes, *times, "sleep_after", "remove_after"]})
    for k in attributes:
        assert getattr(box, k) == wire[k]
    for k in times:
        assert getattr(box, k) == (None if wire.get(k) is None else datetime.fromtimestamp(wire[k]/1000, timezone.utc))
    assert (box.cpu, box.memory, box.disk) == (2, 4 << 30, 20 << 30)
    assert (box.state, box.machine, box.labels) == ("running", "0000000000000001", labels)
    assert (box.sleep_after, box.remove_after) == ("10m", "1d" if generated else None)
    assert wire["sleep_after"] == 600000 and wire.get("remove_after") == (86400000 if generated else None)
    assert box.name and box.used_at >= box.created_at


def context(cluster):
    before = {b.id for b in cluster.sandboxes.list()}
    with cluster.sandboxes.create() as box:
        present = {b.id for b in cluster.sandboxes.list()}
        assert present == before | {box.id} and len(present) == len(before) + 1
        attempt("generated defaults", metadata, box, {}, True)
        box.write("/root/hello.tar", Path("hello-world.tar").read_bytes())
        loaded = box.run("timeout 60 sh -c 'until docker info >/dev/null 2>&1; do sleep .2; done' && docker load -i /root/hello.tar")
        assert loaded.exit_code == 0
        reply = box.run("uname -a && docker run --rm hello-world")
        print("hello", reply.exit_code, "Linux" in reply.output, "Hello from Docker!" in reply.output)
        assert not reply.exit_code and "Linux" in reply.output and "Hello from Docker!" in reply.output
    assert {b.id for b in cluster.sandboxes.list()} == before


def prepare(cluster):
    first = cluster.sandboxes.create("fix-123", **OPTIONS)
    print("named state", first.state)
    return first


def reuse(cluster, box):
    nonce = box.read("/app/nonce")
    with cluster.sandboxes.create("reuse", **OPTIONS) as second:
        assert second.id != box.id and len(nonce.strip()) == 36 and nonce == second.read("/app/nonce")
        matches = {b.id for b in cluster.sandboxes.list(labels=LABELS)}
        assert matches == {box.id, second.id} and not cluster.sandboxes.list(labels=OTHER)
    assert [b.id for b in cluster.sandboxes.list(labels=LABELS)] == [box.id]


def commands(box, ids):
    r = box.run("npm test", cwd="/app", timeout="10m")
    ids["test"] = r.id
    print("test", r.exit_code, "stdout", "checking cart" in r.stdout,
          "stderr", "2 failed" in r.stderr, "ordered", r.output.find("checking cart") < r.output.find("2 failed"))
    assert r.exit_code == 1 and not r.timed_out
    assert "checking cart" in r.stdout and "2 failed" in r.stderr
    assert 0 <= r.output.find("checking cart") < r.output.find("2 failed")


def stream(box, ids):
    lines = box.run("npm run build", cwd="/app", stream=True)
    ids["build"] = lines.id
    output = "".join(line.text for line in lines)
    print("build", lines.exit_code, "ordered", 0 <= output.find("building") < output.find("built"))
    assert lines.exit_code == 0 and 0 <= output.find("building") < output.find("built")


def background(box, ids):
    server = box.start("npm run dev", cwd="/app")
    ids["dev"] = server.id
    try:
        wait(lambda: "listening" in server.logs(tail=50))
        server.write("rs\n")
        wait(lambda: "ack-rs" in server.logs())
    finally:
        server.stop()
    status = server.wait()
    print("stopped", status.exit_code)
    assert status.exit_code is not None and not status.timed_out


def history(box, ids):
    rows = {r.id: r for r in box.commands.list()}
    print("reconnected", len(rows), "commands")
    assert set(ids) == {"test", "build", "dev"}
    assert rows[ids["test"]].exit_code == 1 and "2 failed" in rows[ids["test"]].output
    assert rows[ids["build"]].exit_code == 0 and "built" in rows[ids["build"]].output
    assert rows[ids["dev"]].exit_code is not None and "ack-rs" in rows[ids["dev"]].output


def shell(box):
    session = box.shell()

    def bash(command):
        r = session.run(command, timeout="2m")
        return f"exit {r.exit_code}\n{r.output[-30_000:]}"

    assert bash("cd /app && item=cart && greet() { echo found; }") == "exit 0\n"
    assert bash('pwd; echo "$item"; greet') == "exit 0\n/app\ncart\nfound\n"


def python(box):
    start = box.python("import pandas as pd; df = pd.read_csv('/app/sales.csv')")
    r = box.python("df.groupby('month').total.sum().plot(); df.total.sum()")
    print("Python exits", start.exit_code, r.exit_code, "sum 42", r.value == 42, "PNG bytes", [len(p) for p in r.images])
    assert start.exit_code == r.exit_code == 0 and r.value == 42 and not r.error
    assert len(r.images) == 1 and r.images[0].startswith(PNG)


def files(box):
    box.write("/app/.env", "MODE=test\n")
    assert box.read("/app/.env") == "MODE=test\n"
    assert json.loads(box.read("/app/package.json"))["name"] == "shop"
    box.edit("/app/cart.js", old="qty - 1", new="qty")
    assert "(qty) !== 2" in box.read("/app/cart.js")
    box.upload("./shop", "/app")
    entries = {item.name for item in box.files("/app")}
    assert {"change", "cart.js", "dist", ".env"} <= entries and box.read("/app/change") == "cart fixed\n"
    box.download("/app/dist", "./dist")
    assert Path("dist/proof").read_text() == "done\n"


def site(box):
    box.write("/app/index.html", SITE)
    web = box.start("exec python3 -u -m http.server 3000", cwd="/app")
    wait(lambda: "Serving HTTP" in web.logs())
    return web


def forward(box):
    with box.forward(3000) as f:
        with urlopen(f"http://{f.host}:{f.port}/", timeout=12) as res:
            assert res.status == 200 and res.read().decode() == SITE
    assert f.closed


def no_domain(box):
    try:
        box.url(3000)
    except ValidationError as exc:
        print("no domain", exc.status, "forward advice", "forward" in exc.message)
        assert exc.status == 400 and "forward" in exc.message
    else:
        raise AssertionError()


def visit(host, path="/", cookie=None):
    """A new visitor: its own TLS connection to the ingress, with the wildcard checked for this name."""
    ctx = ssl.create_default_context(cafile="web-root.crt")
    with closing(http.client.HTTPConnection(host, timeout=30)) as conn:
        conn.sock = ctx.wrap_socket(socket.create_connection((EDGE, 443), 10), server_hostname=host)
        conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        reply = conn.getresponse()
        return reply.status, reply.headers, reply.read().decode()


def urls(box):
    hostname = f"{box.name}-3000.{DOMAIN}"
    link = urlsplit(box.url(3000))
    print("private", link.scheme, link.netloc, link.path, "query", list(parse_qs(link.query)))
    assert (link.scheme, link.netloc, link.path) == ("https", hostname, "/") and list(parse_qs(link.query)) == ["nca"]

    # The ingress loads a new domain within seconds. Only the link tells a loaded one from an unknown one.
    seen = []

    def opened():
        try:
            answer = visit(hostname, "/?" + link.query)[0]
        except OSError as exc:
            answer = type(exc).__name__
        if answer not in seen:
            seen.append(answer)
        return answer == 303
    try:
        wait(opened)
    finally:
        print("answers to the link until the first success", seen)
    status, headers, _ = visit(hostname, "/?" + link.query)
    jar = SimpleCookie(headers.get("Set-Cookie", ""))
    cookie = "; ".join(f"{item.key}={item.value}" for item in jar.values())
    print("with the link", status, "to", headers.get("Location"), "cookies", len(jar))
    assert status == 303 and headers["Location"] == "/" and len(jar) == 1
    status, _, page = visit(hostname, cookie=cookie)
    print("whoever has the link", status, "page", page == SITE)
    assert status == 200 and page == SITE
    status, _, page = visit(hostname)
    print("without the link", status, "page", page == SITE)
    assert status == 404 and page != SITE
    public = box.url(3000, public=True)
    print("public", public)
    assert public == f"https://{hostname}/"
    status, _, page = visit(hostname)
    print("everybody", status, "page", page == SITE)
    assert status == 200 and page == SITE


def desktop(box):
    with box.browser() as browser, sync_playwright() as p:
        page = p.chromium.connect_over_cdp(browser.cdp_url, timeout=30000).contexts[0].pages[0]
        page.goto("http://localhost:3000")
        print("Playwright shop", page.title() == "shop")
        assert page.title() == "shop"
        page.bring_to_front()
        png = box.screen.screenshot()
        box.screen.click(640, 380)
        box.screen.type("running shoes")
        box.screen.key("Enter")
        box.screen.scroll(640, 380, down=3)
        page.wait_for_timeout(350)
        event = page.evaluate("[clicks, enters, wheels, document.querySelector('input').value === 'running shoes']")
        print("PNG bytes", len(png), "click enter wheel typed", event)
        assert png.startswith(PNG) and event[:2] == [1, 1] and event[2] >= 1 and event[3]


def forked(copy, idea):
    # No call to browser() here. An HTTP query on CDP inspects the existing page.
    result = copy.run("""set -eu
curl -fs --max-time 10 http://127.0.0.1:3000/ | grep -q '<title>shop'
curl -fs --max-time 10 http://127.0.0.1:9222/json/list | grep -q 'localhost:3000'
grep -q 'cart fixed' /app/change
test ! -f /app/idea
echo """ + str(idea) + " > /app/idea && cat /app/idea", timeout="35s")
    print("fork", idea, copy.state, "exit", result.exit_code, "own marker", result.stdout.strip() == str(idea))
    assert result.exit_code == 0 and result.stdout.strip() == str(idea)


def forks(box):
    ideas = range(5)
    with ExitStack() as copies:
        tries = []
        for i in ideas:
            child = attempt(f"fork {i}", box.fork)
            if child is not None:
                copies.enter_context(child)
            tries.append(child)
        for idea, copy in zip(ideas, tries):
            if copy:
                attempt(f"agent {idea}", forked, copy, idea)
        live = {copy.id for copy in tries if copy and copy.refresh().state == "running"}
        print("unique live children", len(live))
        assert len(live) == 5 and box.id not in live
        assert box.run("test ! -f /app/idea").exit_code == 0


def lifecycle(cluster, box):
    receipt = box.save("python-ml")
    print("saved bytes", receipt.size, "stored", receipt.stored, "team", receipt.labels == LABELS)
    assert receipt.name == "python-ml" and receipt.labels == LABELS and not receipt.stored
    assert cluster.sandboxes.snapshots.list(labels=LABELS) == [receipt]
    assert cluster.sandboxes.snapshots.list(labels=OTHER) == []


def restore(cluster):
    with cluster.sandboxes.create("other", snapshot="python-ml") as restored:
        r = restored.run("grep -q 'cart fixed' /app/change && ! curl --max-time 4 -fs http://localhost:3000")
        print("restored disk without live server", r.exit_code == 0)
        assert r.exit_code == 0


def denied(call):
    try:
        call()
    except (ForbiddenError, NotFoundError) as exc:
        print("denied", exc.status)
        assert exc.status in (403, 404)
    else:
        raise AssertionError()


def control(cluster, box):
    token = cluster.tokens.create(scope="sandbox", labels=OTHER)
    try:
        with client(token.value) as other:
            # Use the same handle class and metadata as get(), but the other team's
            # transport. Attempt a real command even when lookup is hidden.
            target = Sandbox(other._transport, api("sandboxes/" + box.name))
            attempt("other get", denied, lambda: other.sandboxes.get(box.name))
            attempt("other run", denied, lambda: target.run("touch /app/forbidden"))
            attempt("other snapshot", denied, lambda: other.sandboxes.create("stolen", snapshot="python-ml"))
            assert "stolen" not in {row.name for row in cluster.sandboxes.list()}
            assert box.run("test ! -e /app/forbidden").exit_code == 0
    finally:
        cluster.tokens.revoke(token.id)


def remove_snapshot(cluster):
    cluster.sandboxes.snapshots.remove("python-ml")
    assert not cluster.sandboxes.snapshots.list()


def resize(box):
    revised = box.resize(cpu=3, memory="5Gi", disk="21Gi")
    print("resized", revised.state, revised.cpu, revised.memory, revised.disk)
    assert (revised.cpu, revised.memory, revised.disk, revised.state) == (3, 5 << 30, 21 << 30, "running")


def sleep(box):
    box.sleep()
    print("manual sleep", box.state)
    assert box.state == box.refresh().state == "asleep"


def group(admin, key):
    ids = {}
    with client(key) as initial:
        first = attempt("named setup", prepare, initial)
        if first:
            attempt("named defaults", metadata, first, LABELS)
            attempt("setup reuse and label filtering", reuse, initial, first)
            attempt("failing command", commands, first, ids)
            attempt("stream", stream, first, ids)
            attempt("write and stop", background, first, ids)
    # A separate client, with no inherited command connection.
    box = attempt("get fix-123", admin.sandboxes.get, "fix-123")
    if not box or box.state != "running":
        # Continue independent examples even if the shop setup failed.
        box = admin.sandboxes.create("examples", labels=LABELS, files={"/app/sales.csv": "month,total\n1,10\n2,32\n"})
    else:
        assert first is not None and box.id == first.id
        attempt("reconnect history", history, box, ids)
    for check in [shell, python, files, site, forward, no_domain, desktop, forks]:
        attempt(check.__name__, check, box)
    # The private release cluster has no S3 role. Save before declaring
    # a store so the snapshot is local to this host.
    attempt("save and list", lifecycle, admin, box)
    attempt("cross-team controls", control, admin, box)
    attempt("restore saved disk", restore, admin)
    attempt("remove snapshot", remove_snapshot, admin)
    attempt("resize", resize, box)
    attempt("explicit sleep", sleep, box)
    attempt("remove handle", box.remove)
    assert all(row.id != box.id for row in admin.sandboxes.list())


def shared(admin):
    """A domain and a store are declared last: the bucket is out of reach, so no disk may depend on it."""
    attempt("deploy with Sandboxes", deploy, True)
    with admin.sandboxes.create("fix-123", labels=LABELS, files={"/app/change": "cart fixed\n"}) as box:
        site(box)
        attempt("private and public URL", urls, box)
    assert not admin.sandboxes.list()


@contextmanager
def endpoints(cluster):
    values = {name: secrets.token_hex(24) for name in ("anthropic", "github")}
    for name, value in values.items():
        cluster.secrets.set(name, value)
    proc = sp.Popen(["nsenter", "--net=/run/netns/pybox-origin",
                     "python3", "-I", "-B", "-u", HERE / "listener.py"], stdin=sp.PIPE, stdout=sp.PIPE)
    try:
        proc.stdin.write(json.dumps(values).encode() + b"\n")
        proc.stdin.close()
        assert proc.stdout.readline() == b"ready\n"
        # The host and the port that the example leaves out answer as well, to anyone the firewall lets through.
        other = sp.run(["curl", "-sS", "--max-time", "10", "--cacert", "ca.crt", "https://gist.github.com/user"],
                       capture_output=True, text=True)
        port = socket.create_connection(("10.0.5.20", 5433), 10).recv(80)
        print("from the machine itself: unlisted host", other.returncode, other.stdout, other.stderr.strip(),
              "unlisted port", port)
        assert other.stdout == "denied" and port == b"listed\n"
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def agent(cluster):
    with cluster.sandboxes.create("worker-7", setup=AGENT, env={
        "ANTHROPIC_API_KEY": Secret("anthropic", only_for=["api.anthropic.com"])
    }) as box:
        box.upload("./shop", "/app")
        r = box.run("claude -p 'write the release notes'", cwd="/app")
        print("local agent", r.exit_code, "authenticated notes", r.stdout == "notes: cart fixed\n")
        assert not r.exit_code and r.stdout == "notes: cart fixed\n"


# Answers every line, so one connection can carry many exchanges.
DATABASE = """
import socketserver
class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            self.wfile.write(b"db " + line)
class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True
server = Server(("0.0.0.0", 5432), Handler)
print("ready", flush=True)
server.serve_forever()
"""
# Six exchanges on one connection over five seconds, then three new connections.
QUERY = """
import socket, sys, time
def ask(s, text):
    s.sendall(text.encode() + b"\\n")
    print(s.makefile().readline().strip(), flush=True)
def connect():
    return socket.create_connection((sys.argv[1], 5432), 8)
s = connect()
for i in range(6):
    ask(s, f"kept {i}")
    time.sleep(1)
for i in range(3):
    ask(connect(), f"new {i}")
"""
ANSWERS = [f"db kept {i}" for i in range(6)] + [f"db new {i}" for i in range(3)]


def redirects():
    """ICMP redirects that the kernel of this network sent. An app beside the sandbox makes it send them."""
    names, values = [line.split() for line in Path("/proc/self/net/snmp").read_text().splitlines()
                     if line.startswith("Icmp:")]
    return int(values[names.index("OutRedirects")])


@contextmanager
def application(cluster):
    """The app of the example. The runtime double starts no container: this listener has the app's address on nca0."""
    # A grant opens the port that the app declares and no other one.
    cluster.deploy(App("db", image="busybox:latest", port=5432, env={"FIXTURE_ROLE": "db"}))
    wait(lambda: Path("pod-db").exists() and Path("pod-db").read_text())
    ip = Path("pod-db").read_text()
    run = lambda *args: sp.run(args, check=True)
    inside = ["ip", "-n", "pybox-db"]
    proc = None
    run("ip", "netns", "add", "pybox-db")
    try:
        run("ip", "link", "add", "pybox-db", "type", "veth", "peer", "name", "eth0", "netns", "pybox-db")
        run("ip", "link", "set", "pybox-db", "master", "nca0", "up")
        run(*inside, "addr", "add", ip + "/24", "dev", "eth0")
        run(*inside, "link", "set", "eth0", "mtu", "1420", "up")
        run(*inside, "route", "add", "default", "via", Path("gateway").read_text())
        proc = sp.Popen(["nsenter", "--net=/run/netns/pybox-db", "python3", "-I", "-u", "-c", DATABASE], stdout=sp.PIPE)
        assert proc.stdout.readline() == b"ready\n"
        answer = sp.run([sys.executable, "-I", "-c", QUERY, ip], capture_output=True, text=True)
        print("from the machine itself: app db", answer.stdout.splitlines() == ANSWERS, answer.stderr[-300:])
        assert answer.stdout.splitlines() == ANSWERS
        yield
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=10)
        run("ip", "netns", "del", "pybox-db")


def query(box):
    box.write("/tmp/query.py", QUERY)
    return box.run("timeout 60 python3 /tmp/query.py db.internal")


def read_port(box, port):
    """What the guest receives. The proxy may accept a connection that it then refuses, and close it without a byte."""
    return box.run(f"""python3 -c 'import socket; s = socket.create_connection(("10.0.5.20", {port}), 8); print(s.recv(80).decode().strip())'""")


def listed(cluster):
    with cluster.sandboxes.create(
        internet=["github.com", "api.github.com", "*.npmjs.org", "10.0.5.20:5432"],
        connects_to=["db"],
        env={"GITHUB_TOKEN": Secret("github", only_for=["api.github.com", "github.com"])},
    ) as box:
        # Isolated resolver fixture for the sample curl commands.
        bind = box.run("echo '11.55.0.1 github.com api.github.com gist.github.com registry.npmjs.org' >> /etc/hosts")
        standin = box.run("echo $GITHUB_TOKEN")
        masked = bool(re.fullmatch(r"nca-secret-[0-9a-f]{64}\n", standin.output))
        sample = box.run('curl -s -H "Authorization: Bearer $GITHUB_TOKEN" https://api.github.com/user')
        allowed = box.run('curl -s -H "Authorization: Bearer $GITHUB_TOKEN" https://github.com/user')
        wild = box.run("curl -s https://registry.npmjs.org/wild")
        private = read_port(box, 5432)
        print("curl sees", box.run("curl -sS -o /dev/null -w 'HTTP/%{http_version} %{http_code}' https://api.github.com/user").output)
        before = redirects()
        db = query(box)
        print("app at db.internal", db.exit_code, db.output.splitlines(), "redirects held back", redirects() - before)
        # Only these: a name beside the listed ones and another port of the listed address. Both send every caller
        # some bytes, so an empty answer means that the guest did not reach them.
        other = box.run('curl -s --max-time 15 -H "Authorization: Bearer $GITHUB_TOKEN" https://gist.github.com/user')
        port = read_port(box, 5433)
        print("stand-in", masked, "resolver", bind.exit_code, "example", sample.exit_code, repr(sample.output),
              "github.com", repr(allowed.output), "wildcard", repr(wild.output), "port", repr(private.output))
        print("unlisted name", other.exit_code, repr(other.stdout), "unlisted port", port.exit_code, repr(port.stdout))
        assert masked and bind.exit_code == 0
        assert sample.exit_code == 0 and sample.output == "user"
        assert allowed.output == "user" and wild.output == "wild" and private.output == "listed\n"
        assert not other.stdout and not port.stdout.strip()
        assert db.exit_code == 0 and db.output.splitlines() == ANSWERS
    with cluster.sandboxes.create(internet=False) as box:
        web = box.run("curl -sk --max-time 10 --resolve github.com:443:11.55.0.1 https://github.com/user")
        port = read_port(box, 5432)
        db = query(box)
        print("internet=False: web", web.exit_code, repr(web.stdout), "port", port.exit_code, repr(port.stdout),
              "app without a grant", db.exit_code, repr(db.stdout), db.stderr.strip().splitlines()[-1:])
        assert not web.stdout and not port.stdout.strip() and not db.stdout


def lifetime(cluster):
    box = cluster.sandboxes.create("dev", sleep_after="1h", remove_after="30d")
    print("lifetimes", box.sleep_after, box.remove_after, box.state)
    assert (box.sleep_after, box.remove_after, box.state) == ("1h", "30d", "running")
    cluster.sandboxes.remove("dev")
    assert all(b.name != "dev" for b in cluster.sandboxes.list())


def image_files(cluster):
    with cluster.sandboxes.create(image=Path("image").read_text().strip(),
                                   files={"/root/seed": "one"}, sleep_after=None, remove_after=None) as box:
        print("explicit image", box.state, "timers", box.sleep_after, box.remove_after)
        assert box.sleep_after is box.remove_after is None and box.files.read("/root/seed") == "one"


@contextmanager
def ingress():
    proc = sp.Popen([sys.executable, "-I", "-B", DAEMON / "VBOX-019/ingress.py"], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        wait(lambda: Path("/run/nca-ingress/1.sock").is_socket() or proc.poll() is not None)
        assert proc.poll() is None
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=12)


def main(part):
    Path("shop").mkdir()
    Path("shop/change").write_text("cart fixed\n")
    Path("fullchain.pem").write_bytes(Path("web.crt").read_bytes() + Path("web-root.crt").read_bytes())
    isolated()
    with ingress(), controller() as key, client(key) as admin:
        os.environ.update(NCA_ENDPOINT=ENDPOINT, NCA_API_KEY=key)
        try:
            stored = admin.certificates.add("fullchain.pem", "web.key")
            print("wildcard", *stored.domains, stored.state)
            if part == "dry":
                assert Path("aws-image").read_text().strip().encode() in Path("host").read_bytes()
                assert re.fullmatch(r"127\.0\.0\.1:\d+/wp1/base@sha256:[0-9a-f]{64}\n", Path("image").read_text())
                print("hello-world", Path("hello-world.tar").stat().st_size)
                with sync_playwright() as p:
                    print("Playwright", p.chromium.name)
                with endpoints(admin), application(admin):
                    return not FAILURES
            if part == "list":
                with endpoints(admin), application(admin):
                    attempt("allowlist", listed, admin)
                print("remaining guests", len(admin.sandboxes.list()))
                return not FAILURES
            attempt("deploy without Sandboxes", deploy, False)
            attempt("generated context and cleanup", context, admin)
            attempt("lifetime and collection removal", lifetime, admin)
            attempt("explicit image, files and no timers", image_files, admin)
            with endpoints(admin):
                attempt("guest agent", agent, admin)
                with application(admin):
                    attempt("allowlist", listed, admin)
            attempt("named examples", group, admin, key)
            attempt("sandbox domain", shared, admin)
            attempt("machines at the end", asked, admin)
            print("remaining guests", len(admin.sandboxes.list()))
        finally:
            os.environ.pop("NCA_API_KEY")
    return not FAILURES


if __name__ == "__main__":
    success = attempt("fixture" if sys.argv[1] == "dry" else "controller", main, sys.argv[1])
    print("failed observations", FAILURES)
    sys.exit(0 if success and not FAILURES else 1)
