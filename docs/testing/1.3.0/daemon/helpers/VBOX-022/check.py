"""One scheduled 1.2 → 1.3 → higher fixture run. Start through run.sh."""
import gzip
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from nabedra_container_apps import App, Cluster, ConflictError, Route, Volume

SHARED = Path(sys.argv[1])
PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
LIVE = Path(os.environ["FIX_WORK"])
OLD = Path.cwd() / "src-1.2.12/sdk/python"
API = (LIVE / "api_key").read_text().strip()
IMAGE = SUBNET + ".29:5000/live/busybox:stable"
LABEL = {"team": "blue"}
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi", sleep_after=None, internet=False)
problems = []
now = time.monotonic


def check(what, ok):
    print(what, bool(ok))
    if not ok:
        problems.append(what)


def invoke(*args):
    return sp.run(args, stdin=sp.DEVNULL, capture_output=True, text=True, timeout=150, check=True).stdout.strip()


def machine(n, script, *args):
    return invoke("docker", "exec", f"{PREFIX}-m{n}", "sh", "-ec", script, "--", *args)


def client(n=1, timeout="90s"):
    return Cluster(f"https://{SUBNET}.{10+n}:7400", api_key=API, timeout=timeout)


def inventory(c, token):
    app = c.apps.get("web")
    with Cluster(f"https://{SUBNET}.11:7400", api_key=token.value) as scoped:
        check("original credential reads app", scoped.apps.get("web") == app)
    grant = next(t for t in c.tokens.list() if t.id == token.id)
    q = c.quotas.get(LABEL)
    pods = c.apps.pods("web")
    slots = sorted((p.slot, p.id, p.ready, p.created_at.isoformat()) for p in pods)
    # Docker StartedAt distinguishes a restart in the same container.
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
    print("pods", slots, "containers and volume digests", sorted(containers))
    print("grant", grant.scope, grant.workloads, "quota", quota)
    check("four ready pods and four distinct disks", len(slots) == 4 and all(s[2] for s in slots)
          and len(containers) == len({row[2] for row in containers}) == 4)
    check("label, route, deploy scope and quota", dict(app.labels) == LABEL
          and app.routes[0].domain == "web.test" and grant.scope == "deploy"
          and grant.workloads == ("app/web",) and quota == (2, 1 << 30, 4, True))
    return slots, sorted(containers), app.to_dict(), grant.workloads, grant.scope, quota


def verify_inventory(c, token, original):
    try:
        check("app, disks, token grant and quota unchanged", inventory(c, token) == original)
    except Exception as exc:
        failure("post-update inventory", exc)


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


def collect(c, tag, start, end):
    invoke("bash", SHARED / "cluster.sh", "load", "stop", "route", "pod", "deploy")
    for name in ("route", "pod", "deploy"):
        log = LIVE / f"out/{tag}-{name}.jsonl"
        summary = json.loads(Path(str(log) + ".summary.json").read_text())
        rows = sorted((json.loads(row) for row in log.read_text().splitlines()), key=lambda x: x["n"])
        during = [r for r in rows if start <= r["mono"] <= end]
        print(tag, name, "sent", summary["sent"], "during move", len(during))
        interval = 5 if name == "deploy" else .05
        check(name + " load covers move", rows and rows[0]["mono"] <= start
              and rows[-1]["mono"] + interval + .02 >= end and len(rows) == summary["sent"]
              and len(during) >= int((end-start)/interval))
        if name == "deploy":
            print("accepted", summary["deploy_ok"], "ready", summary["ready"],
                  "slowest acceptance ms", summary["max_deploy_ms"], "slowest ready ms", summary["max_ready_ms"])
            check("every old SDK deploy", summary["sent"] == summary["ready"] == summary["deploy_ok"]
                  and not summary["deploy_over_10s"] and not summary["unfinished"])
            latest = {r["app"]: r for r in rows if r["deploy_ok"]}
            check("latest old SDK writes persisted", bool(latest) and all(
                c.apps.get(app).env["STAMP"].endswith("-" + str(row["n"]))
                for app, row in latest.items()))
            fields = ("n", "mono", "deploy_ok", "deploy_ms", "ready", "ready_ms", "ready_state")
        else:
            print("HTTP 200 within deadline", summary["ok"], "slowest ms", summary["max_ms"])
            check(name + " all within deadline", summary["sent"] == summary["ok"])
            fields = ("n", "mono", "ms", "status", "ok", "late_ms")
        with gzip.open(f"{tag}-{name}.tsv.gz", "wt") as file:
            print(*fields, sep="\t", file=file)
            for row in rows:
                print(*(row.get(k) for k in fields), sep="\t", file=file)


def premature(n):
    with client(n, "10s") as c:
        try:
            c.sandboxes.create("early", **SIZE)
        except ConflictError as exc:
            print("mixed cluster create", exc.status, exc.code)
            check("upgrade required", exc.status == 409 and "finish updating" in exc.message)
        except Exception as exc:
            print("mixed cluster create", type(exc).__name__, getattr(exc, "status", None))
            check("upgrade required", False)
        else:
            check("upgrade required", False)


