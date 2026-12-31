"""VUPD-007: an update from 1.2.12 to 1.3.1 with a worker off, an old leader that comes back and versions that never answer.
Start it with `run.sh BUILD mix OUT` of VUPD-006."""
import json
import os
from pathlib import Path
import re
import sys
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VUPD-006"))
from live import (ALL, BUILD, LIVE, OUT, PREFIX, Load, client, containers, daemon, downloads, events, get, invoke,  # noqa: E402
                  machine, now, number, same_tables, source, until)
import before  # noqa: E402
from nabedra_container_apps import App  # noqa: E402

TARGET, SERVED = "1.3.1", "1.3.1"
SIZE = (BUILD / SERVED / "nca-linux-amd64").stat().st_size
OFF, LAST = 4, 5  # the worker that is off, and the one that moves last
FULL = ("tiny", "one", "ballast")
JUDGED = os.environ.get("JUDGE") == "yes"
results = []


def check(point, what, ok, detail=""):
    print(("PASS" if ok else "FAIL") if JUDGED else ("seen" if ok else "NOT seen"), f"({point}) {what}" + (f": {detail}" if detail != "" else ""))
    results.append((point, what, bool(ok)))
    return bool(ok)


def step(point, what, run, *args):
    try:
        return run(*args)
    except Exception as exc:  # noqa: BLE001
        at = [f"{Path(f.filename).name}:{f.lineno}" for f in traceback.extract_tb(exc.__traceback__)[-4:]]
        check(point, what, False, f"{type(exc).__name__} {str(exc)[:900]} at {at}")
        return None


def say(*words):
    print(f"[{now() - began:6.1f} s]", *words)


def boxes(*apps):
    """The containers of these apps, or of all others but the ones that the load deploys."""
    return sorted((b["app"], b["alloc"], b["m"], b["id"], b["started"], b["restarts"], b["state"]) for b in containers()
                  if (b["app"] in apps if apps else not b["app"].startswith("rolling")))


def progress():
    rows = downloads(SERVED)
    ended = {n for n, r in rows.items() if any(x["phase"] == "end" and x["complete"] for x in r)}
    return ended, set(rows) - ended


