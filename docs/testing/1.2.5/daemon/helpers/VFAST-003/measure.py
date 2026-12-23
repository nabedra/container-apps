"""VFAST-003: the measurement. Runs on the host of the machine container that run.sh made and set up.

One process deploys, reads the event watch and keeps the clock (time.monotonic). The daemon's CPU time and
resident memory are read inside the machine, from /proc and the cgroup of nca.service. EXPECTED.md fixes
what is measured. NCA_API_KEY holds the admin key; it is never written or printed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

import nabedra_container_apps
from nabedra_container_apps import App, Cluster

WARMUPS, REPS, APPS = 5, 30, 1000
CAP = 30.0
IDLE = 60.0
SETTLE_IDLE = 10.0
WAIT_AFTER = 30.0

# One reading of the daemon. cpu.stat comes first, so that both ends of a window are taken at the same point.
SAMPLE = r"""
pid=$(systemctl show -p MainPID --value nca)
cg=$(systemctl show -p ControlGroup --value nca)
sed 's/^/cpu./' /sys/fs/cgroup$cg/cpu.stat
echo "stat $(cat /proc/$pid/stat)"
echo "uptime $(cut -d' ' -f1 /proc/uptime)"
echo "hz $(getconf CLK_TCK)"
echo "pid $pid"
echo "cgroup $cg"
awk '/^(VmRSS|VmHWM|RssAnon|RssFile|RssShmem|Threads):/ {sub(":", "", $1); print $1, $2}' /proc/$pid/status
echo "memory.current $(cat /sys/fs/cgroup$cg/memory.current)"
grep -E '^(anon|file|kernel) ' /sys/fs/cgroup$cg/memory.stat | sed 's/^/memory./'
for p in $(cat /sys/fs/cgroup$cg/cgroup.procs); do echo "proc $p $(tr '\0' ' ' </proc/$p/cmdline | cut -c1-160)"; done
"""


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True, check=True).stdout.strip()


def rank(samples: list[float], p: float) -> float:
    ordered = sorted(samples)
    return ordered[math.ceil(p * len(ordered)) - 1]


class Run:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.out = Path(args.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.log = (self.out / "run.log").open("w", buffering=1)
        self.results: dict[str, object] = {"args": vars(args), "sdk": nabedra_container_apps.__file__,
                                           "started": time.strftime("%FT%TZ", time.gmtime())}

    def say(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S', time.gmtime())} {text}"
        print(line, flush=True)
        self.log.write(line + "\n")

    def save(self) -> None:
        (self.out / "metrics.json").write_text(json.dumps(self.results, indent=1))

    def mx(self, *args: str, check: bool = True) -> str:
        done = subprocess.run(["docker", "exec", self.args.container, *args], capture_output=True, text=True,
                              timeout=120)
        if check and done.returncode != 0:
            raise RuntimeError(f"{args[:3]} in the machine exited {done.returncode}: {done.stderr.strip()[:500]}")
        return done.stdout

    def client(self) -> Cluster:
        return Cluster(self.args.endpoint, api_key=os.environ["NCA_API_KEY"])

    def containers(self) -> list[str]:
        return self.mx("docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
                       '{{.ID}} {{.Label "nca.alloc"}}').split("\n")[:-1]

    def wait_load(self, label: str) -> dict[str, object]:
        start = time.monotonic()
        while os.getloadavg()[0] >= 8 and time.monotonic() - start < 1800:
            self.say(f"waiting for load below 8 before {label}: {uptime()}")
            time.sleep(30)
        reading = {"label": label, "load1": os.getloadavg()[0], "uptime": uptime(),
                   "waited_s": round(time.monotonic() - start, 1)}
        self.say(f"CHECK load before {label}: {reading['uptime']}")
        return reading

    def sample(self) -> dict[str, object]:
        data: dict[str, object] = {"procs": []}
        for line in self.mx("sh", "-c", SAMPLE).splitlines():
            key, _, value = line.partition(" ")
            if key == "proc":
                data["procs"].append(value.strip())  # type: ignore[union-attr]
            elif key == "stat":
                fields = value.rsplit(")", 1)[1].split()
                data.update(utime=int(fields[11]), stime=int(fields[12]), cutime=int(fields[13]),
                            cstime=int(fields[14]), starttime=int(fields[19]))
            elif key in ("VmRSS", "VmHWM", "RssAnon", "RssFile", "RssShmem", "Threads"):
                data[key] = int(value)
            else:
                data[key] = value.strip()
        return data

    # ── (1) ─────────────────────────────────────────────────────────────────────────────────
    def pod_starts(self, state: str) -> dict[str, object]:
        client = self.client()
        arrivals: "queue.Queue[tuple[object, float]]" = queue.Queue()
        closing = threading.Event()
        watch = client.watch(events=["pod.ready"])

        def read() -> None:
            try:
                for event in watch:
                    arrivals.put((event.app_id, time.monotonic()))
            except BaseException as error:  # handed to the main thread
                if not closing.is_set():
                    arrivals.put((error, time.monotonic()))

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        rows = []
        load = self.wait_load(f"{state} (1)")
        for index in range(WARMUPS + REPS):
            app, counted = f"vf-{state[0]}-{index:03d}", index >= WARMUPS
            left = self.containers()
            row: dict[str, object] = {"app": app, "counted": counted, "containers_before": left,
                                      "load1": os.getloadavg()[0], "errors": []}
            sent = time.monotonic()
            try:
                client.deploy(App(app, image=self.args.image, port=80, scale=1))
            except Exception as error:
                row["errors"].append(f"deploy: {type(error).__name__}: {error}")  # type: ignore[union-attr]
            row["call_s"] = time.monotonic() - sent
            arrived = None
            while arrived is None:
                remaining = sent + CAP - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    who, at = arrivals.get(timeout=remaining)
                except queue.Empty:
                    break
                if isinstance(who, BaseException):
                    raise RuntimeError(f"the event watch ended: {who!r}")
                if who == app:
                    arrived = at
            row["ready"] = arrived is not None
            row["sample_s"] = CAP if arrived is None else min(arrived - sent, CAP)
            client.apps.remove(app)
            gone = time.monotonic()
            while self.containers():
                if time.monotonic() - gone > 120:
                    raise RuntimeError(f"containers of {app} are still there after 120 s")
                time.sleep(0.2)
            row["gone_after_s"] = time.monotonic() - gone
            rows.append(row)
            self.say(f"{state} rep {index:02d} {'counted' if counted else 'warm-up'} sample {row['sample_s']:.3f} "
                     f"call {row['call_s']:.3f} gone {row['gone_after_s']:.2f} load {row['load1']:.2f}"
                     + (f" PRECONDITION left={left}" if left else "")
                     + (f" errors {row['errors']}" if row["errors"] else ""))
        closing.set()
        watch.close()
        client.close()
        reader.join(timeout=10)
        samples = [float(r["sample_s"]) for r in rows if r["counted"]]  # type: ignore[arg-type]
        ordered = sorted(samples)
        return {"load": load, "rows": rows, "count": len(samples), "min_s": ordered[0], "p50_s": rank(samples, 0.50),
                "median_s": (ordered[14] + ordered[15]) / 2, "p95_s": rank(samples, 0.95), "max_s": ordered[-1],
                "p50_with_warmups_s": rank([float(r["sample_s"]) for r in rows], 0.50),  # type: ignore[arg-type]
                "not_ready": sum(not r["ready"] for r in rows), "reader_ended": not reader.is_alive()}

    # ── (2) and (3) ─────────────────────────────────────────────────────────────────────────
    def idle(self, state: str) -> dict[str, object]:
        time.sleep(SETTLE_IDLE)
        load = self.wait_load(f"{state} (2)")
        wall = time.time()
        first = self.sample()
        time.sleep(IDLE)
        last = self.sample()
        memory_load = self.wait_load(f"{state} (3)")
        memory = self.sample()
        hz = int(str(last["hz"]))

        def ticks(s: dict[str, object], *names: str) -> int:
            return sum(int(s[n]) for n in names)  # type: ignore[arg-type]

        result = {
            "load": load, "memory_load": memory_load, "wall_start": wall, "wall_end": time.time(),
            "window_s": float(str(last["uptime"])) - float(str(first["uptime"])),
            "same_process": first["pid"] == last["pid"] and first["starttime"] == last["starttime"],
            "cgroup_cpu_s": (int(str(last["cpu.usage_usec"])) - int(str(first["cpu.usage_usec"]))) / 1e6,
            "cgroup_user_s": (int(str(last["cpu.user_usec"])) - int(str(first["cpu.user_usec"]))) / 1e6,
            "cgroup_system_s": (int(str(last["cpu.system_usec"])) - int(str(first["cpu.system_usec"]))) / 1e6,
            "process_cpu_s": (ticks(last, "utime", "stime") - ticks(first, "utime", "stime")) / hz,
            "children_cpu_s": (ticks(last, "cutime", "cstime") - ticks(first, "cutime", "cstime")) / hz,
            "vmrss_kb": memory["VmRSS"], "rssanon_kb": memory.get("RssAnon"), "rssfile_kb": memory.get("RssFile"),
            "vmrss_at_window_start_kb": first["VmRSS"], "vmhwm_kb": memory.get("VmHWM"),
            "threads": memory.get("Threads"), "memory_current": int(str(memory["memory.current"])),
            "memory_anon": int(str(memory.get("memory.anon", 0))), "processes_in_cgroup": memory["procs"],
            "first": first, "last": last, "memory_read": memory,
        }
        self.say(f"CHECK {state} idle: {result['window_s']:.2f} s, cgroup CPU {result['cgroup_cpu_s']:.4f} s, process "
                 f"{result['process_cpu_s']:.2f} s + children {result['children_cpu_s']:.2f} s, VmRSS "
                 f"{result['vmrss_kb']} kB (anon {result['rssanon_kb']}, file {result['rssfile_kb']}; at the window's "
                 f"start {result['vmrss_at_window_start_kb']}), {result['threads']} threads, "
                 f"{len(result['processes_in_cgroup'])} process(es) in the cgroup, same process {result['same_process']}")
        return result

    def measure(self, state: str) -> None:
        starts = self.pod_starts(state)
        self.say(f"CHECK {state} (1): p50 {starts['p50_s']:.4f} s, min {starts['min_s']:.4f}, p95 {starts['p95_s']:.4f}, "
                 f"max {starts['max_s']:.4f}, {starts['count']} counted, not ready {starts['not_ready']}, p50 with "
                 f"warm-ups {starts['p50_with_warmups_s']:.4f}")
        self.results[state] = {"starts": starts}
        self.save()
        self.results[state]["idle"] = self.idle(state)  # type: ignore[index]
        self.save()

    # ── the 1,000 apps ──────────────────────────────────────────────────────────────────────
    def apps_and_containers(self, when: str) -> dict[str, object]:
        with self.client() as client:
            ids = [app.id for app in client.apps.list()]
        data = {"when": when, "apps": len(ids), "z_apps": sum(i.startswith("z-") for i in ids),
                "app_containers": len(self.containers())}
        self.say(f"CHECK {when}: {data['apps']} apps listed ({data['z_apps']} of the 1,000), "
                 f"{data['app_containers']} app containers")
        return data

    def deploy_apps(self) -> None:
        calls: list[float] = []
        start = time.monotonic()
        with self.client() as client:
            for n in range(APPS):
                sent = time.monotonic()
                client.deploy(App(f"z-{n:04d}", image=self.args.image, port=80, scale=0))
                calls.append(time.monotonic() - sent)
                if (n + 1) % 100 == 0:
                    self.say(f"deployed {n + 1} apps; p50 of the last 100 calls {rank(calls[-100:], 0.5):.3f} s; "
                             f"load {os.getloadavg()[0]:.2f}")
        self.results["deploy_1000"] = {"total_s": time.monotonic() - start, "first_100_p50_s": rank(calls[:100], 0.5),
                                       "last_100_p50_s": rank(calls[-100:], 0.5), "max_s": max(calls)}
        self.say(f"CHECK 1,000 deploys: {self.results['deploy_1000']}")

    def main(self) -> None:
        time.sleep(WAIT_AFTER)
        self.results["before_empty"] = self.apps_and_containers("empty cluster")
        time.sleep(SETTLE_IDLE)
        self.measure("empty")
        self.deploy_apps()
        self.results["before_loaded"] = self.apps_and_containers("after the 1,000 deploys")
        time.sleep(WAIT_AFTER)
        self.measure("loaded")
        self.results["after_loaded"] = self.apps_and_containers("after the second measurement")
        self.save()
        self.report()

    def report(self) -> None:
        r = self.results
        empty, loaded = r["empty"], r["loaded"]  # type: ignore[assignment]
        p50 = (empty["starts"]["p50_s"], loaded["starts"]["p50_s"])  # type: ignore[index]
        cpu = (empty["idle"]["cgroup_cpu_s"], loaded["idle"]["cgroup_cpu_s"])  # type: ignore[index]
        own = tuple(s["idle"]["process_cpu_s"] + s["idle"]["children_cpu_s"] for s in (empty, loaded))  # type: ignore[index]
        rss = (empty["idle"]["vmrss_kb"], loaded["idle"]["vmrss_kb"])  # type: ignore[index]
        more = (rss[1] - rss[0]) * 1024
        loads = [s[p][k]["load1"] for s in (empty, loaded) for p, k in  # type: ignore[index]
                 (("starts", "load"), ("idle", "load"), ("idle", "memory_load"))]
        r["verdict_inputs"] = {
            "p50_empty_s": p50[0], "p50_loaded_s": p50[1], "p50_ratio": p50[1] / p50[0],
            "cpu_empty_s": cpu[0], "cpu_loaded_s": cpu[1], "cpu_ratio": cpu[1] / cpu[0],
            "process_ticks_empty_s": own[0], "process_ticks_loaded_s": own[1],
            "process_ticks_ratio": own[1] / own[0] if own[0] else None,
            "vmrss_empty_kb": rss[0], "vmrss_loaded_kb": rss[1], "vmrss_more_bytes": more,
            "loads_before_parts": loads,
        }
        self.save()
        self.say(f"RESULT six values: p50 empty {p50[0]:.4f} s, loaded {p50[1]:.4f} s; idle CPU empty {cpu[0]:.4f} s, "
                 f"loaded {cpu[1]:.4f} s; VmRSS empty {rss[0]} kB, loaded {rss[1]} kB")
        self.say(f"RESULT (1) p50 loaded/empty = {p50[1] / p50[0]:.3f} (bound 1.25): {p50[1] <= 1.25 * p50[0]}")
        self.say(f"RESULT (2) idle CPU loaded/empty = {cpu[1] / cpu[0]:.3f} (bound 1.5): {cpu[1] <= 1.5 * cpu[0]}; "
                 f"by the process's ticks {own[1]:.2f}/{own[0]:.2f} s: {own[1] <= 1.5 * own[0]}")
        self.say(f"RESULT (3) resident memory more = {more} bytes = {more / 1e6:.1f} MB = {more / 1048576:.1f} MiB "
                 f"(bound 40,000,000 bytes): {more <= 40_000_000}")
        apps = [r[k] for k in ("before_loaded", "after_loaded")]
        zero = all(a["z_apps"] == APPS and a["apps"] == APPS and a["app_containers"] == 0 for a in apps)  # type: ignore[index]
        self.say(f"RESULT 1,000 apps at zero pods before and after the second measurement: {zero}")
        self.say(f"RESULT load below 8 before each of the six parts: {all(v < 8 for v in loads)} "
                 f"({', '.join(f'{v:.2f}' for v in loads)})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    Run(parser.parse_args()).main()
