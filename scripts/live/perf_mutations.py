"""Fixed eight-client, twenty-second mutation streams with committed convergence."""

import copy
import csv
import http.client
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet
from perf_workloads import Daemon, wait_for


SEED = 24_009
APPS = 20
RATE = 25
IMAGES = ("nginx:stable-alpine", "nginx:mainline-alpine")
ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])


def fixture(index, replicas=5, image=IMAGES[0], marker="base", prefix="churn"):
    return {"name": f"{prefix}-{index:02}", "pods": [{
        "name": "web", "image": image, "replicas": replicas,
        "env": {"FIXTURE_MARK": marker}, "resources": {"cpu": .05, "memory": "32Mi"},
    }]}


def stream(seed, count):
    rng = random.Random(seed)
    if count == 50:
        mix = [("scale", 20), ("image", 15), ("env", 10), ("recycle", 5)]
    else:
        mix = [("scale", 200), ("image", 150), ("env", 100), ("recycle", 50)]
    operations = [kind for kind, copies in mix for _ in range(copies)]
    rng.shuffle(operations)
    clients = [[] for _ in range(8)]
    for sequence, kind in enumerate(operations):
        worker = sequence % len(clients)
        app = rng.choice(list(range(worker, APPS, len(clients))))
        params = rng.randint(3, 7) if kind == "scale" else str(sequence)
        clients[worker].append((sequence, kind, app, params))
    return clients


def churn(connect, before, seed, count, rows):
    start = time.monotonic() + 1
    expected = copy.deepcopy(before)

    def run(worker, operations):
        conn = connect(worker)
        events = []
        try:
            for sequence, kind, index, params in operations:
                # Each worker owns a disjoint set of apps, so image/env applies preserve
                # the completed scale and delete/recreate state in that worker's history.
                planned = start + sequence / RATE
                time.sleep(max(0, planned - time.monotonic()))
                app = expected[index]
                pod = app["pods"][0]
                name = app["name"]
                sent = time.monotonic()
                success = True
                try:
                    if kind == "scale":
                        pod["replicas"] = params
                        conn.request("POST", f"/v1/apps/{name}/pods/web:scale", {"replicas": params})
                    elif kind == "recycle":
                        conn.delete(name)
                        conn.request("PUT", "/v1/blueprint", {"apps": [app]})
                    else:
                        if kind == "image":
                            pod["image"] = IMAGES[pod["image"] == IMAGES[0]]
                        else:
                            pod["env"]["FIXTURE_MARK"] = params
                        conn.request("PUT", "/v1/blueprint", {"apps": [app]})
                except (OSError, RuntimeError, http.client.HTTPException):
                    conn.conn.close()
                    success = False
                answered = time.monotonic()
                events.append((sequence, worker, kind, name, sent - start, answered - start, success))
        finally:
            conn.close()
        return events

    with ThreadPoolExecutor(max_workers=8) as clients:
        tasks = [clients.submit(run, worker, actions) for worker, actions in enumerate(stream(seed, count))]
        for task in tasks:
            rows.extend(task.result())
    return expected, start + max(row[5] for row in rows)


def differences(driver, apps, first_only=False):
    mismatches = []
    for app in apps.values():
        target = app["pods"][0]
        current = driver.request("GET", f"/v1/apps/{app['name']}/pods/web")
        differing = [key for key in ("image", "replicas", "env") if current["spec"].get(key) != target[key]]
        instances = driver.instances(app["name"])
        aligned = sum(row["status"] == "Ready" and row["generation"] == current["generation"]
                      for row in instances)
        if differing or aligned != target["replicas"] or len(instances) != target["replicas"]:
            mismatches.append((app["name"], differing, target["replicas"], len(instances), aligned,
                               sorted({(row["generation"], row["status"]) for row in instances})))
            if first_only:
                break
    return mismatches


def converged(driver, apps):
    return not differences(driver, apps, first_only=True)


def main():
    ca, *hosts = sys.argv[1:]
    fleet = Fleet(ca, hosts)
    measured = []
    try:
        wait_for(fleet.all_ready, "three Ready machines")
        for machine in fleet.hosts:
            fleet.exec(machine, "docker", "image", "inspect", *IMAGES)
        hosts = list(fleet.hosts.values())

        def connect(worker):
            return Daemon(hosts[worker % len(hosts)], fleet.ca_file, None)

        def no_runtime_left():
            for machine in fleet.hosts:
                rows = fleet.exec(machine, "docker", "ps", "-a", "--filter", "label=nca.alloc",
                    "--format", '{{.Label "nca.alloc"}}').stdout.splitlines()
                if any(row.startswith("churn-r") for row in rows):
                    return False
            return True

        with (ARTIFACTS / "perf009-requests.csv").open("w") as file:
            table = csv.writer(file)
            table.writerow(("repeat", "seed", "sequence", "client", "operation", "app",
                            "sent_s", "answered_s", "success"))
            for repetition in range(6):
                before = {i: fixture(i, prefix=f"churn-r{repetition}") for i in range(APPS)}
                fleet.driver.request("PUT", "/v1/blueprint", {"apps": list(before.values())})
                wait_for(lambda: converged(fleet.driver, before), "100 Ready at start", timeout=150)
                count, seed = (500, SEED) if repetition else (50, SEED - 1)
                samples = []
                desired, last = churn(connect, before, seed, count, samples)
                for sample in sorted(samples):
                    table.writerow((repetition, seed, *sample))
                file.flush()
                try:
                    wait_for(lambda: converged(fleet.driver, desired), "desired Ready set", timeout=60)
                    settled = time.monotonic() - last
                except RuntimeError:
                    settled = float("inf")
                    print(f"PERF-009 unsettled={differences(fleet.driver, desired)[:6]}", flush=True)
                latencies = [(row[5] - row[4]) * 1000 for row in samples]
                timely = sum(row[4] <= 20 for row in samples)
                good = sum(row[6] for row in samples)
                p50, p99 = pct(latencies, .50), pct(latencies, .99)
                passed = timely >= 480 and good == count and p50 <= 50 and p99 <= 300 and settled <= 60
                print(f"PERF-009 run={repetition} seed={seed} mutations={count} sent_in_20s={timely} "
                      f"successes={good} p50_ms={p50:.5f} p99_ms={p99:.5f} "
                      f"settled_s={settled:.5f} absolute_pass={passed}", flush=True)
                if repetition:
                    measured.append(passed)
                for app in before.values():
                    fleet.driver.delete(app["name"])
                wait_for(no_runtime_left, "previous nca cohort containers removed", timeout=150)
        assert len(measured) == 5 and all(measured)
    finally:
        fleet.driver.close()


if __name__ == "__main__":
    main()
