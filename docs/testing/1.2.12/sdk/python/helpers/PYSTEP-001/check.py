"""PYSTEP-001: a rollout is declared, followed and moved from Python. run.sh installs the two SDKs and starts this.

    run.sh NCA NCA_1.2.11 OUT                      the whole record, 7 minutes and the wait
    run.sh NCA NCA_1.2.11 OUT --only same follow   some of its parts

  forms     (1) the four forms and back, (2) no key without a rollout, and the negative control: the SDK of 1.2.11
  old       (2) an app without a rollout on a cluster of 1.2.11
  follow    (4) wait_ready for the first step, for 50% and for everybody, and for three rollouts that fail. (5) rollback
            after a failure and when nothing is kept
  move      (5) promote, rollback and redeploy, and each field of the status
  same      (1) the four forms through a cluster, (3) what the SDK and the cluster refuse, and where
  unknown   (6) a state from the future, and what a lost answer to promote does
  readme    (7) the two blocks of the README's section about rollouts

`forms` asks no cluster, `old` has one of 1.2.11 and the others share one of the release build, each of one machine.
`follow` and `move` measure times: they wait for ~/nca1212.lock and a quiet laptop, and hold it for about 6 minutes.
What the SDK says is held against somebody else: the API without the SDK (harness.py), the visitors (load.py), the log
of the app and the registry. OUT/evidence is what the evidence keeps. Exit 0: every number is as the record wants it.
"""
import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import nabedra_container_apps as nca  # the installed one, before harness.py puts the source on the path
from nabedra_container_apps import App, ConflictError, DeploymentError, Rollout, Route, ValidationError, Volume

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[6]
sys.path[:0] = [str(ROOT / "docs/testing/1.2.12/daemon/helpers/shared"), str(ROOT / "sdk/python/tests")]
from harness import Cluster, say, timed, until  # noqa: E402

RATE, VISITORS, PODS, WAIT = 400, 2000, 2, 30
ROUND = VISITORS / RATE  # seconds in which every visitor asks once
NEAR = {10: (.07, .13), 20: (.16, .24), 50: (.45, .55)}  # of 2,000 visitors: chance alone stays four deviations inside
results = []


def expect(criterion, part, what, value, wanted, ok):
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({criterion}) {what}: {value} (wanted {wanted})")
    return ok


def note(criterion, part, what, value):
    """Something the record sets no limit for."""
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({criterion}) {what}: {value}")


def equal(criterion, part, what, value, wanted):
    return expect(criterion, part, what, value, wanted, value == wanted)


def raised(call, kind=Exception):
    """The error that a call raises, else None."""
    try:
        call()
    except kind as error:
        return error
    return None


def told(error):
    return f"{type(error).__name__}: {error}" if error else "no error"


def short(digest):
    return (digest or "-").rpartition("sha256:")[2][:12]


def client():
    """A new client of the cluster, as a program of its owner has it."""
    return nca.Cluster(f"https://{cluster.ip('m1')}:7400", api_key=(cluster.work / "api_key").read_text().strip())


def web(app, image, **more):
    """The app of the check, declared as a user of the SDK does it."""
    return App(app, **{"image": image, "port": 8080, "health": "/health", "scale": PODS, "reserved_cpu": 0.05, "max_cpu": 1,
                       "reserved_memory": "64Mi", "max_memory": "128Mi", "stop_timeout": "5s",
                       "routes": [Route(f"{app}.test", https=False)], **more})


def moves(app, after):
    """[(when, from, to, by)] of each change of the share, from the cluster's events."""
    return [(e["timestamp"] / 1000, e["data"].get("from"), e["data"].get("to"), e["data"].get("by"))
            for e in cluster.events(after, kind="app.rollout", app=app)]


def newest_event():
    return max((e["cursor"] for e in cluster.events()), default=0)


def gone(app):
    cluster.call("DELETE", f"/v3/apps/{app}")
    until(f"{app} is gone", 60, lambda: not cluster.containers(app), 1)


