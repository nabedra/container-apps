"""VUPD-006: a cluster on the published 1.2.12 moves to 1.3.1. Start it through run.sh, which says what MODE is. VUPD-009
asks the same of other versions: FROM and TARGET.

Every sentence of the record is a line "PASS (n) ..." or "FAIL (n) ...". A run in a mode that judges nothing says
"seen" and "NOT seen" instead. The control is over when the sentences that it has to break read FAIL."""
from datetime import datetime, timezone
import json
import os
import re
import signal
import subprocess as sp
import sys
import threading
import time
import traceback

from live import (ALL, API, BUILD, CONTROLLERS, FROM, LIVE, OUT, PREFIX, SUBNET, TARGET, WORKERS, Load, client, containers, daemon,
                  downloads, events, get, invoke, machine, now, number, old_sdk, same_tables, source, until)
import before
import usage as records
from nabedra_container_apps import App

MODE = os.environ["MODE"]
JUDGED, CONTROL, BY_HAND = MODE in ("count", "control"), MODE.startswith("control"), MODE.endswith("quick")
HOLD = 75  # s that a slow download holds the move
REFUSED = FROM == "1.2.12"  # what this version cannot do is refused until every machine has moved
KEPT = ("web", "front", "store", "shop", "crowd", "note-4", "note-5")
WORDS = re.compile(r"environment=\S+ (?:holds|reserves) .*? and this pod needs [\d.]+\w*")
results = []


def check(point, what, ok, detail=""):
    yes, no = ("PASS", "FAIL") if JUDGED else ("seen", "NOT seen")
    print(yes if ok else no, f"({point}) {what}" + (f": {detail}" if detail != "" else ""))
    results.append((point, what, bool(ok)))
    return bool(ok)


def step(point, what, run, *args):
    """A step that breaks is a sentence that was not observed."""
    try:
        return run(*args)
    except Exception as exc:  # noqa: BLE001
        frames = traceback.extract_tb(exc.__traceback__)
        at = [f"{os.path.basename(f.filename)}:{f.lineno}" for f in frames[-4:]]
        check(point, what, False, f"{type(exc).__name__} {str(exc)[:900]} at {at}")
        return None


# ── what has to stay ────────────────────────────────────────────────────────────────────────────

def inventory(c):
    # A pod that waits for a machine has no creation time: the API gives the time of the answer.
    pods = {app: sorted([p.slot, p.id, p.machine_id and p.created_at.isoformat(), p.machine_id] for p in c.apps.pods(app)) for app in KEPT}
    boxes = sorted([b["app"], b["alloc"], b["m"], b["id"], b["started"], b["restarts"], b["state"], b["files"]]
                   for b in containers() if b["app"] in KEPT)
    return pods, boxes


def words(c, app):
    """What its waiting pod says of the limit."""
    found = WORDS.search(before.waiting(c, app))
    return found and found.group()


def compare(old, new, skip=()):
    """The pods and containers of the apps that nobody touched."""
    keep = lambda rows: [r for r in rows if r[0] not in skip]
    pods, boxes = ({a: r for a, r in part[0].items() if a not in skip} for part in (old, new)), (keep(old[1]), keep(new[1]))
    first, second = pods
    print(f"{sum(map(len, first.values()))} pods and {len(boxes[0])} containers before, "
          f"{sum(map(len, second.values()))} and {len(boxes[1])} after, without {list(skip)}")
    check(3, "pods keep their ID, creation time and machine", first == second and all(first.values()),
          [a for a in first if first[a] != second.get(a)] or "")
    same = [r[:7] for r in boxes[0]] == [r[:7] for r in boxes[1]]
    check(3, "containers keep their ID, start time and count of restarts", same and all(r[6] == "running" for r in boxes[0]),
          "" if same else f"{sum(r[:7] not in [x[:7] for x in boxes[1]] for r in boxes[0])} of {len(boxes[0])} are others")
    files = {r[1]: r[7] for r in boxes[0] if r[7]}
    check(3, "files on the disks are the same", len(files) == (7 if not skip else 6) and all(len(f) == 3 for f in files.values())
          and files == {r[1]: r[7] for r in boxes[1] if r[7]}, f"{len(files)} disks with 3 files each")


