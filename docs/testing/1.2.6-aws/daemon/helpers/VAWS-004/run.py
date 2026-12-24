#!/usr/bin/env python3
"""VAWS-004, the helper updates with the cluster. EXPECTED.md says what counts; aws.sh makes the releases and runs this.

    run.py OUT [FLOW...]     flows, in order: main registry kill control nobuild   (default: all)
    run.py OUT shake         the fixture alone, on a product without built-in images; judges nothing of the record

Releases in $VAWS_REL: old (1.2.5), r1 (the product, 1.2.6, digest A), r2 (1.2.7, digest B), control (r2 whose leader
never proposes), each a binary and a signed release-<name>/. $NCA_BIN is the product as GitHub builds it, without any
AWS image. Every line of the result is `PASS|FAIL|NOT OBSERVED (n) what: measured`.
"""
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import traceback

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[5]
FIXTURE = ROOT / "docs/testing/1.2.4/daemon/helpers/shared/final"
sys.path.insert(0, str(ROOT / "sdk/python/src"))
sys.dont_write_bytecode = True

from nabedra_container_apps import App, Cluster, Job, MachineScale, Volume, aws  # noqa: E402

spec = importlib.util.spec_from_file_location("images", HERE / "image/images.py")
images = importlib.util.module_from_spec(spec)
spec.loader.exec_module(images)

PREFIX = "nca-129t3"
SUBNET = os.environ.get("VAWS_SUBNET", "172.31.229")  # the digest patches name the registry in it
HELPERS = f"{SUBNET}.28:5000"  # a registry of its own, so that stopping it stops nothing but the helper's images
BUSYBOX = f"{SUBNET}.29:5000/live/busybox:stable"  # live.sh's registry: the pods of the check
REFERENCE = {m: f"{HELPERS}/nca-aws@{images.sha(images.image(m)[0])}" for m in ("A", "B")}
OWN_TAG = f"{HELPERS}/nca-own:own"
OWN = f"{HELPERS}/nca-own@{images.sha(images.image('own')[0])}"
ENDPOINTS = [f"https://{SUBNET}.{n}:7400" for n in (11, 12, 13)]
MOVED = "the built-in image of this version is in use"
NO_IMAGE = "this build of nca has no AWS image; pass image="
UNREADABLE = re.compile(r"unknown (variant|field)|no such (column|table)|has no column|missing field|invalid type|"
                        r"(deserializ|decod|pars)\w* (the |a )?(entry|command|snapshot|state)|panicked|failed to apply")

OPEN_EVERY = 20  # s between two shortages (the record)
ANSWER_WAIT = 300  # s for one answer: capacity_grace is 30 s, a responder's run a few seconds
MOVE_WAIT = 300  # s after the last machine's update, or the registry's return (the record)
CONTROL_WAIT = 300  # the same 300 s: what the product has to do it in, the control gets to not do it
UPDATE_WAIT = 600  # s for three machines; one takes about 20 s at the source's 2 MB/s
SOURCE_RATE = 2_000_000  # bytes/s, so that two versions run together for a while

OUT = pathlib.Path(sys.argv[1]).resolve()
REL = pathlib.Path(os.environ.get("VAWS_REL", pathlib.Path.home() / ".cache/vaws004/rel"))
SHAKE = sys.argv[2:] == ["shake"]
verdicts = []


def note(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def verdict(number, ok, what):
    state = "NOT OBSERVED" if ok is None else "PASS" if ok else "FAIL"
    verdicts.append((number, state, what))
    note(f"{state} ({number}) {what}")


def run(*words, check=True, timeout=600, env=None, stdin=None):
    done = subprocess.run([str(w) for w in words], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}, input=stdin)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(map(str, words[:5]))} exited {done.returncode}: {(done.stderr or done.stdout)[-1500:]}")
    return done.stdout