@contextlib.contextmanager
def quiet():
    """Alone among the timed checks of this laptop."""
    if options.now:
        yield
        return
    with open(Path.home() / "nca1212.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with timed():
            say(f"the laptop is quiet, its load is {os.getloadavg()[0]:.1f}")
            yield
            note("-", "-", "the laptop's load after the timed parts", round(os.getloadavg()[0], 1))


class Watch(threading.Thread):
    """The status of an app four times a second, through the SDK and without it."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.rows, self.errors, self.open, self.sdk = app, [], [], True, client()
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                raw = cluster.status(self.app)
                self.rows.append((at, raw, self.sdk.apps.status(self.app)))
            except Exception as error:
                self.errors.append(told(error))
            time.sleep(max(0, at + 0.25 - time.time()))

    def end(self):
        self.open = False
        self.join(20)
        self.sdk.close()
        lines, before = ["second\tstate\tshare\tnext\tnew_ready\told_ready\tapp\tmessage"], None
        for at, _, status in self.rows:
            r = status.rollout
            row = [*((r.state, r.share, r.next, f"{r.new.ready_pods}/{r.new.pods}", f"{r.old.ready_pods}/{r.old.pods}")
                     if r else "-----"), status.state, status.message or "-"]
            if row != before:
                lines.append("\t".join([f"{at - self.rows[0][0]:.1f}", *map(str, row)]))
            before = row
        (kept / f"{self.app}-status.tsv").write_text("\n".join(lines) + "\n")


@contextlib.contextmanager
def visited(app):
    """Visitors and a reader of the status for as long as a part asks. A part must not lose a request."""
    load = cluster.visitors(f"{app}.test", name=app, get=RATE, visitors=VISITORS, to=f"m1={cluster.ip('m1')}")
    watch, began = Watch(app), time.time()
    time.sleep(ROUND)
    try:
        yield load, watch
    finally:
        watch.end()
        visits = load.stop()
        (kept / f"{app}-visitors.tsv").write_text(visits.table(began, 1) + "\n")
        note("-", app, "visitors: requests, failed, a second, how late the latest 1% of them began (s)",
             [len(visits), len(visits.failed()), load.sum["rate"], load.sum["late_p99"]])
        equal("-", app, "errors of the SDK while it read the status", watch.errors[:3], [])


# ── the parts ──


def forms():
    def run(version):
        done = subprocess.run([options.out / f"sdk-{version}/bin/python", HERE / "forms.py"], capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(done.stderr[-500:])
        (kept / f"forms-{version}.jsonl").write_text(done.stdout.replace(str(options.out), "OUT"))
        return [json.loads(line) for line in done.stdout.splitlines()]

    new, old = run("1.2.12"), run("1.2.11")
    for row in new[1:]:
        expect("2" if "without" in row["what"] else "1", "forms", row["what"].removeprefix("rollout: "),
               row["value"] if "without" not in row["what"] else sorted(row["value"]), "as the plan has it", row["ok"])
    equal("control", "forms", "the versions that spoke", [new[0]["value"][0], old[0]["value"][0]], ["1.2.12", "1.2.11"])
    said = {row["what"]: row for row in old}
    equal("2", "forms", "the dictionary of an app without a rollout, held against the one of the SDK of 1.2.11",
          said["an app without a rollout"]["value"] == new[1]["value"], True)
    field = {w: r for w, r in said.items() if w.startswith("rollout: ")}
    expect("control", "forms", "the same lines with the SDK of 1.2.11: how many of those with a rollout it refuses",
           [sum(not r["ok"] for r in field.values()), len(field)], "all", not any(r["ok"] for r in field.values()))
    refused = {r["value"] for w, r in field.items() if w.startswith("rollout: the wire format")}
    expect("control", "forms", "what it says to the field", sorted(refused), "ValidationError at rollout",
           all(v.startswith("ValidationError at rollout:") for v in refused))
    note("control", "forms", "and to `Rollout`", sorted({r["value"] for w, r in field.items() if "wire format" not in w}))


def same():
    sdk, image = client(), cluster.image("1")
    # (1) The four forms, through the state of a cluster and back.
    texts = ['Rollout([5, 20, 50], wait="10m")', 'Rollout.canary(10, wait="10m")', "Rollout.blue_green()",
             "Rollout([5, 20, 50], wait=None)"]
    apps = [web(f"form{n}", image, scale=1, rollout=eval(text)) for n, text in enumerate(texts)]
    sdk.deploy(*apps).wait_ready()
    for text, app in zip(texts, apps):
        back = sdk.apps.get(app.id)
        expect("1", "same", f"{text}, deployed and read from the cluster", back.rollout, "the same declaration",
               back == app and back.to_dict() == app.to_dict())
        gone(app.id)

    # (3) Each refusal, of a declaration that is good but for this.
    good = web("wrong", image, rollout=Rollout([5, 20, 50])).to_dict()

    def but(**rollout):
        return {**good, "rollout": {**good["rollout"], **rollout}}

    day, python = 86_400_000, dict(id="wrong", image=image, routes=["wrong.test"])
    wrong = [  # what, on the wire, in Python
        ("no steps", but(steps=[]), lambda: Rollout([])),
        ("21 steps", but(steps=list(range(21))), lambda: Rollout(range(21))),
        ("a step of 100", but(steps=[5, 100]), lambda: Rollout([5, 100])),
        ("a step of -1", but(steps=[-1, 5]), lambda: Rollout([-1, 5])),
        ("a step of 5.5", but(steps=[5.5, 20]), lambda: Rollout([5.5, 20])),
        ("a step of True", but(steps=[True, 20]), lambda: Rollout([True, 20])),
        ("a step like the one before", but(steps=[5, 20, 20]), lambda: Rollout([5, 20, 20])),
        ("a step below the one before", but(steps=[5, 20, 10]), lambda: Rollout([5, 20, 10])),
        ("a wait of 9 s", but(wait=9_000), lambda: Rollout([5], wait="9s")),
        ("a wait of 31 days", but(wait=31 * day), lambda: Rollout([5], wait="31d")),
        ("a keep of 8 days", but(keep=8 * day), lambda: Rollout([5], keep="8d")),
        ("a user header with a space", but(user_header="X User"), lambda: Rollout([5], user_header="X User")),
        ("the user header Cookie", but(user_header="Cookie"), lambda: Rollout([5], user_header="Cookie")),
        ("a rollout without a route", {**good, "routes": []},
         lambda: App(**{**python, "routes": []}, rollout=Rollout([5]))),
        ("a rollout with a local volume", {**good, "volumes": {"/data": Volume("data", type="local", size="1Gi").to_dict()}},
         lambda: App(**python, rollout=Rollout([5]), volumes={"/data": Volume("data", type="local", size="1Gi")})),
    ]
    table, revision = ["refused\tpath in the cluster\tpath in the SDK\tthe cluster says\tthe SDK says"], sdk.status().revision
    for what, spec, build in wrong:
        batch = {"resources": [{"kind": "app", "spec": spec}]}
        answer = cluster.call("POST", "/v3/deploy", batch)  # without the SDK, which would not send it
        error = (answer["json"] or {}).get("error") or {}
        single, batched, own = (raised(call, ValidationError) for call in (
            lambda: App.from_dict(spec), lambda: nca.Cluster.resources_from_dict(batch), build))
        paths = [error.get("path"), getattr(batched, "path", None), getattr(single, "path", None), getattr(own, "path", None)]
        whole, bare = paths[0] or "", (paths[0] or "").removeprefix("resources[0].")
        expect("3", "same", f"{what}: the status, and the path from the cluster, from the SDK for the same document, for "
               "the app alone and for what a person writes", [answer["status"], *paths], "refused, one path",
               400 <= answer["status"] < 500 and error.get("code") == "invalid" and bare and paths[1] == whole
               and paths[2] == bare and paths[3] in (bare, bare.removeprefix("rollout.")))
        table.append("\t".join([what, *map(str, paths[:2]), str(error.get("message")), str(single)]))
    (kept / "refused.tsv").write_text("\n".join(table) + "\n")
    equal("3", "same", "what the refused deploys left behind: the app, and new revisions",
          [cluster.call("GET", "/v3/apps/wrong")["status"], sdk.status().revision - revision], [404, 0])

    # The nearest that is allowed, so that it was the rule that refused and not the document.
    fine = {"1 step of 0": but(steps=[0]), "20 steps up to 99": but(steps=[*range(19), 99]), "a wait of 10 s": but(wait=10_000),
            "a wait of 30 days": but(wait=30 * day), "no wait": but(wait=None), "a keep of 0": but(keep=0),
            "a keep of 7 days": but(keep=7 * day), "the user header X-User-Id": but(user_header="X-User-Id"),
            "an ephemeral volume": {**good, "volumes": {"/tmp/x": Volume("x", size="16Mi").to_dict()}}}
    for what, spec in fine.items():
        answer = cluster.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}], "dry_run": True})
        error = raised(lambda: App.from_dict(spec))
        expect("3", "same", f"allowed, {what}: the cluster and the SDK", [answer["status"], told(error)], [200, "no error"],
               answer["status"] == 200 and not error)
    sdk.close()


def follow():
    sdk, rollout = client(), Rollout([10, 50], wait=f"{WAIT}s", keep="15s")
    one, two = cluster.image("1"), cluster.image("2")
    first = sdk.deploy(web("follow", one, rollout=rollout)).wait_ready()
    equal("4", "follow", "the first deploy: no version before, so no steps", [first.state, first.apps[0].rollout], ["ready", None])

    def waits(deployment, **several):
        """What each of these wait_ready does, at the same time: {name: (when, status or DeploymentError)}."""
        out = {}

        def wait(name, arguments):
            try:
                value = deployment.wait_ready(**arguments)
            except Exception as error:
                value = error
            out[name] = (time.time(), value)

        threads = {name: threading.Thread(target=wait, args=(name, a), daemon=True) for name, a in several.items()}
        [t.start() for t in threads.values()]
        return out, threads

    def ready(image, since):
        """When the first pod of a version said that it is ready."""
        found = until("the first new pod is ready", 60, lambda: [
            x["t"] for x in cluster.pods_log.find(e="ready", version=image) if x["t"] > since], 0.1)
        return found[0] if found else None

    with visited("follow") as (load, _):
        cursor, sent = newest_event(), time.time()
        deployment = sdk.deploy(web("follow", two, rollout=rollout, env={"VERSION": "2"}))
        out, threads = waits(deployment, first={}, half={"timeout": "4m", "share": 50}, all={"timeout": "4m", "share": 100})
        pod = ready("2", sent)
        [t.join(240) for t in threads.values()]
        time.sleep(ROUND + 1)
        visits, changes = load.visits(), moves("follow", cursor)
        equal("4", "follow", "the changes of the share", [m[1:] for m in changes], [(10, 50, "time"), (50, 100, "time")])
        note("4", "follow", "seconds after the deploy: the first new pod ready, its first visitor, 50%, everybody",
             [round(t - sent, 1) for t in (pod, visits.first("2").begin, *(m[0] for m in changes))])

        def said(name, low):
            """A wait that has to return, not fail."""
            at, status = out[name]
            if isinstance(status, Exception):
                expect("4", "follow", f"wait_ready for {name}", told(status), "a status", False)
                return None
            seen = status.apps[0].rollout
            had = visits.between(at, at + ROUND).share("2")
            return at, status.state, seen and seen.share, seen and seen.state, had

        if got := said("first", 10):
            at, state, share, now, had = got
            expect("4", "follow", "wait_ready() returned so many seconds after the first new pod was ready", round(at - pod, 1),
                   "10 to 25", 10 <= at - pod <= 25)
            equal("4", "follow", "with a share of, and the states", [share, now, state], [10, "waiting", "rolling_out"])
            expect("4", "follow", "the visitors with the new version then", had, "7% to 13%", NEAR[10][0] <= had <= NEAR[10][1])
        if got := said("half", 50):
            at, state, share, now, had = got
            expect("4", "follow", "wait_ready(share=50) returned so many seconds after 50% was set", round(at - changes[0][0], 1),
                   "10 to 25, as for the first step", 10 <= at - changes[0][0] <= 25)
            expect("4", "follow", "with a share of, and the visitors with the new version then", [share, had], "50, 45% to 55%",
                   share == 50 and NEAR[50][0] <= had <= NEAR[50][1])
        if got := said("all", 100):
            at, state, share, now, had = got
            expect("4", "follow", "wait_ready(share=100) returned so many seconds after everybody was given it",
                   round(at - changes[1][0], 1), "after it, and within 25", 0 <= at - changes[1][0] <= 25)
            equal("4", "follow", "with the state, the share, the visitors with the new version then, and requests to the one "
                  "before", [state, share, had, visits.between(at).versions()["1"]], ["ready", 100, 1.0, 0])

        # Rollouts that fail: while the first step is young, by an exit in it, and in the second step.
        for number, env, where in (("3", {"FAIL": "500"}, 10), ("4", {"EXIT_AFTER": "3"}, 10),
                                   ("5", {"FAIL": "500", "FAIL_AFTER": str(WAIT + 15)}, 50)):
            cursor, sent = newest_event(), time.time()
            deployment = sdk.deploy(web("follow", one, rollout=rollout, env={"VERSION": number, **env}))
            out, threads = waits(deployment, first={}, all={"timeout": "4m", "share": 100})
            [t.join(240) for t in threads.values()]
            ended = cluster.get(f"/v3/deployments/{deployment.id}")
            changes = moves("follow", cursor)
            failed = next((m for m in changes if m[3] == "failure"), None)
            note("4", "follow", f"version {number} {env}: the changes of the share, and what the cluster says",
                 [[m[1:] for m in changes], ended["state"], ended.get("message")])
            equal("4", "follow", f"version {number} failed by itself at", failed and failed[1], where)
            for name in ("first", "all"):
                at, value = out[name]
                what = f"wait_ready({'share=100' if name == 'all' else ''}) for version {number}"
                if name == "first" and where != 10:
                    good = not isinstance(value, Exception) and value.apps[0].rollout.share == 10
                    expect("4", "follow", what, told(value) if isinstance(value, Exception) else "returned at 10%",
                           "returned at 10%: it failed later", good)
                    continue
                expect("4", "follow", f"{what} raised", told(value), "DeploymentError with the reason of the cluster",
                       isinstance(value, DeploymentError) and value.state == "failed" and value.deployment_id == deployment.id
                       and ended.get("message") and ended["message"] in str(value) and value.targets[0].id == "follow")
                if failed:
                    note("4", "follow", f"{what}: seconds from the failure to the error", round(at - failed[0], 2))
            time.sleep(2)

        # (5) rollback without a revision where no step is in progress: version 5 has just failed, and after that the
        # version before 2 has no pod any more.
        for when, app in (("after a failure", web("follow", two, rollout=rollout, env={"VERSION": "2"})),
                          ("when the version before is gone", web("follow", one, rollout=rollout))):
            cursor, had = newest_event(), sorted({c["version"] for c in cluster.containers("follow")})
            sent = time.time()
            state = sdk.apps.rollback("follow").wait_ready()
            took, version = round(time.time() - sent, 1), (app.env or {}).get("VERSION", "1")
            time.sleep(1)
            visits = load.visits().between(time.time() - 1)
            equal("5", "follow", f"rollback {when}: its end, the steps on the way, who answers then, and the declaration",
                  [state.state, [m[1:] for m in moves("follow", cursor)], sorted(visits.versions()),
                   sdk.apps.get("follow") == app], ["ready", [], [version], True])
            note("5", "follow", f"rollback {when}: the versions that had pods before it, and the seconds until it was ready",
                 [had, took])
    sdk.close()
    gone("follow")


FIELDS = {  # of the plan's table, with the type that each one has in Python
    "rollout": {"state": str, "share": int, "next": (int, None), "next_at": (datetime, None), "new": nca.RolloutVersion,
                "old": nca.RolloutVersion, "preview": str, "kept_until": (datetime, None)},
    "version": {"revision": int, "images": list, "pods": int, "ready_pods": int, "requests": int, "errors": int},
}


def of_type(value, kinds):
    kinds = kinds if isinstance(kinds, tuple) else (kinds,)
    return any(value is None if k is None else type(value) is k for k in kinds) and (
        not isinstance(value, datetime) or value.tzinfo is not None) and (
        not isinstance(value, list) or bool(value) and all(type(v) is str for v in value))


def typed(rollout):
    """What is wrong with the fields of a RolloutStatus."""
    bad = [f"no RolloutStatus: {rollout!r}"] if type(rollout) is not nca.RolloutStatus else []
    for of, fields, name in ((rollout, FIELDS["rollout"], ""), (getattr(rollout, "new", None), FIELDS["version"], "new."),
                             (getattr(rollout, "old", None), FIELDS["version"], "old.")):
        # The plan says "the link" and names no null. Once everybody has the new version there is nothing to try, and the
        # cluster sends null: read as allowed in `kept` and nowhere else. `move` notes it.
        bad += [f"{name}{f}: {getattr(of, f, 'missing')!r}" for f, kinds in fields.items()
                if not hasattr(of, f) or not of_type(getattr(of, f), kinds)
                and not (f == "preview" and rollout.state == "kept" and of.preview is None)]
        if dataclasses.is_dataclass(of):
            bad += [f"{name}{f.name}: not in the plan" for f in dataclasses.fields(of) if f.name not in fields]
    return bad


def move():
    sdk = client()
    ref = cluster.push("11", "move:latest")
    one = ref["digest"]
    app = web("move", ref["ref"], rollout=Rollout([10, 50], wait=f"{WAIT}s", keep="60s"))
    sdk.deploy(app).wait_ready()

    def share_of(image, since, seconds=ROUND):
        """The part of the visitors that this image answered in the `seconds` after `since`."""
        time.sleep(max(0, since + seconds + 0.2 - time.time()))
        return load.visits().between(since, since + seconds).share(image)

    def at(share, state="waiting", limit=60):
        found = until(f"{state} at {share}%", limit, lambda: next((s for s in [sdk.apps.status("move")] if s.rollout and (
            s.rollout.share, s.rollout.state) == (share, state)), None), 0.1)
        if not found:
            raise RuntimeError(f"not {state} at {share}%: {cluster.status('move')}")
        return found

    def promoted(what, before, share, held, *arguments, **named):
        """One promote: its answer, the share that the visitors have, and the clock."""
        cursor, sent = newest_event(), time.time()
        answer = sdk.apps.promote("move", *arguments, **named)
        equal("5", "move", f"{what}: what is wrong in the fields of its answer, and its share", [typed(answer), answer.share],
              [[], share])
        equal("5", "move", f"{what}: the changes of the share", [m[1:] for m in moves("move", cursor)],
              [(before, share, "promote")])
        # The share is never above the part of the pods that is ready, so it counts from when the status has it in effect.
        now = at(share).rollout
        note("5", "move", f"{what}: seconds until the share was in effect, and the state in the answer",
             [round(time.time() - sent, 1), answer.state])
        had = share_of(numbers["new"], time.time())
        low, high = NEAR.get(share, (1, 1))
        expect("5", "move", f"{what}: the visitors with the new version", had, f"{low:.0%} to {high:.0%}", low <= had <= high)
        if share == 100:
            equal("5", "move", f"{what}: nothing comes after it", [now.next, now.next_at], [None, None])
        else:
            left = now.next_at and round(now.next_at.timestamp() - sent, 1)
            expect("5", "move", f"{what}: the share after it, and in how many seconds from the call", [now.next, left],
                   "nobody's clock runs" if held else f"{WAIT} or a little more: the clock runs again",
                   left is None if held else left is not None and WAIT <= left <= WAIT + 10)
        return answer

    def back(what, before):
        """rollback() without a revision, and how soon nobody has the new version."""
        cursor, sent = newest_event(), time.time()
        answer = sdk.apps.rollback("move")
        returned = time.time()
        expect("5", "move", f"{what}: its answer", [type(answer).__name__, answer.app_id, answer.action], "a Deployment of move",
               type(answer) is nca.Deployment and answer.app_id == "move")
        time.sleep(ROUND + 2)
        last = load.visits().between(sent).last(numbers["new"])
        expect("5", "move", f"{what}: the last request that the new version got, in seconds after the call",
               round(last.begin - sent, 2) if last else "none", "at most 1", not last or last.begin - sent <= 1)
        equal("5", "move", f"{what}: the changes of the share", [m[1:] for m in moves("move", cursor)], [(before, 0, "rollback")])
        state = answer.wait_ready()
        expect("5", "move", f"{what}: it is ready without a step", [state.state, state.apps[0].rollout and
               state.apps[0].rollout.state, round(time.time() - returned, 1)], "ready", state.state == "ready")
        newest = cluster.history("move")[0]
        equal("5", "move", f"{what}: the digest of the newest revision", [short(d) for d in newest["resolved_images"].values()],
              [short(one)])
        until("the rollout is over", 90, lambda: not sdk.apps.status("move").rollout, 0.5)

    def shipped(what, answer, digest, before):
        """A redeploy: its answer, that it goes through the steps, and with which images."""
        expect("5", "move", f"{what}: its answer", [type(answer).__name__, answer.app_id, answer.action], "a Deployment of move",
               type(answer) is nca.Deployment and answer.app_id == "move")
        status = at(10)
        had = share_of(numbers["new"], time.time()) if numbers["new"] != numbers["old"] else "the same image"
        expect("5", "move", f"{what}: the share, the visitors with the new image, and the digests of the new and the old version",
               [status.rollout.share, had, *(short(v.images[0]) for v in (status.rollout.new, status.rollout.old))],
               ["10", "7% to 13%", short(digest), short(before)],
               (isinstance(had, str) or NEAR[10][0] <= had <= NEAR[10][1])
               and [v.images[0].rpartition("@")[2] for v in (status.rollout.new, status.rollout.old)] == [digest, before])
        note("5", "move", f"{what}: the sentence of the status", status.message)
        return status

    with visited("move") as (load, watch):
        for what, call in (("promote", sdk.apps.promote), ("rollback", sdk.apps.rollback)):
            error = raised(lambda: call("move"))
            expect("5", "move", f"{what} with nothing to do", told(error), "ConflictError", type(error) is ConflictError)

        # The newest image behind the tag, and one step after another.
        declared, two = sdk.apps.get("move"), cluster.push("12", "move:latest")["digest"]
        again = sdk.deploy(app)
        equal("5", "move", "the same declaration again after a push", [again.action, len(again.changes)], ["unchanged", 0])
        numbers = {"new": "12", "old": "11"}
        shipped("redeploy", sdk.apps.redeploy("move"), two, one)
        equal("5", "move", "redeploy: the declaration afterwards is the one before", sdk.apps.get("move") == declared, True)
        promoted("promote", 10, 50, False)
        promoted("promote(to=20)", 50, 20, True, to=20)
        time.sleep(WAIT + 5)
        held = sdk.apps.status("move").rollout
        equal("5", "move", f"promote(to=20): the share {WAIT + 5} s later, and its clock", [held.share, held.next_at], [20, None])
        promoted("promote after a share by hand", 20, 50, False)
        back("rollback in a step", 50)
        equal("5", "move", "rollback in a step: the declaration afterwards", sdk.apps.get("move") == app, True)

        # Another image, everybody at once, and back while the version before is kept.
        three = cluster.push("13", "move:v3")
        numbers = {"new": "13", "old": "11"}
        before = sdk.apps.get("move").to_dict()
        shipped("redeploy(image=...)", sdk.apps.redeploy("move", image=three["ref"]), three["digest"], one)
        after = sdk.apps.get("move").to_dict()
        equal("5", "move", "redeploy(image=...): what differs in the declaration",
              {k: [before[k], after[k]] for k in after if before.get(k) != after[k]}, {"image": [ref["ref"], three["ref"]]})
        promoted("promote(to=100)", 10, 100, False, to=100)
        kept_status = at(100, "kept", 30)
        left = kept_status.rollout.kept_until.timestamp() - time.time()
        expect("5", "move", "then the version before is kept: for how many seconds more, and its pods that are ready",
               [round(left), kept_status.rollout.old.ready_pods], f"at most 60, {PODS}",
               0 < left <= 61 and kept_status.rollout.old.ready_pods == PODS)
        error = raised(lambda: sdk.apps.promote("move"))
        expect("5", "move", "promote when everybody has it", told(error), "ConflictError", type(error) is ConflictError)
        back("rollback while it is kept", 100)
        equal("5", "move", "rollback while it is kept: the declaration afterwards", sdk.apps.get("move") == app, True)

        # The image that runs already, once more.
        cluster.push("11", "move:latest")
        numbers = {"new": "11", "old": "11"}
        sent = time.time()
        shipped("redeploy of the image that runs", sdk.apps.redeploy("move"), one, one)
        started = [x["container"] for x in cluster.pods_log.find(by="docker", e="start")
                   if x["alloc"].startswith("move/") and x["t"] > sent]
        equal("5", "move", "redeploy of the image that runs: the containers that Docker started for its first step", len(started), 1)
        sdk.apps.promote("move", to=100)
        at(100, "kept", 40)
        time.sleep(1)

    # (5) Every field, in every state that there was.
    states = {}
    for _, raw, status in watch.rows:
        if status.rollout:
            states.setdefault(status.rollout.state, []).append((raw["rollout"], status.rollout))
    equal("5", "move", "the states that the status had", sorted(states), ["kept", "starting", "waiting"])
    for state, rows in sorted(states.items()):
        bad = sorted({b for _, r in rows for b in typed(r)})
        equal("5", "move", f"{state}: fields of the plan that are missing or of another type, in {len(rows)} answers", bad, [])
        keys = {tuple(sorted(raw)) for raw, _ in rows}
        equal("5", "move", f"{state}: the fields that the cluster sends are those of the plan", sorted(map(list, keys)),
              [sorted(FIELDS["rollout"])])
    note("5", "move", "the link while the version before is kept, for which the plan names no null",
         sorted({str(r.preview)[:24] for _, r in states.get("kept", [])}))
    samples = {state: {"sent by the cluster": rows[len(rows) // 2][0], "read by the SDK": repr(rows[len(rows) // 2][1])}
               for state, rows in states.items()}
    text = re.sub(r"(nca-preview=)[0-9A-Za-z_-]+", r"\1...", json.dumps(samples, indent=1))
    (kept / "status.json").write_text(text + "\n")
    waiting = states["waiting"][-1][1]
    expect("5", "move", "the link to the new version", re.sub(r"=.*", "=...", waiting.preview), "of the route, with a token",
           re.fullmatch(r"http://move\.test/\?nca-preview=[0-9A-Za-z_-]{22,}", waiting.preview))
    messages = sorted({re.sub(r"\d\d:\d\d", "HH:MM", s.message) for _, _, s in watch.rows if s.message})
    note("5", "move", "the sentences of the status", messages)
    global recorded
    recorded = next(raw for _, raw, s in watch.rows if s.rollout and s.rollout.state == "waiting")
    sdk.close()
    gone("move")


def unknown():
    """The answers of the cluster in `move`, from a server that the check scripts, with a state nobody knows yet."""
    from support import Drop, FakeCluster, ok
    status = recorded or {"app_id": "move", "state": "rolling_out", "generation": 2, "revision": 2, "desired_pods": 2,
                          "ready_pods": 2, "running_pods": 2, "pending_pods": 0, "stopped": False, "rollout": {
                              "state": "waiting", "share": 10, "next": 50, "next_at": 1798467600000, "preview": "http://x/",
                              "kept_until": None, **{v: {"revision": 1, "images": ["a@sha256:b"], "pods": 1, "ready_pods": 1,
                                                         "requests": 0, "errors": 0} for v in ("new", "old")}}}
    status = {**status, "rollout": {**status["rollout"], "state": "paused_by_the_moon"}}
    receipt = {"id": "d-1", "kind": "app", "resource_id": status["app_id"], "app_id": status["app_id"], "revision": 2,
               "action": "updated", "changes": []}
    whole = {"deployment_id": "d-1", "revision": 2, "state": "rolling_out", "message": None, "apps": [status]}
    path = f"/v3/apps/{status['app_id']}"
    with FakeCluster() as fake, nca.Cluster(fake.endpoint, api_key=fake.api_key.text) as sdk:
        fake.on("GET", f"{path}/status", ok(status))
        fake.on("POST", f"{path}:promote", Drop(), ok(status["rollout"]))
        fake.on("POST", f"{path}:redeploy", ok(receipt))
        fake.on("GET", "/v3/deployments/d-1", ok(whole))
        deployment = sdk.apps.redeploy(status["app_id"])
        got = [sdk.apps.status(status["app_id"]).rollout.state, sdk.apps.promote(status["app_id"]).state,
               deployment.status().apps[0].rollout.state]
        expect("6", "unknown", "the state from apps.status, promote and Deployment.status", [*got, type(got[0]).__name__],
               "the string that was sent", got == ["paused_by_the_moon"] * 3 and all(type(s) is str for s in got))
        sent = [r for r in fake.requests if r.target.endswith(":promote")]
        keys = {r.headers.get("idempotency-key") for r in sent}
        expect("5", "unknown", "promote when the first answer is lost: the requests, and their idempotency keys",
               [len(sent), len(keys)], "2, one key: a retry never moves two steps", len(sent) == 2 and len(keys) == 1 and None not in keys)
        began = time.monotonic()
        error = raised(lambda: deployment.wait_ready(timeout=20))
        note("6", "unknown", "wait_ready with that state", [told(error), round(time.monotonic() - began, 1)])


def readme():
    text = (ROOT / "sdk/python/README.md").read_text(encoding="utf-8")
    section = text.partition("\n## Release to a few visitors first\n")[2].partition("\n## ")[0]
    blocks = re.findall(r"^```python\n(.*?)^```", section, re.S | re.M)
    equal("7", "readme", "the blocks of Python in the section", len(blocks), 2)
    # web.example.com is nobody's here. So the cluster asks no authority for its certificate.
    cluster.on("m1", "sh", "-c", "echo '127.0.0.1 acme-v02.api.letsencrypt.org' >>/etc/hosts")
    said = []

    def run(which, when):
        """Blocks byte for byte as the README has them, one after another in one Python that has only the SDK."""
        name = " and ".join(map(str, which))
        file = options.out / f"readme-{len(said)}.py"
        file.write_text("\n".join(blocks[n - 1] for n in which), encoding="utf-8")
        environment = {"PATH": os.environ["PATH"], "NCA_ENDPOINT": f"https://{cluster.ip('m1')}:7400",
                       "NCA_API_KEY": (cluster.work / "api_key").read_text().strip()}
        began = time.time()
        done = subprocess.run([sys.executable, "-I", file], capture_output=True, text=True, env=environment, timeout=400)
        out = re.sub(r"(nca-preview=)[0-9A-Za-z_-]+", r"\1...", done.stdout + done.stderr).rstrip()
        said.append(f"── block {name}, {when}: exit {done.returncode} after {time.time() - began:.1f} s\n{out}\n")
        equal("7", "readme", f"block {name}, {when}: its exit code, and what it wrote to stderr", [done.returncode,
              done.stderr[-300:]], [0, ""])
        return out

    with client() as sdk:
        first = run([1], "on a cluster without the app")
        equal("7", "readme", "the first deploy prints a message and no share: there is no version before it", first, "None")
        note("7", "readme", "block 2 when no rollout is in progress", (e := raised(lambda: sdk.apps.promote("web"))) and told(e))
        note("7", "readme", "names that block 2 has from block 1", sorted(
            {"App", "Cluster", "Rollout"} & set(re.findall(r"\w+", blocks[1])) - set(re.findall(r"import (.*)", blocks[1]))))
        # Around it: a new version. The declaration is the same, so only a redeploy starts one.
        cursor = newest_event()
        sdk.apps.redeploy("web")
        # Block 2 has no import: it goes on where block 1 ended, as the section is read.
        second = run([1, 2], "in one session, while a new version is on its way").splitlines()
        expect("7", "readme", "what it prints then", second, "the sentence of the comment, the share, its next time, errors, link",
               len(second) == 3 and re.fullmatch(r"5% of visitors have the new version, 20% at \d\d:\d\d UTC", second[0])
               and re.fullmatch(r"5 20\d\d-\d\d-\d\d \d\d:\d\d:\d\d.*\+00:00 0", second[1])
               and second[2] == "https://web.example.com/?nca-preview=...")
        changes = [m[1:] for m in moves("web", cursor)]
        expect("7", "readme", "the changes of the share that block 2 made", changes,
               "5 to 20 and 100 by promote, back by rollback", changes[:3] == [(5, 20, "promote"), (20, 100, "promote"),
                                                                             (100, 0, "rollback")])
        status = until("its redeploy is at 5%", 60, lambda: next((s for s in [sdk.apps.status("web")] if s.rollout and
                                                                 s.rollout.share == 5 and s.rollout.state == "waiting"), None))
        expect("7", "readme", "the redeploy at its end goes through the steps", status and status.message, "5% of visitors", status)
    (kept / "readme.txt").write_text("\n".join(said))
    gone("web")


def old():
    sdk = client()
    app = web("plain", cluster.image("1"))
    equal("2", "old", "the version of the cluster", cluster.get("/v3/info")["daemon_version"], "1.2.11")
    equal("2", "old", "an app without a rollout: `rollout` in its dictionary", "rollout" in app.to_dict(), False)
    ended = sdk.deploy(app).wait_ready()
    answer = subprocess.run(["curl", "-sS", "-H", "Host: plain.test", f"http://{cluster.ip('m1')}/"], capture_output=True, text=True)
    status = sdk.apps.status("plain")
    equal("2", "old", "deployed by the SDK: its state, its pods that are ready, its status and what a visitor gets",
          [ended.state, status.ready_pods, status.rollout, answer.stdout.split(" ")[0]], ["ready", PODS, None, "version=1"])
    equal("2", "old", "read back it is the same", sdk.apps.get("plain") == app, True)
    ended = sdk.deploy(app.replace(image=cluster.image("2"))).wait_ready()
    equal("2", "old", "and its next version", ended.state, "ready")
    note("2", "old", "what a cluster of 1.2.11 says to an app with a rollout",
         told(raised(lambda: sdk.deploy(app.replace(rollout=Rollout.canary())))))
    note("2", "old", "and to promote and redeploy", [told(raised(lambda: call("plain"))) for call in (
        sdk.apps.promote, sdk.apps.redeploy)])
    sdk.close()


PARTS = {f.__name__: f for f in (forms, old, follow, move, same, unknown, readme)}  # in this order
NEW = [name for name in PARTS if name not in ("forms", "old")]

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary", type=Path)
parser.add_argument("old", type=Path, help="nca 1.2.11")
parser.add_argument("out", type=Path)
parser.add_argument("--only", nargs="+", choices=PARTS, default=list(PARTS))
parser.add_argument("--now", action="store_true", help="a try: does not wait until the laptop is quiet")
options = parser.parse_args()
kept, recorded = options.out / "evidence", None


def go(name):
    say(f"── {name}")
    try:
        PARTS[name]()
    except Exception as error:
        traceback.print_exception(error)
        expect("-", name, "the part ran to its end", told(error)[:400], "no error", False)
    (kept / "result.json").write_text("[\n" + ",\n".join(json.dumps(r, default=str) for r in results) + "\n]\n")


def main():
    global cluster
    kept.mkdir()
    (kept / "sdk.txt").write_text(f"{nca.__version__} from {Path(nca.__file__).relative_to(options.out)}\n")
    if "forms" in options.only:
        go("forms")
    if "old" in options.only:
        with Cluster("vpyold", options.old, options.out / "old", machines=1, voters=1) as cluster:
            (kept / "version-old.txt").write_text((options.out / "old/version.txt").read_text())
            go("old")
    some = [name for name in NEW if name in options.only]
    timed_parts = [name for name in some if name in ("follow", "move")]
    with contextlib.ExitStack() as stack:
        # The cluster comes after the wait for a quiet laptop, so that none stands idle, and stays after the timed parts.
        with quiet() if timed_parts else contextlib.nullcontext():
            if some:
                cluster = stack.enter_context(Cluster("vpy", options.binary, options.out / "new", machines=1, voters=1))
                (kept / "version.txt").write_text((options.out / "new/version.txt").read_text())
            [go(name) for name in timed_parts]
        [go(name) for name in some if name not in timed_parts]


main()
bad = [r for r in results if not r["ok"]]
say(f"{len(results) - len(bad)} of {len(results)} as wanted")
for r in bad:
    say(f"BAD ({r['criterion']}) {r['part']}: {r['what']}: {r['value']} (wanted {r['wanted']})")
sys.exit(bool(bad))
