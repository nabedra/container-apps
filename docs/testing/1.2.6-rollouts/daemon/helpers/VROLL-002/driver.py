"""VROLL-002 on a cluster that run.sh made: deploys the versions, sends the faults, and writes down what
happened. It decides nothing; judge.py does, from these files alone.

  data.jsonl      one object for each case and each other step
  load-*.jsonl    every request of the load (load.py)
  pods.jsonl      pod events from bad versions and batches of upstream replies from p10 pods
  events.jsonl    Docker's events of the app's containers on every machine

    python3 driver.py OUT STEP...      STEP: cases ten eight kill (3 controllers), cut (1 controller)
"""
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
sys.path.insert(0, str(ROOT / "docs/testing/1.2.5/daemon/helpers/shared"))
from clients import Direct  # noqa: E402
from nabedra_container_apps import App, Route  # noqa: E402

OUT = Path(sys.argv[1])
PREFIX, SUBNET, WORK = os.environ["LIVE_PREFIX"], os.environ["LIVE_SUBNET_PREFIX"], Path(os.environ["LIVE_WORK"])
IMAGE = os.environ["POD_IMAGE"]
IP = {m: f"{SUBNET}.{10 + m}" for m in (1, 2, 3)}

STABLE = float(os.environ.get("STABLE", 65))  # past the "minute before" of the product's rule
WINDOW = float(os.environ.get("WINDOW", 60))  # sentence (3)
DEPLOYS = int(os.environ.get("DEPLOYS", 20))  # sentence (8)
CASES = os.environ.get("CASES", "a b c d e f").split()
MODES = {"a": "all500", "b": "p30", "c": "close", "d": "exit", "e": "hang", "f": "late500"}
TIMEOUT = 10  # the load's, seconds
DOWN = 45  # how long the killed leader stays down: below the 60 s after which its pods are moved elsewhere


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def note(kind, **more):
    with open(OUT / "data.jsonl", "a") as file:
        file.write(json.dumps({"kind": kind, **more}) + "\n")


def until(what, limit, predicate, pause=0.05):
    """The first true value of predicate within `limit` seconds, else None (and it says so)."""
    end = time.monotonic() + limit
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > end:
            say(f"not within {limit:.0f} s: {what}")
            return None
        time.sleep(pause)


def sleep_until(at):
    time.sleep(max(0.0, at - time.time()))


def machine(m, *command, timeout=60):
    return subprocess.run(["docker", "exec", f"{PREFIX}-m{m}", *command], capture_output=True, text=True,
                          timeout=timeout)


def probe_peers(controller):
    """The actual peer port, in both directions. 124 is a timeout, not a refused connection."""
    def connect(from_m, to_m):
        return machine(from_m, "timeout", "1", "bash", "-c", f"exec 3<>/dev/tcp/{IP[to_m]}/7400",
                       timeout=4).returncode

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        out = pool.submit(connect, 2, controller)
        into = pool.submit(connect, controller, 2)
        return {"out": out.result(), "in": into.result()}


def cut_counters():
    done = machine(2, "nft", "-j", "list", "table", "inet", "vroll_cut", timeout=4)
    if done.returncode != 0:
        return {}
    return {rule["chain"]: expr["counter"]["packets"]
            for item in json.loads(done.stdout)["nftables"] if (rule := item.get("rule"))
            for expr in rule["expr"] if "counter" in expr}


def cut_peer(controller):
    # This is the worker's namespace. Apply both directions in one nft transaction.
    rules = f"""
table inet vroll_cut {{
    chain inbound {{
        type filter hook input priority -300; policy accept;
        ip saddr {IP[controller]} counter drop;
    }}
    chain outbound {{
        type filter hook output priority -300; policy accept;
        ip daddr {IP[controller]} counter drop;
    }}
}}
"""
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m2", "nft", "-f", "-"], input=rules, text=True,
                          capture_output=True, timeout=4)


# ── the machines: what runs, what stops, what the pods say ──