def move(c, target, pod):
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    nodes = {m.id: int(m.address.split(":")[0].split(".")[-1])-10 for m in c.machines.list()}
    leader = nodes[c.status().leader_id]
    check("automatic", c.updates.status().automatic)
    print("target", target, "leader", leader)
    loads(target, pod)
    published = now()
    invoke("bash", SHARED / "source.sh", "publish", Path.cwd() / target)
    last, seen, first, mixed, serial = None, [], None, False, True
    with client(1, "2s") as poll:
        while now() < (first + 600 if first else published + 130):
            time.sleep(.2)
            try:
                status = poll.updates.status()
            except Exception:
                continue
            active = sorted(nodes[m.machine_id] for m in status.machines if m.state == "updating")
            done = sorted(nodes[m.machine_id] for m in status.machines if m.version == target)
            if first is None and (status.target == target or done):
                first = now()
                print("discovered after publish s", round(first-published, 3), "mono", round(first, 3))
                if status.last_check:
                    print("scheduled check", status.last_check.at, status.last_check.result, status.last_check.version)
            if (active, done, status.state) != last:
                print(round(now() - (first or published), 3), status.state, "moving", active, "on target", done)
                last = active, done, status.state
            if len(active) > 1:
                serial = False
            for n in active:
                if n not in seen:
                    serial &= set(seen).issubset(done)
                    seen.append(n)
            if target == "1.3.0" and not mixed and len(done) == 3 and active:
                mixed = True
                premature(done[0])
            if status.state == "stopped" or (len(done) == 5 and status.state == "idle"):
                break
    end = now()
    print("end mono", round(end, 3), "discovery to convergence s", round(end-first, 3) if first else None)
    collect(c, target, first or published, end)
    trace = [json.loads(line) for line in (LIVE / "src/source/access.log").read_text().splitlines()]
    downloads = [r for r in trace if r["phase"] == "start" and r["served"].endswith("-" + target)
                 and r["path"] == "/nca-linux-amd64"]
    print("release downloads", [(int(r["client"].split(".")[-1])-10, r["status"]) for r in downloads])
    check("one machine at a time, controllers first, initial leader last",
          serial and sorted(seen[:3]) == [1, 2, 3] and seen[2] == leader and sorted(seen[3:]) == [4, 5])
    if not first or last != ([], [1, 2, 3, 4, 5], "idle"):
        raise RuntimeError("no convergence")
    # Even publication is earlier than the scheduled discovery.
    check("converged within 600 s", end-published <= 600)
    if target == "1.3.0":
        check("mixed window observed, no early allocation", mixed and not c.sandboxes.list())
    hashes = [machine(n, 'sha256sum /proc/$(systemctl show -P MainPID nca)/exe').split()[0] for n in range(1, 6)]
    check("five daemon digests", hashes == [invoke("sha256sum", target + "/nca-linux-amd64").split()[0]] * 5)
    print("running", hashes[0], "machines", len(hashes))

# The server keeps a random value exclusively in process memory. The abstract
# Unix socket has no file on disk. A cold boot must leave no listener.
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
print(json.dumps([Path("/proof").read_text(),Path("/proc/sys/kernel/random/boot_id").read_text(),marker]))
PY"""


def identity(box):
    result = box.run(READ)
    assert result.exit_code == 0
    return json.loads(result.stdout)


def engine(box, version):
    return machine(4, """
p=$(systemctl show -P MainPID "nca-sandbox@$1.service")
test "$p" -gt 1
test "/proc/$p/exe" -ef "/var/lib/nca/sandbox-runtime/$2/cloud-hypervisor"
echo "$p $(cut -d' ' -f22 "/proc/$p/stat")"
""", box.id, version)


def runtime(c, version):
    end = now() + 120
    previous = ""
    while now() < end:
        m = next(m for m in c.machines.list() if m.address.startswith(SUBNET + ".14:"))
        if m.sandboxes != previous:
            print("worker runtime", m.daemon_version, m.sandboxes)
            previous = m.sandboxes
        if m.sandboxes == "ready" and m.daemon_version == version:
            return
        time.sleep(1)
    raise TimeoutError("runtime")


def guest(c, name):
    box = c.sandboxes.create(name, **SIZE)
    assert box.run("cat /proc/sys/kernel/random/uuid > /proof && sync").exit_code == 0
    service = box.start(SERVER)
    end = now() + 20
    while "ready" not in service.logs():
        assert now() < end
        time.sleep(.1)
    data = identity(box)
    assert all(data)
    pid = engine(box, "1.3.0")
    print(name, "engine PID and start ticks", pid, "disk, boot and memory markers present")
    return box, data, pid, box.refresh().restarted_at


def snapshot(box, point):
    # Metadata reads alone never wake a guest or rerun a failed command.
    try:
        with client(2, "10s") as fresh:
            meta = fresh.sandboxes.get(box.name)
        print(point, box.name, "API", meta.state, "same ID", box.id == meta.id, "restarted_at", meta.restarted_at)
        raw = machine(4, 'cat "/var/lib/nca/sandboxes/boxes/$1/identity.json"', box.id)
        record = json.loads(raw)
        unit = machine(4, """
