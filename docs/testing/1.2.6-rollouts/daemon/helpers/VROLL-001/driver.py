"""The deploys of VROLL-001. It records and judges nothing: judge.py does, from OUT/load.tsv, OUT/deploys.jsonl
and the container events of the machines.

    driver.py OUT IMAGE_A IMAGE_B      environment: KEY_FILE, PREFIX, M1, M2, M3 (addresses)

It deploys through the SDK to m1 and reads the pods' logs only between the deploys' measured moments, so it
takes no time from the machines while a new pod takes over. SMOKE_SEVEN and SMOKE_VOLUME shorten a run of
the harness; a run that sets them is no check.
"""
import http.client
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from nabedra_container_apps import App, Cluster, DeploymentError, Route, Volume  # noqa: E402

OUT, IMAGES = Path(sys.argv[1]), {"a": sys.argv[2], "b": sys.argv[3]}
PREFIX = os.environ["PREFIX"]
MACHINES = {name: os.environ[name.upper()] for name in ("m1", "m2", "m3")}
INGRESS = {name: MACHINES[name] for name in ("m1", "m2")}
SEVEN, VOLUME = int(os.environ.get("SMOKE_SEVEN", 7)), int(os.environ.get("SMOKE_VOLUME", 3))
APPS = {"roll": ("v.test", 3), "vol": ("vol.test", 1)}
SLOWER = 5  # seconds the second and third pod of the slow deploy get ready after the first
AFTER = 15  # seconds watched after the last new pod is ready: the old ones stop after 10


def say(text):
    print(f"driver {time.strftime('%H:%M:%S')} {text}", flush=True)


def inner(machine, *args):
    done = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "docker", *args], capture_output=True,
                          text=True, timeout=60, check=args[0] == "ps")
    return done.stdout


def running(app):
    """The running containers of an app on all machines: id to {alloc, machine}."""
    found = {}
    for machine in MACHINES:
        for line in inner(machine, "ps", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                          '{{.ID}} {{.Label "nca.alloc"}}').splitlines():
            container, alloc = line.split()
            if alloc.startswith(app + "/"):
                found[container] = {"id": container, "alloc": alloc, "machine": machine}
    return found


def passed(container):
    """The startup and readiness successes, in order, from the two NCA probes of /health?probe=ready."""
    lines = [line.split() for line in inner(container["machine"], "logs", container["id"]).splitlines()]
    return [float(p[1]) for p in lines if len(p) == 3 and p[0] == "ready" and p[2] == "nca-health"]


def answers(app, version):
    for address in INGRESS.values():
        try:
            connection = http.client.HTTPConnection(address, 80, timeout=3)
            connection.request("GET", "/", headers={"Host": APPS[app][0], "Connection": "close"})
            response = connection.getresponse()
            body = response.read(200).decode("ascii", "replace")
            connection.close()
        except OSError:
            return False
        if response.status != 200 or f"v={version} " not in body:
            return False
    return True


def declaration(app, version, env):
    host, scale = APPS[app]
    volumes = {"volumes": {"/data": Volume("data", type="local", size="64Mi")}} if app == "vol" else {}
    return App(app, image=IMAGES[version], port=8080, health="/health", scale=scale, env=env,
               routes=[Route(host, https=False)], reserved_cpu=0.1, reserved_memory="64Mi", **volumes)


def deploy(cluster, record, kind, app, version, env=None):
    scale = APPS[app][1]
    before = running(app)
    entry = {"kind": kind, "app": app, "version": version, "env": env or {}, "pre": list(before.values())}
    entry["t_change"] = time.time()
    try:
        deployment = cluster.deploy(declaration(app, version, env))
        entry["t_accepted"] = time.time()
        status = deployment.wait_ready(timeout="90s")
        entry["state"], entry["message"] = status.state, status.message
    except DeploymentError as error:
        entry["state"], entry["message"] = error.state, str(error)
    except Exception as error:  # what a deploy ran into is a result of sentence (7), and the run goes on
        entry["state"], entry["message"] = "error", f"{type(error).__name__}: {error}"
    entry["t_done"] = time.time()

    new, end = {}, time.monotonic() + 90
    while True:
        now = running(app)
        fresh = {i: c for i, c in now.items() if i not in before}
        for i, container in fresh.items():
            if not new.get(i, {}).get("ready2"):
                seen = passed(container)
                new[i] = dict(container, ready=seen[0] if seen else None,
                              ready2=seen[1] if len(seen) > 1 else None, by="nca-health" if seen else None)
        ready = [new[i]["ready2"] for i in fresh if new[i]["ready2"]]
        entry["settled"] = len(now) == scale and len(fresh) == scale and len(ready) == scale
        if entry["settled"] and time.time() >= max(ready) + AFTER:
            break
        if time.monotonic() > end:
            entry["settled"] = False
            break
        time.sleep(2)
    entry["new"] = list(new.values())
    entry["left"] = [i for i in running(app) if i in before]  # old containers that had not stopped by now
    record.write(json.dumps(entry) + "\n")
    record.flush()
    first = min((c["ready"] for c in new.values() if c["ready"]), default=None)
    say(f"{kind} {app} -> {version}: {entry['state']} after {entry['t_done'] - entry['t_change']:.1f} s, "
        f"first pod ready {first - entry['t_change']:.2f} s after the change, settled {entry['settled']}"
        if first else f"{kind} {app} -> {version}: {entry['state']} {entry['message']}, no new pod was ready")


def main():
    cluster = Cluster(f"https://{MACHINES['m1']}:7400", api_key=Path(os.environ["KEY_FILE"]).read_text().strip())
    with (OUT / "deploys.jsonl").open("w") as record:
        for app in APPS:
            deploy(cluster, record, "first", app, "a")
            end = time.monotonic() + 90
            while not answers(app, "a"):
                if time.monotonic() > end:
                    raise SystemExit(f"{app} answers on no ingress machine within 90 s of its first deploy")
                time.sleep(1)
        load = subprocess.Popen([sys.executable, str(HERE / "load.py"), str(OUT / "load.tsv"), "50",
                                 *(f"{a}={host}" for a, (host, _) in APPS.items()), "--",
                                 *(f"{n}={ip}" for n, ip in INGRESS.items())])
        try:
            time.sleep(10)
            current = "a"
            for _ in range(SEVEN):
                current = "b" if current == "a" else "a"
                deploy(cluster, record, "seven", "roll", current)
            slots = sorted(int(c["alloc"].rsplit("/", 1)[1]) for c in running("roll").values())
            current = "b" if current == "a" else "a"
            deploy(cluster, record, "slow", "roll", current, {"SLOW": str(SLOWER), "FAST_SLOT": str(slots[0])})
            current = "a"
            for _ in range(VOLUME):
                current = "b" if current == "a" else "a"
                deploy(cluster, record, "volume", "vol", current)
            time.sleep(5)
        finally:
            load.send_signal(signal.SIGTERM)
            load.wait(timeout=60)


main()
