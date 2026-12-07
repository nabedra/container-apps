"""Pinned k3s Job and CronJob runtime-start companions for PERF-020/021."""

import calendar
import csv
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_kube_workloads import Kube
from perf_workloads import wait_for


COLLECTION = "/apis/batch/v1/namespaces/default/"
SCHEDULED = "batch.kubernetes.io/cronjob-scheduled-timestamp"
LABELS = {"fixture": "perf"}
MINUTE_NS = 60 * 10**9


def time_ns(value):
    if str(value).isdigit():
        return int(value)
    head, fraction, _ = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|\+00:00)", value).groups()
    epoch = calendar.timegm(time.strptime(head, "%Y-%m-%dT%H:%M:%S"))
    return epoch * 10**9 + int((fraction or "").ljust(9, "0"))


def job_resource(image):
    return {"backoffLimit": 0, "parallelism": 1, "completions": 1, "template": {
        "metadata": {"labels": LABELS}, "spec": {"restartPolicy": "Never", "containers": [
            {"name": "one-shot", "image": image, "imagePullPolicy": "Never", "command": ["sh", "-c", "exit 0"]},
        ]}}}


def start_monitor(kube):
    def monitor():
        try:
            while True:
                sample = kube.events.get()
                if isinstance(sample, Exception):
                    raise sample
                row = sample.pod
                phase = row.get("status", {}).get("phase")
                if phase == "Failed":
                    raise RuntimeError(f"one-shot Pod failed: {row['metadata']['name']}")
                if phase != "Succeeded":
                    continue
                pod = row["metadata"]
                [state] = row["status"]["containerStatuses"]
                assert state["restartCount"] == 0 and state["state"]["terminated"]["exitCode"] == 0
                name = pod["labels"]["batch.kubernetes.io/job-name"]
                machine = row["spec"]["nodeName"]
                container = state["containerID"].split("://", 1)[1]
                result = docker("exec", Fleet.container(machine), "k3s", "crictl", "inspect", container)
                runtime = json.loads(result.stdout)["status"]
                assert runtime["exitCode"] == 0
                started = time_ns(runtime["startedAt"])
                available.put((name, pod["uid"], machine, started))
        except Exception as error:
            available.put(error)

    available = queue.Queue()
    threading.Thread(target=monitor, daemon=True).start()
    return available


def collect(available, expected, timeout=100):
    results = {}
    until = time.monotonic() + timeout
    while len(results) != len(expected):
        item = available.get(timeout=max(0.01, until - time.monotonic()))
        if isinstance(item, Exception):
            raise item
        name, uid, machine, started = item
        if name in expected:
            existing = results.setdefault(name, (uid, machine, started))
            assert existing == (uid, machine, started), name
        assert time.monotonic() < until
    return results


def measure_jobs(kube, available, image):
    answers = {}
    started = time.monotonic() + 1
    for i in range(210):
        time.sleep(max(0, started + i - time.monotonic()))
        assert time.monotonic() - started - i <= .20
        name = f"perf-job-{i:03}"
        answer = kube.request("POST", COLLECTION + "jobs", {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": name, "labels": LABELS}, "spec": job_resource(image)})
        assert answer["metadata"]["name"] == name
        answers[name] = time.time_ns()
    rows = collect(available, answers)
    return [(name, answer, *rows[name]) for name, answer in answers.items() if int(name[-3:]) >= 10]


def measure_cron(kube, available, image):
    owners = set()
    for i in range(20):
        name = f"perf-minute-{i:02}"
        kube.request("POST", COLLECTION + "cronjobs", {"apiVersion": "batch/v1", "kind": "CronJob",
            "metadata": {"name": name}, "spec": {"schedule": "* * * * *", "timeZone": "Etc/UTC",
                "successfulJobsHistoryLimit": 12, "jobTemplate": {"metadata": {"labels": LABELS},
                    "spec": job_resource(image)}}})
        owners.add(name)
    warm = (time.time_ns() // MINUTE_NS + 1) * MINUTE_NS
    first, last = warm + MINUTE_NS, warm + 10 * MINUTE_NS
    time.sleep(max(0, last / 1e9 - time.time() + 6))
    planned = {(name, t) for name in owners for t in range(first, last + 1, MINUTE_NS)}

    def occurrences():
        expected = {}
        for row in kube.request("GET", COLLECTION + "jobs?labelSelector=fixture%3Dperf")["items"]:
            meta = row["metadata"]
            [owner] = meta["ownerReferences"]
            anchor = time_ns(meta["annotations"][SCHEDULED])
            if first <= anchor <= last:
                key = owner["name"], anchor
                assert owner["name"] in owners and meta["name"] not in expected
                expected[meta["name"]] = key
        assert len(expected) <= 200
        return expected if len(expected) == 200 and set(expected.values()) == planned else None

    expected = wait_for(occurrences, "200 unique K3s CronJob schedule slots", timeout=65)
    rows = collect(available, expected)
    return [(name, anchor, *rows[name]) for name, (_, anchor) in expected.items()]


def main(mode, host, client_dir, image):
    kube = Kube(host, Path(client_dir))
    available = start_monitor(kube)
    rows = (measure_jobs if mode == "jobs" else measure_cron)(kube, available, image)
    assert len(rows) == 200
    uid = {row[2] for row in rows}
    assert len(uid) == len(rows)
    record = "PERF-020" if mode == "jobs" else "PERF-021"
    with (Path(os.environ["PERF_ARTIFACTS"]) / f"{record.lower()}-k3s.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("job", "anchor_ns", "pod_uid", "machine", "runtime_started_ns", "delay_s"))
        delays = []
        for name, anchor, pod, machine, started in rows:
            elapsed = (started - anchor) / 1e9
            delays.append(elapsed)
            writer.writerow((name, anchor, pod, machine, started, elapsed))
    if mode == "cron":
        assert min(delays) >= 0
    print(f"{record} product=k3s n=200 min_s={min(delays):.6f} p50_s={pct(delays, .50):.6f} "
          f"p99_s={pct(delays, .99):.6f} max_s={max(delays):.6f} image_pull_policy=Never", flush=True)


def compare_jobs(nca_file, comparator_file, comparator="k3s"):
    import re
    from decimal import Decimal

    def summary(path):
        row, = [dict(re.findall(r"(\w+)=([\w.]+)", line))
                for line in Path(path).read_text().splitlines() if line.startswith("PERF-020 ") and " n=200 " in line]
        return row

    nca, other = summary(nca_file), summary(comparator_file)
    assert nca["image_pulls"] == "0"
    if comparator == "k3s":
        assert other["product"] == "k3s" and other["image_pull_policy"] == "Never"
        limit = Decimal("1.0")
    else:
        assert comparator == "nomad" and other["engine"] == "nomad" and other["image_pulls"] == "0"
        limit = Decimal("1.5")
    ratio = Decimal(nca["p99_s"]) / Decimal(other["p99_s"])
    passed = nca["absolute_pass"] == "True" and ratio <= limit
    print(f"PERF-020 comparator={comparator} p99_ratio={ratio:.6f} limit={limit} pass={passed}", flush=True)
    return passed


if __name__ == "__main__":
    if sys.argv[1] == "compare-jobs":
        sys.exit(not compare_jobs(*sys.argv[2:]))
    main(*sys.argv[1:])
