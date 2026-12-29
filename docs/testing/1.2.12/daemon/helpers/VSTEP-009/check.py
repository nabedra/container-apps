"""VSTEP-009: the newest image behind `latest` is shipped with one command.

    python3 check.py NCA OUT                      the whole record, about 12 minutes
    python3 check.py NCA OUT --only latest keys   some of its parts
    python3 check.py NCA OUT --try                all of it with steps of 10 s and no wait for a quiet laptop

Each part has a repository, an app and a history of its own, so nothing that goes wrong in one is there in the next:

  latest      (1) the same declaration after a push, the negative control, (2) the command, (3) the command without a push
  again       (4) the command after a rollout that failed by itself in its second step
  other       (5) another image for an app that declares a bit of everything
  private     (6) a private image, with its tag, with another tag and with another registry
  keys        (7) a deploy key and a read key, each on two apps in the middle of a rollout
  once        (8) the same idempotency key at the same moment on two machines, and again later

The negative control is in `latest`: after the push and before the command, `nca app restart` goes through the same
measurement as the command of (2). It has to fail there on the digest.

Who says what, so that the product does not grade itself: the visitors (load.py) say which pod and which image answered
them, the image's number is baked into it, Docker says which containers started and from which digest, and the registry
said which digest a push has. OUT/evidence/ is what the evidence keeps. Exit 0: every number is as the record wants it.
"""
import argparse
import json
import os
import re
import shlex
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, Visits, say, timed, until  # noqa: E402
from clients import Direct  # noqa: E402
from nabedra_container_apps import Login, PrivateImage, Rollout, Route, Secret, Volume  # noqa: E402

RATE, VISITORS, PODS = 200, 2000, 4
ROUND = VISITORS / RATE  # seconds in which every visitor asks once
STEPS = [10, 50]
NEAR = {10: (.07, .13), 50: (.46, .54)}  # the bounds of VSTEP-006 and VSTEP-001 for these shares

results = []


def expect(criterion, part, what, value, wanted, ok):
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({criterion}) {what}: {value} (wanted {wanted})")


def note(criterion, part, what, value):
    """Something the record sets no limit for."""
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({criterion}) {what}: {value}")


def short(digest):
    return (digest or "-").rpartition("sha256:")[2][:12]


def error_of(answer):
    return ((answer["json"] or {}).get("error") or {}).get("code")


def quiet():
    if not options.short and os.getloadavg()[0] >= 8:
        say(f"waiting for a load below 8, it is {os.getloadavg()[0]:.1f}")
        until("a load below 8", 1800, lambda: os.getloadavg()[0] < 8, 2)


