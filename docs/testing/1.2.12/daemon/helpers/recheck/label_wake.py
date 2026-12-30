"""How long a run or a pod that waits for a machine with a label waits on after the label is set, on two builds of NCA.
No record: a check of the fix 2e760ae1d.

    python3 label_wake.py WITH WITHOUT OUT          both builds, one after the other, about 25 minutes
    python3 label_wake.py - - OUT --read            only judges a finished OUT again

WITH is a release build of a commit that has the fix, WITHOUT one of the same commit with only 2e760ae1d reverted. Each
runs on a new cluster of 3 Docker machines, all of them controllers, on one computer, so everything has one clock.

The counted tries, 20 runs and 20 pods, one at a time and mixed: a run or a pod requires a label that no machine has.
It waits for at least 2 s. Then the label is set with one request, on a connection that is already open. Ten of the 20
requests go to the leader and five to each other machine, and the machine that gets the label takes turns. The leader's
passes come once a second, so each of the 20 requests of a kind is sent in another twentieth of the second, at a random
moment of it and in a random order: they cover the second evenly and cannot line up with the passes. Both builds get
the same plan.

  answered   when the client had read the whole answer to the label request
  assigned   the time that the leader wrote into the log entry that assigns the run or the pod (raft.db, in ms). The
             entry is committed some milliseconds later. It can be before `answered`: both start from the same commit
  started    Docker's own time of the container's `start`

After them, not timed: three runs and three pods whose label request is repeated with the same Idempotency-Key and
written again with another one, on all machines (3), a run and a pod whose label nobody has, and a label that is taken
away while its pod runs (4).

LIMITS and `judge` say what counts. They were set before the counted run.
"""
import argparse
import concurrent.futures
import http.client
import json
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, done, run, say, timed, until  # noqa: E402
from nabedra_container_apps import Job  # noqa: E402

LIMITS = {"with": {"median at most": 100, "each at most": 300}, "without": {"median at least": 300}}  # ms, for each kind

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("with_fix")
parser.add_argument("without_fix")
parser.add_argument("out", type=Path)
parser.add_argument("--tries", type=int, default=20, help="of each kind; fewer is no check")
parser.add_argument("--read", action="store_true")
options = parser.parse_args()

COLUMNS = ("try", "kind", "name", "sent to", "leader", "label on", "phase", "load", "compilers", "sent", "answered", "label entry",
           "assigned", "started", "clock moved ms", "entries between")


