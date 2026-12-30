"""One scheduled 1.2 → 1.3 → higher fixture run. Start through run.sh.

Two rehearsals judge nothing. MODE=rehearse stops after a guest of the first update has started, slept
and woken. MODE=second starts on 1.3.0 and does what follows the first update.
"""
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from nabedra_container_apps import App, Cluster, Route, Volume

MODE = os.environ["MODE"]
REHEARSAL = MODE != "count"
SHARED = Path(sys.argv[1])
PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
LIVE, OUT = Path(os.environ["FIX_WORK"]), Path(os.environ["RECORD_OUT"])
OLD = Path.cwd() / "src-1.2.12/sdk/python"
API = (LIVE / "api_key").read_text().strip()
IMAGE = SUBNET + ".29:5000/live/busybox:stable"
LABEL = {"team": "blue"}
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi", sleep_after=None, internet=False)
CONTROLLERS = {1, 2, 3}
problems = []
now = time.monotonic


def check(what, ok):
    if REHEARSAL:
        return
    print("PASS" if ok else "FAIL", what)
    if not ok:
        problems.append(what)


def invoke(*args):
    done = sp.run(args, stdin=sp.DEVNULL, capture_output=True, text=True, timeout=150)
    if done.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} exit {done.returncode}: {done.stderr.strip()[-600:]}")
    return done.stdout.strip()


def machine(n, script, *args):
    return invoke("docker", "exec", f"{PREFIX}-m{n}", "sh", "-ec", script, "--", *args)


def client(n=1, timeout="90s"):
    return Cluster(f"https://{SUBNET}.{10+n}:7400", api_key=API, timeout=timeout)


