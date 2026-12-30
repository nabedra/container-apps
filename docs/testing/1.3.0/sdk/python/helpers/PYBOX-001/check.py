"""PYBOX-001. One pass over plan sections 1–6, via the real v3 server."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import subprocess as sp
import sys
import time
import traceback
from urllib.request import urlopen
from urllib.parse import urlsplit, parse_qs

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller, api
from nabedra_container_apps import (
    App, Cluster, MachineScale, Sandbox, Sandboxes, Secret, aws, ForbiddenError,
    NotFoundError, ValidationError,
)

ENDPOINT = "10.90.23.1:7400"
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
        reason = next((part for part in (
            "sandbox network unavailable", "setup failed", "sandbox did not start",
            "sandbox assignment ended", "not enough room", "sandbox failed",
            "no machine", "no domain", "requires", "not ready", "sandbox snapshot",
            "unknown outcome", "cannot start Chromium", "no longer exists",
        ) if part in str(exc)), "-")
        print("error", label, type(exc).__name__, getattr(exc, "status", None),
              getattr(exc, "code", None), reason,
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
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
        options = [Sandboxes(domain="box.example.com", store=aws.Bucket("acme-sandboxes"))] if configured else []
        receipt = cluster.deploy(MachineScale(min=1, max=20),
                                 aws.Machines(["m8i.large", "m8i.2xlarge"]), *options)
        kinds = sorted(c.kind for c in receipt.changes)
        print("revision", receipt.revision, "changes", kinds)
        if configured:
            assert kinds == ["sandboxes"]
            diff = next(c.diff for c in receipt.changes if c.kind == "sandboxes")
            assert "acme-sandboxes" in str(diff) and "box.example.com" in str(diff)
        else:
            assert kinds == ["job", "machine_scale"]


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
        box.write("/root/hello.tar", Path("../stage/hello-world.tar").read_bytes())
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


def urls(box):
    link = urlsplit(box.url(3000))
    public = box.url(3000, public=True)
    hostname = f"{box.name}-3000.box.example.com"
    assert (link.scheme, link.netloc, link.path) == ("https", hostname, "/")
    assert parse_qs(link.query).get("nca") and public == f"https://{hostname}/"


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
    attempt("deploy with Sandboxes", deploy, True)
    attempt("URL shapes", urls, box)
    attempt("resize", resize, box)
    attempt("explicit sleep", sleep, box)
    attempt("remove handle", box.remove)
    assert all(row.id != box.id for row in admin.sandboxes.list())


@contextmanager
def endpoints(cluster):
    values = {name: secrets.token_hex(24) for name in ("anthropic", "github")}
    for name, value in values.items():
        cluster.secrets.set(name, value)
    proc = sp.Popen(["nsenter", "--net=/run/netns/" + os.environ["ORIGIN"],
                     "python3", "-I", "-B", "-u", HERE / "listener.py"], stdin=sp.PIPE, stdout=sp.PIPE)
    try:
        proc.stdin.write(json.dumps(values).encode() + b"\n")
        proc.stdin.close()
        assert proc.stdout.readline() == b"ready\n"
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


def listed(cluster):
    cluster.deploy(App("db", image="busybox:latest"))
    with cluster.sandboxes.create(
        internet=["github.com", "*.npmjs.org", "10.0.5.20:5432"],
        connects_to=["db"],
        env={"GITHUB_TOKEN": Secret("github", only_for=["api.github.com", "github.com"])},
    ) as box:
        standin = box.run("echo $GITHUB_TOKEN")
        masked = bool(re.fullmatch(r"nca-secret-[0-9a-f]{64}\n", standin.output))
        # Isolated resolver fixture for the sample curl commands.
        bind = box.run("echo '11.55.0.1 github.com api.github.com registry.npmjs.org' >> /etc/hosts")
        sample = box.run('curl -s -H "Authorization: Bearer $GITHUB_TOKEN" https://api.github.com/user', timeout="20s")
        allowed = box.run('curl -fsS --http1.1 -H "Authorization: Bearer $GITHUB_TOKEN" https://github.com/user', timeout="20s")
        wild = box.run("curl -fsS --http1.1 https://registry.npmjs.org/wild", timeout="20s")
        private = box.run("""python3 -c 'import socket; print(socket.create_connection(("10.0.5.20",5432),10).recv(80).decode().strip())'""")
        print("stand-in", masked, "resolver", bind.exit_code, "example curl", sample.exit_code,
              "example authenticated", sample.stdout == "user", "listed authenticated", allowed.stdout == "user",
              "wildcard", wild.stdout == "wild", "port", private.stdout == "listed\n")
        assert masked and bind.exit_code == 0 and allowed.stdout == "user" and wild.stdout == "wild"
        assert private.stdout == "listed\n"
        # only_for cannot grant api.github.com network access.
        assert sample.exit_code != 0 and not sample.stdout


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


def main():
    Path("shop").mkdir()
    Path("shop/change").write_text("cart fixed\n")
    with controller() as key, client(key) as admin:
        os.environ.update(NCA_ENDPOINT=ENDPOINT, NCA_API_KEY=key)
        try:
            attempt("deploy without Sandboxes", deploy, False)
            attempt("generated context and cleanup", context, admin)
            attempt("lifetime and collection removal", lifetime, admin)
            attempt("explicit image, files and no timers", image_files, admin)
            with endpoints(admin):
                attempt("guest agent", agent, admin)
                attempt("allowlist", listed, admin)
            attempt("named examples", group, admin, key)
            print("remaining guests", len(admin.sandboxes.list()))
        finally:
            os.environ.pop("NCA_API_KEY")
    return not FAILURES


if __name__ == "__main__":
    success = attempt("controller", main)
    print("failed observations", FAILURES)
    sys.exit(0 if success else 1)
