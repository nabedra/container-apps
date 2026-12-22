"""VSTART-001: the measurement. Runs on the WSL host against a cluster made by cluster.sh.

One process does the deploy, reads the event watch and keeps the clock (time.monotonic). The HTTP
GET to a pod runs on the machine that hosts it, through a shell loop kept open with `docker exec`,
because pod addresses are reachable only from the machines. EXPECTED.md fixes what is measured.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from nabedra_container_apps import App, Cluster
import nabedra_container_apps

MACHINES = ("m1", "m2", "m3")
CAP = 30.0
BOUND = 1.000
GET_LOOP = (
    "while read -r id url; do code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \"$url\" </dev/null); "
    "echo \"$id $code\"; done"
)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True, check=True).stdout.strip()


def rank(samples: list[float], p: float) -> float:
    ordered = sorted(samples)
    return ordered[math.ceil(p * len(ordered)) - 1]


class Machine:
    def __init__(self, prefix: str, name: str) -> None:
        self.name, self.container = name, f"{prefix}-{name}"

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["docker", "exec", self.container, *args], capture_output=True, text=True,
                              timeout=90, check=check)

    def app_containers(self) -> list[str]:
        return self.run("docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
                        '{{.ID}} {{.Label "nca.alloc"}}').stdout.split("\n")[:-1]

    def has_image(self, ref: str) -> bool:
        return self.run("docker", "image", "inspect", "--format", "{{.Id}}", ref, check=False).returncode == 0


class Getter:
    """A `curl` loop on one machine: the request leaves as soon as its line is written."""

    def __init__(self, machine: Machine) -> None:
        self.process = subprocess.Popen(["docker", "exec", "-i", machine.container, "sh", "-c", GET_LOOP],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.answers: dict[str, "queue.Queue[tuple[str, float]]"] = {}
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            done = time.monotonic()
            key, _, code = line.strip().partition(" ")
            with self.lock:
                box = self.answers.get(key)
            if box is not None:
                box.put((code, done))

    def get(self, key: str, url: str) -> tuple[str, float, float]:
        box: "queue.Queue[tuple[str, float]]" = queue.Queue()
        assert self.process.stdin is not None
        with self.lock:
            self.answers[key] = box
            sent = time.monotonic()
            self.process.stdin.write(f"{key} {url}\n")
            self.process.stdin.flush()
        code, done = box.get(timeout=15)
        return code, sent, done

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Run:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.out = Path(args.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.machines = [Machine(args.prefix, name) for name in MACHINES]
        self.client = Cluster(args.endpoint, api_key=os.environ["NCA_API_KEY"])
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)
        self.getters = {m.name: Getter(m) for m in self.machines}
        self.machine_names: dict[str, str] = {}
        self.events: "queue.Queue[object]" = queue.Queue()
        self.app = ""
        self.gets: dict[str, dict[str, object]] = {}
        self.get_threads: list[threading.Thread] = []
        self.recorders: list[subprocess.Popen[bytes]] = []
        self.log = (self.out / "run.log").open("w", buffering=1)

    def say(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}"
        print(line, flush=True)
        self.log.write(line + "\n")

    # ── observers ───────────────────────────────────────────────────────────────────────────
    def record_docker_events(self) -> None:
        for m in self.machines:
            target = (self.out / f"docker-events-{m.name}.jsonl").open("wb")
            self.recorders.append(subprocess.Popen(
                ["docker", "exec", m.container, "docker", "events", "--filter", "event=create",
                 "--filter", "event=pull", "--format", "{{json .}}"], stdout=target))

    def read_watch(self) -> None:
        try:
            for event in self.watch:
                arrived = time.monotonic()
                pod_id = event.data.get("pod_id")
                if event.type == "pod.ready" and event.app_id == self.app and pod_id not in self.gets:
                    record: dict[str, object] = {"arrived": arrived, "machine_id": event.machine_id
                                                 or event.data.get("machine_id")}
                    self.gets[pod_id] = record
                    thread = threading.Thread(target=self.probe, args=(self.app, pod_id, record), daemon=True)
                    self.get_threads.append(thread)
                    thread.start()
                    self.events.put(pod_id)
        except BaseException as error:  # handed to the main thread
            self.events.put(error)

    def probe(self, app: str, pod_id: str, record: dict[str, object]) -> None:
        try:
            pod = next(p for p in self.client.apps.pods(app) if p.id == pod_id)
            address = pod.addresses[0]
            host = address if address.count(":") != 1 else address.split(":")[0]
            code, sent, done = self.getters[self.machine_names[str(record["machine_id"])]].get(
                pod_id, f"http://{host}:80/")
            record.update(address=host, code=code, get_sent=sent, get_done=done)
        except BaseException as error:
            record.update(code="error", error=f"{type(error).__name__}: {error}")

    # ── cluster ─────────────────────────────────────────────────────────────────────────────
    def snapshot(self, label: str) -> dict[str, object]:
        status = self.client.status()
        listed = self.client.machines.list()
        for machine in listed:
            host = machine.address.split(":")[0]
            self.machine_names[machine.id] = "m" + str(int(host.rsplit(".", 1)[1]) - 10)
        rows = [{"name": self.machine_names[m.id], "state": m.state, "role": m.role, "raft_role": m.raft_role,
                 "ingress": m.ingress, "version": m.daemon_version} for m in listed]
        data = {"label": label, "cluster_status": repr(status), "machines": rows}
        self.say(f"{label}: machines {[(r['name'], r['state'], r['raft_role'], r['version']) for r in rows]}")
        return data

    def clean_machines(self) -> tuple[bool, list[str]]:
        images = list(self.pool.map(lambda m: m.has_image(self.args.image), self.machines))
        left = [line for lines in self.pool.map(Machine.app_containers, self.machines) for line in lines]
        return all(images), left

    def wait_gone(self) -> float:
        start = time.monotonic()
        while time.monotonic() - start < 120:
            if not any(self.pool.map(Machine.app_containers, self.machines)):
                return time.monotonic() - start
            time.sleep(0.2)
        raise RuntimeError("containers of the removed app are still there after 120 s")

    def wait_load(self) -> None:
        deadline = time.monotonic() + 1800
        while os.getloadavg()[0] >= 8 and time.monotonic() < deadline:
            self.say(f"waiting for load below 8: {uptime()}")
            time.sleep(30)

    # ── one repetition ──────────────────────────────────────────────────────────────────────
    def repetition(self, index: int, counted: bool) -> dict[str, object]:
        app = f"vs-{index:03d}"
        image_present, left = self.clean_machines()
        self.app, self.gets, self.get_threads = app, {}, []
        while not self.events.empty():
            self.events.get()
        declaration = App(app, image=self.args.image, port=80, scale=3)
        result: dict[str, object] = {"index": index, "counted": counted, "app": app, "image_present": image_present,
                                     "containers_before": left, "load": os.getloadavg(), "errors": []}
        errors: list[str] = result["errors"]  # type: ignore[assignment]
        sent_wall = time.time_ns()
        sent = time.monotonic()
        try:
            self.client.deploy(declaration)
        except Exception as error:
            errors.append(f"deploy: {type(error).__name__}: {error}")
        result["deploy_call_s"] = time.monotonic() - sent
        result["sent_wall_ns"] = sent_wall
        ready: list[str] = []
        while len(ready) < 3:
            remaining = sent + CAP - time.monotonic()
            if remaining <= 0:
                break
            try:
                item = self.events.get(timeout=remaining)
            except queue.Empty:
                break
            if isinstance(item, BaseException):
                raise RuntimeError(f"the event watch ended: {item!r}")
            ready.append(str(item))
        for thread in list(self.get_threads):
            thread.join(timeout=30)
        pods = []
        for pod_id in ready:
            record = self.gets[pod_id]
            arrived = float(record["arrived"])  # type: ignore[arg-type]
            row = {"pod_id": pod_id, "sample_s": min(arrived - sent, CAP),
                   "machine": self.machine_names.get(str(record["machine_id"])), "address": record.get("address"),
                   "code": record.get("code"), "error": record.get("error")}
            if "get_sent" in record:
                row["get_sent_after_ready_s"] = float(record["get_sent"]) - arrived  # type: ignore[arg-type]
                row["get_done_after_ready_s"] = float(record["get_done"]) - arrived  # type: ignore[arg-type]
            pods.append(row)
        for _ in range(3 - len(pods)):
            pods.append({"pod_id": None, "sample_s": CAP, "machine": None, "address": None, "code": None,
                         "error": "no Ready event within 30 s"})
        result["pods"] = pods
        self.client.apps.remove(app)
        result["gone_after_s"] = self.wait_gone()
        samples = " ".join(f"{p['sample_s']:.3f}" for p in pods)
        self.say(f"rep {index:03d} {'counted' if counted else 'warm-up'} samples {samples} "
                 f"codes {[p['code'] for p in pods]} machines {sorted(str(p['machine']) for p in pods)} "
                 f"deploy {result['deploy_call_s']:.3f} load {result['load'][0]:.2f}"
                 + ("" if image_present and not left else f" PRECONDITION image={image_present} left={left}")
                 + (f" errors {errors}" if errors else ""))
        return result

    # ── the whole run ───────────────────────────────────────────────────────────────────────
    def main(self) -> None:
        args = self.args
        summary: dict[str, object] = {"args": vars(args), "sdk": nabedra_container_apps.__file__,
                                      "started": time.strftime("%FT%TZ", time.gmtime())}
        results: list[dict[str, object]] = []
        try:
            summary["cluster_before"] = self.snapshot("before")
            self.wait_load()
            summary["uptime_warmup_start"] = uptime()
            self.record_docker_events()
            self.watch = self.client.watch(events=["pod.ready"])
            threading.Thread(target=self.read_watch, daemon=True).start()
            for index in range(args.warmups):
                results.append(self.repetition(index, False))
            self.wait_load()
            summary["uptime_counted_start"] = uptime()
            summary["counted_start_wall_ns"] = time.time_ns()
            self.say(f"counted part starts: {summary['uptime_counted_start']}")
            for index in range(args.warmups, args.warmups + args.reps):
                results.append(self.repetition(index, True))
            summary["counted_end_wall_ns"] = time.time_ns()
            summary["uptime_counted_end"] = uptime()
            self.say(f"counted part ends: {summary['uptime_counted_end']}")
            summary["cluster_after"] = self.snapshot("after")
            # Positive control of the pull recorder, after the counted part: a pull of the present image.
            summary["control_pull_wall_ns"] = time.time_ns()
            for m in self.machines:
                m.run("docker", "pull", args.image)
            time.sleep(3)
        finally:
            (self.out / "repetitions.json").write_text(json.dumps(results, indent=1))
            for recorder in self.recorders:
                recorder.terminate()
                recorder.wait(timeout=10)
            for getter in self.getters.values():
                getter.close()
            (self.out / "summary.json").write_text(json.dumps(summary, indent=1))
        self.report(summary, results)

    def report(self, summary: dict[str, object], results: list[dict[str, object]]) -> None:
        counted = [r for r in results if r["counted"]]
        samples = [p["sample_s"] for r in counted for p in r["pods"]]  # type: ignore[index]
        start, end = int(summary["counted_start_wall_ns"]), int(summary["counted_end_wall_ns"])  # type: ignore[arg-type]
        sent = {r["app"]: int(r["sent_wall_ns"]) for r in results}  # type: ignore[arg-type]
        pulls, control_pulls, creates, early, per_app, others = [], {}, 0, [], {}, []
        for m in self.machines:
            for line in (self.out / f"docker-events-{m.name}.jsonl").read_text().splitlines():
                event = json.loads(line)
                at, kind, action = int(event["timeNano"]), event.get("Type"), event.get("Action")
                if kind == "image" and action == "pull":
                    if at >= int(summary["control_pull_wall_ns"]):  # type: ignore[arg-type]
                        control_pulls[m.name] = control_pulls.get(m.name, 0) + 1
                    else:
                        pulls.append({"machine": m.name, "at": at, "counted": start <= at <= end})
                if kind == "container" and action == "create":
                    label = event.get("Actor", {}).get("Attributes", {}).get("nca.alloc")
                    if label is None:
                        name = event.get("Actor", {}).get("Attributes", {}).get("name")
                        others.append({"machine": m.name, "name": name, "at": at, "counted": start <= at <= end})
                        continue
                    app = label.split("/")[0]
                    creates += 1
                    per_app[app] = per_app.get(app, 0) + 1
                    if app not in sent or at < sent[app]:
                        early.append({"machine": m.name, "app": app, "at": at})
        pods = [p for r in counted for p in r["pods"]]  # type: ignore[index]
        metrics = {
            "samples": len(samples),
            "min_s": min(samples), "p50_s": rank(samples, 0.50), "p95_s": rank(samples, 0.95),
            "p99_s": rank(samples, 0.99), "max_s": max(samples),
            "over_bound": sum(s > BOUND for s in samples), "at_cap": sum(s >= CAP for s in samples),
            "p95_within_bound": rank(samples, 0.95) <= BOUND,
            "get_200": sum(p["code"] == "200" for p in pods), "get_other": [p for p in pods if p["code"] != "200"],
            "get_sent_after_ready_max_s": max((p.get("get_sent_after_ready_s", 0) for p in pods), default=None),
            "get_sent_after_ready_p50_s": rank([p.get("get_sent_after_ready_s", CAP) for p in pods], 0.5),
            "deploy_call_min_s": min(r["deploy_call_s"] for r in counted),
            "deploy_call_p50_s": rank([float(r["deploy_call_s"]) for r in counted], 0.5),  # type: ignore[arg-type]
            "deploy_call_max_s": max(r["deploy_call_s"] for r in counted),
            "pull_events_total_before_control": len(pulls), "pull_events_counted_part": sum(p["counted"] for p in pulls),
            "pull_events_of_the_control_pull": control_pulls,
            "app_container_creates": creates, "creates_before_their_deploy": early,
            "other_container_creates": others,
            "apps_without_3_creates": {a: n for a, n in per_app.items() if n != 3},
            "apps_without_any_create": [a for a in sent if a not in per_app],
            "repetitions_counted": len(counted),
            "repetitions_without_image_on_all": [r["index"] for r in results if not r["image_present"]],
            "repetitions_with_containers_before": [r["index"] for r in results if r["containers_before"]],
            "repetitions_not_on_3_machines": [r["index"] for r in counted
                                              if len({p["machine"] for p in r["pods"]}) != 3],  # type: ignore[index]
            "load1_max_during_counted": max(r["load"][0] for r in counted),  # type: ignore[index]
            "errors": [(r["index"], r["errors"]) for r in results if r["errors"]],
            "uptime_counted_start": summary["uptime_counted_start"], "uptime_counted_end": summary["uptime_counted_end"],
        }
        (self.out / "metrics.json").write_text(json.dumps(metrics, indent=1))
        with (self.out / "samples.csv").open("w") as out:
            out.write("repetition,pod,sample_s,machine,http_code,get_sent_after_ready_s\n")
            for r in counted:
                for i, p in enumerate(r["pods"]):  # type: ignore[arg-type]
                    out.write(f"{int(r['index']) - self.args.warmups},{i},{p['sample_s']:.6f},{p['machine']},"  # type: ignore[call-overload]
                              f"{p['code']},{p.get('get_sent_after_ready_s', '')}\n")
        self.say("METRICS " + json.dumps(metrics))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--reps", type=int, default=70)
    Run(parser.parse_args()).main()
    os._exit(0)
