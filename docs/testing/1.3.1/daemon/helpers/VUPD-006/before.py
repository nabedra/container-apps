"""What exists before the move, made and read with the SDK of 1.2.12. Both SDKs have one name, so this is a process of its own.

    before.py make      the machines' labels, secrets, usage webhook, limits, apps and a token
    before.py read      what the old SDK reads of them, as JSON
    before.py again     deploys the app of the route again as it was
    before.py note N    a new version of the app with a disk on machine N
"""
import json
import os
from pathlib import Path
import sys
import time

from nabedra_container_apps import App, Autoscale, Cluster, Route, Secret, UsageWebhook, Volume

SUBNET, LIVE = os.environ["FIX_SUBNET"], Path(os.environ["FIX_WORK"])
BUSYBOX, PYTHON = (f"{SUBNET}.29:5000/live/{name}" for name in ("busybox:stable", "python:slim"))
SMALL = dict(reserved_cpu=.1, max_cpu=.4, reserved_memory="64Mi", max_memory="128Mi", stop_timeout="1s")
PAGE = 'mkdir -p /tmp/www; echo "$VERSION" > /tmp/www/index.html; exec httpd -f -p 8080 -h /tmp/www'
FILES = """if ! test -s /data/deep/c; then
    mkdir -p /data/deep
    for f in a b deep/c; do head -c 200000 /dev/urandom > /data/$f; done
    sync
fi
"""
# About 1% of a CPU, so that the CPU that the usage records count is worth a comparison.
BUSY = "(while :; do i=0; while [ $i -lt 4000 ]; do i=$((i+1)); done; sleep 1; done) &\n"
SERVER = """
import http.server, os, time
version = os.environ["VERSION"]
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if version.startswith("hang") and self.path != "/health":
            time.sleep(600)
        self.send_response(500 if version.startswith("bad") and self.path != "/health" else 200)
        self.send_header("Content-Length", str(len(version)))
        self.end_headers()
        self.wfile.write(version.encode())
    def log_message(self, *args):
        pass
class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128
Server(("", 8080), Handler).serve_forever()
"""


def page(name, version="v1", script="", **more):
    return App(name, image=BUSYBOX, command=["sh", "-ec", script + PAGE], env={"VERSION": version}, port=8080, **{**SMALL, **more})


def disk():
    return {"/data": Volume("disk", type="local", size="64Mi")}


def note(n, version="v1"):
    return page(f"note-{n}", version, FILES, volumes=disk(), requires={"host": f"m{n}"})


def web():
    return page("web", script=FILES + BUSY, scale=4, labels={"team": "blue"}, volumes=disk(),
                routes=[Route("web.test", https=False)])


def front(version="v1", name="front"):
    """Its versions: v... answers, bad... answers 500, hang... never answers. Each says that it is healthy."""
    return App(name, image=PYTHON, command=["python", "-uc", SERVER], env={"VERSION": version}, port=8080, health="/health",
               scale=3, routes=[Route(name + ".test", https=False)], **SMALL)


def store(version="v1", script=FILES):
    return page("store", version, script, volumes=disk(), routes=[Route("store.test", https=False)])


def wait(what, look, seconds=180):
    end = time.monotonic() + seconds
    while not (found := look()):
        if time.monotonic() > end:
            raise TimeoutError(what)
        time.sleep(.5)
    return found


def waiting(c, app):
    """Why pods of the app are pending: what they say and what the app's status says."""
    return " | ".join(str(m) for m in [p.message for p in c.apps.pods(app) if not p.ready] + [c.apps.status(app).message] if m)


def make(c):
    started = time.monotonic()
    hosts = {int(m.address.split(":")[0].split(".")[-1]) - 10: m.id for m in c.machines.list()}
    for n in (4, 5):
        c.machines.label(hosts[n], {"host": f"m{n}"})
    c.secrets.set("usage-key", "dummy-live-secret")  # what the receiver of VUSE-001 knows
    c.secrets.set("greeting", "hello-from-1.2.12")
    c.deploy(UsageWebhook(url=f"https://{SUBNET}.41:8443/", secret=Secret("usage-key"), every="10s"))
    print("usage receiver:", test := c.usage.test())
    assert test.ok, test
    c.quotas.set({"team": "blue"}, cpu=2, memory="1Gi", pods=4)
    c.quotas.set({"environment": "production"}, cpu=2)
    c.quotas.set({"environment": "staging"}, cpu=4)
    wide = dict(reserved_cpu=.25, max_cpu=1)
    first = c.deploy(
        web(), front(), store(), note(4), note(5),
        page("crowd", scale=2, labels={"environment": "staging"}, **wide),
        App("sleeper", image=BUSYBOX, command=["sh", "-ec", PAGE], env={"VERSION": Secret("greeting")}, port=8080,
            scale=Autoscale(min=0, max=1, scale_down_cooldown="30s"), routes=[Route("sleeper.test", https=False)], **SMALL))
    c.deploy(page("shop", scale=3, labels={"environment": "production"}, **wide))
    first.wait_ready(timeout="180s")
    c.quotas.set({"environment": "staging"}, cpu=1)
    wait("two pods of shop, and the third held back", lambda: sum(p.ready for p in c.apps.pods("shop")) == 2
         and "environment=production" in waiting(c, "shop"))
    token = c.tokens.create(scope="deploy", workloads=["app/web"])
    (LIVE / "scoped").write_text(token.value)  # 0600: run.sh sets the umask
    wait("sleeper asleep", lambda: "sleeping" in str(c.apps.status("sleeper").message) and not c.apps.pods("sleeper"))
    print("made in s", round(time.monotonic() - started))


def read(c):
    plain = lambda rows: sorted((json.loads(json.dumps(vars(r) if hasattr(r, "__dict__") else r, default=str)) for r in rows), key=str)
    return {
        "apps": {a.to_dict()["id"]: a.to_dict() for a in c.apps.list() if not a.to_dict()["id"].startswith(("rolling", "early", "plain"))},
        "limits": [[q.key, q.value, q.cpu, q.memory, q.pods] for q in c.quotas.list() if q.key != "early"],
        "tokens": [[t.id, t.scope, list(t.workloads), dict(t.labels), str(t.expires_at)] for t in c.tokens.list()],
        "secrets": [[s.id, s.version, str(s.updated_at)] for s in c.secrets.list()],
        "volumes": plain([str(v) for v in c.volumes.list()]),
    }


def main(command, *rest):
    with Cluster(f"https://{SUBNET}.11:7400", api_key=(LIVE / "api_key").read_text().strip(), timeout="60s") as c:
        if command == "make":
            make(c)
        elif command == "read":
            print(json.dumps(read(c), sort_keys=True))
        elif command == "again":
            print(c.deploy(web()).action)
        elif command == "note":
            began = time.monotonic()
            state = c.deploy(note(int(rest[0]), "v2")).wait_ready(timeout="90s").state
            print(state, round(time.monotonic() - began, 1))


if __name__ == "__main__":
    main(*sys.argv[1:])