class Watch(threading.Thread):
    """What the status says of the rollout, four times a second."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.rows, self.open = app, [], True
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                status = cluster.status(self.app)
                self.rows.append((at, status.get("rollout") or {}, status))
            except (RuntimeError, OSError):
                pass
            time.sleep(max(0, at + 0.25 - time.time()))

    def table(self, start):
        """One line for each change."""
        def side(rollout, name):
            return f"{rollout[name]['ready_pods']}/{rollout[name]['pods']}" if rollout else "-"

        lines, before = ["second\tshare\tstate\tnext\tnew_ready\told_ready\tapp\tmessage"], None
        for at, r, status in self.rows:
            row = [str(r.get("share", "-")), r.get("state", "-"), str(r.get("next", "-")), side(r, "new"), side(r, "old"),
                   str(status.get("state")), str(status.get("message") or "-")]
            if row != before:
                lines.append("\t".join([f"{at - start:.1f}", *row]))
            before = row
        return "\n".join(lines) + "\n"


class Part:
    """One app with its repository, from its first version to its removal. `image` makes what is declared of the
    reference to `latest`. Image 1 of the first part is number 11, image 2 of the third one 32: no machine has had it
    before, so each one has to be pulled, and with a login where the registry wants one."""
    count = 0

    def __init__(self, app, private=False, visitors=False, image=lambda ref: ref, **declaration):
        self.app, self.private, self.commands, self.load, self.watch = app, private, [], None, None
        self.numbers = {}  # digest: number of the image
        Part.count += 1
        self.tens = 10 * Part.count
        quiet()
        say(f"── {app}, the laptop's load is {os.getloadavg()[0]:.1f}")
        self.loadavg, self.began = [round(os.getloadavg()[0], 1)], time.time()
        self.seen = max((e["cursor"] for e in cluster.events()), default=0)
        self.latest = self.push(1)
        self.spec = cluster.spec(app, **{"image": image(self.latest["ref"]), "host": f"{app}.test", "scale": PODS,
                                         "rollout": Rollout(STEPS, wait=f"{WAIT}s", keep=f"{KEEP}s"), **declaration})
        said = self.declare("--wait", "120s")
        if said.returncode or cluster.status(app)["state"] != "ready":
            raise RuntimeError(f"version 1 did not start: {said.stdout[-500:]} {said.stderr[-500:]}")
        self.watch = Watch(app)
        if visitors:
            self.load = cluster.visitors(f"{app}.test", name=app, get=RATE, visitors=VISITORS)
            time.sleep(ROUND)

    def __enter__(self):
        return self

    def __exit__(self, kind, error, _):
        if isinstance(error, Exception):
            traceback.print_exception(error)
            expect("-", self.app, "the part ran to its end", repr(error)[:300], "no error", False)
        self.watch.open = False
        self.watch.join(20)
        visits = None
        if self.load:
            visits, held = self.load.stop(), self.load.sum
            self.loadavg.append(round(os.getloadavg()[0], 1))
            expect("-", self.app, "requests a second", held["rate"], RATE, abs(held["rate"] / RATE - 1) < 0.02)
            note("-", self.app, "how late the latest 1% of them began (s), above 0.1 on a busy laptop", held["late_p99"])
        self.save(visits)
        cluster.call("DELETE", f"/v3/apps/{self.app}")
        until(f"{self.app} is gone", 60, lambda: not cluster.containers(self.app), 1)
        return isinstance(error, Exception)

    # ── what is done ──

    def push(self, number, tag="latest"):
        """Image `number` of this part under a tag of its repository: what `docker push` says of it."""
        number = str(self.tens + number)
        pushed = cluster.push(number, f"{self.app}:{tag}", private=self.private)
        self.numbers[pushed["digest"]] = number
        self.commands.append({"what": f"push of image {number} as {tag}", "at": round(time.time() - self.began, 2),
                              "digest": pushed["digest"]})
        say(f"  image {number} is {tag} now: {short(pushed['digest'])}")
        return pushed

    def nca(self, *words):
        """A command line on m1, as the owner of the app writes it."""
        sent = time.time()
        answer = cluster.on("m1", "nca", *words, timeout=180)
        answer.sent, took = sent, round(time.time() - sent, 2)
        self.commands.append({"what": shlex.join(["nca", *words]), "at": round(sent - self.began, 2), "took": took,
                              "exit": answer.returncode, "said": (answer.stdout + answer.stderr)[:1500]})
        say(f"  nca {shlex.join(words)}: exit {answer.returncode} after {took} s")
        return answer

    def declare(self, *more):
        """The same declaration, from the same file."""
        file = f"/tmp/{self.app}.json"
        text = json.dumps({"resources": [{"kind": "app", "spec": self.spec}]}, indent=1)
        if cluster.on("m1", "sh", "-c", f"cat >{file}", input=text).returncode:
            raise RuntimeError(f"{file} was not written")
        return self.nca("deploy", "-f", file, *more)

    # ── what is there ──

    def get(self):
        return cluster.get(f"/v3/apps/{self.app}")

    def status(self):
        return cluster.status(self.app).get("rollout") or {}

    def pods(self):
        """The running containers of the app, with the digest that Docker started them from. The harness names an image
        by the last push of its tag, and here a tag moves."""
        fields = '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.Image}}'
        out = []
        for machine, answer in cluster.each(lambda m: cluster.on(
                m, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc", "--format", fields)).items():
            if answer.returncode:
                raise RuntimeError(f"Docker on {machine}: {answer.stderr[-300:]}")
            for line in answer.stdout.splitlines():
                container, alloc, generation, image = line.split(" ")
                if alloc.split("/")[0] == self.app:
                    out.append({"id": container, "alloc": alloc, "generation": int(generation),
                                "digest": image.rpartition("@")[2]})
        return sorted(out, key=lambda p: (p["alloc"], p["generation"]))

    def names(self):
        """{container: [(the name of a pod in it, the number of its image)]}, as the app itself logs and answers them."""
        out = {}
        for x in cluster.pods_log.find(e="start"):
            if "pod" in x:
                out.setdefault(x["container"], []).append((x["pod"], x["image"]))
        return out

    def started(self, since):
        """The containers of the app that Docker started since then."""
        return [x["container"] for x in cluster.pods_log.find(by="docker", e="start")
                if x["alloc"].split("/")[0] == self.app and x["t"] >= since]

    def revisions(self):
        """The history, newest first: (number, the digests it is pinned to)."""
        return [(h["id"], sorted(d.rpartition("@")[2] for d in h["resolved_images"].values()))
                for h in cluster.history(self.app)]

    def events(self, after=None):
        return [e for e in cluster.events(self.seen if after is None else after, app=self.app)
                if e["type"].startswith("app.")]

    def moves(self, after):
        """[(when, from, to, by)] of each change of the share."""
        return [(e["timestamp"] / 1000, e["data"].get("from"), e["data"].get("to"), e["data"].get("by"))
                for e in self.events(after) if e["type"] == "app.rollout"]

    def everything(self):
        """All that a refused command must leave as it was."""
        return {"declaration": self.get(), "history": self.revisions(), "share": self.status().get("share"),
                "containers": sorted((p["id"], p["generation"], p["digest"]) for p in self.pods()),
                "events": [e["cursor"] for e in self.events()]}

    def at(self, share, limit=60):
        """Waits until this share is in effect with the pods that it needs."""
        if not until(f"{self.app} at {share}%", limit, lambda: (
                self.status().get("share"), self.status().get("state")) == (share, "waiting"), 0.1):
            raise RuntimeError(f"{self.app} did not get to {share}%: {cluster.status(self.app)}")

    def alone(self, digest, old, limit=90):
        """Whether the app's pods are at last PODS of this digest, and none of the `old` ones."""
        def there():
            pods = self.pods()
            return len(pods) == PODS and {p["digest"] for p in pods} == {digest} and not {p["id"] for p in pods} & old
        return bool(until(f"{PODS} new pods of {short(digest)} alone in {self.app}", limit, there, 1))

    def save(self, visits):
        info = {"loadavg": self.loadavg, "images": {number: digest for digest, number in self.numbers.items()},
                "declared": self.spec, "commands": self.commands,
                "events": [{"second": round(e["timestamp"] / 1000 - self.began, 2), "type": e["type"],
                            "data": {k: v for k, v in e["data"].items() if k != "app_id"}} for e in self.events()],
                "history": [{"revision": r, "digests": d} for r, d in self.revisions()]}
        if visits is not None:
            info |= {"requests": len(visits), "failed": len(visits.failed()), "load": self.load.sum}
            (kept / f"{self.app}-visitors.tsv").write_text(visits.table(self.began, 1) + "\n")
            if failed := visits.failed():
                Visits(failed[:300]).save(kept / f"{self.app}-failed.tsv.gz")
        (kept / f"{self.app}-status.tsv").write_text(self.watch.table(self.began))
        # The token of a preview link is worth nothing after its rollout, and still does not belong into a file.
        info = json.loads(re.sub(r"nca-preview=\w+", "nca-preview=TOKEN", json.dumps(info)))
        lines = ",\n".join(f'"{k}": ' + (json.dumps(v) if not isinstance(v, list) else "[\n" + ",\n".join(
            " " + json.dumps(x) for x in v) + "]") for k, v in info.items())
        (kept / f"{self.app}.json").write_text("{" + lines + "}\n")