def until(seconds, probe, every=1.0):
    """The first true value of probe() within `seconds`, else None. An error of the probe is "not yet", and the
    last one is printed when the time is up, so that a broken probe is not taken for a slow product."""
    deadline = time.monotonic() + seconds
    failure = None
    while True:
        try:
            value = probe()
            if value:
                return value
            failure = None
        except Exception as error:  # an API call during a restart
            probe.last = failure = error
        if time.monotonic() >= deadline:
            if failure is not None:
                note(f"gave up after {seconds} s; the last error: {type(failure).__name__}: {failure}"[:600])
            return None
        time.sleep(every)


class Flow:
    """One cluster of three controllers for one flow, with the helpers' registry."""

    def __init__(self, name, binary, serve, controllers=3, updates=True):
        self.name, self.controllers = name, controllers
        self.out = OUT / name
        self.out.mkdir(parents=True, exist_ok=True)
        self.work = pathlib.Path.home() / f".cache/vaws004/live-{PREFIX}-{name}"
        self.env = {"FIX_PREFIX": PREFIX, "FIX_SUBNET": SUBNET, "FIX_WORK": str(self.work)}
        self.seen = []  # (time, resolved_image) of the helper's job, when it changes
        self.shortages = {}  # app id -> time its deploy was asked for; None when it was never accepted
        self.opened, self.lock, self.opening = 0, threading.Lock(), []
        self.local = threading.local()
        note(f"== flow {name}: cluster of {controllers} on {binary.name}, source serving {serve.name}")
        try:
            self.up(binary, serve, updates)
        except BaseException:
            self.close()
            raise

    def up(self, binary, serve, updates):
        controllers = self.controllers
        args = ["up", "--manual", "--binary", binary, "--serve", serve, "--controllers", controllers, "--workers", 0]
        self.fixture(*args, *([] if updates else ["--no-updates"]), timeout=900)
        self.key = (self.work / "api_key").read_text().strip()
        run("docker", "run", "-d", "--name", f"{PREFIX}-helpers", "--network", f"{PREFIX}-net", "--ip", f"{SUBNET}.28",
            "registry:2.8.3")
        until(30, lambda: run("curl", "-fsS", f"http://{HELPERS}/v2/"))
        run(sys.executable, "-I", HERE / "image/images.py", "push", HELPERS)
        for m in self.machines():
            config = json.loads(self.mx(m, "cat", "/etc/docker/daemon.json"))  # the machines have no Python
            config["insecure-registries"] = config.get("insecure-registries", []) + [HELPERS]
            run("docker", "exec", "-i", f"{PREFIX}-{m}", "sh", "-c", "cat > /etc/docker/daemon.json",
                stdin=json.dumps(config))
            self.mx(m, "systemctl", "reload", "docker")
            assert until(30, lambda: f"{SUBNET}.28:5000" in self.mx(m, "docker", "info")), f"{m} ignores the registry"

    # ── the machines ────────────────────────────────────────────────────────────────────────
    def fixture(self, *words, check=True, timeout=600):
        return run("bash", FIXTURE / "cluster.sh", *words, env=self.env, check=check, timeout=timeout)

    def source(self, *words):
        return run("bash", FIXTURE / "source.sh", *words, env=self.env)

    def machines(self):
        return [f"m{n}" for n in range(1, self.controllers + 1)]

    def mx(self, machine, *words, check=True, timeout=120):
        return run("docker", "exec", f"{PREFIX}-{machine}", *words, check=check, timeout=timeout)

    def journal(self, machine):
        return self.mx(machine, "journalctl", "-u", "nca", "-o", "short-iso-precise", "--no-pager", check=False)

    def has_image(self, machine, reference):
        return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "docker", "image", "inspect", reference],
                              capture_output=True, timeout=30).returncode == 0

    def close(self):
        for m in self.machines():
            try:
                (self.out / f"{m}.nca.log").write_text(self.journal(m))
                (self.out / f"{m}.containers.txt").write_text(self.mx(m, "docker", "ps", "-a", "--no-trunc", check=False))
            except Exception as error:
                note(f"no journal of {m}: {error}")
        (self.out / "job-images.json").write_text(json.dumps(self.seen, indent=1))
        run("docker", "rm", "-f", "-v", f"{PREFIX}-helpers", check=False)
        self.fixture("down", check=False, timeout=300)

    # ── the API, at whichever controller answers ────────────────────────────────────────────
    def call(self, do):
        cache = self.local.__dict__.setdefault("clusters", {})
        preferred = self.local.__dict__.get("preferred", 0)
        failure = None
        for i in range(self.controllers):
            at = (preferred + i) % self.controllers
            try:
                if at not in cache:
                    cache[at] = Cluster(ENDPOINTS[at], api_key=self.key, timeout="10s")
                value = do(cache[at])
                self.local.preferred = at
                return value
            except Exception as error:
                if type(error).__name__ not in ("TransportError", "UnavailableError", "UnknownOutcomeError"):
                    raise
                failure = error
        raise failure

    def get(self, path, query=()):
        return self.call(lambda c: c._transport.request("GET", path, query=list(query) or None))

    def job(self, name="aws-machines"):
        return self.get(f"/v3/jobs/{name}")

    def resolved(self):
        image = self.job().get("resolved_image")
        if not self.seen or self.seen[-1][1] != image:
            self.seen.append((round(time.time(), 3), image))
            note(f"the helper's job runs {image}")
        return image

    def versions(self):
        return {m.id: m.daemon_version for m in self.call(lambda c: c.machines.list())}

    def all_on(self, version):
        status = self.call(lambda c: c.updates.status())
        if status.state == "stopped":
            raise SystemExit(f"the update stopped: {status.reason}")
        found = self.versions()
        return len(found) == self.controllers and set(found.values()) == {version} and status.state == "idle" \
            and status.target is None

    def start_update(self):
        self.source("rate", SOURCE_RATE)
        def start():
            return self.call(lambda c: c.updates.start())
        if not until(60, start):
            raise RuntimeError(f"the update can't be started: {getattr(start, 'last', None)}")
        note("update started")

    def updated(self, version):
        """The time at which every machine was first seen on `version`."""
        def probe():
            try:
                return self.all_on(version) and time.time()
            except SystemExit as stop:
                note(str(stop))
                return "stopped"
        at = until(UPDATE_WAIT, probe)
        if not at or at == "stopped":
            raise RuntimeError(f"the cluster did not reach {version} within {UPDATE_WAIT} s: {self.versions()}")
        note(f"every machine runs {version}")
        return at

    # ── the helper ──────────────────────────────────────────────────────────────────────────
    def helper(self):
        if SHAKE:  # a product without built-in images: the same job with the reference itself
            return Job("aws-machines", image=REFERENCE["A"], command=["nca-aws", "machines"], on=["capacity.needed"],
                       infrastructure=True, reserved_memory="64Mi", max_memory="256Mi")
        return aws.Machines("m7i.large")

    def deploy(self, *resources):
        return self.call(lambda c: c.deploy(*resources))

    def open_shortage(self):
        """A pod no machine can hold, with a label of its own, so that it is a shortage of its own."""
        with self.lock:
            self.opened += 1
            name = f"short-{self.opened:03d}"
            self.shortages[name] = None
        app = App(name, image=BUSYBOX, port=None, command=["sleep", "3600"], requires={"vaws": name},
                  reserved_cpu=0.01, reserved_memory="16Mi", max_memory="32Mi", stop_timeout="1s")
        opened = time.time()

        def attempt():
            self.deploy(app)
            return True
        ok = until(90, attempt, every=2)
        if ok:
            self.shortages[name] = opened
        else:
            note(f"{name} could not be deployed within 90 s: {getattr(attempt, 'last', None)}")
        return name

    def opener(self, stop):
        due = time.monotonic()
        while not stop.is_set():
            self.opening.append(threading.Thread(target=self.open_shortage))
            self.opening[-1].start()
            due += OPEN_EVERY
            stop.wait(max(0.0, due - time.monotonic()))
        for thread in self.opening:
            thread.join()

    def answers(self):
        """What the cluster recorded: {app: {"events", "answers": [{marker,status,run,image,...}]}}.

        The events say which shortage belongs to which pod's label, the runs of the helper's job say which image
        each run had (the cluster's record), and the run's log says which marker answered and what the API said
        (the helper's record)."""
        types = "capacity.needed" if SHAKE else "capacity.needed,capacity.failed"  # the second is new in this product
        events = self.call(lambda c: c._transport.paginate("/v3/events", query=[("types", types), ("cursor", 0)]))
        needed = {e["id"]: e for e in events if e["type"] == "capacity.needed"}
        apps = {}
        for e in needed.values():
            name = (e["data"].get("requires") or {}).get("vaws")
            if name:
                apps.setdefault(name, {"events": [], "answers": [], "reasons": []})["events"].append(e["id"])
        by_shortage = {e["data"]["shortage_id"]: (e["data"].get("requires") or {}).get("vaws") for e in needed.values()}
        for e in events:
            name = by_shortage.get(e["data"].get("shortage_id"))
            if e["type"] == "capacity.failed" and name in apps:
                apps[name]["reasons"].append(e["data"].get("message"))
        logs = self.local.__dict__.setdefault("logs", {})
        for r in self.call(lambda c: c.jobs.runs.list("aws-machines")):
            e = needed.get(r.event_id)
            name = e and (e["data"].get("requires") or {}).get("vaws")
            if name not in apps:
                continue
            for attempt in range(1, r.attempt + 1):
                lines = logs.get((r.id, attempt))
                if lines is None:
                    lines = self.call(lambda c, r=r, a=attempt: self.read_log(c, r.id, a))
                    if r.state in ("succeeded", "failed"):
                        logs[(r.id, attempt)] = lines
                for line in lines:
                    apps[name]["answers"].append({"run": r.id, "attempt": attempt, "run_image": r.image, **line})
        return apps

    @staticmethod
    def read_log(cluster, run_id, attempt):
        try:
            with cluster.jobs.runs.logs(run_id, attempt=attempt) as stream:
                return [json.loads(x.message[5:]) for x in stream if x.message.startswith("VAWS ")]
        except Exception as error:
            if type(error).__name__ == "NotFoundError":
                return []
            raise

    @staticmethod
    def markers(entry):
        """The markers that answered a shortage: the API took the answer (in a shake-out: the helper ran, because
        this product has no such route)."""
        return sorted({a["marker"] for a in entry.get("answers", []) if (a["step"] in ("answered", "refused") and SHAKE)
                       or (a["step"] == "answered" and a.get("status") == 200)})

    def answered(self, name):
        return self.markers(self.answers().get(name, {}))

    def next_answer(self):
        name = self.open_shortage()
        markers = until(ANSWER_WAIT, lambda: self.answered(name), every=3)
        note(f"{name} answered by {markers}")
        return name, markers or []

    def forget(self, names):
        for name in names:  # a shortage left open is repeated after 10 minutes
            try:
                self.call(lambda c, n=name: c.apps.remove(n))
            except Exception as error:
                note(f"could not remove {name}: {error}")

    def judge_stream(self, number, label, wanted):
        """Every shortage of this flow was answered, each by exactly one of the two digests."""
        time.sleep(30)  # for a second run of the same shortage, if there were one
        def all_answered():
            found = self.answers()
            return found if all(self.markers(found.get(n, {})) for n in self.shortages) else None
        table = until(ANSWER_WAIT, all_answered, every=5) or self.answers()
        (self.out / "shortages.json").write_text(json.dumps(
            {n: {"opened": t, **table.get(n, {})} for n, t in self.shortages.items()}, indent=1))
        bad, count = [], {}
        for name, opened in self.shortages.items():
            entry = table.get(name, {})
            markers = self.markers(entry)
            used = {a["run_image"] for a in entry.get("answers", []) if a["marker"] in markers}
            said = {re.sub(r".*answered by image (\w+).*", r"\1", m or "") for m in entry.get("reasons", [])}
            if opened is None or len(markers) != 1 or markers[0] not in wanted or len(said - set(markers)) \
                    or (not SHAKE and used != {REFERENCE[markers[0]]}):
                bad.append((name, opened is not None, markers, sorted(map(str, used)), sorted(said)))
            else:
                count[markers[0]] = count.get(markers[0], 0) + 1
        verdict(number, None if not self.shortages else not bad,
                f"{label}: {len(self.shortages)} shortages, one every {OPEN_EVERY} s, answered once each {count}; "
                f"not so: {bad[:8] or 'none'}")