# ── the move ────────────────────────────────────────────────────────────────────────────────────

class Asked:
    """What is asked of the cluster while one machine still runs the old version."""

    def __init__(self, nodes):
        self.nodes, self.rows, self.done, self.threads = nodes, [], {}, {}

    def start(self, stage, updated, held):
        if stage not in self.threads:
            self.threads[stage] = threading.Thread(target=self.run, args=(stage, updated, held), daemon=True)
            self.threads[stage].start()

    def run(self, stage, updated, held):
        step(4, f"asked at hold {stage}", self.ask, stage, updated, held)

    def ask(self, stage, updated, held):
        small = dict(image=before.BUSYBOX, command=["sh", "-ec", before.PAGE], env={"VERSION": "v1"}, port=8080, stop_timeout="1s",
                     reserved_cpu=.1, reserved_memory="64Mi")
        for n in [updated] + [held] * (held in CONTROLLERS):
            name, kind = f"{stage}-m{n}", "updated" if n == updated else "older"
            with client(n, "15s") as c:
                for what, call, good in [
                    ("reserved limit", lambda: c.quotas.set({"early": name}, reserved_cpu=1, reserved_memory="1Gi"), not REFUSED),
                    ("no maximum", lambda: c.deploy(App(f"early-{name}", max_cpu=None, max_memory=None, **small)), not REFUSED),
                    ("old limit", lambda: c.quotas.set({"early": "old-" + name}, cpu=1), True),
                    ("old maximum", lambda: c.deploy(App(f"plain-{name}", max_cpu=.1, max_memory="64Mi", **small)), True),
                ]:
                    try:
                        call()
                        row = dict(status=200, said="")
                    except Exception as exc:  # noqa: BLE001
                        row = dict(status=getattr(exc, "status", None), said=f"{type(exc).__name__}: {str(exc)[:300]}")
                    self.rows.append(dict(stage=stage, kind=kind, m=n, what=what, good=good, **row))
        seen = {}
        for n in sorted(CONTROLLERS):
            with client(n, "15s") as c:
                seen[n] = self.present(c)
        note = old_sdk("note", held) if held in WORKERS else None
        self.done[stage] = dict(held=held, seen=seen, note=note, daemon=daemon(held), at=time.time())

    @staticmethod
    def present(c):
        limits = {q.selector["early"]: (q.cpu, q.reserved_cpu) for q in c.quotas.list() if "early" in q.selector}
        apps = {a.id: a.max_cpu for a in c.apps.list() if a.id.startswith(("early", "plain"))}
        return limits, apps

    @staticmethod
    def wanted(names):
        limits, apps = {f"old-{n}": (1, None) for n in names}, {f"plain-{n}": .1 for n in names}
        if not REFUSED:
            limits.update({n: (None, 1) for n in names})
            apps.update({f"early-{n}": None for n in names})
        return limits, apps

    def judge(self, processes, served):
        for thread in self.threads.values():
            thread.join(150)
        for row in self.rows:
            print("while versions differ:", *(row[k] for k in ("stage", "kind", "m", "what", "status", "said")))
        new, old = ([r for r in self.rows if r["what"].startswith("old") != is_new] for is_new in (True, False))
        check(4, "asked an updated and the older controller at the first hold, and an updated one at the second",
              [(r["stage"], r["kind"]) for r in new] == [("a", "updated")] * 2 + [("a", "older")] * 2 + [("b", "updated")] * 2)
        if REFUSED:
            check(4, "a limit on what pods reserve and an app without maximums are refused, with the version or the field",
                  new and all(400 <= (r["status"] or 0) < 500 and re.search(re.escape(TARGET) + r"|1\.3\.\d|max_cpu|max_memory|reserved_", r["said"])
                              for r in new), [r["status"] for r in new])
        else:
            check(4, "a limit on what pods reserve and an app without maximums are accepted", new and all(r["status"] == 200 for r in new),
                  [r["status"] for r in new])
        check(4, "the old forms are accepted", old and all(r["status"] == 200 for r in old), [r["status"] for r in old])
        names = {f"{r['stage']}-m{r['m']}" for r in self.rows}
        with client() as c:
            last = self.present(c)
        for stage, found in self.done.items():
            so_far = {n for n in names if n[0] <= stage}
            want = self.wanted(so_far)
            check(4, f"hold {stage}: each controller has the old forms and " + ("nothing of the new ones" if REFUSED else "the new ones"),
                  len(found["seen"]) == 3 and all(s == want for s in found["seen"].values()), "" if last else found["seen"])
        check(4, "and so it is after the move", last == self.wanted(names), "" if last == self.wanted(names) else last)
        rows = downloads(served)
        for stage, found in sorted(self.done.items()):
            held = found["held"]
            slow = [r for r in rows[held] if r["phase"] == "end"][-1]
            text = machine(held, 'journalctl -q -u nca -o cat --no-pager "_PID=$1"', processes[held].split()[0])
            errors = [line for line in text.splitlines() if re.search(r"\bERROR\b", line)]
            print(f"hold {stage}: machine {held} downloaded for {slow['seconds']} s at {slow['rate']} bytes/s;",
                  f"it logged {len(errors)} lines of level ERROR in its life", errors[:3])
            check(4, f"hold {stage}: all of it was asked while machine {held} ran {FROM}, in the same process and without a panic",
                  found["at"] < slow["t"] and found["daemon"] == processes[held] and "panicked" not in text)
        note = (self.done.get("b") or {}).get("note")
        check(4, f"a new version of the app with a disk on the last machine with {FROM} became ready", str(note).startswith("ready"), note)
        return self.done.get("b", {}).get("held")