def newest_event():
    return max(e["cursor"] for e in cluster.events())


def deployment_of(answer):
    """What the command line says it started."""
    found = re.search(r"deployment (d-\w+)", answer.stdout)
    if answer.returncode or not found:
        raise RuntimeError(f"no deployment: {answer.stdout[-300:]} {answer.stderr[-300:]}")
    return {"id": found[1]}


def ship(part, digest, *words):
    """Gives a command and measures what (2) says of it, up to the moment when no pod from before is left:
    {what: (value, wanted, ok)}. The negative control, (3) and (4) go through the same function."""
    old, known, cursor = {p["id"] for p in part.pods()}, part.revisions(), newest_event()
    answer = part.nca(*words)
    ended = cluster.ended(deployment_of(answer), 60 + len(STEPS) * (WAIT + 20)) or {}
    say(f"  it ended {ended.get('state')} {ended.get('message') or ''}")
    until("the pods from before are gone", KEEP + 60, lambda: not old & {p["id"] for p in part.pods()}, 1)
    time.sleep(2)
    after, moves, names = part.pods(), part.moves(cursor), part.names()
    # The pods that the command started, by the names under which they answer.
    new = {pod for c in part.started(answer.sent) if c not in old for pod, _ in names.get(c, [])}
    visits = Visits(v._replace(version="new" if v.pod in new else "old") if v.version else v
                    for v in part.load.visits().between(answer.sent))
    first = visits.first("new")

    out = {"the deployment ended": (ended.get("state"), "ready", ended.get("state") == "ready")}
    changes, wanted = [m[1:] for m in moves], [(10, 50, "time"), (50, 100, "time")]
    out["changes of the share"] = (changes, wanted, changes == wanted)
    begins = [first.begin if first else None, *(m[0] for m in moves)]
    # The first step began after the last answer of the status that did not have it in effect. Its first visitor may
    # come a little later, so counted from that one alone a step of the right length can look too short.
    early = [at for at, r, _ in part.watch.rows if first and answer.sent < at < first.begin and r.get("state") != "waiting"]
    for n, share in enumerate(STEPS):
        low, high = NEAR[share]
        value = "none"
        if changes == wanted and first:
            start, end = begins[n], begins[n + 1]
            step = visits.between(start + 1, end)  # the two ingress machines need not change at the same instant
            value = [round(step.share("new"), 4), round(end - (early[-1] if n == 0 and early else start), 1)]
        out[f"the step of {share}%: the visitors with a new pod, and its seconds"] = (
            value, f"{low:.0%} to {high:.0%}, at least {WAIT}", value != "none" and low <= value[0] <= high and value[1] >= WAIT)
    numbers, number = sorted({v.image for v in visits if v.version == "new"}), part.numbers[digest]
    out["the number baked into the image that answered from the new pods"] = (numbers, [number], numbers == [number])
    digests = [short(p["digest"]) for p in after]
    out["the digests of the pods at the end"] = (digests, [short(digest)] * PODS, digests == [short(digest)] * PODS)
    left = len(old & {p["id"] for p in after})
    out["pods from before that are left"] = (left, 0, not left)
    added = [r for r in part.revisions() if r not in known]
    out["new revisions in the history, with their digests"] = (
        [[r, [short(d) for d in ds]] for r, ds in added], f"one, with {short(digest)}",
        len(added) == 1 and added[0][1] == [digest])
    note("-", part.app, f"failed requests of {len(visits)} from `{shlex.join(words)}` on", len(visits.failed()))
    return out