def hold(k, seconds):
    """The next download, the one after `k` finished ones, takes `seconds`. Returns its machine once it has begun."""
    until(f"{k} downloads", lambda: len(progress()[0]) == k, 300, .1)
    source("rate", SIZE // seconds)
    until(f"download {k + 1}", lambda: progress()[1], 300, .2)
    held, = progress()[1]
    say(f"hold: machine {held} downloads for {seconds} s, updated {sorted(progress()[0])}")
    return held


def released(held, what):
    ok = held in progress()[1]
    check(0, f"{what} was over before machine {held} moved", ok)
    until("the held download", lambda: held not in progress()[1], 400, .1)


# ── the steps ───────────────────────────────────────────────────────────────────────────────────

def set_up(c, nodes):
    ids = {n: i for i, n in nodes.items()}
    invoke("docker", "stop", "-t", "20", f"{PREFIX}-m{OFF}")
    until("the worker is seen as gone", lambda: c.machines.get(ids[OFF]).state != "active", 120)
    say(f"worker {OFF} is off:", c.machines.get(ids[OFF]).state)
    c.machines.label(ids[LAST], {"host": f"m{LAST}"})
    here = dict(requires={"host": f"m{LAST}"}, reserved_cpu=.01, max_cpu=.1, reserved_memory="8Mi", max_memory="64Mi")
    c.quotas.set({"environment": "tiny"}, cpu=2, memory=20 * (64 << 20), pods=20)
    c.deploy(before.page("tiny", scale=20, labels={"environment": "tiny"}, **here)).wait_ready(timeout="180s")
    c.deploy(one("v1")).wait_ready(timeout="60s")
    room = c.machines.get(ids[LAST]).resources
    free = room.allocatable.cpu - room.allocated.cpu
    c.deploy(before.page("ballast", requires={"host": f"m{LAST}"}, reserved_cpu=round(free - .1, 2), max_cpu=round(free - .1, 2))).wait_ready(timeout="60s")
    c.deploy(before.web(), before.front(), before.front("v1", "mute")).wait_ready(timeout="180s")
    return ids


def one(version):
    from nabedra_container_apps import Route
    return before.page("one", version, requires={"host": f"m{LAST}"}, reserved_cpu=.01, max_cpu=.1, reserved_memory="8Mi",
                       max_memory="64Mi", routes=[Route("one.test", https=False)])


def room(c, ids, when):
    r = c.machines.get(ids[LAST]).resources
    say(f"worker {LAST} {when}: allocatable {r.allocatable.cpu} CPU, allocated {r.allocated.cpu}")
    return r.allocatable.cpu - r.allocated.cpu


def refused(updated, older):
    small = dict(image=before.BUSYBOX, command=["sh", "-ec", before.PAGE], env={"VERSION": "v1"}, port=8080)
    for n, kind in ((updated, "updated"), (older, "older")):
        with client(n, "15s") as c:
            for what, call in [
                ("sandbox", lambda: c.sandboxes.create("early", cpu=1, memory="1Gi", disk="2Gi", sleep_after=None, internet=False)),
                ("no maximum", lambda: c.deploy(App("early", max_cpu=None, max_memory=None, **small))),
                ("reserved limit", lambda: c.quotas.set({"early": "x"}, reserved_cpu=1)),
            ]:
                try:
                    call()
                    status, said = 200, "accepted"
                except Exception as exc:  # noqa: BLE001
                    status, said = getattr(exc, "status", None), str(exc)[:300]
                check(4, f"{what} is refused by the {kind} controller {n}", 400 <= (status or 0) < 500
                      and (kind == "older" or re.search(r"1\.3\.\d|update", said)), f"{status} {said}")


def never_answers(c, stage, ingresses, bound=None):
    """A version that never answers, then a good one. With `bound` it must not take over within so many seconds."""
    load = Load("mute")
    for kind, n in ingresses.items():
        load.start(f"{stage}-{kind}", "requests", "--url", f"http://{before.SUBNET}.{10+n}/", "--host", "mute.test", "--rate", "5", "--timeout", "15")
    time.sleep(62 if bound else 25)
    old = {b["id"] for b in containers("mute")}
    at, seen, gone = now(), [], None
    ended = c.deploy(before.front(f"hang-{stage}", "mute"))
    while now() < at + (bound or 40):
        state, left = ended.status().state, len(old & {b["id"] for b in containers("mute") if b["state"] == "running"})
        if (state, left) not in [s[1:] for s in seen[-1:]]:
            seen.append((round(now() - at, 1), state, left))
        gone = gone or (left == 0 and round(now() - at, 1))
        time.sleep(1)
    say(f"stage {stage}: (s after the deploy, its state, old containers that run)", seen)
    good_at = now()
    good = c.deploy(before.front(f"v-{stage}", "mute")).wait_ready(timeout="60s").state
    ready_at = now()
    time.sleep(8)
    whole = True
    for name, (summary, rows) in load.stop().items():
        kind = name.removeprefix(stage + "-")
        phases = {"before": lambda t: t < at, "while it was the newest": lambda t: at <= t < good_at,
                  "until the good one was ready": lambda t: good_at <= t < ready_at, "after": lambda t: t >= ready_at}
        counts = {k: (sum(r["ok"] for r in rows if f(r["mono"])), sum(f(r["mono"]) for r in rows)) for k, f in phases.items()}
        whole &= counts["after"][0] == counts["after"][1] > 10
        say(f"stage {stage}, {kind} ingress {ingresses[kind]}: answered 200 of sent", counts, "slowest ms", summary["max_ms"], summary["failures"])
    check(5, f"stage {stage}: a good version deployed next is ready within 60 s and answers every request", good == "ready" and whole, f"{ready_at - good_at:.0f} s")
    if bound:
        check(5, "when every machine runs 1.3.1 the version does not take over within 60 s and the old pods go on",
              all(s[1] != "ready" and s[2] == len(old) for s in seen))
    else:
        say(f"stage {stage}: the version that never answers", f"has replaced all old pods after {gone} s" if gone else "has not taken over in 40 s")


def old_leader(c, nodes, held):
    lead = lambda n: nodes.get(client(n, "3s").status().leader_id)
    leader = until("a leader", lambda: lead(held), 30)
    check(2, "at the second hold the lead is with 1.3.1", leader != held, f"machine {leader}")
    others = boxes("web", "mute", *FULL)
    for attempt in range(1, 11):
        at = now()
        trial = client(held).deploy(before.front(f"v2-{attempt}"))
        until("the trial", lambda: sum(b["state"] == "running" for b in containers("front")) > 3, 30, .3)
        machine(leader, "systemctl stop nca")

        def other():
            try:
                return (n := lead(held)) and n != leader and n
            except Exception:  # noqa: BLE001
                return None
        after = until("a new leader", other, 60, .2)
        say(f"attempt {attempt}: stopped the leader {leader}, now machine {after} leads, {now() - at:.1f} s after the deploy")
        # At once: a machine whose daemon is away for a minute counts as lost, and its pods start elsewhere.
        machine(leader, "systemctl start nca")
        until("the stopped one is back", lambda: client(leader, "3s").status().id, 60)
        if after == held:
            break
        time.sleep(5)
        leader = after
    check(2, "the controller on 1.2.12 leads again", after == held and held in progress()[1], f"attempt {attempt}")
    state = trial.wait_ready(timeout="120s").state
    check(2, "the deploy that was on trial ends as ready within 120 s", state == "ready" and now() - at <= 120, f"{now() - at:.1f} s")
    with client(held) as old:
        later = now()
        state = old.deploy(before.page("later")).wait_ready(timeout="60s").state
        check(2, "a new deploy sent to the old leader is ready within 60 s", state == "ready", f"{now() - later:.1f} s")
    check(2, "it leads all the time until then", lead(held) == held)
    left = boxes("web", "mute", *FULL)
    changed = [(b[0], b[2], b[3][:12], *b[4:]) for b in sorted(set(others) ^ set(left))]
    check(2, "no container of another app stops or restarts", not changed and len(others) == 29, f"{len(others)} containers {changed or ''}")


def worker_returns(c, nodes, ids):
    others = ALL - {OFF}
    until("the other four", lambda: {nodes[m.machine_id] for m in c.updates.status().machines if m.version == TARGET} >= others, 300)
    time.sleep(5)
    status = c.updates.status()
    ready = c.deploy(before.page("meanwhile")).wait_ready(timeout="60s").state
    say("with the worker off:", status.state, "to", status.target, "|", status.reason, "| machines",
        {nodes[m.machine_id]: (m.version, m.state) for m in status.machines})
    check(6, "with the worker off the others run 1.3.1, the update goes on and a deploy becomes ready",
          status.state == "updating" and status.target == TARGET and ready == "ready")
    source("rate", 8000000)
    at = now()
    invoke("docker", "start", f"{PREFIX}-m{OFF}")
    until("the update is over", lambda: (s := c.updates.status()).state == "idle" and {m.version for m in s.machines} == {TARGET}, 420)
    check(6, "it moves within 5 minutes of its return, and the update is over", now() - at <= 300, f"{now() - at:.0f} s")


def full(c, ids, old):
    time.sleep(60)
    left = room(c, ids, "after the move")
    check(3, "for 60 s no pod or container on the full worker stops, moves or restarts", boxes(*FULL) == old and len(old) == 22, f"{len(old)} containers")
    held = c.quotas.get({"environment": "tiny"}).held
    say("the environment holds", held)
    began_at = now()
    new = c.deploy(one("v2"))
    time.sleep(20)
    status, body, _ = get("one.test")
    message = before.waiting(c, "one")
    say("the small app waits:", new.status().state, "|", message)
    check(3, "its old pod goes on answering and the status names the CPU", left < 0 and (status, body) == (200, "v1") and "cpu" in str(message).lower())
    at = now()
    c.apps.stop("ballast")
    state = new.wait_ready(timeout="60s").state
    check(3, "the new version is ready at most 60 s after the large app has stopped", state == "ready" and get("one.test")[1] == "v2", f"{now() - at:.1f} s")
    say(f"it waited {at - began_at:.0f} s before that")


def compared(when):
    at, differ, count = same_tables()
    check(1, f"every table is the same on the three controllers {when}", at and not differ and count > 40, f"{count} tables at entry {at}, not the same: {differ}")


def controls(c):
    _, differ, _ = same_tables(spoiled=2)
    check("control", "a changed row in the copy of controller 2 is reported", differ == ["quota"], differ)
    old = boxes("web")
    machine(old[0][2], 'docker restart -t 1 "$1" >/dev/null', old[0][3])
    until("it runs again", lambda: len([b for b in boxes("web") if b[6] == "running"]) == 4, 60)
    check("control", "a container that is restarted by hand is reported", boxes("web") != old)


def main():
    with client() as c:
        nodes = {m.id: number(m.address) for m in c.machines.list()}
        kinds = sorted((m.role, m.daemon_version) for m in c.machines.list())
        check(0, "three controllers and two workers on 1.2.12", kinds == [("controller", "1.2.12")] * 3 + [("worker", "1.2.12")] * 2)
        ids = set_up(c, nodes)
        leader = nodes[c.status().leader_id]
        load = Load("deploys")
        load.start("deploy", "deploy", "--endpoint", f"https://{before.SUBNET}.12:7400", "--interval", "5")
        time.sleep(15)
        first = boxes(*FULL)
        check(3, "the worker is full before the update", 0 <= room(c, ids, "before the move") < .2)
        source("publish", BUILD / SERVED)
        say("leader", leader, "| the update starts:", c.updates.start().state)
        held = hold(1, 170)
        updated, = progress()[0]
        check(0, "at the first hold the leader is still on 1.2.12", nodes[c.status().leader_id] == leader and leader not in (updated, held))
        step(4, "what is refused", refused, updated, leader)
        fresh, stale = [n for n in (1, 2) if n == updated], [n for n in (1, 2, LAST) if n != updated]
        step(5, "never answers, old leader", never_answers, c, "old-leader", {"old": stale[0], **({"new": fresh[0]} if fresh else {})})
        released(held, "all of the first hold")
        held = hold(2, 260)
        step(2, "the old leader again", old_leader, c, nodes, held)
        released(held, "all of the second hold")
        held = hold(3, 150)
        check(0, "at the third hold only the last running worker is on 1.2.12", held == LAST)
        until("a leader", lambda: nodes.get(c.status().leader_id), 30)
        step(5, "never answers, new leader", never_answers, c, "new-leader", {"old": LAST, "new": 1})
        released(held, "all of the third hold")
        step(6, "the worker that was off", worker_returns, c, nodes, ids)
        step(3, "the full worker", full, c, ids, first)
        step(5, "never answers, all on 1.3.1", never_answers, c, "all-new", {"one": 1, "two": LAST}, 60)
        summary, rows = load.stop()["deploy"]
        say("deploys of the old SDK:", {k: summary[k] for k in ("sent", "deploy_ok", "ready", "max_deploy_ms", "max_ready_ms", "errors")})
        time.sleep(15)
        step(1, "the tables", compared, "after the move")
        step("control", "the controls", controls, c)
        time.sleep(15)
        step(1, "the tables", compared, "at the end")
        (OUT / "events.json").write_text(json.dumps([e for e in events(c) if e["type"].startswith(("update.", "machine.", "app."))]))


began = now()
try:
    main()
except Exception as exc:  # noqa: BLE001
    traceback.print_exc()
    check(0, "the run came to its end", False, f"{type(exc).__name__} {str(exc)[:600]}")
missing = [f"({p}) {w}" for p, w, ok in results if not ok]
print(f"{len(results)} sentences, not observed: {missing}")
if not JUDGED:
    print("This run judges nothing.")
sys.exit(bool(missing) or len(results) < 28)