class Line:
    """An open connection to one machine, for requests whose moment counts."""

    def __init__(self, cluster, machine):
        self.key = cluster.api.key
        self.connection = http.client.HTTPSConnection(cluster.ip(machine), 7400, timeout=20, context=self.key.tls_context())
        self.send("GET", "/v3/info")

    def send(self, method, path, body=None, key=None):
        """(sent, answered, status, body as text)"""
        headers = {"X-NCA-API-Version": "3", "Authorization": "Bearer " + self.key.bearer(), "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        sent = time.time()
        self.connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        answer = self.connection.getresponse()
        text = answer.read().decode()
        return sent, time.time(), answer.status, text

    def close(self):
        self.connection.close()


class Side:
    """One build on its cluster."""

    def __init__(self, cluster, folder):
        self.cluster, self.folder = cluster, folder
        self.ids = cluster.ids()
        self.failures = []

    def expect(self, true, what):
        if not true:
            self.failures.append(what)
            say(f"NOT TRUE: {what}")
        return bool(true)

    def machine(self, role):
        """Who is the leader now, or one of the two others: 0 is the leader."""
        leader = self.cluster.leader()
        return leader if role == 0 else [m for m in self.cluster.machines if m != leader][role - 1], leader

    # ── what waits ──

    def wait_for(self, kind, name, label, seconds=3, scale=1):
        """Creates a run or a pod that requires the label. Its instance, as the log and the container call it."""
        c = self.cluster
        common = {"reserved_cpu": 0.05, "reserved_memory": "64Mi", "stop_timeout": "1s", "requires": label}
        if kind == "pod":
            c.deploy(name, scale=scale, **common)
            return f"{name}/main/0"
        spec = Job(name, image=c.image("1"), command=["sleep", str(seconds)], **common).to_dict()
        self.ok("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": spec}]})
        started = self.ok("POST", f"/v3/jobs/{name}/runs", {})
        return f"_crons/{name}.{started['id']}/1"

    def ok(self, method, path, body=None):
        answer = self.cluster.call(method, path, body)
        if answer["status"] >= 300:
            raise RuntimeError(f"{method} {path}: {answer['status']} {answer['body'][:300]}")
        return answer["json"]

    def label(self, line, machine, labels, key=None):
        return line.send("POST", f"/v3/machines/{self.ids[machine]}:label", {"labels": labels}, key or str(uuid.uuid4()))

    def docker(self, instance, *what):
        return [x for x in self.cluster.pods_log.find(alloc=instance) if x["e"] in what]

    def remove(self, kind, name, instance):
        if kind == "pod":
            time.sleep(1)
            self.ok("DELETE", f"/v3/apps/{name}")
        until(f"{instance} ended", 30, lambda: self.docker(instance, "die"), 0.05)
        if kind == "run":
            until(f"{name} can go", 30, lambda: self.cluster.call("DELETE", f"/v3/jobs/{name}")["status"] < 300, 0.3)
        time.sleep(1)

    # ── the counted tries ──

    def plan(self):
        dice, n = random.Random(1053), options.tries
        tries = []
        for kind in ("run", "pod"):
            phases = [(i + dice.random()) / n for i in range(n)]
            dice.shuffle(phases)
            for i, phase in enumerate(phases):
                role = 0 if i % 2 == 0 else 1 + i // 2 % 2
                tries.append((kind, phase, role, self.cluster.machines[i % 3]))
        dice.shuffle(tries)
        return tries

    def tries(self):
        rows = []
        for n, (kind, phase, role, on) in enumerate(self.plan(), 1):
            name = f"{kind}{n:02}"
            instance = self.wait_for(kind, name, {"wake": name})
            created = time.time()
            to, leader = self.machine(role)
            line = Line(self.cluster, to)
            moment = int(created + 2) + phase
            moment += moment < created + 2
            load, compilers = os.getloadavg()[0], int(run("pgrep", "-cx", "cargo|rustc").stdout or 0)
            early = self.docker(instance, "start")
            clock = time.time() - time.monotonic()
            time.sleep(max(0, moment - time.time()))
            sent, answered, status, _ = self.label(line, on, {"wake": name})
            self.expect(status == 200 and not early, f"{name}: the label was set with 200 ({status}) and nothing had started before")
            begun = until(f"{name} starts", 15, lambda: self.docker(instance, "start"), 0.02)
            moved = (time.time() - time.monotonic() - clock) * 1000
            line.close()
            rows.append({"try": n, "kind": kind, "name": name, "sent to": to, "leader": leader, "label on": on,
                         "phase": f"{phase:.3f}", "load": f"{load:.2f}", "compilers": compilers, "sent": sent, "answered": answered,
                         "started": begun[0]["t"] if begun else None, "clock moved ms": f"{moved:.1f}", "instance": instance})
            say(f"{n:2} {kind} label to {to}{' (leader)' if to == leader else ''}, on {on}: "
                + (f"container {1000 * (begun[0]['t'] - answered):.0f} ms after the answer" if begun else "no container"))
            self.remove(kind, name, instance)
            (self.folder / "seen.json").write_text(json.dumps(rows) + "\n")
        return rows

    # ── (3) the same request again, and a label that is there ──

    def repeats(self):
        out = []
        for n in range(6):
            kind, first = ("run", "pod")[n % 2], self.cluster.machines[n % 3]
            on, name = self.cluster.machines[(n + 1) % 3], f"again{n}"
            instance = self.wait_for(kind, name, {"wake": name}, seconds=6)
            lines = {m: Line(self.cluster, m) for m in self.cluster.machines}
            time.sleep(2 + random.random())
            key = str(uuid.uuid4())
            with concurrent.futures.ThreadPoolExecutor(3) as pool:
                def all_three(key_of):
                    return list(pool.map(lambda m: self.label(lines[m], on, {"wake": name}, key_of), lines))
                answer = self.label(lines[first], on, {"wake": name}, key)
                at_once = all_three(key)
                until(f"{name} starts", 15, lambda: self.docker(instance, "start"), 0.02)
                time.sleep(1)
                later = all_three(key)
                other_key = all_three(None)
            same = [a[2:] == answer[2:] for a in at_once + later]
            wake = [json.loads(a[3])["labels"].get("wake") for a in other_key if a[2] == 200]
            for line in lines.values():
                line.close()
            time.sleep(4)  # four passes of the leader
            if kind == "run":
                until(f"{name} ended", 30, lambda: self.docker(instance, "die"), 0.05)
                time.sleep(2)
            starts = [x for x in self.cluster.pods_log.find(e="start", by="docker") if x["alloc"].split("/")[1 if kind == "run" else 0].split(".")[0] == name]
            ends = self.docker(instance, "die", "kill", "stop")
            row = {"name": name, "kind": kind, "instance": instance, "first to": first, "status": answer[2], "same answer": f"{sum(same)}/6",
                   "with another key": f"{len(wake)}/3", "starts": len(starts), "ends": len(ends)}
            self.expect(answer[2] == 200 and all(same), f"{name}: the 6 repeats get the first answer ({[a[2] for a in at_once + later]})")
            self.expect(wake == [name] * 3, f"{name}: the label that is there can be written again: {[a[2] for a in other_key]}")
            self.expect(len(starts) == 1, f"{name}: one start ({len(starts)})")
            self.expect(len(ends) == (1 if kind == "run" else 0), f"{name}: no end but a run's own ({len(ends)})")
            if kind == "run":
                state = self.cluster.get(f"/v3/runs/{instance.split('.')[1].split('/')[0]}")
                row |= {"state": state["state"], "attempt": state["attempt"]}
                self.expect((state["state"], state["attempt"]) == ("succeeded", 1), f"{name}: succeeded at its first attempt ({state['state']}, {state['attempt']})")
            out.append(row)
            say(f"again: {row}")
            self.remove(kind, name, instance)
        return out

    # ── (4) a label that nobody has, and one that is taken away ──

    def taken_away(self):
        c, line = self.cluster, Line(self.cluster, self.machine(0)[0])
        instance = self.wait_for("pod", "stay", {"stay": "yes"})
        time.sleep(1)
        self.label(line, "m3", {"stay": "yes"})
        begun = until("stay starts", 15, lambda: self.docker(instance, "start"), 0.02)
        until("stay is ready", 30, lambda: c.status("stay")["state"] == "ready", 0.2)
        removed = self.label(line, "m3", {"stay": None})
        self.expect(removed[2] == 200 and "stay" not in json.loads(removed[3])["labels"], "the label is gone from the machine")
        time.sleep(12)
        alive = [x for x in c.containers("stay")]
        out = {"kept for s": round(time.time() - removed[1], 1), "container is the same": [x["id"] for x in alive] == [begun[0]["container"]],
               "ends": len(self.docker(instance, "die", "kill", "stop")), "app": c.status("stay")["state"]}
        self.expect(out["container is the same"] and out["ends"] == 0 and out["app"] == "ready", f"the pod stays when its label goes ({out})")
        # What comes after it waits.
        c.deploy("stay", scale=2, reserved_cpu=0.05, reserved_memory="64Mi", stop_timeout="1s", requires={"stay": "yes"})
        late = self.wait_for("run", "stayrun", {"stay": "yes"})
        time.sleep(6)
        waiting = len(self.docker("stay/main/1", "start")) + len(self.docker(late, "start"))
        self.expect(waiting == 0, f"a second pod and a run wait without the label ({waiting} started)")
        self.expect(not self.docker(instance, "die", "kill", "stop"), "the first pod stays meanwhile")
        line.close()
        line = Line(c, self.machine(1)[0])
        back = self.label(line, "m3", {"stay": "yes"})
        both = until("both start", 15, lambda: self.docker("stay/main/1", "start") and self.docker(late, "start"), 0.02)
        self.expect(both, "both start when the label is back")
        out |= {"later ones that started without it": waiting, "instances": ["stay/main/1", late], "label back": back[1]}
        self.expect(not self.docker(instance, "die", "kill", "stop"), "the first pod stays to the end")
        line.close()
        self.ok("DELETE", "/v3/apps/stay")
        self.remove("run", "stayrun", late)
        return out

    def then(self, part, *arguments):
        """A part after the counted tries. What it runs into is a result, and the tries stay."""
        try:
            return part(*arguments)
        except Exception as error:
            self.expect(False, f"{part.__name__} came to its end: {type(error).__name__}: {error}")
            return None

    def run(self):
        with timed():
            out = {"leader at the start": self.cluster.leader(), "began": time.time(), "load": os.getloadavg()[0]}
            rows = self.tries()
        out |= {"counted until": time.time(), "leader after the tries": self.cluster.leader()}
        never = {kind: self.wait_for(kind, f"never{kind}", {"wake": "never"}) for kind in ("run", "pod")}
        waits_since = time.time()
        again = self.then(self.repeats) or []
        away = self.then(self.taken_away) or {}
        out["never"] = self.then(self.nobody, never, waits_since) or {}
        out["leader at the end"] = self.cluster.leader()
        time.sleep(1)
        log = self.log()
        out["terms"] = sorted({e["term"] for e in log if e["at"] / 1000 >= out["began"]})
        self.measured(rows, log)
        self.then(self.finish, again, away, out, log)
        out |= {"again": again, "taken away": away, "not true": self.failures}
        (self.folder / "result.json").write_text(json.dumps(out, indent=1) + "\n")

    def nobody(self, never, since):
        """The two that waited all the time for a label that nobody had, and then somebody got."""
        started = [kind for kind, instance in never.items() if self.docker(instance, "start")]
        pods, state = self.cluster.pods("neverpod"), self.cluster.get(f"/v3/runs/{never['run'].split('.')[1].split('/')[0]}")
        out = {"waited s": round(time.time() - since, 1), "started": started, "run": state["state"],
               "pod": [p["state"] for p in pods], "message": [p["message"] for p in pods]}
        self.expect(not started, "what requires a label that nobody has goes on waiting")
        line = Line(self.cluster, self.machine(2)[0])
        out["then"] = {"set": self.label(line, "m2", {"wake": "never"})[1], "instances": never}
        self.expect(until("both start", 15, lambda: all(self.docker(i, "start") for i in never.values()), 0.02), "both start when a machine gets it")
        line.close()
        return out

    # ── the leader's log ──

    def log(self):
        """The commands of the leader's raft.db, in order, batches taken apart."""
        name = f"{self.cluster.prefix}-{self.cluster.leader()}"
        done("docker", "exec", name, "systemctl", "stop", "nca")
        entries = []
        with tempfile.TemporaryDirectory() as folder:
            for file in ("raft.db", "raft.db-wal"):
                run("docker", "cp", "-q", f"{name}:/var/lib/nca/{file}", folder)
            database = sqlite3.connect(Path(folder) / "raft.db")
            for index, term, raw in database.execute("SELECT idx, term, entry FROM log ORDER BY idx"):
                entry = find_entry(json.loads(raw))
                if entry:
                    for command in flat(entry["command"]):
                        entries.append({"index": index, "term": term, "at": entry["at"], **command})
            database.close()
        return entries

    def measured(self, rows, log):
        """Adds what the log says to what the client and Docker saw of the counted tries."""
        for row in rows:
            mine, label = assigned(log, row["instance"]), labelled(log, row["name"])
            self.expect(len(mine) == 1 and len(label) == 1, f"{row['name']}: one label entry ({len(label)}) and one assignment ({len(mine)})")
            if mine and label:
                self.expect(mine[0]["index"] > label[0]["index"], f"{row['name']}: assigned after the label entry")
                self.expect(mine[0]["machine"] == self.ids[row["label on"]], f"{row['name']}: assigned to the machine with the label")
                between = [e["type"] for e in log if label[0]["index"] < e["index"] < mine[0]["index"]]
                row |= {"label entry": label[0]["at"] / 1000, "assigned": mine[0]["at"] / 1000, "entries between": ",".join(between) or "-"}
        with open(self.folder / "tries.tsv", "w") as file:
            file.write("\t".join(COLUMNS) + "\n")
            for row in rows:
                file.write("\t".join(f"{v:.4f}" if isinstance(v, float) else str(v) for v in (row.get(c) for c in COLUMNS)) + "\n")

    def finish(self, again, away, out, log):
        """The same for the rest, and what is worth keeping of the log."""
        for row in again:
            row |= {"assignments": len(assigned(log, row["instance"])), "label entries": len(labelled(log, row["name"]))}
            self.expect(row["assignments"] == 1, f"{row['name']}: one assignment ({row['assignments']})")
        kinds = ("label_machine", "allocate", "allocate_surge", "record_job_attempt", "dispatch_event_job", "release")
        with open(self.folder / "log.tsv", "w") as file:
            file.write("index\tat\tcommand\tmachine\tinstance or label\tstate\n")
            for e in log:
                if e["type"] in kinds and e["at"] / 1000 >= out["began"]:
                    what = json.dumps(e["labels"]) if "labels" in e else e.get("instance") or f"_crons/{e.get('job')}.{e.get('run')}/{e.get('attempt')}"
                    file.write(f"{e['index']}\t{e['at']}\t{e['type']}\t{e.get('machine') or e.get('id') or '-'}\t{what}\t{e.get('state', '-')}\n")
        if away:
            away["assigned after ms"] = [round(e["at"] - 1000 * away["label back"]) for i in away["instances"] for e in assigned(log, i)]
            self.expect(len(away["assigned after ms"]) == 2, "each that waited for the label to come back was assigned once")
        if then := out["never"].get("then"):
            found = {k: assigned(log, i) for k, i in then["instances"].items()}
            then["assigned after ms"] = {k: [round(e["at"] - 1000 * then["set"]) for e in v] for k, v in found.items()}
            self.expect(all(len(v) == 1 and v[0]["at"] / 1000 > then["set"] - 1 for v in found.values()), "the two that waited were assigned once, after their label")