def judge(criterion, part, measured):
    for what, (value, wanted, ok) in measured.items():
        expect(criterion, part.app, what, value, wanted, ok)


def same_again(part, criterion, when):
    """The same declaration again starts nothing. Returns what the command line said."""
    before, sent = part.everything(), time.time()
    answer = part.declare()
    time.sleep(HOLD)
    started, after = part.started(sent), part.everything()
    expect(criterion, part.app, f"the same declaration {when}: its exit code, and the pods started within {HOLD} s",
           [answer.returncode, len(started)], [0, 0], answer.returncode == 0 and not started)
    other = [k for k in before if before[k] != after[k]]
    expect(criterion, part.app, f"the same declaration {when}: what else it changed", other or 0, 0, not other)
    return answer.stdout


# ── the parts ──


def latest():
    with Part("latest", visitors=True) as part:
        one, two = part.latest["digest"], part.push(2)["digest"]
        expect("-", "latest", "the push gave latest another digest", [short(one), short(two)], "two", one != two)

        said = same_again(part, "1", "after a push")
        named = re.search(r"nca (app redeploy \S+)", said)
        expect("1", "latest", "the command that the command line names", named and named[0], "nca app redeploy latest",
               named and named[0] == "nca app redeploy latest")
        images = {v.image for v in part.load.visits().between(time.time() - HOLD)}
        expect("1", "latest", "the images that answered in that time", sorted(map(str, images)), [part.numbers[one]],
               images == {part.numbers[one]})

        say("  the negative control: restart instead of the command")
        control = ship(part, two, "app", "restart", "latest")
        for what, (value, wanted, ok) in control.items():
            note("control", "latest", f"{'holds' if ok else 'fails'}: {what} (wanted {wanted})", value)
        digests, left = (control[k] for k in ("the digests of the pods at the end", "pods from before that are left"))
        expect("control", "latest", "a restart after the push: the pods from before that are left, and the digests, so the "
               "measurement of (2) fails", [left[0], digests[0]], [0, [short(one)] * PODS],
               left[2] and not digests[2] and digests[0] == [short(one)] * PODS)

        words = shlex.split(named[1]) if named else ["app", "redeploy", "latest"]  # word for word what it said
        judge("2", part, ship(part, two, *words))
        same_again(part, "2", "after the command")
        judge("3", part, ship(part, two, *words))


