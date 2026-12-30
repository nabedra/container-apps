"""VROLL-005 on a cluster that run.sh made. Every case is an app of its own and they run beside each other. It writes down what
happened and judges nothing: judge.py does, from these files alone.

  deploys.jsonl   one object for each deploy: the containers before and after, the states, and the packets of its versions
  requests.jsonl  every request of the visitors (load.py)
  wire.jsonl      every request of the ingress machines in the minute before each deploy, and to each version on trial (tap.py)
  pods.jsonl, events.jsonl   what the pods say, and Docker's events of their containers on every machine

    python3 driver.py OUT product|control

The API calls, the containers and the pods' output are those of VROLL-002. For a try that judges nothing: CASES="a e 6",
DEPLOYS=1, STABLE=30, AFTER=10.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "1.2.6-rollouts/daemon/helpers/VROLL-002"))
import driver as old  # noqa: E402
sys.path.insert(0, str(HERE))  # judge.py is the one of this folder
from nabedra_container_apps import App, Route, Volume  # noqa: E402
import judge  # noqa: E402
import tap  # noqa: E402

OUT, MODE = Path(sys.argv[1]), sys.argv[2]
STABLE = float(os.environ.get("STABLE", 62))  # s that a good version has served before a deploy: the record says 60
AFTER = float(os.environ.get("AFTER", 60))  # s that are watched after a deploy has failed
MOST = 130  # requests a second of all cases together
TIMEOUT = 15  # s, of the load
FAIL_BY, START_BY, TAKE_BY = 300, 660, 300  # s: how long the driver waits for a failure and for a good version
BACK_BY, HELP_BY = 300, 60  # s: how long (l) and (m) are watched, and how long a rollback or a deploy gets to help
TRIES = 3  # times the deploys that a case asks for, when what it asks of the minute before did not happen

# letter: requests a second, deploys, the good versions, the version on trial, and what else it is
CASES = {
    "l": (10, 3, "good", "exit", {}),
    "m": (10, 3, "good", "all500", {}),
    "a": (10, 1, "good", "good", {"env": {"LISTEN": "8081"}}),
    "b": (10, 1, "good", "exit", {}),
    "c": (10, 1, "good", "good", {"image": "gone"}),
    "d": (10, 1, "good", "good", {"reserved_memory": "1Ti", "max_memory": "1Ti"}),
    "e": (20, 5, "good", "hang", {}),
    "f": (20, 5, "good", "hang", {}),
    "g": (20, 5, "good", "hang", {}),
    "i": (2, 5, "good", "all500", {}),
    "j": (0.5, 5, "good", "all500", {}),
    "k": (0.1, 5, "good", "all500", {}),
    "n": (0.5, 3, "good", "good", {}),
    "7": (2, 10, "p10", "p10", {}),
    "8": (0, 3, "good", "good", {}),
    "o": (10, 4, "good", "good", {}),
    "h": (20, 5, "slow1", "hang", {}),
    "6": (20, 10, "slow10", "slow10", {}),
}
GOOD = "no678"  # the version on trial is a good one
ALONE = "lmo"  # one pod with a local volume
CONTROL = "b e i"

say = old.say


class Budget:
    """At most MOST requests a second at once. The cases get their part in the order in which they ask."""

    def __init__(self):
        self.free, self.turn = MOST, threading.Condition()
        self.queue = []

    def take(self, letter, rate):
        with self.turn:
            self.queue.append(letter)
            self.turn.wait_for(lambda: self.queue[0] == letter and self.free >= rate)
            self.queue.pop(0)
            self.free -= rate
            self.turn.notify_all()

    def give(self, rate):
        with self.turn:
            self.free += rate
            self.turn.notify_all()


class Load:
    def __init__(self):
        self.path, self.rows, self.tail = OUT / "requests.jsonl", {}, ""
        self.path.write_text("")
        self.process = subprocess.Popen([sys.executable, str(HERE / "load.py"), str(self.path), old.IP[1], old.IP[2]],
                                        stdin=subprocess.PIPE, text=True, bufsize=1)
        self.file, self.lock = open(self.path), threading.Lock()

    def order(self, **what):
        with self.lock:
            self.process.stdin.write(json.dumps(what) + "\n")

    def of(self, app):
        with self.lock:
            lines = (self.tail + self.file.read()).split("\n")
            self.tail = lines.pop()
            for line in lines:
                row = json.loads(line)
                self.rows.setdefault(row["app"], []).append(row)
            return list(self.rows.get(app, ()))

    def stop(self):
        self.process.stdin.close()
        self.process.wait(timeout=60)


class Case:
    def __init__(self, shared, letter):
        self.__dict__.update(shared)
        self.letter, self.app = letter, f"v{letter}"
        self.rate, self.deploys, self.good, self.trial, self.more = CASES[letter]
        self.deploys = min(self.deploys, int(os.environ.get("DEPLOYS", 99))) if MODE == "product" else 1
        self.first = (list(CASES).index(letter) + 1) * 1_000_000  # the numbers of its requests begin here
        self.version, self.since, self.count = None, 0.0, 0

    # ── what it does ──

    def spec(self, version, mode, more=None):
        more = dict(more or {})
        env = {"APP": self.app, "VERSION": version, "MODE": mode, **more.pop("env", {})}
        other = more.pop("image", None)
        image = old.IMAGE.split("/")[0] + f"/vroll/{other}:1" if other else old.IMAGE
        spec = dict(port=8080, health="/health", scale=3, routes=[Route(f"{self.app}.test", https=False)], reserved_cpu=0.05,
                    reserved_memory="48Mi", max_memory="128Mi", stop_timeout="1s")
        if self.letter in ALONE:
            spec.update(scale=1, volumes={"/data": Volume("data", type="local", size="64Mi")})
        return App(self.app, image=image, env=env, **{**spec, **more}).to_dict()

    def deploy(self, version, mode, more=None):
        spec, sent = self.spec(version, mode, more), time.time()
        answer = self.api.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]})
        if answer["status"] >= 300:
            raise RuntimeError(f"deploy of {version}: {answer['status']} {answer['body'][:400]}")
        say(f"{self.letter}: deployed {version} ({mode})")
        return sent, answer["json"]["id"]

    def ready(self, version):
        """When each pod of a version passed its ready check for the first time, by its own word."""
        with self.pods.lock:
            return sorted(x["t"] for x in self.pods.lines if x["v"] == version and x["e"] == "ready")

    def running(self):
        """{container: version} of the app, from Docker's events."""
        out = {}
        with self.pods.lock:
            for x in self.pods.events:
                if x["v"].startswith(self.app + "-") and x["action"] in ("start", "die"):
                    out[x["id"]] = x["v"] if x["action"] == "start" else None
        return {i: v for i, v in out.items() if v}

    def containers(self):
        for _ in range(20):
            try:
                return [c for c in old.containers() if c["app"] == self.app]
            except RuntimeError:  # one was removed between the list and the look at it
                time.sleep(0.2)
        raise RuntimeError("Docker could not be asked")

    def all_over(self, until):
        """Waits until every request sent before `until` is over: a later one is, and no number below it is missing."""
        def done():
            rows = self.load.of(self.app)
            later = min((r["i"] for r in rows if r["s"] >= until), default=None)
            return later is not None and sum(r["i"] < later for r in rows) == later - self.first - 1

        old.until(f"every request of {self.letter} is over", 1 / self.rate + TIMEOUT + 5, done, 0.5)

    def takeover(self, version, ident, limit):
        """When the deploy reads as ready, no container of another version runs, and what was sent since then is
        answered by this version. Returns the states' times; judge.py works out the takeover from the answers."""
        end, ready, alone = time.time() + limit, None, None
        while time.time() < end:
            state = self.api.deployment(ident)["state"]
            if state == "failed":
                break
            if state == "ready":
                ready = ready or time.time()
                if set(self.running().values()) == {version}:
                    alone = time.time()
                    break
            time.sleep(0.5)
        if alone and self.rate:  # 5 s of answers from then on, and at least one through each ingress machine
            old.sleep_until(alone + 5)
            while time.time() < end and {r["g"] for r in self.load.of(self.app) if r["s"] >= alone} != {1, 2}:
                time.sleep(0.3)
        return {"ready_seen": ready, "alone": alone, "state": self.api.deployment(ident)["state"]}

    def good_next(self, version):
        sent, ident = self.deploy(version, self.good)
        found = self.takeover(version, ident, TAKE_BY)
        self.version, self.since = version, time.time()
        say(f"{self.letter}: {version} {'took over' if found['alone'] else 'did NOT take over'}")
        return {"good": version, "t_good": sent, "t_good_end": self.since, "good_ready": self.ready(version), "good_found": found}

    # ── the minute before ──

    def prepare(self):
        """Lets the minute before pass, with what (f) and (g) ask of it, and returns when that was."""
        old.sleep_until(self.since + STABLE - 25)
        done = time.time()
        if self.letter == "f":
            self.load.order(app=self.app, first=self.first, slow=2)
        if self.letter == "g":
            pods = sorted(self.containers(), key=lambda c: c["m"] in (1, 2))  # one on m3 has no ready checks from m1 or m2
            tap.refuse_one(f"{old.PREFIX}-m{pods[0]['m']}", next(c["id"] for c in pods if c["running"]))
        while self.letter == "e" and (bad := self.trouble(time.time() - 60, time.time())):
            old.sleep_until(max(r["end"] for r in bad) + 61)
        old.sleep_until(max(self.since + STABLE, done + 20 if self.letter in "fg" else 0))
        return done if self.letter in "fg" else None

    def refused(self):
        """What the call says about an image whose name does not exist, and what it changed."""
        before = self.api.call("GET", f"/v3/apps/{self.app}")["json"]
        spec = self.spec("none", "good", {"image": "none"})
        answer = self.api.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]})
        time.sleep(5)
        return {"refused": {"status": answer["status"], "body": answer["body"],
                            "changed": self.api.call("GET", f"/v3/apps/{self.app}")["json"] != before}}

    def trouble(self, since, until):
        return [r for r in self.tap.window(self.version, since, until) if not r["how"].isdecimal() or r["end"] - r["t"] > 1]

    # ── one deploy ──

    def once(self):
        self.count += 1
        name = f"{self.app}-{self.count}"
        injected = self.prepare()
        before, was, since = self.containers(), self.version, self.since
        row = self.refused() if self.letter == "c" else {}
        if self.letter in "lm":
            row["file"] = {"before": self.file(was)}
        big = self.letter == "o" and self.count == self.deploys
        sent, ident = self.deploy(f"{name}-new", self.trial, {"image": "big"} if big else self.more)
        row.update(case=self.letter, n=self.count, rate=self.rate, old=was, new=f"{name}-new", since=since, t_deploy=sent,
                   injected=injected, before=before)
        if self.letter in GOOD:
            found = self.takeover(row["new"], ident, TAKE_BY)
            row.update(t_end=time.time(), found=found)
            if found["alone"]:
                self.version, self.since = row["new"], time.time()
        elif self.letter in ALONE:
            row.update(self.comes_back(row, ident))
        else:
            row.update(self.verdict(row, ident))
        end = time.time()
        row.update(ready=self.ready(row["new"]), after=self.containers(), t_after=end,
                   watchers_alive=all(p.poll() is None for p in self.pods.processes),
                   got=self.tap.window(row["new"], sent, end), **self.api.facts(self.app, ident))
        # An answer to a request of that minute can come up to 15 s later.
        rows = [r for r in self.tap.window(was, sent - 60, min(end, sent + TIMEOUT + 1)) if r["t"] < sent]
        minute = [r for r in rows if r["how"] != "200" or r["end"] - r["t"] > 1]
        row.update(minute=minute, counts=judge.fits(self.letter, minute, sent),
                   minute_asked={g: sum(r["g"] == g for r in rows) for g in (1, 2)})
        for reply in ("deployment", "status"):  # what is asked of them, without the rest
            row[reply] = {k: row[reply].get(k) for k in ("state", "message", "generation")}
        del row["declaration"]
        if self.letter in "lm":
            row["helped"] = [] if row["back"] else self.help(was)
            row["file"]["after"] = self.file(was)
        if self.letter not in GOOD:
            row.update(self.good_next(f"{name}-good"))
        time.sleep(1)
        with self.write:
            with open(OUT / "deploys.jsonl", "a") as file:
                file.write(json.dumps(row) + "\n")
            with open(OUT / "wire.jsonl", "a") as file:
                for to, part in ((was, rows), (row["new"], row["got"])):
                    file.writelines(json.dumps({"to": to, **r}) + "\n" for r in part)
        say(f"{self.letter} {self.count}: {row['deployment']['state']}, {row['status']['message']!r}"
            + ("" if row["counts"] else ", NOT COUNTED: the minute before was another"))
        return row["counts"]

    def verdict(self, row, ident):
        """Waits until the deploy has failed or passed, or the record gives it no more time."""
        states = []
        while True:
            state = self.state(ident, states)
            ready = self.ready(row["new"])
            limit = ready[-1] + FAIL_BY if len(ready) == 3 else row["t_deploy"] + START_BY
            if state in ("failed", "ready") or time.time() > limit + 5:
                break
            time.sleep(0.5)
        at = time.time()
        if state == "failed":
            time.sleep(AFTER)
            self.all_over(at + AFTER)
        else:
            time.sleep(10)  # who is asked now, and which containers stop
        return {"ended": state, "states": states, "t_end": at}

    def state(self, ident, states):
        """What the deploy reads as now. `states` gets [time, state, message] whenever that is new."""
        found = self.api.deployment(ident)
        now = [time.time(), found["state"], found.get("message")]
        if not states or states[-1][1:] != now[1:]:
            states.append(now)
        return found["state"]

    # ── (l) and (m) ──

    def answered(self, version, since):
        """Whether the last 20 requests sent after `since` were all answered well by `version`."""
        rows = [r for r in self.load.of(self.app) if r["s"] > since]
        return len(rows) >= 20 and all(r["st"] == 200 and r["v"] == version for r in rows[-20:])

    def comes_back(self, row, ident):
        """Until the old version answers again and a minute more, or for 5 minutes."""
        states, end, back = [], row["t_deploy"] + BACK_BY, None
        while time.time() < end and not back:
            self.state(ident, states)
            with self.pods.lock:
                exits = [e["t"] for e in self.pods.events if e["v"] == row["new"] and e["action"] == "die"]
            first = min(exits + [r["e"] for r in self.load.of(self.app) if r.get("v") == row["new"] and r["st"] != 200], default=None)
            if first and self.answered(row["old"], first):
                back = time.time()
                end = max(back, first + judge.BACK_BY) + judge.WINDOW + 1
                while time.time() < end:
                    self.state(ident, states)
                    time.sleep(0.5)
            time.sleep(0.5)
        return {"ended": states[-1][1], "states": states, "t_end": time.time(), "first": first, "back": back}

    def help(self, version):
        """Somebody brings `version` back: with a rollback, and with a deploy if that does not do it in a minute."""
        tried = []
        for how in ("rollback", "deploy"):
            begin, said = time.time(), None
            try:
                if how == "deploy":
                    self.deploy(version, self.good)
                else:
                    answer = self.api.call("POST", f"/v3/apps/{self.app}:rollback", {})
                    said = None if answer["status"] < 300 else f"{answer['status']} {answer['body'][:300]}"
            except RuntimeError as error:
                said = str(error)
            worked = said is None and old.until(f"{version} is back by a {how}", HELP_BY, lambda: self.answered(version, begin), 0.5)
            tried.append({"how": how, "said": said, "worked": bool(worked), "after": time.time() - begin})
            if worked:
                break
        return tried

    def file(self, version):
        """What the file says that `version` wrote on the volume, or None."""
        for box in (c for c in self.containers() if c["running"]):
            done = old.machine(box["m"], "docker", "exec", box["id"], "cat", f"/data/{version}")
            if done.returncode == 0:
                return done.stdout
        return None

    def run(self):
        self.budget.take(self.letter, self.rate)
        try:
            _, ident = self.deploy(f"{self.app}-0-good", self.good)
            if self.rate:
                old.until(f"{self.letter} is ready", 180, lambda: self.api.deployment(ident)["state"] == "ready", 0.5)
                self.load.order(app=self.app, first=self.first, rate=self.rate)
            if not self.takeover(f"{self.app}-0-good", ident, 180)["alone"]:
                raise RuntimeError("the first version never served: the fixture or the product is broken")
            self.version, self.since = f"{self.app}-0-good", time.time()
            counted = 0
            for _ in range(self.deploys * TRIES):
                counted += self.once()
                if counted == self.deploys:
                    break
        except Exception as error:  # a case that breaks leaves the others
            say(f"{self.letter} ended early: {error!r}")
            with open(OUT / "errors.txt", "a") as file:
                file.write(f"{self.letter}: {error!r}\n")
        finally:
            self.load.order(app=self.app, first=self.first, rate=0)
            self.budget.give(self.rate)


def main():
    letters = os.environ.get("CASES", " ".join(CASES) if MODE == "product" else CONTROL).split()
    shared = {"api": old.Api([1, 2, 3]), "pods": old.Pods(), "load": Load(), "budget": Budget(), "write": threading.Lock(),
              "tap": tap.Tap({m: f"{old.PREFIX}-m{m}" for m in old.IP}, (1, 2))}
    threads = []
    for letter in letters:
        threads.append(threading.Thread(target=Case(shared, letter).run))
        threads[-1].start()
        time.sleep(2)
    for thread in threads:
        thread.join()
    shared["load"].stop()
    (OUT / "dropped.json").write_text(json.dumps(shared["tap"].stop()))
    for process in shared["pods"].processes:
        process.terminate()


main()