class Pods:
    def __init__(self):
        self.lines, self.events, self.processes = [], [], []
        self.lock = threading.Lock()
        self.files = {name: open(OUT / f"{name}.jsonl", "a", buffering=1) for name in ("pods", "events")}
        for m in IP:
            subprocess.run(["docker", "cp", str(HERE / "follow.sh"), f"{PREFIX}-m{m}:/follow.sh"], check=True,
                           capture_output=True)
            process = subprocess.Popen(["docker", "exec", f"{PREFIX}-m{m}", "sh", "/follow.sh"],
                                       stdout=subprocess.PIPE, text=True)
            self.processes.append(process)
            threading.Thread(target=self.read, args=(m, process), daemon=True).start()

    def read(self, m, process):
        for line in process.stdout:
            parts = line.split(maxsplit=2)
            if len(parts) < 3:
                continue
            if parts[0] == "E":
                rest = parts[2].split()
                if len(rest) < 3:
                    continue
                row = {"t": int(parts[1]) / 1e9, "m": m, "action": rest[0], "id": rest[1], "v": rest[2],
                       "mode": rest[3] if len(rest) > 3 else ""}
                name, rows = "events", self.events
            else:
                try:
                    row = json.loads(parts[2])
                    row.update(m=m, id=parts[1])
                except (ValueError, AttributeError):
                    continue
                name, rows = "pods", self.lines
            with self.lock:
                rows.append(row)
                self.files[name].write(json.dumps(row) + "\n")

    def first(self, version, event, **also):
        with self.lock:
            found = [x for x in self.lines if x["v"] == version and x["e"] == event
                     and all(x.get(k) in v for k, v in also.items())]
        return min((x["t"] for x in found), default=None)

    def first_exit(self, version):
        with self.lock:
            return min((x["t"] for x in self.events if x["v"] == version and x["action"] == "die"), default=None)


def containers():
    """Every container of the app on every machine that can be asked."""
    out = []
    script = ("docker ps -aq --no-trunc | xargs -r docker inspect -f "
              "'{{.Id}} {{.State.Running}} {{.State.StartedAt}} {{.RestartCount}} {{json .Config.Env}}'")
    for m in IP:
        result = machine(m, "sh", "-c", script)
        if result.returncode:
            raise RuntimeError(f"container inspection failed on m{m} (exit {result.returncode})")
        for line in result.stdout.splitlines():
            cid, running, started, restarts, env = line.split(" ", 4)
            env = dict(e.split("=", 1) for e in json.loads(env) or [])
            if "VERSION" in env:
                out.append({"id": cid, "m": m, "running": running == "true", "started": started,
                            "restarts": int(restarts), "v": env["VERSION"], "app": env.get("APP")})
    return out


# ── the load ──

class Load:
    def __init__(self, app, host):
        self.name, self.rows, self.tail = f"{PREFIX}-load-{app}", [], ""
        self.stopped = False
        (WORK / "out").mkdir(exist_ok=True)
        self.path = WORK / "out" / f"load-{app}.jsonl"
        self.path.write_text("")
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        subprocess.run(
            ["docker", "run", "-d", "--name", self.name, "--network", f"{PREFIX}-net",
             "--ulimit", "nofile=65536:65536", "--sysctl", "net.ipv4.ip_local_port_range=1024 65535",
             "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{HERE}/load.py:/load.py:ro",
             "-v", f"{WORK}/out:/out", "python:3.11-slim-bookworm", "python3", "-u", "/load.py",
             "--targets", f"{IP[1]},{IP[2]}", "--host", host, "--out", f"/out/load-{app}.jsonl",
             "--timeout", str(TIMEOUT)], check=True, capture_output=True)
        self.file = open(self.path)
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            chunk = self.tail + self.file.read()
            lines = chunk.split("\n")
            self.tail = lines.pop()
            self.rows += [json.loads(x) for x in lines if x]
            return self.rows

    def sent(self, start, end):
        return [r for r in self.read()[-60000:] if start <= r["s"] < end]

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        subprocess.run(["docker", "stop", "-t", "20", self.name], capture_output=True)
        logs = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True)
        if logs.stdout or logs.stderr:
            say(f"{self.name} said: {(logs.stdout + logs.stderr)[-1500:]}")
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        with open(OUT / self.path.name, "ab") as file:
            file.write(self.path.read_bytes())


# ── the API ──