def again():
    with Part("again", visitors=True) as part:
        two, old, cursor = part.push(2)["digest"], {p["id"] for p in part.pods()}, newest_event()
        deployment = deployment_of(part.nca("app", "redeploy", "again"))
        part.at(50, 60 + WAIT + 20)
        time.sleep(3)
        broke = cluster.tell([c for c in cluster.containers("again") if c["id"] not in old], FAIL=500)
        ended = cluster.ended(deployment, 60) or {}
        moves = part.moves(cursor)
        expect("4", "again", "the rollout failed by itself in its second step", [ended.get("state"), [m[1:] for m in moves]],
               "failed, from 50 by failure", ended.get("state") == "failed" and [(m[1], m[3]) for m in moves] == [
                   (10, "time"), (50, "failure")])
        note("4", "again", "how long after its pods broke (s), and why", [round(moves[-1][0] - broke, 1), ended.get("message")])
        time.sleep(5)
        note("4", "again", "what the command line says to the same declaration then",
             same_again(part, "4", "after the failure").strip()[-300:])

        sent = time.time()
        judge("4", part, ship(part, two, "app", "redeploy", "again"))
        shares = []
        for at, r, _ in part.watch.rows:
            if at > sent and r and r["share"] not in shares[-1:]:
                shares.append(r["share"])
        expect("4", "again", "the shares in the status after the command", shares, [10, 50, 100], shares == [10, 50, 100])