def assigned(log, instance):
    return [e for e in log if instance_of(e) == instance]


def labelled(log, name):
    return [e for e in log if e["type"] == "label_machine" and name in e["labels"].values()]


def find_entry(value):
    """The dictionary with `at` and `command` in what OpenRaft stores around it."""
    if isinstance(value, dict):
        if "at" in value and isinstance(value.get("command"), dict):
            return value
        value = list(value.values())
    if isinstance(value, list):
        return next((e for e in map(find_entry, value) if e), None)
    return None


def flat(command):
    if command["type"] == "batch":
        return [c for inner in command["commands"] for c in flat(inner)]
    if command["type"] == "infrastructure_action":
        return flat(command["command"])
    return [command]


def instance_of(e):
    """The instance that a command assigns to a machine, else None."""
    if e["type"] in ("allocate", "allocate_surge"):
        i = e["instance"]
        return i if isinstance(i, str) else f"{i['app']}/{i['pod']}/{i['ordinal']}"
    if e["type"] == "record_job_attempt" and e["machine"] and e["state"] == "pending":
        return f"{e['app']}/{e['job']}.{e['run']}/{e['attempt']}"
    return None


# ── what counts ──

def table(folder):
    lines = (folder / "tries.tsv").read_text().rstrip("\n").split("\n")
    rows = [dict(zip(lines[0].split("\t"), line.split("\t"))) for line in lines[1:]]
    for row in rows:
        for name in ("sent", "answered", "label entry", "assigned", "started"):
            row[name] = None if row[name] == "None" else float(row[name])
    return rows