def failure(where, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print("FAIL", where, type(exc).__name__, getattr(exc, "status", None), getattr(exc, "code", None), str(exc)[:900],
          [(Path(f.filename).name, f.lineno) for f in frames[-5:]])
    problems.append(where)


# ── what has to stay as it was ──────────────────────────────────────────────────────────────────

def inventory(c, token):
    app = c.apps.get("web")
    with Cluster(f"https://{SUBNET}.11:7400", api_key=token.value) as scoped:
        check("the original scoped token reads its app", scoped.apps.get("web") == app)
    grant = next(t for t in c.tokens.list() if t.id == token.id)
    q = c.quotas.get(LABEL)
    slots = sorted((p.slot, p.id, p.ready, p.created_at.isoformat()) for p in c.apps.pods("web"))
    # Docker's StartedAt tells a restart in the same container.
    containers = []
    for n in range(1, 6):
        lines = machine(n, """
for id in $(docker ps -q --filter label=nca.alloc); do
    tag=$(docker inspect -f '{{index .Config.Labels "nca.alloc"}}' "$id" 2>/dev/null || :)
    case "$tag" in web/main/*)
        docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' "$id"
        docker exec "$id" sha256sum /data/index.html
    esac
done""").splitlines()
        for i in range(0, len(lines), 2):
            containers.append((n, lines[i], lines[i+1].split()[0]))
    quota = (q.cpu, q.memory, q.pods, q.explicit)
    for row in slots:
        print("pod", *row)
    for n, state, digest in sorted(containers):
        print(f"container on m{n}", state, "data", digest)
    print("grant", grant.scope, grant.workloads, "quota", quota)
    check("four ready pods and four distinct disks", len(slots) == 4 and all(s[2] for s in slots)
          and len(containers) == len({row[2] for row in containers}) == 4)
    check("label, route, deploy scope and quota", dict(app.labels) == LABEL
          and app.routes[0].domain == "web.test" and grant.scope == "deploy"
          and grant.workloads == ("app/web",) and quota == (2, 1 << 30, 4, True))
    return slots, sorted(containers), app.to_dict(), grant.workloads, grant.scope, quota


def verify_inventory(c, token, original):
    try:
        check("pod IDs, start times, data, token grant and quota unchanged", inventory(c, token) == original)
    except Exception as exc:
        failure("inventory after the update", exc)


# ── the load ────────────────────────────────────────────────────────────────────────────────────

def loads(tag, pod):
    for name, args in [
        ("route", ["requests", "--url", f"http://{SUBNET}.11/", "--host", "web.test"]),
        ("pod", ["requests", "--url", f"http://{pod}:8080/"]),
        ("deploy", ["deploy", "--endpoint", f"https://{SUBNET}.12:7400", "--interval", "5"]),
    ]:
        network = f"container:{PREFIX}-m1" if name == "pod" else PREFIX + "-net"
        invoke("docker", "run", "-d", "--name", f"{PREFIX}-load-{name}", "--network", network,
               "--user", f"{os.getuid()}:{os.getgid()}",
               "-v", f"{OLD}:/sdk:ro", "-v", f"{SHARED}:/fix:ro", "-v", f"{LIVE}/out:/out",
               "-v", f"{LIVE}/api_key:/key:ro", "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "-e", f"NCA_FIXTURE_IMAGE={IMAGE}", "python:3.11-slim-bookworm",
               "python", "-u", "/fix/clients.py", *args, "--out", f"/out/{tag}-{name}.jsonl")
    time.sleep(1)


def collect(tag, start, end):
    invoke("bash", SHARED / "cluster.sh", "load", "stop", "route", "pod", "deploy")
    for name in ("route", "pod", "deploy"):
        log = LIVE / f"out/{tag}-{name}.jsonl"
        summary = json.loads(Path(str(log) + ".summary.json").read_text())
        rows = sorted((json.loads(row) for row in log.read_text().splitlines()), key=lambda x: x["n"])
        during = [r for r in rows if start <= r["mono"] <= end]
        interval = 5 if name == "deploy" else .05
        print(tag, name, "sent", summary["sent"], "during the move", len(during),
              "expected at least", int((end-start)/interval))
        check(name + " load covers the move", rows and rows[0]["mono"] <= start
              and rows[-1]["mono"] + interval + .02 >= end and len(rows) == summary["sent"]
              and len(during) >= int((end-start)/interval))
        if name == "deploy":
            print("accepted", summary["deploy_ok"], "ready", summary["ready"], "over 10 s", summary["deploy_over_10s"],
                  "slowest acceptance ms", summary["max_deploy_ms"], "slowest ready ms", summary["max_ready_ms"],
                  "errors", summary["errors"])
            check("every deploy of the old SDK accepted within 10 s and ready",
                  summary["sent"] == summary["ready"] == summary["deploy_ok"]
                  and not summary["deploy_over_10s"] and not summary["unfinished"])
            latest = {r["app"]: r["n"] for r in rows if r["deploy_ok"]}
            for n in sorted(CONTROLLERS):
                with client(n) as c:
                    seen = {app: c.apps.get(app).env["STAMP"] for app in latest}
                print(f"last writes on m{n}", seen, "sent", latest)
                check(f"last writes of the old SDK are on m{n}", len(latest) == 5 and all(
                    seen[app].endswith(f"-{number}") for app, number in latest.items()))
            fields = ("n", "mono", "deploy_ok", "deploy_ms", "ready", "ready_ms", "ready_state")
        else:
            print("HTTP 200 within 2 s", summary["ok"], "slowest ms", summary["max_ms"],
                  "failures", summary["failures"])
            check(name + " answered every request with 200 within 2 s", summary["sent"] == summary["ok"])
            fields = ("n", "mono", "ms", "status", "ok", "late_ms")
        with open(OUT / f"{tag}-{name}.tsv", "w") as file:
            print(*fields, sep="\t", file=file)
            for row in rows:
                print(*(row.get(k) for k in fields), sep="\t", file=file)


# ── what 1.3 must refuse while a peer cannot do it ──────────────────────────────────────────────

class Early:
    """While versions are mixed, ask one updated and one older controller for what only 1.3 knows.

    An old write goes to the same controller just before and just after each refusal."""

    def __init__(self):
        self.rows, self.written, self.threads = [], {}, {}

    def start(self, stage, updated, older):
        if stage not in self.threads:
            self.threads[stage] = threading.Thread(target=self.ask, args=(stage, updated, older), daemon=True)
            self.threads[stage].start()

    def ask(self, stage, updated, older):
        for n in filter(None, (updated, older)):
            kind = "updated" if n == updated else "older"
            with client(n, "10s") as c:
                for name, call in [
                    ("create", lambda: c.sandboxes.create("early", **SIZE)),
                    ("sandbox key", lambda: c.tokens.create(scope="sandbox", labels=LABEL)),
                ]:
                    self.write(c, stage, n, name, "before")
                    try:
                        call()
                        row = (stage, kind, n, name, "accepted", None, "")
                    except Exception as exc:
                        row = (stage, kind, n, name, type(exc).__name__, getattr(exc, "status", None), str(exc)[:300])
                    self.write(c, stage, n, name, "after")
                    self.rows.append(row)

    def write(self, c, *key):
        label = "-".join(map(str, key)).replace(" ", "-")
        try:
            c.quotas.set({"early": label}, pods=len(self.written) + 1)
            self.written[label] = len(self.written) + 1
        except Exception as exc:
            self.rows.append((key[0], "old write", key[1], label, type(exc).__name__,
                              getattr(exc, "status", None), str(exc)[:300]))

    def judge(self, stages):
        for thread in self.threads.values():
            thread.join(120)
        for row in self.rows:
            print("mixed versions:", *row)
        refused = [r for r in self.rows if r[1] != "old write"]
        check("asked while controllers and while workers moved", [stage for stage in stages if stage in self.threads] == stages
              and {(r[0], r[1]) for r in refused} == {("controllers", "updated"), ("controllers", "older"), ("workers", "updated")}
              and len(refused) == 6)
        check("every early sandbox operation refused by an explicit answer",
              all(r[5] is not None and 400 <= r[5] < 500 for r in refused))
        print("says that the update has to finish first:", sum("finish updating" in r[6] for r in refused), "of", len(refused))
        for n in sorted(CONTROLLERS):
            with client(n) as c:
                kept = {label: c.quotas.get({"early": label}).pods for label in self.written}
                check(f"no old write lost, no sandbox and no sandbox key on m{n}", len(kept) == 12 and kept == self.written
                      and not list(c.sandboxes.list()) and not [t for t in c.tokens.list() if t.scope == "sandbox"])


# ── one automatic update ────────────────────────────────────────────────────────────────────────

def move(c, target, pod):
    nodes = {m.id: int(m.address.split(":")[0].split(".")[-1])-10 for m in c.machines.list()}
    leader = nodes[c.status().leader_id]
    status = c.updates.status()
    print("target", target, "leader", leader, "version", status.version, "automatic", status.automatic,
          "next check", status.next_check, "last check", status.last_check)
    check("the cluster updates by itself", status.automatic)
    wait = status.next_check.timestamp() - time.time()
    publish = lambda: invoke("bash", SHARED / "source.sh", "publish", Path.cwd() / target)
    if wait > 90:
        publish()
        published = now()
        print("published; the daily check is due in s", round(wait))
        time.sleep(wait - 45)
    while os.getloadavg()[0] >= 8:
        time.sleep(1)
    print("load", os.getloadavg()[0])
    loads(target, pod)
    began, early = now(), Early()
    if wait <= 90:  # the load has to run before the first check that can find the release
        publish()
        published = now()
    due = began + max(0, status.next_check.timestamp() - time.time())
    last, seen, first, serial = None, [], None, True
    trace = open(OUT / f"{target}-status.txt", "w", buffering=1)
    with client(1, "2s") as poll:
        while now() < (first + 600 if first else due + 130):
            time.sleep(.2)
            try:
                status = poll.updates.status()
            except Exception as exc:
                print(round(now(), 3), "no answer", type(exc).__name__, file=trace)
                continue
            active = sorted(nodes[m.machine_id] for m in status.machines if m.state == "updating")
            done = sorted(nodes[m.machine_id] for m in status.machines if m.version == target)
            print(round(now(), 3), status.state, active, done, file=trace)
            if first is None and (status.target == target or done):
                first = now()
                print("discovered s after publication", round(first-published, 3), "after the load began", round(first-began, 3),
                      "mono", round(first, 3))
                if status.last_check:
                    print("scheduled check", status.last_check.at, status.last_check.result, status.last_check.version)
            if (active, done, status.state) != last:
                print(round(now() - (first or published), 3), status.state, "moving", active, "on target", done, status.reason or "")
                last = active, done, status.state
            if len(active) > 1:
                serial = False
            for n in active:
                if n not in seen:
                    serial &= set(seen).issubset(done)
                    seen.append(n)
            if target == "1.3.0" and active:
                if done and not CONTROLLERS.issubset(done):
                    older = CONTROLLERS - set(done) - set(active)
                    if older:
                        early.start("controllers", done[0], min(older))
                elif CONTROLLERS.issubset(done):
                    early.start("workers", done[0], None)
            if status.state == "stopped" or (len(done) == 5 and status.state == "idle"):
                break
    end = now()
    print("end mono", round(end, 3), "from discovery to all five s", round(end-first, 3) if first else None)
    collect(target, first or published, end)
    downloads = [r for r in map(json.loads, (LIVE / "src/source/access.log").read_text().splitlines())
                 if r["phase"] == "start" and r["served"].endswith("-" + target) and r["path"] == "/nca-linux-amd64"]
    print("release downloads", [(int(r["client"].split(".")[-1])-10, r["status"]) for r in downloads])
    print("order", seen, "leader at the start", leader)
    check("one machine at a time, controllers first, the starting leader last of them",
          serial and set(seen[:3]) == CONTROLLERS and seen[2] == leader and sorted(seen[3:]) == [4, 5])
    if not first or last != ([], [1, 2, 3, 4, 5], "idle"):
        raise RuntimeError(f"no convergence: {last}, {status.reason}")
    check("all five on the target within 600 s of discovery", end-first <= 600)
    if target == "1.3.0":
        early.judge(["controllers", "workers"])
    hashes = [machine(n, 'sha256sum /proc/$(systemctl show -P MainPID nca)/exe').split()[0] for n in range(1, 6)]
    expected = invoke("sha256sum", target + "/nca-linux-amd64").split()[0]
    print("running on five machines", set(hashes))
    check("all five daemons run the published file", hashes == [expected] * 5)


# ── the guests ──────────────────────────────────────────────────────────────────────────────────

# The server keeps a random value in its memory only. The abstract Unix socket has no file on disk,
# so a cold boot leaves no listener.
SERVER = """exec python3 -u - <<'PY'
import os, socket, uuid
server = socket.socket(socket.AF_UNIX)
server.bind(bytes([0])+b"continuity")
server.listen()
marker = f"{os.getpid()} {uuid.uuid4()}".encode()
print("ready")
while True:
    connection, _ = server.accept()
    with connection:
        connection.sendall(marker)
PY"""
READ = """exec python3 - <<'PY'
import json, socket
from pathlib import Path
s = socket.socket(socket.AF_UNIX)
s.settimeout(4)
try:
    s.connect(bytes([0])+b"continuity")
except ConnectionRefusedError:
    marker = None
else:
    marker = s.recv(128).decode()
print(json.dumps([Path("/proof").read_text().strip(),Path("/proc/sys/kernel/random/boot_id").read_text().strip(),marker]))
PY"""


def identity(box):
    result = box.run(READ)
    if result.exit_code:
        raise RuntimeError(f"probe in the guest: exit {result.exit_code} {result.stderr[-300:]}")
    return json.loads(result.stdout)


def engine(box):
    """The engine's process, when it started, the installation its program lies in and the program's hash."""
    return machine(4, """
p=$(systemctl show -P MainPID "nca-sandbox@$1.service")
test "$p" -gt 1
for v in 1.3.0 1.3.1; do
    if test "/proc/$p/exe" -ef "/var/lib/nca/sandbox-runtime/$v/cloud-hypervisor"; then runtime=$v; fi
done
echo "$p $(cut -d' ' -f22 "/proc/$p/stat") ${runtime:-unknown} $(sha256sum "/proc/$p/exe" | cut -d' ' -f1)"
""", box.id).split()


def runtime(c, version):
    end, previous = now() + 300, None
    while now() < end:
        m = next(m for m in c.machines.list() if m.address.startswith(SUBNET + ".14:"))
        if m.sandboxes != previous:
            print("worker 4", m.daemon_version, "sandboxes:", m.sandboxes)
            previous = m.sandboxes
        if m.sandboxes == "ready" and m.daemon_version == version:
            return
        time.sleep(1)
    raise TimeoutError(f"worker 4 not ready: {previous}")


def guest(c, name):
    began = now()
    box = c.sandboxes.create(name, **SIZE)
    made = box.run("cat /proc/sys/kernel/random/uuid > /proof && sync")
    assert made.exit_code == 0, made.stderr
    service = box.start(SERVER)
    end = now() + 20
    while "ready" not in service.logs():
        assert now() < end, "the server in the guest did not start"
        time.sleep(.1)
    data = identity(box)
    assert all(data), data
    print("guest", name, box.id, "after s", round(now()-began, 2), "disk, boot, memory", data, "engine", *engine(box))
    return box, data, engine(box), box.refresh().restarted_at


def snapshot(box, point):
    # Reads of metadata never wake a guest.
    try:
        with client(2, "10s") as fresh:
            meta = fresh.sandboxes.get(box.name)
        record = json.loads(machine(4, 'cat "/var/lib/nca/sandboxes/boxes/$1/identity.json"', box.id))
        unit = machine(4, """
u="nca-sandbox@$1.service"
echo "PID $(systemctl show -P MainPID "$u") $(systemctl show -P ActiveState "$u") result $(systemctl show -P Result "$u")"
cd "/var/lib/nca/sandboxes/boxes/$1"
for s in checkpoint restore; do if test -d "$s"; then echo "$s: $(ls "$s" | tr '\n' ' ')"; fi; done""", box.id)
        print(point, box.name, "API", meta.state, "restarted_at", meta.restarted_at, "| worker", record["phase"],
              "restarted", record.get("restarted"), "|", " ".join(unit.split()))
    except Exception as exc:
        print(point, box.name, "no metadata", type(exc).__name__, str(exc)[:300])


def observe(box, before, previous, restart, what):
    try:
        disk, boot, memory = identity(box)
        stamp = box.refresh().restarted_at
    finally:
        snapshot(box, "after the call")
    print(what, box.name, "before", before, "after", [disk, boot, memory], "restarted_at", previous, "->", stamp)
    if restart:
        check(f"{what}: disk content kept", disk == before[0])
        check(f"{what}: a new boot", bool(boot) and boot != before[1])
        check(f"{what}: no memory marker", memory is None)
        check(f"{what}: a new restarted_at", stamp is not None and (previous is None or stamp > previous))
    else:
        check(f"{what}: same disk, same boot, same program and no restart reported",
              [disk, boot, memory] == before and stamp == previous)
    return stamp


def compatible_wake(c, box, before, previous, what):
    snapshot(box, "asleep")
    check(f"{what}: asleep before the call", box.refresh().state == "asleep")
    observe(box, before, previous, False, what)
    used = engine(box)
    print(what, "engine", *used)
    check(f"{what}: the engine is the one of 1.3.1", used[2] == "1.3.1" and used[3] == ENGINES["1.3.1"] != ENGINES["1.3.0"])


CONTROLS = {
    # Another CPU model in the saved description. The daemon compares it with this machine's.
    "incompatible CPU": """
printf 'incompatible-model\\n' >"$1/cpu"
""",
    # A saved state that this engine cannot read. The engine itself has to refuse it.
    "unreadable by the engine": """
printf '{"version":"incompatible"}' >"$1/state.json"
""",
}


def spoil(box, kind):
    box.sleep()
    snapshot(box, "asleep")
    machine(4, 'd="/var/lib/nca/sandboxes/boxes/$1/checkpoint"; test -s "$d/cpu"; test -s "$d/state.json"\nset -- "$d"'
            + CONTROLS[kind], box.id)
    print("control: changed the saved memory image,", kind)


def control(box, kind):
    if not box.run("true").exit_code == 0:
        raise RuntimeError("the guest does not answer before the control")
    if identity(box)[2] is None:  # after an earlier cold start
        service = box.start(SERVER)
        while "ready" not in service.logs():
            time.sleep(.1)
    before, previous = identity(box), box.refresh().restarted_at
    assert all(before), before
    spoil(box, kind)
    observe(box, before, previous, True, kind)


def rehearse(c):
    runtime(c, "1.3.0")
    box, before, _, _ = guest(c, "rehearsal")
    box.sleep()
    snapshot(box, "asleep")
    print("rehearsal wake: still the same guest and program", identity(box) == before, "engine", *engine(box))
    for kind in CONTROLS:
        spoil(box, kind)
        print("rehearsal", kind, "answered", box.run("true").exit_code == 0)
        snapshot(box, "after the call")
        box.start(SERVER)
    print(machine(4, "journalctl -u nca --no-pager -o cat | grep -i 'sandbox' | tail -n 15"))


ENGINES = {v: invoke("sha256sum", f"engine-{v}/cloud-hypervisor").split()[0] for v in ("1.3.0", "1.3.1")}


def main():
    with client() as c:
        initial = sorted((m.role, m.daemon_version) for m in c.machines.list())
        print("machines", initial)
        check("three controllers and two workers on 1.2.12",
              initial == [("controller", "1.2.12")] * 3 + [("worker", "1.2.12")] * 2)
        c.quotas.set(LABEL, cpu=2, memory="1Gi", pods=4)
        web = App("web", image=IMAGE, labels=LABEL, scale=4,
                  command=["sh", "-ec", "test -s /data/index.html || cat /proc/sys/kernel/random/uuid "
                           "> /data/index.html; sync; exec httpd -f -p 8080 -h /data"],
                  volumes={"/data": Volume("disk", type="local", size="64Mi", retain=True)},
                  port=8080, routes=[Route("web.test", https=False)], reserved_cpu=.1, max_cpu=.4,
                  reserved_memory="32Mi", max_memory="128Mi", stop_timeout="1s")
        c.deploy(web).wait_ready(timeout="180s")
        token = c.tokens.create(scope="deploy", workloads=["app/web"])
        original = inventory(c, token)
        m1 = next(m.id for m in c.machines.list() if m.address.startswith(SUBNET + ".11:"))
        pod = next(p.addresses[0] for p in c.apps.pods("web") if p.machine_id != m1)
        if MODE != "second":
            move(c, "1.3.0", pod)
        if MODE == "rehearse":
            return rehearse(c)
        verify_inventory(c, token, original)
        live = sleeping = None
        try:
            runtime(c, "1.3.0")
            live = guest(c, "running")
            sleeping = guest(c, "sleeping")
            sleeping[0].sleep()
            for box, *_ in (live, sleeping):
                snapshot(box, "before the second update")
            check("one guest runs and one sleeps", live[0].refresh().state == "running"
                  and sleeping[0].refresh().state == "asleep")
        except Exception as exc:
            failure("the two guests", exc)
        move(c, "1.3.1", pod)
        verify_inventory(c, token, original)
        try:
            box, before, used, previous = live
            print("running guest: engine before", *used, "after", *engine(box))
            check("running guest: same engine process, never started again", engine(box) == used and used[2] == "1.3.0")
            observe(box, before, previous, False, "running guest through the update")
        except Exception as exc:
            failure("running guest", exc)
        try:
            runtime(c, "1.3.1")
            box, before, _, previous = sleeping
            compatible_wake(c, box, before, previous, "sleeping guest, first wake after the update")
            box, before, _, previous = live
            box.sleep()
            compatible_wake(c, box, before, previous, "running guest, sleep and wake after the update")
        except Exception as exc:
            failure("compatible wake", exc)
        for kind, kept in zip(CONTROLS, (live, sleeping)):
            try:
                control(kept[0], kind)
            except Exception as exc:
                failure("control " + kind, exc)


try:
    main()
except Exception as exc:
    failure("main", exc)
print("rehearsal, nothing judged" if REHEARSAL else "failed or missing checks", problems)
sys.exit(bool(problems))