def offer(served):
    source("publish", BUILD / served)


def due_in(status):
    return status.next_check.timestamp() - time.time()


def found_by_itself(c, due, by_hand):
    """Seconds from `due` until the cluster moves to TARGET, or None and what its last check said."""
    while time.time() < due + 90:
        status = c.updates.status()
        if status.target == TARGET or TARGET in {m.version for m in status.machines}:
            return time.time() - due, status
        last = status.last_check
        if last and last.at.timestamp() >= due - 5 and last.result != "available":
            break
        time.sleep(.2)
    return None, c.updates.status()


def judge_found(seconds, status, by_hand):
    print("the check:", status.last_check, "| target", status.target, "| state", status.state)
    check(1, f"finds {TARGET} within 60 s of the time named for its daily check, and no client starts it",
          seconds is not None and seconds <= 60 and not by_hand, "never" if seconds is None else f"after {seconds:.1f} s")


def move(served, nodes, asked=None):
    """Watches until all five run it, and writes down what it saw."""
    size = (BUILD / served / "nca-linux-amd64").stat().st_size
    seen = dict(order=[], together=0, polls=0, silent=0, lead=[], lead_at={}, hands_off=True)
    polls, at, slow, last = {n: client(n, "2s") for n in CONTROLLERS}, 1, False, None
    began = now()
    with open(OUT / f"{served}-status.txt", "w", buffering=1) as trace:
        while now() < began + 1500:
            time.sleep(.2)
            try:
                status, lead = polls[at].updates.status(), nodes.get(polls[at].status().leader_id)
            except Exception as exc:  # noqa: BLE001
                print(round(time.time(), 2), f"m{at}", type(exc).__name__, file=trace)
                at, seen["silent"] = at % 3 + 1, seen["silent"] + 1
                continue
            active = sorted(nodes[m.machine_id] for m in status.machines if m.state == "updating")
            done = sorted(nodes[m.machine_id] for m in status.machines if m.version == TARGET)
            print(round(time.time(), 2), f"m{at}", status.state, "lead", lead, "moving", active, "done", done, file=trace)
            seen["polls"] += 1
            seen["together"] += len(active) > 1
            if lead and lead not in seen["lead"][-1:]:
                seen["lead"].append(lead)
            for n in active:
                if n not in seen["order"]:
                    seen["order"].append(n)
                    seen["lead_at"][n] = lead
            if (state := (status.state, active, done, lead)) != last:
                print(f"{now() - began:7.1f} s", *state, status.reason or "")
                last = state
            if asked:
                rows = downloads(served)
                ended = {n for n, r in rows.items() if any(x["phase"] == "end" and x["complete"] for x in r)}
                going = set(rows) - ended
                if not slow and not going and len(ended) in (2, 4):
                    source("rate", size // HOLD)
                    slow = True
                if slow and going:
                    source("rate", 8000000)
                    slow = False
                    asked.start("a" if len(ended) == 2 else "b", min(ended & CONTROLLERS), min(going))
            if status.state == "stopped" or (set(done) == ALL and status.state == "idle"):
                break
    seen.update(seconds=now() - began, end=now(), done=done, state=status.state, reason=status.reason)
    return seen


def judge_move(seen, served, leader, asked):
    ends = {n: [r for r in rows if r["phase"] == "end"][-1] for n, rows in downloads(served).items()}
    held = sum(ends[a["held"]]["seconds"] for a in asked.done.values()) if asked else 0
    print(f"the move took {seen['seconds']:.1f} s, {seen['seconds'] - held:.1f} s without the held downloads;",
          "downloads in s", {n: r["seconds"] for n, r in sorted(ends.items())})
    print("order", seen["order"], "| leader at the start", leader, "| leaders", seen["lead"], "| leader at each turn", seen["lead_at"],
          "| polls", seen["polls"], "without an answer", seen["silent"], "with two moving", seen["together"])
    check(1, f"all five run {TARGET} within 10 minutes, the holds not counted",
          set(seen["done"]) == ALL and seen["state"] == "idle" and seen["seconds"] - held <= 600, seen["reason"] or "")
    # The log of the source says it too: each download begins after the one before has ended.
    turns = sorted((r["t"] - r["seconds"], r["t"], n) for n, r in ends.items())
    check(1, "one machine at a time, controllers first, the leader of the start as their last, then the workers",
          not seen["together"] and [t[2] for t in turns] == seen["order"] and all(a[1] <= b[0] for a, b in zip(turns, turns[1:]))
          and set(seen["order"][:3]) == CONTROLLERS and seen["order"][2] == leader and set(seen["order"][3:]) == WORKERS)
    check(1, "another controller had the lead before the first leader moved", seen["lead_at"].get(leader) not in (None, leader))
    expected = invoke("sha256sum", BUILD / served / "nca-linux-amd64").split()[0]
    running = [machine(n, 'sha256sum "/proc/$(systemctl show -P MainPID nca)/exe"').split()[0] for n in sorted(ALL)]
    check(1, "all five daemons run the offered file", running == [expected] * 5, expected[:12])


def judge_load(found, due, end):
    """due, end: on the clock of the clients (monotonic)."""
    for name, (summary, rows) in found.items():
        first, last = rows[0]["mono"], rows[-1]["mono"]
        each = 5 if name == "deploy" else .05
        whole = first <= due - 30 and last >= end + 30 - 2 * each and len(rows) >= (last - first) / each - 2
        during = sum(due <= r["mono"] <= end for r in rows)
        if name == "deploy":
            print("deploys:", {k: summary[k] for k in ("sent", "deploy_ok", "ready", "max_deploy_ms", "max_ready_ms", "errors")}, "during the move", during)
            check(2, "every deploy accepted within 10 s and ready within 60 s, one each 5 s", whole and not summary["unfinished"]
                  and summary["sent"] == summary["deploy_ok"] == summary["ready"] and not summary["deploy_over_10s"]
                  and summary["max_ready_ms"] <= 60000, f"{summary['ready']} of {summary['sent']}")
            latest = {r["app"]: r["n"] for r in rows if r["deploy_ok"]}
            for n in sorted(CONTROLLERS):
                with client(n) as c:
                    seen = {app: int(c.apps.get(app).env["STAMP"].rsplit("-", 1)[1]) for app in latest}
                check(2, f"the last deploy of each app is on m{n}", len(latest) == 5 and seen == latest)
        else:
            print(f"{name}:", {k: summary[k] for k in ("sent", "ok", "failures", "max_ms", "p99_ms")}, "during the move", during)
            check(2, f"{name}: every request answered 200 within 2 s, 20 a second", whole and summary["sent"] == summary["ok"],
                  f"{summary['ok']} of {summary['sent']}")


# ── after the move ──────────────────────────────────────────────────────────────────────────────

def stayed(c, old, before_pods, skip):
    check(3, "deploying the app of the route again as it was, with the old SDK, changes nothing", (a := old_sdk("again")) == "unchanged", a)
    after = json.loads(old_sdk("read"))
    for part in old:
        a, b = old[part], after[part]
        if part == "apps":  # one of them got a new version on purpose
            a, b = ({k: v for k, v in x.items() if k not in skip} for x in (a, b))
        if part == "tokens":  # the invitations with which the machines joined end by themselves after 15 minutes
            over = [t for t in a if t[3] != "None" and datetime.fromisoformat(t[3]) <= datetime.now(timezone.utc)]
            a = [t for t in a if t not in over]
            b = [t for t in b if t not in over]
        if part == "volumes":
            a, b = ([v for v in x if "rolling" not in v] for x in (a, b))
        check(3, f"{part} are the same for the old SDK", a == b and len(a) > 0, f"{len(a)}" if a == b else f"{str(a)[:500]} -> {str(b)[:500]}")
    compare(before_pods, inventory(c), skip)
    key = (LIVE / "scoped").read_text()
    with client(2, key=key) as scoped:
        mine = scoped.apps.get("web").id == "web"
        try:
            scoped.apps.get("store")
            other = 200
        except Exception as exc:  # noqa: BLE001
            other = getattr(exc, "status", None)
    check(3, "the token for one app reads that app and is refused another one", mine and other in (403, 404), other)
    check(3, "the environment over its limit has both pods", sum(p.ready for p in c.apps.pods("crowd")) == 2
          and c.quotas.get({"environment": "staging"}).cpu == 1)


def wakes(c, since):
    placed = [e for e in events(c) if e["type"] == "pod.scheduled" and e["data"].get("app_id") == "sleeper" and e["timestamp"] / 1000 > since]
    asleep = str(c.apps.status("sleeper").message)
    status, body, seconds = get("sleeper.test", timeout=35)
    pods = [p.id for p in c.apps.pods("sleeper")]
    check(3, "the sleeping app started no pod during the move and wakes with its secret", not placed and "sleeping" in asleep
          and status == 200 and seconds <= 30 and body == "hello-from-1.2.12" and len(pods) == 1, f"{status} after {seconds:.1f} s, {asleep}")


def old_limit(c, said):
    after, ready = words(c, "shop"), sum(p.ready for p in c.apps.pods("shop"))
    print("the third pod of shop waits:", after)
    check(3, "the limit from before the move holds the same pod back with the same words", ready == 2 and after == said and after)
    c.quotas.set({"environment": "production"}, cpu=3)
    until("the third pod of shop", lambda: sum(p.ready for p in c.apps.pods("shop")) == 3, 60)
    check(3, "and lets it start at 3 CPUs, set in the old form", True)


def bad_without_disk(c):
    load = Load("bad")
    load.route("front", "front.test", 1)
    time.sleep(62)
    old, began = {b["id"]: b["started"] for b in containers("front")}, now()
    ended = c.deploy(before.front("bad"))
    state = until("the deploy ends", lambda: (s := ended.status()).state in ("failed", "ready") and s, 330)
    seconds = now() - began
    time.sleep(30)
    kept = {b["id"]: b["started"] for b in containers("front") if b["state"] == "running"}
    summary = load.stop()["front"][0]
    print("bad version without a disk:", state.state, f"after {seconds:.0f} s:", state.message, "|", c.apps.status("front").message)
    check(5, "a version that answers 500 ends as failed within 5 minutes", state.state == "failed" and seconds <= 300, f"{seconds:.0f} s")
    check(5, "every GET is answered 200 meanwhile", summary["sent"] == summary["ok"] > 1200, f"{summary['ok']} of {summary['sent']}, {summary['failures']}")
    check(5, "the old containers go on", len(old) == 3 and old.items() <= kept.items(),
          f"{len(old.items() & kept.items())} of {len(old)}, and {len(kept) - len(old)} of the new version runs without requests")


def bad_with_disk(c):
    box, = containers("store")
    log = open(OUT / "store-docker.jsonl", "w")
    watch = sp.Popen(["docker", "exec", f"{PREFIX}-m{box['m']}", "docker", "events", "--filter", "event=die", "--filter", "event=start",
                      "--format", "{{json .}}"], stdout=log, stdin=sp.DEVNULL)
    answers, stop = [], threading.Event()

    def ask():
        while not stop.is_set():
            at = time.time()
            answers.append((at, *get("store.test", timeout=20)))
            time.sleep(.1)
    prober = threading.Thread(target=ask)
    prober.start()
    try:
        time.sleep(5)
        ended = c.deploy(before.store("bad", "exit 1\n"))
        state = until("the deploy ends", lambda: (s := ended.status()).state in ("failed", "ready") and s, 120)
        time.sleep(15)
    finally:
        stop.set()
        prober.join()
        watch.send_signal(signal.SIGTERM)
        log.close()
    rows = [json.loads(line) for line in (OUT / "store-docker.jsonl").read_text().splitlines()]
    exits = [r["timeNano"] / 1e9 for r in rows if r["Action"] == "die" and r["Actor"]["Attributes"].get("nca.alloc", "").startswith("store/")
             and r["Actor"]["ID"] != box["id"]]
    back = next((a[0] + a[3] for a in answers if exits and a[0] + a[3] > exits[0] and a[1] == 200 and a[2] == "v1"), None)
    new, = [b for b in containers("store") if b["state"] == "running"]
    status = c.apps.status("store")
    message = f"{status.state}: {status.message}"
    print("bad version with a disk:", state.state, "|", message, "|", len(exits), "exits,", len(answers), "requests, not 200:",
          [(a[1], round(a[3], 1)) for a in answers if a[1] != 200][:8], "slowest s", round(max(a[3] for a in answers), 1))
    check(5, "the old version of the app with a disk answers again by itself at most 60 s after the new one first exited",
          exits and back and back - exits[0] <= 60 and answers[-1][1:3] == (200, "v1"), back and exits and f"{back - exits[0]:.1f} s")
    check(5, "with the same files, and the status says that the update failed", new["files"] == box["files"] and len(new["files"]) == 3
          and state.state == "failed" and "the version before" in message)


def new_forms(c):
    wide = dict(max_cpu=1, reserved_memory="64Mi", max_memory="128Mi", reserved_cpu=.1)
    c.quotas.set({"environment": "tight"}, reserved_cpu=.3)
    c.deploy(before.page("tight", scale=4, labels={"environment": "tight"}, **wide))
    until("three pods of tight", lambda: sum(p.ready for p in c.apps.pods("tight")) == 3 and words(c, "tight"), 60)
    time.sleep(5)
    print("the fourth pod of tight waits:", words(c, "tight"))
    check(5, "a limit of 0.3 CPU on what pods reserve lets three of four start, and the fourth names it",
          sum(p.ready for p in c.apps.pods("tight")) == 3 and str(words(c, "tight")).startswith("environment=tight reserves 0.3 "))
    c.deploy(before.page("free", max_cpu=None, max_memory=None)).wait_ready(timeout="60s")
    raw, (pod,), (box,) = c._transport.request("GET", "/v3/apps/free"), c.apps.pods("free"), containers("free")
    limits = machine(box["m"], "docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.CpuQuota}} {{.HostConfig.Memory}}' \"$1\"", box["id"])
    print("app without maximums:", raw.get("max_cpu"), raw.get("max_memory"), "| pod", pod.max_cpu, pod.max_memory, "| Docker", limits)
    check(5, "an app with None as both maximums is ready and reads as having none, and Docker has no limit for it",
          raw.get("max_cpu") == raw.get("max_memory") == "unlimited" and pod.max_cpu is pod.max_memory is None and limits == "0 0 0")
    spec = {**before.page("null").to_dict(), "max_cpu": None, "max_memory": None}
    c._transport.request("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]}, write="repeatable")
    pod, = until("the app with null", lambda: [p for p in c.apps.pods("null") if p.ready], 60)
    check(5, "null as both maximums is accepted and means what the pod reserves",
          (pod.max_cpu, pod.max_memory) == (pod.reserved_cpu, pod.reserved_memory) == (.1, 64 << 20), (pod.max_cpu, pod.max_memory))


def counted(c, nodes, first):
    """The end: stops every app and holds the usage records against the event log. first: the pods before the move."""
    reserved = {a.id: (a.reserved_cpu, a.to_dict()["reserved_memory"]) for a in c.apps.list()}
    reserved = {a: (cpu, records_mib(mem)) for a, (cpu, mem) in reserved.items()}
    read_at = int(time.time() * 1000)
    boxes = [b for b in containers("web") if b["state"] == "running"]
    counters = [int(machine(b["m"], 'docker exec "$1" cat /sys/fs/cgroup/cpu.stat', b["id"]).split()[1]) / 1000 for b in boxes]
    for app in reserved:
        c.apps.stop(app)
    until("all pods gone", lambda: not any(c.apps.pods(a) for a in reserved), 120)
    until("everything delivered", lambda: c.usage.get().undelivered == 0, 60)
    time.sleep(25)
    until("everything delivered", lambda: c.usage.get().undelivered == 0, 60)
    log = events(c)
    (OUT / "events.json").write_text(json.dumps([e for e in log if e["type"].startswith(("pod.", "update.", "usage."))]))
    invoke("cp", LIVE / "usage/batches.ndjson", OUT / "batches.ndjson")
    placed = {e["data"]["pod_id"]: e["timestamp"] for e in log if e["type"] == "pod.scheduled"}
    slots, labels = {}, {m.id: dict(m.labels) for m in c.machines.list()}
    volumes = {r["resource_id"] for b in records.read(OUT / "batches.ndjson")[1].values() for r in b["records"] if r["kind"] == "volume"}
    for app in ("web", "store", "note-4", "note-5"):
        names = [v for v in volumes if v.split("/")[0].split(".")[0] == app]
        slots[names[0] if len(names) == 1 else app] = 64, [(pod[3], placed[pod[1]]) for pod in first[0][app]]
    print("volumes in the records", sorted(volumes))
    found, table = records.usage(OUT / "batches.ndjson", log, reserved, labels, slots, {"web": counters}, read_at)
    for row in table:
        print("usage (app, pod intervals, ms in the event log, ms in the records, difference)", *row)
    for what, (ok, detail) in found.items():
        check(6, what, ok, detail)


def records_mib(size):
    from nabedra_container_apps._units import parse_size
    return (size if isinstance(size, int) else parse_size(size)) / (1 << 20)


# ── the runs ────────────────────────────────────────────────────────────────────────────────────

def ready_state(c):
    nodes = {m.id: number(m.address) for m in c.machines.list()}
    kinds = sorted((m.role, m.daemon_version) for m in c.machines.list())
    check(0, f"three controllers and two workers on {FROM}", kinds == [("controller", FROM)] * 3 + [("worker", FROM)] * 2)
    print(old_sdk("make"))
    return nodes, json.loads(old_sdk("read")), inventory(c)


def attended(c, nodes, served, by_hand):
    """Offers the release, starts the load and waits for the check, or starts the update."""
    leader, status = nodes[c.status().leader_id], c.updates.status()
    print("leader", leader, "| next check", status.next_check, "| automatic", status.automatic, "| source", status.source)
    offer(served)
    if not by_hand:
        print(f"offered {due_in(status):.0f} s before the check")
        time.sleep(max(0, due_in(status) - 45))
    pod = next(p.addresses[0] for p in c.apps.pods("web") if nodes[p.machine_id] != 1)
    load, processes = Load(served), {n: daemon(n) for n in ALL}
    load.everything(pod)
    if by_hand:
        time.sleep(35)
        due = time.time()
        c.updates.start()
    else:
        due = status.next_check.timestamp()
        time.sleep(max(0, due - time.time()))
    return leader, load, processes, due


def main():
    with client() as c:
        nodes, old, first = ready_state(c)
        said = words(c, "shop")
        leader, load, processes, due = attended(c, nodes, TARGET, BY_HAND)
        asked, due_mono = Asked(nodes), now() - (time.time() - due)
        judge_found(*found_by_itself(c, due, BY_HAND), BY_HAND)
        seen = move(TARGET, nodes, asked)
        time.sleep(31)
        found = load.stop()
        step(1, "the move", judge_move, seen, TARGET, leader, asked)
        step(2, "the load", judge_load, found, due_mono, seen["end"])
        last = step(4, "the holds", asked.judge, processes, TARGET)
        note = f"note-{last}"
        files = lambda rows: [r[7] for r in rows[1] if r[0] == note]
        step(4, "the disk of the app that was updated then", lambda: check(4, "and it has its files", files(first) == [b["files"] for b in containers(note)]
             and get_version(note) == "v2"))
        step(3, "what has to stay", stayed, c, old, first, (note,))
        step(3, "the sleeping app", wakes, c, due - 45)
        step(3, "the limit from before the move", old_limit, c, said)
        step(5, "a bad version without a disk", bad_without_disk, c)
        step(5, "a bad version with a disk", bad_with_disk, c)
        step(5, "the new forms", new_forms, c)
        step(6, "the usage records", counted, c, nodes, first)
        print("the events of the update:", [(e["type"], nodes.get((e.get("data") or {}).get("machine_id"))) for e in events(c) if e["type"].startswith("update.")])
        at, differ, count = same_tables()
        print(f"not part of this record (VUPD-007 asks it): {count} tables of the three controllers at entry {at}, not the same: {differ}")


def get_version(app):
    box, = [b for b in containers(app) if b["state"] == "running"]
    return machine(box["m"], 'docker exec "$1" cat /tmp/www/index.html', box["id"])


def control():
    with client() as c:
        nodes, _, first = ready_state(c)
        status = c.updates.status()
        offer("before-1119")
        due = status.next_check.timestamp()
        if BY_HAND:
            due = time.time()
            c.updates.start()
        else:
            print(f"offered {due_in(status):.0f} s before the check")
            time.sleep(max(0, due - time.time()))
        judge_found(*found_by_itself(c, due, False), False)
        refused = c.updates.status().last_check
        leader, load, processes, due = attended(c, nodes, "control", True)
        seen, due_mono = move("control", nodes), now() - (time.time() - due)
        time.sleep(31)
        found = load.stop()
        step(1, "the move", judge_move, seen, "control", leader, None)
        step(2, "the load", judge_load, found, due_mono, seen["end"])
        step(3, "what has to stay", compare, first, inventory(c))
        step(6, "the usage records", counted, c, nodes, first)
    broken = [(p, w) for p, w, ok in results if not ok]
    asked = {
        f"(a) the list without {FROM} is refused, and (1) reads FAIL": refused.result == "refused" and any(p == 1 and w.startswith("finds") for p, w in broken),
        "(b) requests fail in (2)": any(p == 2 and "answered 200" in w for p, w in broken),
        "(b) other containers in (3)": any(p == 3 and w.startswith("containers") for p, w in broken),
        "(b) too much usage in (6)": any(p == 6 and w.startswith("the time") for p, w in broken),
    }
    for what, ok in asked.items():
        print("CONTROL", "holds" if ok else "does NOT hold", what)
    return all(asked.values())


try:
    ok = control() if CONTROL else main()
except Exception as exc:  # noqa: BLE001
    traceback.print_exc()
    ok = check(0, "the run came to its end", False, f"{type(exc).__name__} {str(exc)[:600]}")
missing = [f"({p}) {w}" for p, w, good in results if not good]
if CONTROL:
    print("the control", "holds" if ok else "does NOT hold")
else:
    ok = not missing and len(results) > 40
    print(f"{len(results)} sentences, not observed: {missing}")
if not JUDGED:
    print("This run judges nothing.")
sys.exit(not ok)
