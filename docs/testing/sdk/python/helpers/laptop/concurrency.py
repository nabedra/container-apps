"""Exercise ordinary SDK calls concurrently against an isolated fleet."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

import nabedra_container_apps as nca


ENDPOINTS = os.environ["NCA_ENDPOINTS"].split(",")
CREDENTIALS = nca.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"])
PREFIX = os.environ["NCA_REVIEW_PREFIX"]
REPORT = Path(os.environ["SDK_REVIEW_REPORT"])
DURATION = 300


def emit(record, **fields):
    with REPORT.open("a", encoding="utf-8") as file:
        print(json.dumps({"record": record, **fields}), file=file, flush=True)


def connect():
    return nca.Cluster.connect(ENDPOINTS, CREDENTIALS, timeout=12)


def pod(name):
    return nca.Pod(name, "busybox:stable", replicas=0, command=["sleep", "1800"],
                   resources=nca.Resources(cpu=0.02, memory="16Mi"),
                   lifecycle=nca.Lifecycle(grace_period="2s"))


def set_and_read(app, handle, count):
    handle.scale(count)
    response = app.pods.get(handle.name)
    if response.spec.replicas != count:
        raise AssertionError(f"{app.name}/{handle.name}: expected {count}, got {response.spec.replicas}")


def workers():
    """A real process, installed interpreter and its own pod handle."""
    app_name, pod_name = sys.argv[2:4]
    with connect() as cluster:
        app = cluster.apps.get(app_name)
        handle = app.pods.get(pod_name)
        started = time.monotonic()
        for step in range(50):
            time.sleep(max(0, started + (step * DURATION / 50) - time.monotonic()))
            set_and_read(app, handle, step % 2)
        print(json.dumps({"pod": pod_name, "scales": 50, "all_reads_match": True,
                          "elapsed_s": round(time.monotonic() - started, 3)}), flush=True)


def processes():
    app_name = "process-review-" + uuid.uuid4().hex[:6]
    owners = [pod(f"process-{number}") for number in range(8)]
    script = str(Path(__file__).resolve())
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(app_name, pods=owners)]))
        processes = []
        try:
            started = time.monotonic()
            for spec in owners:
                processes.append(subprocess.Popen(
                    [sys.executable, "-I", script, "worker", app_name, spec.name],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
            outcomes = []
            for child in processes:
                stdout, stderr = child.communicate(timeout=max(1, started + 350 - time.monotonic()))
                if child.returncode:
                    raise RuntimeError(f"worker exit={child.returncode}: {stderr[-800:]}")
                outcomes.append(json.loads(stdout))
            emit("PYCOR-022", elapsed_s=round(time.monotonic() - started, 3),
                 scale_calls=sum(record["scales"] for record in outcomes), processes=outcomes)
        finally:
            for child in processes:
                if child.poll() is None:
                    child.kill()
                child.wait()
            cluster.apps.delete(app_name)


def threads():
    tag = "thread-review-" + uuid.uuid4().hex[:6]
    fixtures = [nca.App(f"{tag}-{number}", env={"FIXTURE_MARKER": str(number)},
                        pods=[pod(f"worker-{index}") for index in range(4)])
                for number in range(4)]
    existing = []
    with connect() as cluster:
        existing = list(cluster.secrets.list())
        assert not existing, "thread corpus needs an empty secret store"
        for index in range(250):
            cluster.secrets.set(f"{tag}-{index:03}", "synthetic-concurrency-value")
        cluster.apply(nca.Blueprint(apps=fixtures))
        started = time.monotonic()
        barrier = threading.Barrier(17)

        def worker(index):
            group, slot = divmod(index, 4)
            app_name = fixtures[group].name
            app = cluster.apps.get(app_name)
            handle = app.pods.get(f"worker-{slot}")
            barrier.wait(timeout=45)
            count = 0
            for tick in range(125):
                time.sleep(max(0, started + tick * DURATION / 125 - time.monotonic()))
                operation = tick % 4
                if operation == 0:
                    assert cluster.status().id
                elif operation == 1:
                    assert cluster.apps.get(app_name).spec.env["FIXTURE_MARKER"] == str(group)
                elif operation == 2:
                    set_and_read(app, handle, count % 2)
                    count += 1
                else:
                    sequence = [item.name for item in cluster.secrets.list()]
                    assert len(sequence) == len(set(sequence)) == 250
            return {"worker": index, "operations": 125, "scale_and_read_pairs": count}

        def restart():
            for offset in (60, 180):
                time.sleep(max(0, started + offset - time.monotonic()))
                subprocess.run(
                    ["docker", "exec", PREFIX + "-m1", "systemctl", "restart", "nca"],
                    check=True, timeout=25, capture_output=True,
                )
                emit("PYCOR-004", daemon_restart_epoch_s=offset,
                     observed_elapsed_s=round(time.monotonic() - started, 3))

        try:
            with ThreadPoolExecutor(max_workers=17) as pool:
                results = [pool.submit(worker, index) for index in range(16)]
                barrier.wait(timeout=45)
                interruption = pool.submit(restart)
                for future in results:
                    emit("PYCOR-004", **future.result(timeout=330))
                interruption.result(timeout=330)
            emit("PYCOR-004", threads=16, scheduled_operations=2000,
                 elapsed_s=round(time.monotonic() - started, 3), exceptions=0)
        finally:
            for fixture in fixtures:
                cluster.apps.delete(fixture.name)
            for index in range(250):
                cluster.secrets.delete(f"{tag}-{index:03}")


def overscheduled_wire():
    sys.path.insert(0, str(Path(sys.argv[2]) / "tests"))
    from review_wire import answer, certificates, endpoint

    def script(request):
        path = urlsplit(request.path).path
        if path == "/v1/status":
            return answer({"id": "cluster", "name": "scripted", "revision": 0, "voters": ["m1"]})
        if path == "/v1/machines":
            return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
        _, _, ident = path.removeprefix("/v1/apps/").partition("-")
        seed, request_number = map(int, ident.split("-"))
        time.sleep(random.Random(seed * 1_000 + request_number).randrange(51) / 1_000)
        name = path.removeprefix("/v1/apps/")
        return answer({"name": name, "env": {"FIXTURE_MARKER": name}})

    started = time.monotonic()
    negative = "negative" in sys.argv
    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        with endpoint(cert, script) as (server, trace):
            creds = nca.Credentials.from_token("local-thread-fixture", ca=str(cert[0]))
            with nca.Cluster.connect([f"https://{server}"], creds, timeout=5) as cluster:
                seeded = range(1, 21) if not negative else range(1, 2)
                requests = 0
                with ThreadPoolExecutor(max_workers=16) as pool:
                    for seed in seeded:
                        names = [f"echo-{seed}-{i}" for i in range(500 if not negative else 80)]

                        def ask(name):
                            observed = cluster.apps.get(name).spec.env["FIXTURE_MARKER"]
                            assert observed == name, (name, observed)

                        try:
                            for _ in pool.map(ask, names):
                                requests += 1
                        except (nca.ContainerAppsError, AssertionError) as error:
                            if not negative:
                                raise
                            emit("PYCOR-004", unlocked_control_rejected=type(error).__name__,
                                 successful_before_failure=requests)
                            return
                assert not negative, "unlocked SDK passed the contention control"
                assert requests == 10_000 and len(trace) == requests + 2, (requests, len(trace))
                emit("PYCOR-004", scripted_calls=requests, seeds=list(seeded), mismatches=0,
                     concurrent_clients=16, elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    {"worker": workers, "processes": processes, "threads": threads, "wire": overscheduled_wire}[sys.argv[1]]()