def ms(rows, end, begin="answered"):
    return [1000 * (r[end] - r[begin]) for r in rows if r[end] and r[begin]]


def line(values):
    return f"median {statistics.median(values):5.0f}, {min(values):5.0f} to {max(values):5.0f} ms ({len(values)})" if values else "nothing"


def judge(out):
    good = True

    def sentence(true, text):
        nonlocal good
        good &= bool(true)
        print(f"{'PASS' if true else 'FAIL'} {text}")

    for side in ("with", "without"):
        rows, result = table(out / side), json.loads((out / side / "result.json").read_text())
        print(f"---- {side} the fix, {' '.join((out / side / 'cluster/version.txt').read_text().split())}, leader {result['leader at the start']} and {result['leader after the tries']} after the tries, "
              f"load {min(float(r['load']) for r in rows)} to {max(float(r['load']) for r in rows)}, "
              f"compilers in {sum(r['compilers'] != '0' for r in rows)} tries, the clock moved by at most "
              f"{max(abs(float(r['clock moved ms'])) for r in rows)} ms")
        for kind in ("run", "pod"):
            mine = [r for r in rows if r["kind"] == kind]
            waits = ms(mine, "assigned")
            print(f"{kind}: answer to assignment   {line(waits)}")
            for name, some in (("to the leader", [r for r in mine if r["sent to"] == r["leader"]]), ("to another  ", [r for r in mine if r["sent to"] != r["leader"]])):
                print(f"     label sent {name} {line(ms(some, 'assigned'))}")
            print(f"     label entry to assignment {line(ms(mine, 'assigned', 'label entry'))}")
            print(f"     answer to container start {line(ms(mine, 'started'))}")
            print(f"     label request to answer   {line(ms(mine, 'answered', 'sent'))}")
            limit = LIMITS[side]
            enough = len(waits) == len(mine) == options.tries
            sentence(enough, f"{side}, {kind}: {len(waits)} of {options.tries} were assigned and measured")
            if not enough:
                continue
            if side == "with":
                sentence(statistics.median(waits) <= limit["median at most"], f"with, {kind}: the median is at most {limit['median at most']} ms")
                sentence(max(waits) <= limit["each at most"], f"with, {kind}: each is at most {limit['each at most']} ms")
            else:
                sentence(statistics.median(waits) >= limit["median at least"], f"without, {kind}: the median is at least {limit['median at least']} ms, so the check sees the fault")
        if side == "with":
            sentence(not result["not true"], f"with: everything else holds, (3) and (4) too {result['not true'] or ''}")
        else:
            print(f"without: not true of the rest: {result['not true'] or 'nothing'}")
    print("==== " + ("PASS" if good else "FAIL"))
    return good


if not options.read:
    options.out.mkdir(parents=True)
    for side, binary in (("with", options.with_fix), ("without", options.without_fix)):
        folder = options.out / side
        folder.mkdir()
        say(f"── {side} the fix")
        with Cluster("labellive", binary, folder / "cluster") as cluster:
            Side(cluster, folder).run()
sys.exit(not judge(options.out))