# ── flows ───────────────────────────────────────────────────────────────────────────────────

def main_flow():
    """1.2.5 -> r1 -> r2: sentences 7, 1, 2, 3, 6."""
    f = Flow("main", REL / "old", REL / "release-r1")
    load = None
    try:
        f.fixture("py", "setup-app", "--app", "web", "--replicas", "3")
        url = f"http://{SUBNET}.12/"
        assert until(60, lambda: run("curl", "-fsS", "-m", "2", "-H", "Host: web.test", url)), "web does not answer"
        refusals, accepted = [], []

        def try_helper(where):
            before = sorted(set(f.versions().values()))
            try:
                f.deploy(MachineScale(min=0, max=1000), f.helper())
                outcome, text = "accepted", ""
            except Exception as error:
                if type(error).__name__ in ("TransportError", "UnavailableError", "UnknownOutcomeError"):
                    return
                outcome, text = "refused", f"{type(error).__name__}: {error}"
            after = sorted(set(f.versions().values()))
            record = {"where": where, "before": before, "after": after, "outcome": outcome, "text": text[:300]}
            (refusals if outcome == "refused" else accepted).append(record)

        if not SHAKE:
            try_helper("all 1.2.5")
        f.fixture("load", "start", "route", "requests", "--url", url, "--host", "web.test")
        load = True
        time.sleep(20)
        t_update = time.time()
        f.start_update()
        samples = []
        deadline = time.monotonic() + UPDATE_WAIT
        while time.monotonic() < deadline:
            try:
                found = set(f.versions().values())
                samples.append(sorted(found))
                if not SHAKE and found == {"1.2.5", "1.2.6"}:
                    try_helper("two versions")
                if found == {"1.2.6"}:
                    break
            except Exception:
                pass
            time.sleep(2)
        t_r1 = f.updated("1.2.6")
        time.sleep(30)
        summary = f.fixture("load", "stop", "route")
        load = None
        (f.out / "route-load.txt").write_text(summary)
        requests = json.loads(summary[summary.index("{"):summary.rindex("}") + 1])
        unreadable, errors, restarts = {}, {}, {}
        for m in f.machines():
            journal = f.journal(m)
            starts = [i for i, line in enumerate(journal.splitlines()) if "nabedra_container_apps: daemon started" in line]
            # The lifetime of the 1.2.5 daemon: up to the start of its successor.
            old = journal.splitlines()[:starts[1] if len(starts) > 1 else None]
            unreadable[m] = [x[:300] for x in old if UNREADABLE.search(x)]
            errors[m] = [x[:300] for x in old if " ERROR " in x]
            restarts[m] = (len(starts), f.mx(m, "systemctl", "show", "nca", "-P", "NRestarts").strip())
        (f.out / "from125.json").write_text(json.dumps({"requests": requests, "refusals": refusals, "accepted": accepted,
                                                        "unreadable": unreadable, "errors": errors, "starts": restarts,
                                                        "versions": samples}, indent=1))
        mixed = [r for r in refusals if r["before"] == r["after"] == ["1.2.5", "1.2.6"]]
        wrong = [r for r in accepted if "1.2.5" in r["before"] + r["after"]]
        verdict(7, requests["sent"] > 500 and requests["failed"] == 0,
                f"apps answer throughout: {requests['sent']} requests at 20/s across the update from 1.2.5, "
                f"{requests['failed']} failed {requests['failures']}, longest {requests['max_ms']} ms")
        bad = {m: v for m, v in unreadable.items() if v}
        crashed = {m: v for m, v in restarts.items() if v != (2, "0")}
        verdict(7, not bad and not crashed and not wrong,
                f"the 1.2.5 controllers got nothing they can't read: unreadable lines {bad or 'none'}, ERROR lines "
                f"{ {m: len(v) for m, v in errors.items()} } (read them in from125.json), (starts, restarts) {restarts}, "
                f"helper accepted while a 1.2.5 ran {wrong or 'no'}")
        if SHAKE:
            note(f"shake: versions seen {sorted({'+'.join(s) for s in samples})}, update took {t_r1 - t_update:.0f} s")
        else:
            verdict(7, True if mixed else None,
                    f"helper refused while both versions ran, {len(mixed)} times: {mixed[0]['text'] if mixed else refusals}")

        # (1) the helper on the first release
        def deployed():
            f.deploy(MachineScale(min=0, max=1000), f.helper(), *([] if SHAKE else [aws.Volumes(image=OWN_TAG, id="own-volumes")]))
            return True
        if not until(120, deployed, every=5):
            raise RuntimeError(f"the helper can't be deployed on the first release: {getattr(deployed, 'last', None)}")
        t_deploy = time.time()
        first = None if SHAKE else f.resolved()
        name, markers = f.next_answer()
        verdict(1, markers == ["A"] and (SHAKE or first == REFERENCE["A"]),
                f"on release 1 the job runs {first} and capacity.needed was answered by {markers}, "
                f"{time.time() - t_deploy:.0f} s after the deploy")
        f.forget([name])
        before, own_before = f.job(), None
        if not SHAKE:
            own_before = f.job("own-volumes")
            volume_request(f, "vol-before")

        # (2), (3) the update to the second release, with a shortage every 20 s
        f.source("publish", REL / "release-r2")
        stop = threading.Event()
        opener = threading.Thread(target=f.opener, args=(stop,))
        opener.start()
        switched = None
        try:
            time.sleep(45)  # two or three shortages before the update begins
            f.start_update()
            t_r2 = f.updated("1.2.7")
            if not SHAKE:
                switched = until(MOVE_WAIT, lambda: f.resolved() == REFERENCE["B"] and time.time(), every=1)
            time.sleep(70)  # shortages after the change
        finally:
            stop.set()
            opener.join()
            time.sleep(3)
        if not SHAKE:
            after = f.job()
            name, markers = f.next_answer()
            took = None if not switched else max(0.0, switched - t_r2)
            verdict(2, bool(switched) and after["version"] == before["version"] and markers == ["B"],
                    f"the job shows the second digest {f.seen[-1][1]} {'never' if took is None else f'{took:.0f} s'} after "
                    f"the last machine's update (bound {MOVE_WAIT}), version {before['version']} -> {after['version']} (no "
                    f"deploy), the next request answered by {markers}")
        f.judge_stream(3, "during the whole update", ("A",) if SHAKE else ("A", "B"))
        if not SHAKE:
            f.forget(list(f.shortages))
            own_after = f.job("own-volumes")
            used = volume_request(f, "vol-after")
            same = own_before["image"] == own_after["image"] and own_before["version"] == own_after["version"]
            verdict(6, same and used == ("own", OWN),
                    f"the job with image= keeps it: {own_before['image']} -> {own_after['image']}, resolved "
                    f"{own_after.get('resolved_image')}, its run after the update: marker and image {used}")
    finally:
        if load:
            f.fixture("load", "stop", check=False)
        f.close()