class Api:
    def __init__(self, controllers):
        self.direct = Direct(WORK / "api_key", [IP[m] for m in controllers])
        self.cursor = 0

    def call(self, method, path, body=None, retry=True):
        """One request of the check's own, tried again while the cluster has no leader."""
        end = time.monotonic() + 45
        while True:
            try:
                answer = self.direct.request(method, path, body, timeout=15)
                if answer["status"] < 500:
                    return answer
                failure = f"{answer['status']} {answer['body'][:300]}"
            except OSError as error:
                failure = repr(error)
            if not retry or time.monotonic() > end:
                raise RuntimeError(f"{method} {path}: {failure}")
            time.sleep(0.5)

    def deploy(self, app, version, mode, retry=True):
        spec = App(app, image=IMAGE, port=8080, health="/health", scale=3,
                   routes=[Route(f"{app}.test", https=False)],
                   env={"APP": app, "VERSION": version, "MODE": mode}, reserved_cpu=0.1, reserved_memory="64Mi",
                   max_memory="128Mi", stop_timeout="1s").to_dict()
        sent = time.time()
        answer = self.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]}, retry=retry)
        if answer["status"] >= 300:
            raise RuntimeError(f"deploy of {app} {version}: {answer['status']} {answer['body'][:400]}")
        say(f"deployed {app} {version} ({mode})")
        return sent, answer["json"]["id"]

    def deployment(self, ident):
        return self.call("GET", f"/v3/deployments/{ident}")["json"]

    def new_events(self):
        events = self.direct.events(self.cursor)
        if events:
            self.cursor = events[-1].get("cursor", events[-1].get("id"))
        return events

    def facts(self, app, ident):
        return {"deployment": self.deployment(ident), "status": self.call("GET", f"/v3/apps/{app}/status")["json"],
                "declaration": self.call("GET", f"/v3/apps/{app}")["json"]}


