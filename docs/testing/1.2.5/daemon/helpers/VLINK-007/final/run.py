#!/usr/bin/env python3
"""VLINK-007: the measuring. Records only; analyze.py computes. Definitions: EXPECTED.md.

  run.py OUTDIR PHASE...     (after `eval "$(cluster.sh env)"`)

Phases: deploy, direct, netem, atonce (1), idle_atonce, to_hold, hold (2), idle_hold, control.
"""
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

SHARED = os.environ["FIX_HELPERS"]
sys.path.insert(0, SHARED)
from clients import Direct, Website, app, deploy, wait_ready  # noqa: E402

SEED = 20261222
REQUESTS = 100
IDLE_S = 300
OUT = sys.argv[1]
web = Website(os.environ["WEB"])
direct = Direct.from_env()


def load1():
    with open("/proc/loadavg") as file:
        return float(file.read().split()[0])


def sh(*args, check=True):
    return subprocess.run(args, capture_output=True, text=True, check=check).stdout


def compile_jobs():
    out = sh("pgrep", "-af", "cargo|rustc", check=False)
    # An idle sccache server has `cargo` in its path and compiles nothing.
    return [line[:200] for line in out.splitlines() if not re.fullmatch(r"\d+ \S*/sccache", line.strip())]


def save(name, data):
    with open(os.path.join(OUT, name + ".json"), "w") as file:
        json.dump(data, file, indent=1)


def say(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


def gate(name):
    """Load below 8 and no compile job, for up to 60 minutes."""
    start = time.monotonic()
    while True:
        jobs, load = compile_jobs(), load1()
        if load < 8 and not jobs:
            forced = False
            break
        if time.monotonic() - start > 3600:
            forced = True
            break
        say(f"gate {name}: load {load}, {len(jobs)} compile processes")
        time.sleep(30)
    stats = sh("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}", check=False).splitlines()
    foreign = [line for line in stats if not line.startswith(os.environ["FIX_PREFIX"] + "-")]
    waited, load = time.monotonic() - start, load1()
    return {"forced": forced, "waited_s": round(waited), "load1": load, "compile_jobs": jobs,
            "foreign_container_cpu": foreign,
            "uptime": sh("uptime").strip(), "docker_ps": sh("docker", "ps", "--format", "{{.Names}}").split(),
            "t_ms": int(time.time() * 1000)}


class Sampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.samples, self.done = [], threading.Event()

    def run(self):
        while not self.done.is_set():
            self.samples.append({"t_ms": int(time.time() * 1000), "load1": load1(), "compile": len(compile_jobs())})
            self.done.wait(10)

    def stop(self):
        self.done.set()
        self.join()
        return self.samples


def cluster_facts():
    links = direct.json("GET", "/v3/links")
    status = direct.json("GET", "/v3/cluster/status")
    state = web.state()
    return {"links": links, "leader_id": status.get("leader_id"), "term": status.get("term"),
            "violations": state["violations"], "hits": state["hits"],
            "switches": state["switches"], "inflight": state["links"]["a"]["inflight"]}


def part(name, body):
    """One counted part: gate, facts, sampler, the website's calls of the part."""
    info = {"gate": gate(name), "before": cluster_facts()}
    mark = web.mark()
    info["mark"] = mark
    sampler = Sampler()
    sampler.start()
    say(f"{name}: start, {info['gate']['uptime']}")
    info.update(body(mark))
    info["samples"] = sampler.stop()
    info["uptime_end"] = sh("uptime").strip()
    info["after"] = cluster_facts()
    calls = web.calls(since=mark["seq"], _timeout=120)
    with open(os.path.join(OUT, name + ".calls.jsonl"), "w") as file:
        for call in calls:
            file.write(json.dumps(call) + "\n")
    save(name, info)
    say(f"{name}: end, {info['uptime_end']}")


def requests(mark):
    rng = random.Random(SEED)
    results, previous = [], time.monotonic()
    for i in range(REQUESTS):
        pause = rng.uniform(3, 6)
        time.sleep(max(0.0, previous + pause - time.monotonic()))
        load = load1()
        handed_ms, begun = int(time.time() * 1000), time.monotonic()
        rid = web.queue("a", "GET", "/v3/apps")
        result = web.wait(rid, 60)
        previous = time.monotonic()
        try:
            names = json.dumps(json.loads(result["body"]))
        except (KeyError, TypeError, ValueError):
            names = ""
        result.pop("body", None)
        result.pop("headers", None)
        result.update(i=i, pause_s=round(pause, 3), load1=load, handed_ms=handed_ms,
                      driver_ms=round((previous - begun) * 1000, 1), lists_app='"web"' in names)
        results.append(result)
        if i % 10 == 9:
            say(f"  {i + 1}: latency {result.get('latency_ms')} ms, status {result.get('status')}, load {load}")
    return {"results": results}


def idle(mark):
    held = [c for c in web.calls(since=0) if c.get("open")]
    time.sleep(IDLE_S + 1)
    return {"window_from_ms": mark["t"], "window_to_ms": mark["t"] + IDLE_S * 1000,
            "open_at_mark": [{"seq": c["seq"], "t": c["t"], "wait": c.get("wait")} for c in held]}


def phase(name):
    if name == "deploy":
        answer = direct.request("POST", "/v3/deploy", deploy(app("web", scale=2, domain="web.test")))
        say(f"deploy: {answer['status']}")
        done = wait_ready(lambda m, p: direct.request(m, p), answer["json"]["id"])
        say(f"ready: {done['status']} {done['json']['state']}")
        save("deploy", {"deploy": answer["status"], "ready": done["json"]})
    elif name == "direct":
        info = {"gate": gate(name), "ms": [], "status": []}
        for _ in range(REQUESTS):
            begun = time.monotonic()
            answer = direct.request("GET", "/v3/apps")
            info["ms"].append(round((time.monotonic() - begun) * 1000, 2))
            info["status"].append(answer["status"])
            time.sleep(0.05)
        info["uptime_end"] = sh("uptime").strip()
        save(name, info)
        say(f"direct: max {max(info['ms'])} ms")
    elif name == "netem":
        cluster = os.path.join(SHARED, "cluster.sh")
        probe = ("for i in 1 2 3; do curl -s -o /dev/null --noproxy '*' -w '%{time_connect} %{time_appconnect} "
                 "%{time_total}\\n' https://platform.test/probe; done")
        info = {"m%d" % n: sh("bash", cluster, "mx", "m%d" % n, "sh", "-c", probe).split("\n")[:3] for n in (1, 2, 3)}
        info["qdisc"] = sh("docker", "exec", os.environ["FIX_PREFIX"] + "-fw", "tc", "-s", "qdisc", "show")
        save("netem" if not os.path.exists(os.path.join(OUT, "netem.json")) else "netem_end", info)
        say(f"netem (connect appconnect total, s): {info['m1']}")
    elif name in ("atonce", "control"):
        web.set(mode="at_once")
        time.sleep(5)
        part(name, requests)
    elif name == "hold":
        part(name, requests)
    elif name in ("idle_atonce", "idle_hold"):
        time.sleep(5)
        part(name, idle)
    elif name == "to_hold":
        web.set(mode="hold")
        for _ in range(100):
            held = [c for c in web.calls(since=0) if c.get("open") and c.get("wait") and time.time() * 1000 - c["t"] > 1000]
            if held:
                break
            time.sleep(0.2)
        say(f"to_hold: held calls {len(held)}")
        if not held:
            raise SystemExit("no held call after the switch")
        time.sleep(10)
    else:
        raise SystemExit(f"unknown phase {name}")


for name in sys.argv[2:]:
    phase(name)