def volume_request(f, name):
    """A persistent volume, which the job with its own image is asked for. Gives (marker, image) of the run."""
    seen = {r.id for r in f.call(lambda c: c.jobs.runs.list("own-volumes"))}
    f.deploy(App(name, image=BUSYBOX, port=None, command=["sleep", "3600"], stop_timeout="1s",
                 volumes={"/data": Volume("data", type="persistent", size="1Gi")}))

    def ran():
        for r in f.call(lambda c: c.jobs.runs.list("own-volumes")):
            if r.id not in seen and r.state in ("succeeded", "failed"):
                lines = f.call(lambda c: f.read_log(c, r.id, r.attempt))
                if lines:
                    return lines[0]["marker"], r.image
        return None
    used = until(ANSWER_WAIT, ran, every=3)
    note(f"{name}: volume request answered by {used}")
    f.forget([name])
    return used


def two_releases(name, serve):
    """A cluster that starts on release 1, with the helper answering: the start of three flows."""
    f = Flow(name, REL / "r1", REL / serve)
    try:
        f.deploy(MachineScale(min=0, max=1000), f.helper())
        assert f.resolved() == REFERENCE["A"], "the job does not start on digest A"
        app, markers = f.next_answer()
        assert markers == ["A"], f"release 1 answers with {markers}"
        f.forget([app])
        f.shortages.clear()
    except BaseException:
        f.close()
        raise
    return f