def other():
    cluster.call("PUT", "/v3/secrets/word", {"value": "xyzzy"})
    cluster.ended(cluster.deploy("friend", image="1", scale=1))
    rich = {
        "host": None, "routes": [Route("other.test", https=False), Route("also.test", path="/deep", https=False)],
        "env": {"COLOR": "blue", "WORD": Secret("word")}, "files": {"/etc/check.txt": "one\ntwo\n"},
        "labels": {"account": "acme", "environment": "prod"}, "connects_to": ["friend"], "max_cpu": 0.5,
        "volumes": {"/scratch": Volume("scratch", size="16Mi")}, "max_runtime": "1d", "command": ["python3", "-u", "/app.py"],
        "rollout": Rollout(STEPS, wait=f"{WAIT}s", keep=f"{KEEP}s", user_header="X-User")}
    with Part("other", **rich) as part:
        image, before, old = part.push(2, "v2"), part.get(), {p["id"] for p in part.pods()}
        answer = part.nca("app", "redeploy", "other", "--image", image["ref"])
        soon = part.get()
        expect("5", "other", "the command with another image: exit code", answer.returncode, 0, answer.returncode == 0)
        part.at(10)
        part.nca("app", "promote", "other", "--to", "100")
        alone = part.alone(image["digest"], old)
        expect("5", "other", "at the end only new pods of the other image", alone, True, alone)
        for when, now in (("as soon as the command returned", soon), ("at the end", part.get())):
            differ = {k: [before.get(k), now.get(k)] for k in sorted({*before, *now}) if before.get(k) != now.get(k)}
            version = differ.pop("version", None)
            wanted = {"image": [part.latest["ref"], image["ref"]]}
            expect("5", "other", f"what differs in the {len(before) - 1} fields of the declaration {when}", differ, wanted,
                   differ == wanted)
            note("5", "other", f"`version`, the revision that a read adds to them, {when}", version)
        part.commands.append({"what": "the declaration before", "said": before})
    cluster.call("DELETE", "/v3/apps/friend")


def private():
    user, password = cluster.login()
    cluster.call("PUT", "/v3/secrets/registry", {"value": password})
    login = Login(username=user, password=Secret("registry"))
    with Part("private", private=True, image=lambda ref: PrivateImage(ref, credentials=login)) as part:
        nobody = cluster.on("m1", "docker", "pull", "-q", part.latest["ref"])
        expect("6", "private", "a pull from the registry without a login", [nobody.returncode, nobody.stderr.strip()[-120:]],
               "refused", nobody.returncode != 0)
        credentials = part.get()["image"]["credentials"]
        for number, tag, what in ((2, "latest", "a push to latest"), (3, "v3", "another tag of the same registry")):
            pushed, old = part.push(number, tag), {p["id"] for p in part.pods()}
            answer = part.nca("app", "redeploy", "private", *(["--image", pushed["ref"]] if tag != "latest" else []))
            expect("6", "private", f"{what}, without credentials in the command: exit code", answer.returncode, 0,
                   answer.returncode == 0)
            part.at(10)
            part.nca("app", "promote", "private", "--to", "100")
            alone = part.alone(pushed["digest"], old)
            expect("6", "private", f"{what}: at the end only new pods of its digest", alone, True, alone)
            now = part.get()["image"]
            expect("6", "private", f"{what}: the declared image is that one, with the credentials from before",
                   [now["ref"] == pushed["ref"], now["credentials"] == credentials], [True, True],
                   now == {"ref": pushed["ref"], "credentials": credentials})
        until("the rollout is over", 60, lambda: not part.status(), 0.5)
        time.sleep(3)

        elsewhere = cluster.image("1")  # a registry open to everybody, and every machine has the image already
        before, sent = part.everything(), time.time()
        answer = part.nca("app", "redeploy", "private", "--image", elsewhere)
        api = cluster.call("POST", "/v3/apps/private:redeploy", {"image": elsewhere})
        time.sleep(HOLD / 2)
        after, started = part.everything(), part.started(sent)
        part.commands.append({"what": "the same over the API", "status": api["status"], "said": api["body"][:500]})
        expect("6", "private", "another registry: the exit code, and the answer of the API", [answer.returncode, api["status"],
               error_of(api)], "not 0, and 4xx", answer.returncode != 0 and 400 <= api["status"] < 500)
        note("6", "private", "what the command line says", answer.stderr.strip()[:400])
        changed = [k for k in before if before[k] != after[k]]
        expect("6", "private", "another registry: the pods started, and what changed", [len(started), changed or 0], [0, 0],
               not started and not changed)