class Cluster:
    def __init__(self, controllers):
        self.api, self.pods = Api(controllers), Pods()
        self.load = None
        self.version, self.since = None, 0.0  # the good version of `web` that serves, and since when

    def takeover(self, app, version, load, ident, limit=90, statuses=(200,)):
        """When the deploy reads ready, no container of another version runs and 5 s of answers are
        all of this version. None when that does not happen within `limit`."""
        def done():
            now = time.time()
            rows = load.sent(now - 6, now - 1)
            full = all(sum(r["g"] == ingress and r["m"] == method for r in rows) >= 0.95 * 5 * rate
                       for ingress in (1, 2) for method, rate in (("G", 50), ("P", 10)))
            if not full or not all(r["st"] in statuses and r.get("v") == version for r in rows):
                return None
            if self.api.deployment(ident)["state"] != "ready":
                return None
            if any(c["running"] and c["app"] == app and c["v"] != version for c in containers()):
                return None
            return time.time()

        at = until(f"{version} takes over", limit, done, 0.5)
        say(f"{version} {'took over' if at else 'did NOT take over'}")
        return at

    def start(self):
        _, ident = self.api.deploy("web", "g0", "good")
        until("g0 ready", 120, lambda: self.api.deployment(ident)["state"] == "ready", 0.5)
        self.load = Load("web", "web.test")
        if not self.takeover("web", "g0", self.load, ident):
            raise RuntimeError("the first version never served: the fixture or the product is broken")
        self.version, self.since = "g0", time.time()

    def stable(self):
        sleep_until(self.since + STABLE)

    def next_good(self, version):
        sent, ident = self.api.deploy("web", version, "good")
        taken = self.takeover("web", version, self.load, ident)
        self.version, self.since = version, time.time()
        return {"good": version, "t_good": sent, "t_taken": taken, "good_deployment": self.api.deployment(ident)}

    def first_broken(self, version, mode):
        if mode == "exit":
            return self.pods.first_exit(version)
        at = self.pods.first(version, "req", w=(500, "close", "hang"))
        # A request that gets no answer broke when 3 s were over, not when it arrived.
        return at + 3 if at is not None and mode == "hang" else at

    # ── sentences (1) to (7), one bad version ──
    def case(self, letter):
        mode = MODES[letter]
        self.stable()
        old = self.version
        before = containers()
        self.api.new_events()
        sent, ident = self.api.deploy("web", letter, mode)
        first = until(f"a broken request at {letter}", 60, lambda: self.first_broken(letter, mode))
        after_first = {"b": 5, "d": 2}.get(letter, 3)
        if first:
            start = first + after_first
            sleep_until(start + WINDOW + TIMEOUT + 1)
        else:
            start = None
            sleep_until(sent + after_first + WINDOW + TIMEOUT + 1)
        record = {"letter": letter, "mode": mode, "old": old, "t_deploy": sent, "first_broken": first,
                  "window_start": start, "window": WINDOW, "before": before, "after": containers(),
                  "t_after": time.time(), "watchers_alive": all(p.poll() is None for p in self.pods.processes),
                  **self.api.facts("web", ident), "events": self.api.new_events()}
        say(f"{letter}: deploy {record['deployment']['state']}, status {record['status'].get('state')} "
            f"{record['status'].get('message')!r}")
        record.update(self.next_good("g" + letter))
        record["left"] = [c for c in containers() if c["running"] and c["app"] == "web" and c["v"] != "g" + letter]
        note("case", **record)

    # ── (10): a third version in the middle of the trial of (a) ──
    def ten(self):
        self.stable()
        old, before = self.version, containers()
        self.api.new_events()
        sent, ident = self.api.deploy("web", "a10", "all500")

        # Trigger on traffic. A readiness probe alone does not prove (a) entered the trial.
        until("the first broken request of a10", 60, lambda: self.first_broken("a10", "all500"), 0.01)
        third_sent, third = self.api.deploy("web", "t10", "good", retry=False)
        third_acked = time.time()
        taken = self.takeover("web", "t10", self.load, third)
        time.sleep(10)
        note("ten", old=old, before=before, after=containers(), t_deploy=sent, t_third=third_sent, t_taken=taken,
             t_end=time.time(), watchers_alive=all(p.poll() is None for p in self.pods.processes),
             first_broken=self.first_broken("a10", "all500"), t_third_acked=third_acked,
             startup=self.pods.first("a10", "startup"),
             ready=self.pods.first("a10", "ready"), first=self.api.deployment(ident),
             third=self.api.deployment(third), events=self.api.new_events())
        self.version, self.since = "t10", time.time()

    # ── (8): good versions that fail as often as the old one ──
    def eight(self):
        self.load.stop()
        _, ident = self.api.deploy("flaky", "fl0", "p10")
        until("fl0 ready", 120, lambda: self.api.deployment(ident)["state"] == "ready", 0.5)
        self.load = load = Load("flaky", "flaky.test")
        if not self.takeover("flaky", "fl0", load, ident, statuses=(200, 500)):
            raise RuntimeError("the first version of the flaky app never served")
        note("eight_start", pods=[c for c in containers() if c["running"] and c["app"] == "flaky"])
        time.sleep(STABLE)
        for i in range(1, DEPLOYS + 1):
            version = f"fl{i}"
            sent, ident = self.api.deploy("flaky", version, "p10")

            def over():
                answer = self.api.deployment(ident)
                return answer if answer["state"] in ("ready", "failed", "superseded") else None

            answer = until(f"the deploy of {version}", 90, over, 0.3) or self.api.deployment(ident)
            at = time.time()
            until(f"the pods before {version} are gone", 30, lambda: not any(
                c["running"] and c["app"] == "flaky" and c["v"] != version for c in containers()), 0.5)
            time.sleep(max(0.0, at + 4 - time.time()))
            pods = [c for c in containers() if c["running"] and c["app"] == "flaky"]
            left = sorted({c["v"] for c in pods} - {version})
            say(f"{version}: {answer['state']} after {at - sent:.1f} s {answer.get('message') or ''}")
            note("eight", i=i, version=version, t_deploy=sent, t_over=at, deployment=answer, left=left, pods=pods)
        load.stop()
        ended = time.time()
        alive = [c for c in containers() if c["running"] and c["app"] == "flaky"]

        def flushed():
            with self.pods.lock:
                seen = {x["id"] for x in self.pods.lines
                        if x["mode"] == "p10" and x["e"] == "upstream_checkpoint" and x["t"] >= ended}
            return {c["id"] for c in alive} <= seen

        until("the flaky pods flush observations after the load stopped", 5, flushed, 0.1)
        note("eight_end", t_end=ended, pods=alive, watchers_alive=all(p.poll() is None for p in self.pods.processes))
        self.load = Load("web", "web.test")
        until("the load on web again", 30, lambda: len(self.load.read()) > 500, 0.5)
        self.since = time.time()

    # ── (9): the leader killed, or an ingress machine cut off, at the start of the trial of (a) ──
    def nine(self, how, version):
        self.stable()
        old = self.version
        status = self.api.call("GET", "/v3/cluster/status")["json"]
        machines = self.api.call("GET", "/v3/machines")["json"]["items"]
        number = {m["id"]: int(m["address"].rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10 for m in machines}
        leader = number[status["leader_id"]]
        layout = [{"m": number[m["id"]], "role": m.get("role"), "ingress": bool(m.get("ingress"))} for m in machines]
        voter_machines = [number[voter] for voter in status["voter_ids"]]
        self.api.new_events()
        if how == "cut":
            before = probe_peers(leader)
            if set(voter_machines) != {leader} or leader == 2 or before != {"out": 0, "in": 0}:
                raise RuntimeError(f"cut prerequisite: voters {voter_machines}, peer probes {before}")
        else:
            before = machine(leader, "systemctl", "show", "nca", "-p", "MainPID", "--value").stdout.strip()
            if not before.isdecimal() or int(before) <= 1:
                raise RuntimeError("the elected leader did not have a running daemon")

        sent, ident = self.api.deploy("web", version, "all500")
        startup = until("the new version passes startup", 60, lambda: self.pods.first(version, "startup"), 0.01)
        if startup is None:
            raise RuntimeError("the new version did not pass startup")
        ready = until("the new version passes readiness", max(0, startup + 0.70 - time.time()),
                      lambda: self.pods.first(version, "ready"), 0.01)
        if ready is None:
            raise RuntimeError("the new version did not pass readiness in time for the fault")
        # Only cut once the worker's ingress has received the new view. An earlier
        # cut would keep it on the old version even if local trial rejection were broken.
        ingress = ("2",) if how == "cut" else ("1", "2")
        first_routed = until("the trial reaches the fault target", max(0, startup + 0.70 - time.time()),
                             lambda: self.pods.first(version, "req", g=ingress), 0.01)
        if first_routed is None:
            raise RuntimeError(f"no trial request at the fault target within {time.time() - startup:.3f} s of startup")
        began = time.time()
        if how == "kill":
            done = machine(leader, "sh", "-ec",
                           'test "$(systemctl show nca -p MainPID --value)" = "$1"; kill -KILL "$1"',
                           "check", before, timeout=4)
            landed = time.time()
            stopped = machine(leader, "systemctl", "stop", "nca", timeout=10)
            unit = machine(leader, "systemctl", "is-active", "nca").stdout.strip()
            proof = {"leader": leader, "pid": int(before), "exit": done.returncode,
                     "stop": stopped.returncode, "unit": unit}
        else:
            done = cut_peer(leader)
            landed = time.time()
            proof = {"cut": 2, "from": leader, "exit": done.returncode, "before": before,
                     "stderr": done.stderr[-500:], "after": probe_peers(leader), "drops": cut_counters()}

        firsts = {
            ingress: until(f"ingress {ingress} sees a broken request", max(0, landed + 20 - time.time()),
                           lambda: self.pods.first(version, "req", g=(str(ingress),), w=(500,)), 0.05)
            for ingress in (1, 2)
        }
        last_first = max((value for value in firsts.values() if value is not None), default=landed)
        if how == "kill":
            sleep_until(landed + DOWN)
            proof["new_leader"] = number.get(self.api.call("GET", "/v3/cluster/status")["json"].get("leader_id"))
            proof["still_down"] = machine(leader, "systemctl", "is-active", "nca").stdout.strip() == "inactive"
            proof["t_back"] = time.time()
            proof["start"] = machine(leader, "systemctl", "start", "nca", timeout=20).returncode
        sleep_until(last_first + 3 + WINDOW + TIMEOUT + 1)
        if how == "cut":
            proof["end"] = probe_peers(leader)
            proof["drops_end"] = cut_counters()
            proof["checked_at"] = time.time()
        record = {"how": how, "version": version, "old": old, "t_deploy": sent, "began": began, "landed": landed,
                  "startup": startup, "ready": ready, "first_routed": self.pods.first(version, "req"), "firsts": firsts,
                  "window": WINDOW, "proof": proof, "layout": layout, "voters": voter_machines,
                  "deployment": self.api.deployment(ident), "events": self.api.new_events()}
        note("nine", **record)
        say(f"{how}: deploy {record['deployment']['state']}, fault proof {proof}")
        if how == "kill":
            until("three controllers again", 120, lambda: all(
                m["state"] == "active" for m in self.api.call("GET", "/v3/machines")["json"]["items"]), 2)
            self.next_good("g" + version)


def main():
    steps = sys.argv[2:]
    cluster = Cluster([1] if "cut" in steps else [1, 2, 3])
    try:
        cluster.start()
        for step in steps:
            say(f"step {step}")
            try:
                if step == "cases":
                    for letter in CASES:
                        cluster.case(letter)
                elif step == "ten":
                    cluster.ten()
                elif step == "eight":
                    cluster.eight()
                elif step == "kill":
                    cluster.nine("kill", "k")
                elif step == "cut":
                    cluster.nine("cut", "c9")
                else:
                    raise SystemExit(f"no step {step}")
            except Exception as error:  # one step that breaks leaves the others
                say(f"step {step} ended early: {error!r}")
                note("error", step=step, error=repr(error))
    finally:
        if cluster.load:
            cluster.load.stop()
        for process in cluster.pods.processes:
            process.terminate()


if __name__ == "__main__":
    main()