def registry_flow():
    """(4) The registry of the helper's image is down during the update."""
    f = two_releases("registry", "release-r2")
    try:
        run("docker", "stop", f"{PREFIX}-helpers")
        stop = threading.Event()
        opener = threading.Thread(target=f.opener, args=(stop,))
        opener.start()
        held = []
        try:
            f.start_update()
            f.updated("1.2.7")
            for _ in range(120):  # longer than the 30 s after which a controller tries the pull again, several times
                held.append(f.resolved())
                time.sleep(1)
        finally:
            stop.set()
            opener.join()
            time.sleep(3)
        had_b = [m for m in f.machines() if f.has_image(m, REFERENCE["B"])]
        f.judge_stream(4, "with the registry stopped, the old digest goes on answering", ("A",))
        f.forget(list(f.shortages))
        verdict(4, set(held) == {REFERENCE["A"]} and not had_b,
                f"job during 120 s after the update, registry down: {sorted(set(map(str, held)))}; controllers with B: {had_b}")
        run("docker", "start", f"{PREFIX}-helpers")
        back = time.time()
        moved = until(MOVE_WAIT, lambda: f.resolved() == REFERENCE["B"] and time.time(), every=1)
        _, markers = f.next_answer()
        verdict(4, bool(moved) and markers == ["B"],
                f"registry back: the job shows B after {'never' if not moved else f'{moved - back:.0f} s'} "
                f"(bound {MOVE_WAIT}), the next request answered by {markers}")
    finally:
        f.close()


