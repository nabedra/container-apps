"""The machines, clients, release source and load of a run. It judges nothing. run.sh sets the environment."""
import http.client
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from nabedra_container_apps import Cluster  # noqa: E402

PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
LIVE, BUILD, OUT = (Path(os.environ[name]) for name in ("FIX_WORK", "BUILD", "RECORD_OUT"))
SHARED = LIVE / "shared/final"
FROM, TARGET = (os.environ.get(name, version) for name, version in (("FROM", "1.2.12"), ("TARGET", "1.3.1")))
OLD = BUILD / f"src-{FROM}/sdk/python"
API = (LIVE / "api_key").read_text().strip()
CONTROLLERS, WORKERS, ALL = {1, 2, 3}, {4, 5}, {1, 2, 3, 4, 5}
now = time.monotonic


def invoke(*args, env=None, timeout=200):
    done = sp.run([str(a) for a in args], stdin=sp.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
    if done.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} exit {done.returncode}: {(done.stderr + done.stdout).strip()[-900:]}")
    return done.stdout.strip()


def machine(n, script, *args):
    return invoke("docker", "exec", f"{PREFIX}-m{n}", "sh", "-ec", script, "--", *args)


def client(n=1, timeout="90s", key=API):
    return Cluster(f"https://{SUBNET}.{10+n}:7400", api_key=key, timeout=timeout)


def old_sdk(*args):
    """before.py, in a process with the SDK of the old version."""
    env = {**os.environ, "PYTHONPATH": str(OLD / "src")}
    return invoke(sys.executable, HERE / "before.py", *args, env=env, timeout=600)


def number(address):
    return int(address.split(":")[0].split(".")[-1]) - 10


def source(*args):
    invoke("bash", SHARED / "source.sh", *args)


def events(c):
    return c._transport.paginate("/v3/events")


def until(what, look, seconds, pause=.5):
    end = now() + seconds
    while not (found := look()):
        if now() > end:
            raise TimeoutError(what)
        time.sleep(pause)
    return found


def daemon(n):
    """The daemon's process and when it started, in ticks of its machine."""
    return machine(n, 'p=$(systemctl show -P MainPID nca); echo "$p $(cut -d" " -f22 "/proc/$p/stat")"')


def containers(app=None):
    """Every pod container: machine, app, allocation, container, start, restarts, state and the files on its disk."""
    rows, on = [], set(invoke("docker", "ps", "--format", "{{.Names}}").split())
    for n in sorted(ALL):
        if f"{PREFIX}-m{n}" not in on:
            continue
        text = machine(n, r"""
for id in $(docker ps -aq --no-trunc --filter label=nca.alloc); do
    docker inspect -f '{{index .Config.Labels "nca.alloc"}} {{.Id}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}}' "$id" 2>/dev/null || continue
    docker exec "$id" sh -c 'cd /data 2>/dev/null && find . -type f | sort | xargs sha256sum' 2>/dev/null | sed 's/^/file /' || :
done""")
        for line in text.splitlines():
            word = line.split()
            if not word:  # `docker inspect` prints an empty line for a container that is gone by then
                continue
            if word[0] == "file":
                rows[-1]["files"][word[2]] = word[1]
            else:
                rows.append(dict(m=n, app=word[0].split("/")[0], alloc=word[0], id=word[1], started=word[2],
                                 restarts=int(word[3]), state=word[4], files={}))
    return [r for r in rows if app in (None, r["app"])]


def get(host, n=1, timeout=2.0):
    """One GET through the ingress of machine n: the status, the body and the seconds."""
    began, link = now(), http.client.HTTPConnection(f"{SUBNET}.{10+n}", 80, timeout=timeout)
    try:
        link.request("GET", "/", headers={"Host": host, "Connection": "close"})
        answer = link.getresponse()
        return answer.status, answer.read().decode(errors="replace").strip(), now() - began
    except OSError as exc:
        return type(exc).__name__, "", now() - began
    finally:
        link.close()


# ── the release source ──────────────────────────────────────────────────────────────────────────

def downloads(served):
    """The program's downloads from the release directory `served`: {machine: [its lines of the log]}."""
    rows = {}
    for line in (LIVE / "src/source/access.log").read_text().splitlines():
        row = json.loads(line)
        if row.get("path") == "/nca-linux-amd64" and row["served"].endswith("-" + served):
            rows.setdefault(number(row["client"]), []).append(row)
    return rows


# ── the load, with the clients of 1.2.4 and the SDK of the old version ──────────────────────────

