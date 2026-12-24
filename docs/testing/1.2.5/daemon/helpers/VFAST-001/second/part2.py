"""VFAST-001 part (2), second run: one more pod of an app that runs, then the CPU limits. EXPECTED.md fixes it.

Built on VSTART-001's measure.py: the same event watch, clock, GET from the pod's machine, rank and
load wait.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common
import measure
import quiet_wait
from nabedra_container_apps import App

APP = "vf-one"
LIMIT_APP = "vf-limit"
SETTLED = 10.0

# For every container of a pod: its CPU quota as its cgroup holds it, and what Docker says of it.
LIMITS = r"""
for id in $(docker ps -q --filter label=nca.alloc); do
  pid=$(docker inspect -f '{{.State.Pid}}' "$id")
  path=$(sed -n 's/^0:://p' /proc/$pid/cgroup)
  echo "$(docker inspect -f '{{index .Config.Labels "nca.alloc"}}|{{.HostConfig.NanoCpus}}|{{.HostConfig.NetworkMode}}|{{index .Config.Labels "nca.ip"}}' "$id")|$(cat /sys/fs/cgroup$path/cpu.max)|$path"
done
true
"""


class Part2(measure.Run):
    load_waits = 0

    def wait_load(self) -> None:
        self.load_waits += 1
        if self.load_waits == 1:
            super().wait_load()
        else:
            quiet_wait.wait_counted("part (2), before the counted part", self.say, self.out)

    def declaration(self, name: str, scale: int) -> App:
        return App(name, image=self.args.image, port=80, scale=scale)

    def containers(self) -> dict[str, str]:
        """alloc label -> "machine container-id" over the three machines."""
        found = {}
        for m, lines in zip(self.machines, self.pool.map(measure.Machine.app_containers, self.machines)):
            for line in lines:
                container, alloc = line.split(" ", 1)
                found[alloc] = f"{m.name} {container}"
        return found

    def ready_pods(self, name: str) -> list[str]:
        return [p.id for p in self.client.apps.pods(name) if p.ready]

    def settle(self, name: str, count: int) -> tuple[list[str], dict[str, str]]:
        """Until the app has exactly `count` pods, all ready, and as many containers."""
        start = time.monotonic()
        while time.monotonic() - start < 120:
            pods = self.client.apps.pods(name)
            containers = self.containers()
            mine = {k: v for k, v in containers.items() if k.startswith(name + "/")}
            if len(pods) == count and all(p.ready for p in pods) and len(mine) == count:
                return [p.id for p in pods], mine
            time.sleep(0.2)
        raise RuntimeError(f"{name} did not reach {count} ready pods and containers in 120 s")

    def repetition(self, index: int, counted: bool) -> dict[str, object]:
        settled_pods, _ = self.settle(APP, 1)
        since = time.monotonic()
        time.sleep(SETTLED)
        pods, containers = self.settle(APP, 1)
        if pods != settled_pods:
            raise RuntimeError(f"the pod changed while it was to stay ready: {settled_pods} -> {pods}")
        image_present = all(self.pool.map(lambda m: m.has_image(self.args.image), self.machines))
        self.app, self.gets, self.get_threads = APP, {}, []
        # The pod that runs already: an event of it is not the new pod's.
        self.gets[pods[0]] = {"old": True}
        while not self.events.empty():
            self.events.get()
        more = self.declaration(APP, 2)
        errors: list[str] = []
        result: dict[str, object] = {"index": index, "counted": counted, "old_pod": pods[0],
                                     "old_containers": containers, "settled_s": time.monotonic() - since,
                                     "image_present": image_present, "load": os.getloadavg(), "errors": errors}
        result["sent_wall_ns"] = time.time_ns()
        sent = time.monotonic()
        try:
            self.client.deploy(more)
        except Exception as error:
            errors.append(f"deploy: {type(error).__name__}: {error}")
        result["deploy_call_s"] = time.monotonic() - sent
        pod_id = None
        try:
            item = self.events.get(timeout=max(0.0, sent + measure.CAP - time.monotonic()))
            if isinstance(item, BaseException):
                raise RuntimeError(f"the event watch ended: {item!r}")
            pod_id = str(item)
        except queue.Empty:
            pass
        for thread in list(self.get_threads):
            thread.join(timeout=30)
        if pod_id is None:
            result["pod"] = {"pod_id": None, "sample_s": measure.CAP, "machine": None, "code": None,
                             "error": "no Ready event within 30 s"}
        else:
            record = self.gets[pod_id]
            arrived = float(record["arrived"])  # type: ignore[arg-type]
            row = {"pod_id": pod_id, "sample_s": min(arrived - sent, measure.CAP),
                   "machine": self.machine_names.get(str(record["machine_id"])), "address": record.get("address"),
                   "code": record.get("code"), "error": record.get("error")}
            if "get_sent" in record:
                row["get_sent_after_ready_s"] = float(record["get_sent"]) - arrived  # type: ignore[arg-type]
                row["get_done_after_ready_s"] = float(record["get_done"]) - arrived  # type: ignore[arg-type]
            result["pod"] = row
        after = {k: v for k, v in self.containers().items() if k.startswith(APP + "/")}
        result["new_containers"] = {k: v for k, v in after.items() if k not in containers}
        result["old_container_kept"] = all(after.get(k) == v for k, v in containers.items())
        self.client.deploy(self.declaration(APP, 1))
        self.settle(APP, 1)
        row = result["pod"]
        self.say(f"rep {index:03d} {'counted' if counted else 'warm-up'} sample {row['sample_s']:.3f} "  # type: ignore[index]
                 f"code {row['code']} machine {row['machine']} deploy {result['deploy_call_s']:.3f} "  # type: ignore[index]
                 f"load {result['load'][0]:.2f} new {len(result['new_containers'])} "  # type: ignore[index,arg-type]
                 f"old_kept {result['old_container_kept']}" + (f" errors {errors}" if errors else ""))
        return result

    def cpu_limits(self) -> dict[str, object]:
        """At the end: every pod's quota, on two pods of this part's app and three of part (1)'s."""
        self.client.deploy(self.declaration(APP, 2))
        self.client.deploy(self.declaration(LIMIT_APP, 3))
        self.settle(APP, 2)
        self.settle(LIMIT_APP, 3)
        time.sleep(15)
        declared = {p.id: {"app": p.app_id, "max_cpu": p.max_cpu, "reserved_cpu": p.reserved_cpu}
                    for name in (APP, LIMIT_APP) for p in self.client.apps.pods(name)}
        pods = []
        for m in self.machines:
            for line in m.run("sh", "-c", LIMITS).stdout.splitlines():
                alloc, nano, mode, ip, quota, path = line.split("|")
                pods.append({"machine": m.name, "alloc": alloc, "nano_cpus": int(nano), "network_mode": mode,
                             "nca_ip": ip, "cpu_max": quota, "cgroup": path})
        for name in (APP, LIMIT_APP):
            self.client.apps.remove(name)
        self.wait_gone()
        return {"declared": declared, "pods": pods}

    def main(self) -> None:
        args = self.args
        summary: dict[str, object] = {"args": vars(args), "started": time.strftime("%FT%TZ", time.gmtime())}
        results: list[dict[str, object]] = []
        try:
            summary["cluster_before"] = self.snapshot("before")
            self.wait_load()
            summary["uptime_warmup_start"] = measure.uptime()
            self.record_docker_events()
            self.watch = self.client.watch(events=["pod.ready"])
            threading.Thread(target=self.read_watch, daemon=True).start()
            self.app, self.gets, self.get_threads = APP, {}, []
            self.client.deploy(self.declaration(APP, 1))
            self.settle(APP, 1)
            for index in range(args.warmups):
                results.append(self.repetition(index, False))
            self.wait_load()
            summary["uptime_counted_start"] = measure.uptime()
            summary["counted_start_wall_ns"] = time.time_ns()
            self.say(f"counted part starts: {summary['uptime_counted_start']}")
            for index in range(args.warmups, args.warmups + args.reps):
                results.append(self.repetition(index, True))
            summary["counted_end_wall_ns"] = time.time_ns()
            summary["uptime_counted_end"] = measure.uptime()
            self.say(f"counted part ends: {summary['uptime_counted_end']}")
            summary["cluster_after"] = self.snapshot("after")
            try:
                summary["cpu_limits"] = self.cpu_limits()
            except Exception as error:  # the samples above are reported whatever becomes of this
                summary["cpu_limits"] = {"error": f"{type(error).__name__}: {error}"}
            self.say("cpu limits " + json.dumps(summary["cpu_limits"]))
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
        pods = [r["pod"] for r in counted]
        data = common.statistics([p["sample_s"] for p in pods])  # type: ignore[index]
        data.update(
            get_200=sum(p["code"] == "200" for p in pods),  # type: ignore[index]
            get_other=[p for p in pods if p["code"] != "200"],  # type: ignore[index]
            warmup_get_200=sum(r["pod"]["code"] == "200" for r in results if not r["counted"]),  # type: ignore[index]
            old_container_replaced=[r["index"] for r in results if not r["old_container_kept"]],
            new_containers_not_one=[r["index"] for r in results if len(r["new_containers"]) != 1],  # type: ignore[arg-type]
            settled_min_s=min(r["settled_s"] for r in results),  # type: ignore[type-var]
            deploy_call_p50_s=measure.rank([float(r["deploy_call_s"]) for r in counted], 0.5),  # type: ignore[arg-type]
            deploy_call_max_s=max(r["deploy_call_s"] for r in counted),  # type: ignore[type-var]
            load1_max_during_counted=max(r["load"][0] for r in counted),  # type: ignore[index]
            errors=[(r["index"], r["errors"]) for r in results if r["errors"]],
            uptime_counted_start=summary["uptime_counted_start"], uptime_counted_end=summary["uptime_counted_end"],
        )
        (self.out / "vfast.json").write_text(json.dumps(data, indent=1))
        with (self.out / "samples.csv").open("w") as out:
            out.write("repetition,sample_s,machine,http_code,get_sent_after_ready_s,deploy_call_s,load1\n")
            for r in counted:
                p = r["pod"]
                out.write(f"{int(r['index']) - self.args.warmups},{p['sample_s']:.6f},{p['machine']},{p['code']},"  # type: ignore[call-overload,index]
                          f"{p.get('get_sent_after_ready_s', '')},{r['deploy_call_s']:.6f},{r['load'][0]:.2f}\n")  # type: ignore[union-attr,index]
        self.say("VFAST part2 " + json.dumps(data))
        quiet_wait.after_counted(self.machines, self.say)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--reps", type=int, default=70)
    Part2(parser.parse_args()).main()
    sys.stdout.flush()
    os._exit(0)
