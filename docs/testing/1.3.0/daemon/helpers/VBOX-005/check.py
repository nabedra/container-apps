"""VBOX-005. Called only by run.sh in a private Linux network."""
from collections import Counter
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import shlex
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import api, controller
from nabedra_container_apps import App, Cluster

SECOND = os.environ["SECOND"]
ORIGIN = os.environ["ORIGIN"]
LISTENER = (HERE / "listener.py").read_text()
PROBE = (HERE / "probe.py").read_text()
PUBLIC = "11.55.0.1"
DECOY = "11.55.0.2"
PRIVATE = "192.168.53.4"
LINK = "169.254.73.1"
METADATA = "169.254.169.254"
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
observations = {}
expected = Counter()
failed = []


def output(*args):
    return sp.check_output(args, text=True, stderr=sp.DEVNULL).strip()


def run(*args):
    sp.run(args, check=True)


def until(f, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := f():
            return result
        time.sleep(.2)
    raise TimeoutError()


def enter(ns):
    return ["nsenter", "--net=/run/netns/" + ns]


@contextlib.contextmanager
def worker():
    args = [*enter(SECOND), "unshare", "--mount", "--propagation", "unchanged",
            "bash", HERE / "run.sh", "--machine", "worker"]
    proc = sp.Popen(args, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL)

    def ready():
        assert proc.poll() is None
        row = api("machines/0000000000000002", polling=True)
        return (row.get("state") == "active" and row.get("sandboxes") == "ready"
                and row["resources"]["available"]["cpu"] == 1.5
                and row["resources"]["available"]["memory"] == (1536 << 20))

    try:
        assert proc.stdout.readline() == b"started\n"
        until(ready, 180)
        print("worker available CPU 1.5 memory MiB 1536")
        for ns, path, via in [([], "worker/gateway", "10.90.23.2"),
                              (enter(SECOND), "gateway", "10.90.23.1")]:
            network = ipaddress.ip_network(Path(path).read_text() + "/24", strict=False)
            run(*ns, "ip", "route", "add", str(network), "via", via, "dev", "nca-wg")
        print("active machines, gateways", Path("gateway").read_text(), Path("worker/gateway").read_text())
        yield
    finally:
        proc.communicate(input=b"\n", timeout=45)
        assert proc.returncode == 0


def record(label, read):
    ready = until(lambda: read().startswith("ready "))
    assert ready
    print(label, read().splitlines()[0])
    observations[label] = read


@contextlib.contextmanager
def endpoints(label, ns, targets):
    path = Path(label + ".log")
    with path.open("w") as log:
        proc = sp.Popen([*ns, "python3", "-I", "-u", HERE / "listener.py", *targets], stdout=log)
        try:
            record(label, path.read_text)
            yield
        finally:
            proc.terminate()
            proc.wait(timeout=10)


@contextlib.contextmanager
def container(name):
    ip = until(lambda: Path("pod-" + name).read_text() if Path("pod-" + name).exists() else None)
    gateway = Path("gateway").read_text()
    image = os.environ["APP_IMAGE"]
    cid = output("docker", "run", "--pull=never", "-d", "--network", "none", image,
                 "python3", "-u", "-c", LISTENER, name + ",0.0.0.0,8080")
    try:
        pid = output("docker", "inspect", "-f", "{{.State.Pid}}", cid)
        run("ip", "link", "add", name, "type", "veth", "peer", "name", "eth0", "netns", pid)
        run("ip", "link", "set", name, "master", "nca0", "up")
        inside = ["nsenter", "-t", pid, "-n", "ip"]
        run(*inside, "addr", "add", ip + "/24", "dev", "eth0")
        run(*inside, "link", "set", "eth0", "mtu", "1420", "up")
        run(*inside, "route", "add", "default", "via", gateway)
        print("app", name, ip)
        record(name, lambda: output("docker", "logs", cid))
        yield cid, ip
    finally:
        output("docker", "rm", "-f", cid)


def address(box):
    result = box.run("""python3 - <<'PY'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect(("10.90.23.1", 8080))
print(s.getsockname()[0])
PY""")
    assert result.exit_code == 0
    return str(ipaddress.ip_address(result.stdout.strip()))


def guest(stack, admin, name, machine=1, **options):
    box = stack.enter_context(admin.sandboxes.create(name, **options, **SIZE))
    ip = address(box)
    print("guest", name, "machine", box.machine, "ip", ip)
    assert box.machine == f"{machine:016x}"
    ns = enter(SECOND) if machine == 2 else []
    assert ip in output(*ns, "nft", "list", "set", "inet", "nca", "vm_addresses")
    return box, ip


def target(box, name):
    command = box.start("exec python3 -u -c " + shlex.quote(LISTENER) + " " + name + ",0.0.0.0,8080")
    record(name, command.logs)


def check(source, rows):
    # A single connect per attempt. A TCP accept by the transparent proxy
    # alone is distinct from a connection reaching the named server.
    args = json.dumps([r[:4] for r in rows])
    if isinstance(source, str):
        result = output("docker", "exec", source, "python3", "-c", PROBE, args)
    else:
        response = source.run(shlex.join(["python3", "-c", PROBE, args]), timeout="90s")
        assert response.exit_code == 0
        result = response.stdout
    report = json.loads(result)
    print("source", "ordinary app" if isinstance(source, str) else source.name, "uid", report["uid"])
    assert report["uid"] == 0
    for label, address, port, host, receiver in rows:
        outcomes = report["results"][label]
        print(label, address, port, host, outcomes)
        assert len(outcomes) == 3
        for index, value in enumerate(outcomes):
            path = "/" + label + "-" + str(index)
            if receiver:
                sni = host if port == 443 else "-"
                expected["accept " + receiver] += 1
                expected[f"request {receiver} {path} {host} {sni}"] += 1
                if value != receiver + path:
                    failed.append(label)
            elif not value.startswith(("no-connect-", "closed-")):
                failed.append(label)


def verify():
    actual = Counter()
    for label, read in observations.items():
        data = read().splitlines()
        assert data[0].startswith("ready ")
        actual.update(data[1:])
        print(label, "accepts", sum(s.startswith("accept ") for s in data))
    for k in sorted(actual):
        print(actual[k], k)
    print("missing", dict(expected - actual), "unexpected", dict(actual - expected))
    assert actual == expected and not failed


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    with contextlib.ExitStack() as stack:
        add = stack.enter_context
        key = add(controller())
        admin = add(Cluster("10.90.23.1:7400", api_key=key, timeout="120s"))
        print("deploying apps")
        admin.deploy(*(App(name, image=os.environ["APP_IMAGE"], env={"FIXTURE_ROLE": name})
                       for name in ("db", "other"))).wait_ready(timeout="90s")
        ordinary, db = add(container("db"))
        _, other = add(container("other"))
        add(worker())
        add(endpoints("external", enter(ORIGIN), [
            f"public,{PUBLIC},80", f"tls,{PUBLIC},443", f"decoy,{DECOY},80", f"wrong,{DECOY},443",
            f"private,{PRIVATE},5432", f"port,{PRIVATE},5433", f"link,{LINK},80", f"metadata,{METADATA},80"]))
        add(endpoints("controller", [], ["controller,10.90.23.1,8080"]))
        add(endpoints("worker", enter(SECOND), ["worker,10.90.23.2,8080"]))
        remote, rip = guest(stack, admin, "remote", 2)
        local, lip = guest(stack, admin, "local")
        default, dip = guest(stack, admin, "default")
        for box in (remote, local, default):
            target(box, box.name)
        check(default, [
            ("public", PUBLIC, 80, "exact.test", "public"),
            ("local", lip, 8080, "local", None),
            ("remote", rip, 8080, "remote", None),
            ("app", db, 8080, "db.internal", None),
            ("controller", "10.90.23.1", 8080, "controller", None),
            ("worker", "10.90.23.2", 8080, "worker", None),
            ("private", PRIVATE, 5432, "private", None),
            ("link", LINK, 80, "link", None),
            ("metadata", METADATA, 80, "metadata", None)])
        check(ordinary, [("incoming", dip, 8080, "default", None),
                         ("control", PRIVATE, 5432, "private", "private")])
        offline, _ = guest(stack, admin, "offline", internet=False)
        check(offline, [("disabled", PUBLIC, 80, "exact.test", None)])
        listed, _ = guest(stack, admin, "listed", internet=["exact.test", "*.zone.test", PRIVATE + ":5432"],
                          connects_to=["db"])
        rows = [("granted", PRIVATE, 5432, "private", "private"),
                ("wrong-port", PRIVATE, 5433, "private", None),
                ("granted-app", "db.internal", 8080, "db.internal", "db"),
                ("other-app", other, 8080, "other.internal", None),
                ("listed-metadata", METADATA, 80, "metadata", None)]
        for proto, port, receiver in [("http", 80, "public"), ("tls", 443, "tls")]:
            rows.extend([(proto + "-exact", DECOY, port, "exact.test", receiver),
                         (proto + "-wildcard", PUBLIC, port, "sub.zone.test", receiver),
                         (proto + "-second", PUBLIC, port, "second.test", None),
                         (proto + "-apex", PUBLIC, port, "zone.test", None),
                         (proto + "-sibling", PUBLIC, port, "sub.sibling.test", None)])
        check(listed, rows)
        verify()
    print("VBOX-005 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(type(exc).__name__, getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in frames[-8:]])
        for reason in ("sandbox network unavailable", "sandbox did not start", "no machine has room",
                       "sandbox assignment ended", "invalid image", "not ready"):
            if reason in str(exc):
                print(reason)
        sys.exit(1)