def keys():
    def key(name, *words):
        made = cluster.on("m1", "nca", "token", "create", *words)  # alone on stdout, and it stays in the check's folder
        if made.returncode:
            raise RuntimeError(f"no {name}: {made.stderr[-300:]}")
        file = cluster.work / name.replace(" ", "-")
        file.touch(0o600)
        file.write_text(made.stdout)
        return name, Direct(file, [cluster.ip(m) for m in cluster.machines])

    def ask(who, part, action, body=None):
        body = body or {}
        answer = who[1].request("POST", f"/v3/apps/{part.app}:{action}", body, {"Idempotency-Key": str(uuid.uuid4())})
        part.commands.append({"what": f"{who[0]}: {action} {json.dumps(body)}", "at": round(time.time() - part.began, 2),
                              "status": answer["status"], "said": answer["body"][:300]})
        say(f"  {who[0]}, {part.app}: {action} {json.dumps(body)[:60]}: {answer['status']} {error_of(answer) or ''}")
        return [answer["status"], error_of(answer)]

    def forbidden(when, *actions):
        """The deploy key on the other app and the read key on both. None of them changes anything."""
        before = [p.everything() for p in (mine, theirs)]
        for who, part in ((deploy_key, theirs), (read_key, mine), (read_key, theirs)):
            for action, body in actions:
                got = ask(who, part, action, body)
                expect("7", part.app, f"the {who[0]}, {when}: {action} {json.dumps(body)[:40]}", got, [403, "forbidden"],
                       got == [403, "forbidden"])
        changed = [f"{p.app}: {k}" for p, b in zip((mine, theirs), before) for k, v in p.everything().items() if b[k] != v]
        expect("7", "both", f"what the refused calls changed, {when}", changed or 0, 0, not changed)

    with Part("mine") as mine, Part("theirs") as theirs:
        deploy_key = key("deploy key", "--scope", "deploy", "--workload", "app/mine")
        read_key, admin_key = key("read key", "--scope", "read"), ("admin key", cluster.api)
        two, _, three = mine.push(2), theirs.push(2), theirs.push(3, "v3")
        declared, old = mine.get(), {p["id"] for p in mine.pods()}
        forbidden("before a rollout", ("redeploy", {}), ("redeploy", {"image": three["ref"]}))

        got = ask(deploy_key, mine, "redeploy")
        expect("7", "mine", "the deploy key redeploys its app", got, [200, None], got == [200, None])
        ask(admin_key, theirs, "redeploy")  # so that a move and a way back would be possible there
        mine.at(10), theirs.at(10)
        started = [short(p["digest"]) for p in mine.pods() if p["id"] not in old]
        expect("7", "mine", "the pods that it started", started, [short(two["digest"])] * 2,
               started == [short(two["digest"])] * 2)
        forbidden("at 10%", ("promote", {}), ("promote", {"to": 50}), ("rollback", {}))

        cursor = newest_event()
        got = ask(deploy_key, mine, "promote")
        share = until("50%", 5, lambda: mine.status().get("share") == 50)
        moves = [m[1:] for m in mine.moves(cursor)]
        expect("7", "mine", "the deploy key moves its app", [*got, moves], [200, None, [(10, 50, "promote")]],
               got == [200, None] and share and moves == [(10, 50, "promote")])
        got = ask(deploy_key, mine, "rollback")
        back = bool(until("only pods of version 1", 60, lambda: {p["digest"] for p in mine.pods()} == {
            mine.latest["digest"]} and not mine.status(), 1))
        expect("7", "mine", "the deploy key rolls its app back: at the end only pods of the first digest", [*got, back],
               [200, None, True], got == [200, None] and back)
        note("7", "mine", "the changes of the share", [m[1:] for m in mine.moves(cursor)])
        now = mine.get()
        differ = [k for k in declared if k != "version" and declared[k] != now.get(k)]
        expect("7", "mine", "the fields of the declaration that differ from the first one then", differ or 0, 0, not differ)

        # What refused the others was the key and not the state of the app.
        for action, body in (("promote", {"to": 50}), ("rollback", {}), ("redeploy", {})):
            got = ask(admin_key, theirs, action, body)
            expect("7", "theirs", f"an admin key after that: {action}", got, [200, None], got == [200, None])
            time.sleep(1)


