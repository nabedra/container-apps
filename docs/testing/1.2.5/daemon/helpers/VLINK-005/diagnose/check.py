#!/usr/bin/env python3
"""VLINK-005, scenario (4) once more, to diagnose. Runs on the runner against the cluster run.sh brought
up. It records; the bounds are in EXPECTED.md. The scenario, the preconditions and the measures are those
of ../check.py; added: a baseline with no fault before it, and the recorders.

  check.py --out DIR --mode diagnose|rehearse

`rehearse` injects no fault: a short baseline, then the code of scenario (4) with the website answering
normally throughout. It tries the recorders.
"""
import argparse
import datetime
import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../../shared"))
sys.path.insert(0, SHARED)
from clients import Direct, app, deploy, wait_ready  # noqa: E402
from website import Website  # noqa: E402

PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
WORK = os.environ["FIX_WORK"]
MACHINES = ["m1", "m2", "m3", "m4", "m5"]
WORKERS = ["m4", "m5"]
INGRESS = "m4"
TEMPLATE = [{"method": "GET", "path": "/v3/apps"}]
CAPTURE_FILTER = "tcp port 80 or tcp port 8080 or port 2053"
LOAD_WAIT_S = 900
TIMES = {"diagnose": {"baseline": 240, "period": 120}, "rehearse": {"baseline": 45, "period": 20}}
STATUSES = {"diagnose": (500, 401), "rehearse": (None, None)}

web = Website(os.environ["WEB"])
direct = None
OUT = None
MODE = None
RESULTS = {"scenarios": {}}
BASE = {"mark": 0}
STOP = threading.Event()


def now():
    return time.time()


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


def say(*a):
    print(iso(now()), *a, flush=True)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1)