p=$(systemctl show -P MainPID "nca-sandbox@$1.service")
echo "PID $p"
for v in 1.3.0 1.3.1; do
    if test "/proc/$p/exe" -ef "/var/lib/nca/sandbox-runtime/$v/cloud-hypervisor"; then echo "runtime $v"; fi
done
for s in checkpoint restore; do
    if test -s "/var/lib/nca/sandboxes/boxes/$1/$s/cpu"; then echo "$s present"; fi
done""", box.id)
        print("worker phase", record["phase"], "restart flag", record.get("restarted"), " ".join(unit.split()))
    except Exception as exc:
        print("metadata unavailable", type(exc).__name__)


def observe(box, before, previous, restart):
    try:
        disk, boot, memory = identity(box)
        stamp = box.refresh().restarted_at
    finally:
        snapshot(box, "after")
    print(box.name, "disk unchanged", disk == before[0], "boot unchanged", boot == before[1],
          "same program", memory == before[2], "no memory marker", memory is None,
          "restarted_at", previous, "->", stamp)
    check(box.name + (" incompatible" if restart else " continuity"),
          disk == before[0] and bool(boot) and ((boot != before[1] and memory is None
              and stamp and (not previous or stamp > previous)) if restart else
              (boot == before[1] and memory == before[2] and previous == stamp)))


def control(box):
    before, previous = identity(box), box.refresh().restarted_at
    assert all(before)
    box.sleep()
    snapshot(box, "before control")
    machine(4, """
p="/var/lib/nca/sandboxes/boxes/$1/checkpoint/cpu"
test -s "$p"
printf 'incompatible-model\\n' >"$p"
""", box.id)
    print("control changed saved CPU model")
    observe(box, before, previous, True)


def failure(where, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    message = getattr(exc, "message", "")
    reason = next((s for s in ("sandbox network unavailable", "sandbox did not start", "no capacity",
                                "sandbox assignment ended", "check sandbox secret permissions",
                                "sandbox engine stopped", "sandbox runtime") if s in message), "unclassified")
    print(where, type(exc).__name__, getattr(exc, "status", None), getattr(exc, "code", None), reason,
          [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
    problems.append(where)


def main():
    with client() as c:
        initial = [(m.role, m.daemon_version) for m in c.machines.list()]
        print("initial machines", initial)
        check("three controllers and two workers on old version",
              sorted(initial) == [("controller", "1.2.12")] * 3 + [("worker", "1.2.12")] * 2)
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
        move(c, "1.3.0", pod)
        verify_inventory(c, token, original)
        live = sleeping = None
        try:
            runtime(c, "1.3.0")
            live = guest(c, "running")
            sleeping = guest(c, "sleeping")
            sleeping[0].sleep()
            snapshot(sleeping[0], "before update")
            print("before second update", live[0].refresh().state, sleeping[0].refresh().state)
            check("running and asleep", live[0].state == "running" and sleeping[0].state == "asleep")
        except Exception as exc:
            failure("prepare guests", exc)
        move(c, "1.3.1", pod)
        verify_inventory(c, token, original)
        if live:
            try:
                box, before, pid, previous = live
                check("same running engine and start ticks", engine(box, "1.3.0") == pid)
                observe(box, before, previous, False)
            except Exception as exc:
                failure("running guest", exc)
        if sleeping:
            try:
                box, before, pid, previous = sleeping
                runtime(c, "1.3.1")
                check("still asleep", box.refresh().state == "asleep")
                observe(box, before, previous, False)
                print("wake engine 1.3.1 PID and start ticks", engine(box, "1.3.1"))
            except Exception as exc:
                failure("compatible wake", exc)
        if sleeping or live:
            try:
                control((live or sleeping)[0])
            except Exception as exc:
                failure("incompatible wake", exc)


try:
    main()
except Exception as exc:
    failure("main", exc)
finally:
    if problems:
        # Keep only category counts from potentially sensitive journals.
        for n in range(1, 6):
            log = machine(n, 'journalctl -u nca -u "nca-sandbox@*" --no-pager -o cat')
            categories = ("sandbox installation failed", "sandbox network", "signed release",
                  "sandbox storage", "pull the sandbox image", "extract Docker export",
                  "sandbox image converter", "populate ext4 image", "Failed at step", "NAMESPACE",
                  "Failed to set up", "Failed to execute", "Failed to resolve", "KVM",
                  "sandbox engine", "permission denied", "Permission denied", "sandbox preparation",
                  "not available", "incompatible", "Failed to start", "update failed", "Operation not permitted")
            print("machine", n, {s: log.count(s) for s in categories if s in log})
print("failed or missing checks", problems)
sys.exit(bool(problems))
