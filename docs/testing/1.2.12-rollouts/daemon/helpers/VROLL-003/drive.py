"""The updates of VROLL-003 from v1 to v2 under load. It writes OUT/runs.jsonl and judges nothing: judge.py does.

    drive.py OUT IMAGE_V1 IMAGE_V2      environment: KEY_FILE, PREFIX, M1, M2, M3 (addresses), RUNS, READY_AFTER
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
from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT, IMAGES = Path(sys.argv[1]), {"v1": sys.argv[2], "v2": sys.argv[3]}
PREFIX, MACHINES = os.environ["PREFIX"], ("m1", "m2", "m3")
INGRESS = {"m1": os.environ["M1"], "m2": os.environ["M2"]}
BEFORE, AFTER = 20, 30  # seconds of load before the update and after the rollout has ended
QUIET, LOAD_LIMIT = 10, 8


def say(text):
    print(f"drive {time.strftime('%H:%M:%S')} {text}", flush=True)


def app(version):
    return App("web", image=IMAGES[version], port=8080, health="/health", scale=3, env={"READY_AFTER": os.environ["READY_AFTER"]},
               routes=[Route("roll.test", https=False)], reserved_cpu=0.1, reserved_memory="64Mi")


def containers():
    """The running containers of the app, as Docker lists them on each machine."""
    found = []
    for machine in MACHINES:
        listed = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc"],
                                capture_output=True, text=True, timeout=60, check=True).stdout
        found += [{"machine": machine, "id": i} for i in listed.split()]
    return found


def answers(version):
    for address in list(INGRESS.values()) * 6:
        try:
            connection = http.client.HTTPConnection(address, 80, timeout=3)
            connection.request("GET", "/visitor/setup", headers={"Host": "roll.test", "Connection": "close"})
            response = connection.getresponse()
            body = response.read().decode("latin-1")
            connection.close()
        except OSError:
            return False
        if response.status != 200 or f"version={version} " not in body:
            return False
    return True


def until(what, seconds, true):
    end = time.monotonic() + seconds
    while not true():
        if time.monotonic() > end:
            raise SystemExit(f"after {seconds} s still not: {what}")
        time.sleep(1)


def load():
    return float(open("/proc/loadavg").read().split()[0])


def update(cluster, run):
    cluster.deploy(app("v1")).wait_ready(timeout="180s")
    until("three containers, and both ingress machines answer with v1", 90, lambda: len(containers()) == 3 and answers("v1"))
    time.sleep(QUIET)
    until(f"a load below {LOAD_LIMIT}", 1800, lambda: load() < LOAD_LIMIT)
    record = {"run": run, "load_at_start": load(), "old": containers()}
    clients = [subprocess.Popen([sys.executable, str(HERE / "load.py"), str(OUT / f"requests-{run}-{name}.tsv"), str(run), name, address])
               for name, address in INGRESS.items()]
    try:
        time.sleep(BEFORE)
        record["update"] = time.time()
        deployment = cluster.deploy(app("v2"))
        asked = record["update"]
        while True:
            # The rollout ended between the last look that did not say so and the one that does.
            before, asked = asked, time.time()
            record["state"] = deployment.status().state
            if record["state"] in ("ready", "failed", "superseded", "stopped") or asked > record["update"] + 180:
                break
            time.sleep(0.25)
        record["not_ended_at"], record["ended_at"] = before, time.time()
        time.sleep(AFTER)
    finally:
        for client in clients:
            client.send_signal(signal.SIGTERM)
        for client in clients:
            client.wait(timeout=30)
    record["load_at_end"], record["left"] = load(), containers()
    say(f"run {run}: {record['state']} after {record['ended_at'] - record['update']:.1f} s, load {record['load_at_start']} to {record['load_at_end']}")
    return record


def main():
    cluster = Cluster(f"https://{INGRESS['m1']}:7400", api_key=Path(os.environ["KEY_FILE"]).read_text().strip())
    with (OUT / "runs.jsonl").open("w") as out:
        for run in range(1, int(os.environ["RUNS"]) + 1):
            out.write(json.dumps(update(cluster, run)) + "\n")
            out.flush()


main()