def once():
    with Part("once") as part:
        part.push(2)
        known, cursor, sent = len(part.revisions()), newest_event(), time.time()
        generation = max(p["generation"] for p in part.pods())
        same, barrier, answers = {"Idempotency-Key": str(uuid.uuid4())}, threading.Barrier(2), []

        def ask(machine, when, headers=same):
            answer = cluster.call("POST", "/v3/apps/once:redeploy", {}, headers=headers, endpoint=cluster.ip(machine))
            answers.append({"what": f"redeploy on {machine} {when}", "at": round(time.time() - part.began, 2),
                            "status": answer["status"], "deployment": (answer["json"] or {}).get("id"),
                            "said": answer["body"][:300]})
            say(f"  {answers[-1]['what']}: {answer['status']} {answers[-1]['deployment']}")

        def at_once(machine):
            barrier.wait()
            ask(machine, "at the same moment")

        threads = [threading.Thread(target=at_once, args=(m,)) for m in ("m1", "m2")]
        [t.start() for t in threads], [t.join() for t in threads]
        part.at(10)
        ask("m3", "in the first step")
        part.at(50, 60 + WAIT + 20)
        ask("m1", "in the second step")
        cluster.ended({"id": answers[0]["deployment"]}, 60 + WAIT)
        ask("m2", "when it had ended")
        until("the version before is gone", KEEP + 60, lambda: not part.status() and len(part.pods()) == PODS, 1)
        time.sleep(HOLD / 2)
        got = sorted({(a["status"], a["deployment"]) for a in answers}, key=str)
        expect("8", "once", f"the different answers to {len(answers)} calls with one key", got, "one, 200",
               len(got) == 1 and got[0][0] == 200 and got[0][1])

        def counted():
            return {"revisions": len(part.revisions()) - known,
                    "app.updated": sum(e["type"] == "app.updated" for e in part.events(cursor)),
                    "generations": max(p["generation"] for p in part.pods()) - generation,
                    "pods started": len(part.started(sent)), "changes of the share": [m[1:] for m in part.moves(cursor)]}

        count = counted()
        wanted = {"revisions": 1, "app.updated": 1, "generations": 1, "pods started": PODS,
                  "changes of the share": [(10, 50, "time"), (50, 100, "time")]}
        expect("8", "once", "what they did together", count, wanted, count == wanted)
        ask("m1", "with another key", {})
        part.at(10)
        count = {k: v for k, v in counted().items() if k in ("revisions", "app.updated", "generations")}
        expect("8", "once", "the same count after a call with another key", count, "2 of each", set(count.values()) == {2})
        part.commands += answers


PARTS = {f.__name__: f for f in (latest, again, other, private, keys, once)}

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary")
parser.add_argument("out", type=Path)
parser.add_argument("--only", nargs="+", choices=PARTS, default=list(PARTS))
parser.add_argument("--try", action="store_true", dest="short")
parser.add_argument("--name", default="v009", help="of the cluster")
options = parser.parse_args()
# The record sets the 20 s. HOLD is how long nothing may start, KEEP how long the version before stays.
WAIT, HOLD, KEEP = (10, 10, 5) if options.short else (20, 30, 10)


def main():
    global cluster, kept
    with Cluster(options.name, options.binary, options.out) as cluster:
        kept = options.out / "evidence"
        kept.mkdir()
        (kept / "version.txt").write_text((options.out / "version.txt").read_text())
        for name in options.only:
            try:
                PARTS[name]()
            except Exception as error:  # its first version did not start, or its end could not be read
                traceback.print_exception(error)
                expect("-", name, "the part ran", repr(error)[:300], "no error", False)
            (kept / "result.json").write_text(json.dumps(results, indent=1) + "\n")


if options.short:
    main()
else:
    with timed():
        main()
bad = [r for r in results if not r["ok"]]
say(f"{len(results) - len(bad)} of {len(results)} as wanted")
for r in bad:
    say(f"BAD ({r['criterion']}) {r['part']}: {r['what']}: {r['value']} (wanted {r['wanted']})")
sys.exit(bool(bad))