def kill_trial(trial):
    """(5) once. Gives True when the kill fell between the pull and the change, else None."""
    f = two_releases(f"kill{trial}", "release-r2")
    try:
        # The change waits for the pull: with the registry down the update ends and settles first, and after its return
        # the only thing left between the last pull and the change is the leader's tick (every 5 s).
        run("docker", "stop", f"{PREFIX}-helpers")
        f.start_update()
        f.updated("1.2.7")
        time.sleep(15)
        assert f.resolved() == REFERENCE["A"] and not any(f.has_image(m, REFERENCE["B"]) for m in f.machines())
        ids = {m.id: "m" + str(int(m.address.rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10) for m in f.call(lambda c: c.machines.list())}
        leader = ids[f.call(lambda c: c.status()).leader_id]
        pulled = {}

        def watch(machine):
            while machine not in pulled and time.monotonic() < deadline:
                if f.has_image(machine, REFERENCE["B"]):
                    pulled[machine] = time.time()
                else:
                    time.sleep(0.1)
        deadline = time.monotonic() + 120
        run("docker", "start", f"{PREFIX}-helpers")
        back = time.time()
        watchers = [threading.Thread(target=watch, args=(m,)) for m in f.machines()]
        for w in watchers:
            w.start()
        for w in watchers:
            w.join()
        assert len(pulled) == 3, f"only {sorted(pulled)} pulled B within 120 s of the registry's return"
        run("docker", "kill", f"{PREFIX}-{leader}")
        killed = time.time()
        note(f"killed the leader {leader}, {killed - max(pulled.values()):.2f} s after the third controller had B")
        moved = until(MOVE_WAIT, lambda: f.resolved() == REFERENCE["B"] and time.time(), every=1)
        run("docker", "start", f"{PREFIX}-{leader}")
        rejoined = until(180, lambda: set(f.versions().values()) == {"1.2.7"}
                         and all(m.state == "active" for m in f.call(lambda c: c.machines.list())), every=3)
        for _ in range(90):
            f.resolved()
            time.sleep(1)
        lines = {m: [x[:200] for x in f.journal(m).splitlines() if MOVED in x] for m in f.machines()}
        total = sum(map(len, lines.values()))
        sequence = [image for _, image in f.seen]
        (f.out / "kill.json").write_text(json.dumps({"leader": leader, "pulled": pulled, "killed": killed, "back": back,
                                                     "moved": moved, "lines": lines, "seen": f.seen}, indent=1))
        if lines[leader] or (moved and total == 0):
            note(f"trial {trial}: the kill came after the change was proposed ({lines}): it does not count")
            return None
        _, markers = f.next_answer()
        verdict(5, bool(moved) and total == 1 and sequence == [REFERENCE["A"], REFERENCE["B"]] and markers == ["B"] and bool(rejoined),
                f"leader {leader} killed {killed - max(pulled.values()):.2f} s after the last pull, before its change (no line "
                f"in its journal): B after {'never' if not moved else f'{moved - back:.0f} s from the registry return'}, "
                f"{total} change in all journals, the job went {len(sequence)} values {[s[-8:] for s in sequence]}, next "
                f"request by {markers}, old leader back {bool(rejoined)}")
        return True
    finally:
        f.close()


def kill_flow():
    for trial in (1, 2, 3):  # a kill that lands after the proposal says nothing: at most three tries to land it before
        if kill_trial(trial):
            return
    verdict(5, None, "three kills all came after the leader had proposed the change")


def control_flow():
    """Negative control: a build whose leader never proposes fails (2)."""
    f = two_releases("control", "release-control")
    try:
        f.start_update()
        f.updated("1.2.7")
        all_pulled = until(120, lambda: all(f.has_image(m, REFERENCE["B"]) for m in f.machines()), every=3)
        moved = until(CONTROL_WAIT, lambda: f.resolved() == REFERENCE["B"], every=2)
        _, markers = f.next_answer()
        verdict("control", bool(all_pulled) and not moved and markers == ["A"],
                f"a leader that never proposes fails (2): controllers have B {bool(all_pulled)}, job after {CONTROL_WAIT} s "
                f"{f.seen[-1][1]}, next request answered by {markers}")
    finally:
        f.close()


def nobuild_flow():
    """(8) The product as built without NCA_AWS_IMAGE."""
    f = Flow("nobuild", pathlib.Path(os.environ["NCA_BIN"]), REL / "release-r1", controllers=1, updates=False)
    try:
        try:
            f.deploy(MachineScale(min=0, max=10), aws.Machines("m7i.large"))
            refusal = "accepted"
        except Exception as error:
            refusal = f"{type(error).__name__}: {error}"
        try:
            f.deploy(MachineScale(min=0, max=10), aws.Machines("m7i.large", image=OWN_TAG))
            own = f.job()["image"]
        except Exception as error:
            own = f"{type(error).__name__}: {error}"
        verdict(8, NO_IMAGE in refusal and own == OWN_TAG,
                f"a build without an AWS image says {refusal!r}; the same with image= gives the job image {own!r}")
    finally:
        f.close()


FLOWS = {"main": main_flow, "registry": registry_flow, "kill": kill_flow, "control": control_flow, "nobuild": nobuild_flow}
SENTENCES = {"main": [1, 2, 3, 6, 7], "registry": [4], "kill": [5], "control": ["control"], "nobuild": [8]}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    wanted = ["main"] if SHAKE else sys.argv[2:] or list(FLOWS)
    for name in wanted:
        try:
            FLOWS[name]()
        except (Exception, SystemExit) as error:
            traceback.print_exc()
            for number in SENTENCES[name]:
                if not any(n == number for n, _, _ in verdicts):
                    verdict(number, None, f"flow {name} broke: {str(error)[:600]}")
    lines = [f"{state} ({number}) {what}" for number, state, what in sorted(verdicts, key=lambda v: str(v[0]))]
    (OUT / "result.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(["", "RESULT"] + lines), flush=True)
    needed = {1, 3, 7} if SHAKE else {n for name in wanted for n in SENTENCES[name]}
    good = needed <= {n for n, _, _ in verdicts} and all(state == "PASS" for _, state, _ in verdicts)
    print("SUMMARY " + ("every judged sentence held" if good else "NOT every sentence held"), flush=True)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