class Load:
    def __init__(self, tag):
        self.tag, self.names = tag, []

    def start(self, name, *args, inside=None):
        """`inside`: the machine whose network the client uses, for an address of a pod."""
        network = f"container:{PREFIX}-m{inside}" if inside else PREFIX + "-net"
        invoke("docker", "run", "-d", "--name", f"{PREFIX}-load-{name}", "--network", network,
               "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{OLD}:/sdk:ro", "-v", f"{SHARED}:/fix:ro",
               "-v", f"{LIVE}/out:/out", "-v", f"{LIVE}/api_key:/key:ro", "-e", "PYTHONPATH=/sdk/src",
               "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable",
               "python:3.11-slim-bookworm", "python", "-u", "/fix/clients.py", *args, "--out", f"/out/{self.tag}-{name}.jsonl")
        self.names.append(name)

    def route(self, name, host, n):
        self.start(name, "requests", "--url", f"http://{SUBNET}.{10+n}/", "--host", host)

    def everything(self, pod):
        """The route through two ingress machines, a pod from another machine, and the deploys."""
        self.route("route-m1", "web.test", 1)
        self.route("route-m2", "web.test", 2)
        self.start("pod", "requests", "--url", f"http://{pod}:8080/", inside=1)
        self.start("deploy", "deploy", "--endpoint", f"https://{SUBNET}.12:7400", "--interval", "5")

    def stop(self):
        """{name: (summary, rows)}. Each log goes into OUT as one line per second."""
        invoke("bash", SHARED / "cluster.sh", "load", "stop", *self.names)
        found = {}
        for name in self.names:
            log = LIVE / f"out/{self.tag}-{name}.jsonl"
            rows = sorted(map(json.loads, log.read_text().splitlines()), key=lambda r: r["n"])
            found[name] = json.loads(Path(f"{log}.summary.json").read_text()), rows
            with open(OUT / f"{self.tag}-{name}.tsv", "w") as file:
                if "deploy_ok" in rows[0]:
                    fields = ("n", "app", "mono", "deploy_ok", "deploy_ms", "ready", "ready_ms", "ready_state", "error")
                    print(*fields, sep="\t", file=file)
                    for row in rows:
                        print(*(row.get(k) for k in fields), sep="\t", file=file)
                    continue
                print("second", "sent", "ok", "slowest_ms", "failures", sep="\t", file=file)
                seconds = {}
                for row in rows:
                    seconds.setdefault(int(row["mono"]), []).append(row)
                for second, part in sorted(seconds.items()):
                    bad = sorted({str(r["error"] or r["status"]) for r in part if not r["ok"]})
                    print(second, len(part), sum(r["ok"] for r in part), max(r["ms"] for r in part), "; ".join(bad), sep="\t", file=file)
        self.names = []
        return found


# ── the committed state of each controller ──────────────────────────────────────────────────────

TABLES = """
import hashlib, json, sqlite3, sys
db = sqlite3.connect("file:/d/state.db?mode=ro", uri=True, isolation_level=None)
if sys.argv[1:]:  # the negative control: one changed row, in a copy
    copy = sqlite3.connect(":memory:", isolation_level=None)
    db.backup(copy)
    copy.execute("UPDATE quota SET pods = COALESCE(pods, 0) + 1 WHERE rowid = (SELECT MIN(rowid) FROM quota)")
    db = copy
db.text_factory = bytes
db.execute("BEGIN")
out = {}
for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall():
    name = name.decode()
    rows = sorted(repr(r) for r in db.execute(f'SELECT * FROM "{name}"'))
    out[name] = [len(rows), hashlib.sha256("\\n".join(rows).encode()).hexdigest()[:16]]
out["at"] = (db.execute("SELECT log_idx FROM applied").fetchone() or [None])[0]
print(json.dumps(out))
"""


def tables(spoiled=None):
    """{controller: {table: [rows, digest]}}, each in one read transaction. `spoiled`: the controller whose copy gets a changed row."""
    found, threads = {}, []
    for n in sorted(CONTROLLERS):
        def read(n=n):
            found[n] = json.loads(invoke("docker", "run", "--rm", "-v", f"{PREFIX}-m{n}-data:/d", "python:3.11-slim-bookworm",
                                         "python", "-c", TABLES, *["spoil"] * (n == spoiled)))
        threads.append(threading.Thread(target=read))
        threads[-1].start()
    for thread in threads:
        thread.join()
    return found


def same_tables(spoiled=None, tries=60):
    """Compares the controllers at one entry of the log: that entry or None, the tables that differ, and how many there are."""
    for _ in range(tries):
        found = list(tables(spoiled).values())
        if len(found) == len(CONTROLLERS) and len({f["at"] for f in found}) == 1:
            names = set().union(*found)
            return found[0]["at"], sorted(t for t in names if len({json.dumps(f.get(t)) for f in found}) != 1), len(names) - 1
    return None, [f["at"] for f in found], 0