def run(*args, timeout=120):
    return subprocess.run(list(args), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def inside(machine, *cmd, timeout=120):
    return run("docker", "exec", f"{PREFIX}-{machine}", *cmd, timeout=timeout)


def detach(machine, script):
    done = run("docker", "exec", "-d", f"{PREFIX}-{machine}", "bash", "-c", script)
    if done.returncode != 0:
        say("could not start on", machine, script, done.stderr[-300:])


def cluster(*args, timeout=300, check=True):
    done = run("bash", os.path.join(SHARED, "cluster.sh"), *args, timeout=timeout)
    if check and done.returncode != 0:
        raise RuntimeError(f"cluster.sh {args}: {done.returncode} {done.stdout[-500:]} {done.stderr[-500:]}")
    return done.stdout


def load1():
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def uptime():
    return run("uptime").stdout.strip()


def compiling():
    return len(run("pgrep", "-af", "cargo|rustc").stdout.splitlines())


def gate():
    started = now()
    while load1() >= 8 and now() - started < LOAD_WAIT_S:
        time.sleep(30)
    return {"waited_s": round(now() - started, 1), "load1": load1(), "uptime": uptime(),
            "compile_processes": compiling()}


def link_list():
    done = run("bash", os.path.join(SHARED, "cluster.sh"), "mx", "m1", "nca", "link", "list", timeout=60)
    return {"t": now(), "exit": done.returncode, "text": (done.stdout + done.stderr).strip()}


def links():
    return [{k: x.get(k) for k in ("id", "scope", "state", "reason")} for x in direct.json("GET", "/v3/links")["items"]]


def machine_of_ip(ip):
    return "m%d" % (int(ip.rsplit(".", 1)[1]) - 10) if ip else None


def leader():
    try:
        return cluster("leader", timeout=60).split("\t")[0]
    except Exception as error:
        return f"unknown ({str(error)[:100]})"


def caller():
    return machine_of_ip(web.state()["links"]["a"]["last_peer"])


def health():
    machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
    voters = direct.json("GET", "/v3/cluster/status", timeout=10)["voter_ids"]
    pods = direct.json("GET", "/v3/apps/web/pods", timeout=10)["items"]
    by_id = {m["id"]: machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    ready = sorted(by_id.get(p["machine_id"]) for p in pods if p["ready"])
    link = links()
    return {"machines": {by_id[m["id"]]: m["state"] for m in machines}, "voters": len(voters),
            "ready_pods_on": ready, "pod_ids": sorted(p["id"] for p in pods), "link": link,
            "ok": len(machines) == 5 and all(m["state"] == "active" for m in machines) and len(voters) == 3
                  and ready == WORKERS and len(link) == 1 and link[0]["state"] == "connected"}


def wait_formed(timeout=300):
    began = now()
    while now() - began < timeout:
        try:
            machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
            voters = direct.json("GET", "/v3/cluster/status", timeout=10)["voter_ids"]
            if len(machines) == 5 and all(m["state"] == "active" for m in machines) and len(voters) == 3:
                return round(now() - began, 1)
        except Exception as error:
            say("waiting for the cluster:", str(error)[:200])
        time.sleep(3)
    raise RuntimeError("the cluster did not form")


def pods_on():
    machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
    by_id = {m["id"]: machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    answer = direct.request("GET", "/v3/apps/web/pods", timeout=10)
    pods = (answer["json"] or {}).get("items") or [] if answer["status"] == 200 else []
    return sorted(by_id.get(p["machine_id"]) for p in pods if p["ready"])


def deploy_on_both_workers():
    """As in the first check: one pod of `web` on each worker, deployed again until that holds."""
    deploys = []
    for attempt in range(4):
        where = pods_on()
        if where == WORKERS:
            return deploys
        if where:
            direct.request("DELETE", "/v3/apps/web")
            while direct.request("GET", "/v3/apps/web")["status"] != 404:
                time.sleep(2)
            time.sleep(30)
        say("deploy web: 2 pods on the workers, attempt", attempt + 1)
        done = direct.json("POST", "/v3/deploy", deploy(app("web", scale=2, domain="web.test",
                                                            requires={"pool": "app"})))
        ready = wait_ready(lambda m, p: direct.request(m, p), done["id"], timeout=180)
        deploys.append({"state": ready["json"]["state"], "pods_on": pods_on()})
    if pods_on() != WORKERS:
        raise RuntimeError(f"precondition: web is not on both workers: {deploys}")
    return deploys


def wait_healthy(timeout=300):
    began, last = now(), None
    while now() - began < timeout:
        try:
            last = health()
            if last["ok"]:
                last["after_s"] = round(now() - began, 1)
                return last
        except Exception as error:
            last = {"ok": False, "error": str(error)[:300]}
        time.sleep(3)
    last["after_s"] = round(now() - began, 1)
    return last


def answers(since):
    """Every answer the website received in calls after `since`: (arrival s, status, machine, seq)."""
    out = []
    for call in web.calls(since=since, label="a"):
        sent = call.get("sent") or {}
        if call.get("refused") or sent.get("status") not in (200, None) or call.get("fault"):
            continue
        for answer in call.get("answers") or []:
            out.append((call["t"] / 1000, answer["status"], machine_of_ip(call["peer"]), call["seq"]))
    return sorted(out)


def first_ok_after(since, after, timeout):
    end = now() + timeout
    while True:
        for a in answers(since):
            if a[1] == 200 and a[0] > after:
                return a
        if now() > end:
            return None
        time.sleep(1)


def longest_gap(since, begin, end):
    times = [a[0] for a in answers(since) if a[1] == 200 and begin <= a[0] <= end]
    if not times:
        return {"gap_s": round(end - begin, 3), "from": iso(begin), "answers": 0}
    points = [begin] + times + [end]
    gap, at = max((b - a, a) for a, b in zip(points, points[1:]))
    return {"gap_s": round(gap, 3), "from": iso(at), "answers": len(times)}


def calls_summary(since):
    rows = web.calls(since=since, label="a")
    keys = sorted({c["key_sha256"] for c in rows if c.get("key_sha256")})
    return {"calls": len(rows), "key_sha256": keys,
            "with_code": sum(bool(c.get("has_code")) for c in rows),
            "checks": sum(c.get("kind") == "check" for c in rows),
            "refused_by_website": sum(bool(c.get("refused")) for c in rows)}


def app_rows():
    rows = []
    try:
        with open(os.path.join(WORK, "out", "app.jsonl")) as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return rows


def app_requests(begin, end):
    """As in the first check: the requests that started from 2 s before `begin` to `end`."""
    mine = [r for r in app_rows() if begin - 2 <= r["wall"] <= end]
    bad = [r for r in mine if not r["ok"]]
    return {"sent": len(mine), "failed": len(bad),
            "failures": [{"at": iso(r["wall"]), "n": r["n"], "ms": r["ms"], "status": r["status"],
                          "error": r["error"], "step": r["step"], "port": r["port"],
                          "connect_ms": r["connect_ms"]} for r in bad[:200]]}


# ── what is written down while it runs ──────────────────────────────────────────────────────────

def runner_load():
    """Once a second: the runner's load, the CPU pressure and the CPU time counters."""
    with open(os.path.join(OUT, "load.jsonl"), "w") as out:
        while not STOP.is_set():
            entry = {"t": round(now(), 3)}
            with open("/proc/loadavg") as f:
                entry["load"] = [float(x) for x in f.read().split()[:3]]
            try:
                with open("/proc/pressure/cpu") as f:
                    entry["cpu_some_usec"] = int(f.readline().rsplit("total=", 1)[1])
            except (OSError, IndexError, ValueError):
                entry["cpu_some_usec"] = None
            with open("/proc/stat") as f:
                entry["cpu_ticks"] = [int(x) for x in f.readline().split()[1:]]
            out.write(json.dumps(entry) + "\n")
            out.flush()
            STOP.wait(1)


def limits():
    """The CPU and memory limit of every container of the two workers, from Docker and from its cgroup."""
    found = []
    for m in WORKERS:
        listed = inside(m, "docker", "ps", "--no-trunc", "--format",
                        '{{.ID}}|{{.Names}}|{{.Label "nca.alloc"}}').stdout.split()
        for line in listed:
            cid, name, alloc = line.split("|")
            host = json.loads(inside(m, "docker", "inspect", "-f", "{{json .HostConfig}}", cid).stdout)
            cg = inside(m, "bash", "-c", f'd=$(find /sys/fs/cgroup -type d -name "*{cid}*" -print -quit); '
                                         'echo "$d"; cat "$d/cpu.max" "$d/memory.max" "$d/cpu.weight"').stdout.split("\n")
            found.append({"machine": m, "name": name, "pod": alloc or None, "id": cid[:12],
                          **{k: host.get(k) for k in ("NanoCpus", "CpuQuota", "CpuPeriod", "CpuShares",
                                                      "Memory", "MemoryReservation")},
                          "cgroup": cg[0], "cpu.max": cg[1] if len(cg) > 1 else None,
                          "memory.max": cg[2] if len(cg) > 2 else None,
                          "cpu.weight": cg[3] if len(cg) > 3 else None})
    return found


def recorders_start():
    for m in WORKERS:
        run("docker", "cp", os.path.join(HERE, "sample.sh"), f"{PREFIX}-{m}:/root/sample.sh")
        detach(m, "exec bash /root/sample.sh /root/sample.jsonl 2>/root/sample.err")
        detach(m, f"exec tcpdump -i any -nn -U -Z root -s 512 -B 8192 -w /root/cap.pcap '{CAPTURE_FILTER}' "
                  "2>/root/tcpdump.err")
        detach(m, "exec docker events --format '{{json .}}' >/root/docker-events.jsonl 2>&1")
    run("docker", "cp", os.path.join(HERE, "watch.sh"), f"{PREFIX}-m1:/root/watch.sh")
    detach("m1", "exec bash /root/watch.sh /root/pods.jsonl 2>/root/watch.err")
    thread = threading.Thread(target=runner_load, daemon=True)
    thread.start()
    time.sleep(8)
    state = {}
    for m, files in (("m1", "pods.jsonl watch.err"), ("m4", "sample.jsonl cap.pcap sample.err tcpdump.err"),
                     ("m5", "sample.jsonl cap.pcap sample.err tcpdump.err")):
        state[m] = inside(m, "bash", "-c", f"cd /root && wc -c {files} 2>&1; tail -n 3 *.err").stdout
    say("recorders after 8 s:", json.dumps(state))
    return thread, state


def client_start():
    out = os.path.join(WORK, "out")
    done = run("docker", "run", "-d", "--name", f"{PREFIX}-load-app", "--network", f"{PREFIX}-net",
               "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{HERE}:/diag:ro", "-v", f"{out}:/out",
               "-e", "PYTHONDONTWRITEBYTECODE=1", "python:3.11-slim-bookworm", "python", "-u", "/diag/client.py",
               "--url", f"http://{SUBNET}.14/", "--host", "web.test", "--rate", "10", "--out", "/out/app.jsonl")
    if done.returncode != 0:
        raise RuntimeError(f"the client did not start: {done.stderr}")
    return run("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
               f"{PREFIX}-load-app").stdout.strip()


def client_stop():
    run("docker", "kill", "-s", "TERM", f"{PREFIX}-load-app")
    run("docker", "wait", f"{PREFIX}-load-app")
    log = run("docker", "logs", "--tail", "20", f"{PREFIX}-load-app")
    if log.stdout or log.stderr:
        say("client output:", (log.stdout + log.stderr)[-1000:])
    run("docker", "rm", "-f", f"{PREFIX}-load-app")


def gz(path, data):
    with gzip.open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


def gz_file(source, target):
    with open(source, "rb") as src, gzip.open(target, "wb") as out:
        shutil.copyfileobj(src, out)


def keep_from(machine, name, target):
    """A file of a machine, copied out and compressed."""
    staged = os.path.join(WORK, "staged")
    done = run("docker", "cp", f"{PREFIX}-{machine}:/root/{name}", staged)
    if done.returncode != 0:
        say("could not copy", machine, name, done.stderr[-200:])
        return
    gz_file(staged, os.path.join(OUT, target))
    os.remove(staged)


def output_of(machine, *cmd):
    return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *cmd], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300).stdout


def step(name, function, *args):
    try:
        function(*args)
    except Exception as error:  # one missing file must not lose the others
        say("collecting", name, "failed:", str(error)[:300])


def collect(started):
    for m in WORKERS:  # one `pkill` each, without a shell that `pkill -f` would match itself
        step("stop", inside, m, "pkill", "-INT", "-x", "tcpdump")
        step("stop", inside, m, "pkill", "-f", "/root/sample.sh")
        step("stop", inside, m, "pkill", "-f", "docker events")
    step("stop", inside, "m1", "pkill", "-f", "/root/watch.sh")
    time.sleep(2)
    for m in WORKERS:
        step("tcpdump.err", lambda: say(m, "capture:", inside(m, "cat", "/root/tcpdump.err").stdout.strip()))
        step("sample.err", lambda: say(m, "sampler errors:", inside(m, "tail", "-n", "5", "/root/sample.err").stdout))
        step("pcap", keep_from, m, "cap.pcap", f"cap-{m}.pcap.gz")
        step("sample", keep_from, m, "sample.jsonl", f"sample-{m}.jsonl.gz")
        step("docker events", keep_from, m, "docker-events.jsonl", f"docker-events-{m}.jsonl.gz")
        for container, short in (("nca-caddy", "caddy"), ("nca-caddy-dns", "coredns")):
            step(short, lambda: gz(os.path.join(OUT, f"{short}-{m}.log.gz"),
                                   output_of(m, "docker", "logs", "--timestamps", container)))
        step("capture text", lambda: open(os.path.join(WORK, f"cap-{m}.txt"), "wb").write(
            output_of(m, "tcpdump", "-nn", "-tt", "-A", "-r", "/root/cap.pcap")))
    step("pods", keep_from, "m1", "pods.jsonl", "pods.jsonl.gz")
    for m in MACHINES:
        step("journal", lambda: gz(os.path.join(OUT, f"journal-{m}.log.gz"),
                                   output_of(m, "journalctl", "--no-pager", "-o", "short-iso-precise")))
    step("kernel log", lambda: gz(os.path.join(OUT, "host-kernel.log.gz"), run(
        "sudo", "journalctl", "-k", "--no-pager", "-o", "short-iso-precise", f"--since=@{int(started)}").stdout))
    step("calls", gz_file, os.path.join(WORK, "web", "web", "calls.jsonl"), os.path.join(OUT, "calls.jsonl.gz"))
    step("app", gz_file, os.path.join(WORK, "out", "app.jsonl"), os.path.join(OUT, "app.jsonl.gz"))


# ── the two parts ───────────────────────────────────────────────────────────────────────────────

def baseline():
    """The same client, website, waiting request and listings as in the scenario, and no fault."""
    seconds = TIMES[MODE]["baseline"]
    data = RESULTS["baseline"] = {"seconds": seconds, "before": wait_healthy(), "gate": gate()}
    mark = web.mark()["seq"]
    web.feed("a", TEMPLATE, left_ms=3600000)
    time.sleep(12)
    data["leader_before"], data["caller_before"] = leader(), caller()
    data["uptime_start"] = uptime()
    begin = now()
    say("--- baseline, no fault,", seconds, "s", data["uptime_start"])
    listings = []
    for offset in range(5, seconds, 10):
        time.sleep(max(0, begin + offset - now()))
        listings.append(dict(link_list(), after_start_s=offset))
    time.sleep(max(0, begin + seconds - now()))
    end = now()
    data.update(begin=begin, end=end, begin_iso=iso(begin), end_iso=iso(end), listings=listings,
                uptime_end=uptime(), G=longest_gap(mark, begin, end))
    web.feed_stop("a")
    time.sleep(3)
    data["app"] = app_requests(begin, end)
    data["after"] = wait_healthy()
    data["leader_after"], data["caller_after"] = leader(), caller()
    save()
    say("baseline done:", json.dumps({k: data["app"][k] for k in ("sent", "failed")}))


class Scenario:
    def __init__(self, number, name):
        self.number, self.data = number, {"name": name}
        RESULTS["scenarios"][str(number)] = self.data

    def __enter__(self):
        say(f"--- scenario {self.number}: {self.data['name']}")
        self.data["before"] = wait_healthy()
        if not self.data["before"]["ok"]:
            save()
            raise RuntimeError(f"precondition: the cluster is not healthy: {self.data['before']}")
        self.data["gate"] = gate()
        self.mark = web.mark()["seq"]
        web.feed("a", TEMPLATE, left_ms=3600000)
        time.sleep(12)
        warm = [a for a in answers(self.mark) if a[1] == 200]
        self.data["warmup"] = {"answers_200": len(warm)}
        self.data["leader_before"], self.data["caller_before"] = leader(), caller()
        self.data["link_list_before"] = link_list()
        self.data["uptime_start"] = uptime()
        say("before", self.data["leader_before"], self.data["caller_before"], self.data["uptime_start"])
        return self

    def __exit__(self, *exc):
        web.feed_stop("a")
        self.data["calls"] = calls_summary(self.mark)
        self.data["calls_since_setup"] = calls_summary(BASE["mark"])
        other = [a for a in answers(self.mark) if a[1] != 200]
        self.data["answers_not_200"] = {"count": len(other), "statuses": sorted({a[1] for a in other})}
        self.data["uptime_end"] = uptime()
        if "t0" in self.data:
            self.data["end"] = now()
            time.sleep(3)
            self.data["app"] = app_requests(self.data["t0"], self.data["end"])
        self.data["after"] = wait_healthy()
        self.data["link_list_after"] = link_list()
        self.data["leader_after"], self.data["caller_after"] = leader(), caller()
        save()
        say(f"scenario {self.number} done:", json.dumps({k: self.data.get(k) for k in
            ("D_s", "answers_not_200", "leader_before", "leader_after", "caller_before")}),
            json.dumps({k: (self.data.get("app") or {}).get(k) for k in ("sent", "failed")}))
        return False


def scenario4():
    period = TIMES[MODE]["period"]
    name = ("the website answers 500 for 2 minutes and then 401 for 2 minutes" if MODE == "diagnose"
            else "REHEARSAL, no fault: the website answers normally throughout")
    with Scenario(4, name) as s:
        t0 = now()
        s.data.update(t0=t0, t0_iso=iso(t0))
        periods = []
        for status in STATUSES[MODE]:
            switched = now()
            web.set(status=status)
            listings = []
            for offset in range(5, period, 10):
                time.sleep(max(0, switched + offset - now()))
                listings.append(dict(link_list(), after_switch_s=offset))
            time.sleep(max(0, switched + period - now()))
            periods.append({"status": status, "switched": switched, "switched_at": iso(switched),
                            "listings": listings})
        s.data["periods"] = periods
        by_status = {}
        for c in web.calls(since=s.mark, label="a"):
            sent = (c.get("sent") or {}).get("status")
            if sent in (500, 401):
                by_status.setdefault(str(sent), []).append(c["t"] / 1000)
        s.data["failed_calls"] = {k: {"count": len(v), "between_s": [round(b - a, 3) for a, b in zip(v, v[1:])]}
                                  for k, v in by_status.items()}
        t_ok = now()
        web.set(status=None)
        first = first_ok_after(s.mark, t_ok, 150)
        s.data.update(normal=t_ok, normal_at=iso(t_ok), D_s=round(first[0] - t_ok, 3) if first else None,
                      D_machine=first[2] if first else None)
        time.sleep(15)
        s.data["link_list_after_return"] = link_list()


def main():
    global direct, OUT, MODE
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--mode", required=True, choices=sorted(TIMES))
    args = parser.parse_args()
    OUT, MODE = args.out, args.mode
    os.makedirs(OUT, exist_ok=True)
    direct = Direct.from_env()
    started = now()
    RESULTS.update(mode=MODE, started=started, started_iso=iso(started))

    RESULTS["formed_after_s"] = wait_formed()
    RESULTS["deploys"] = deploy_on_both_workers()
    RESULTS["nca_version"] = cluster("mx", "m1", "nca", "version").strip()
    with open(os.path.join(WORK, "candidate.sha256")) as f:
        RESULTS["binary_sha256"] = f.read().split()[0]
    with open("/proc/meminfo") as f:
        memory_kib = int(f.readline().split()[1])
    RESULTS["runner"] = {"cpus": os.cpu_count(), "memory_mib": memory_kib // 1024, "uptime": uptime()}
    RESULTS["machine_limits"] = run("docker", "inspect", "-f", "{{.Name}} cpus={{.HostConfig.NanoCpus}} "
                                    "memory={{.HostConfig.Memory}}",
                                    *[f"{PREFIX}-{m}" for m in MACHINES]).stdout.split("\n")[:-1]
    RESULTS["limits"] = limits()
    say("limits", json.dumps(RESULTS["limits"]))
    pods = direct.json("GET", "/v3/apps/web/pods", timeout=10)["items"]
    machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
    by_id = {m["id"]: machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    RESULTS["pods"] = [{"id": p["id"], "machine": by_id.get(p["machine_id"]), "addresses": p["addresses"]}
                       for p in pods]
    RESULTS["machine_ids"] = by_id

    try:
        _, RESULTS["recorders_after_8s"] = recorders_start()
        RESULTS["client_ip"] = client_start()
        before = now()
        time.sleep(10)
        RESULTS["setup"] = {"health": wait_healthy(), "link_list": link_list(),
                            "key_sha256": web.state()["links"]["a"]["key_sha256"],
                            "app_first_10s": app_requests(before + 2, now())}
        save()
        say("setup", json.dumps(RESULTS["setup"]["health"]))
        baseline()
        scenario4()
    finally:
        try:
            time.sleep(5)
            client_stop()
        finally:
            STOP.set()
            collect(started)
            state = web.state()
            RESULTS["website"] = {"violations": state["violations"], "key_sha256": state["links"]["a"]["key_sha256"],
                                  "hits": len(state["hits"])}
            RESULTS["calls_whole_run"] = calls_summary(0)
            RESULTS["finished_iso"] = iso(now())
            save()


if __name__ == "__main__":
    main()
