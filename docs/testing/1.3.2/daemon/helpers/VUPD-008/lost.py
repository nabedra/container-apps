"""VUPD-008: a controller that is lost for good while an update is open. Start it with `run.sh BUILD gone OUT` of VUPD-006 and CASE:

    before         controller 2 is off before the update starts. Removed, and machine 6 joins with the old version. At the end 2 comes back
    daily          a controller is off, and the cluster's own daily check starts the update. Removed, and 6 joins with the new version
    none           controller 3 is lost while the first one downloads. Nobody does anything: worker 5 may become a controller. At the end 3 comes back
    moving         controller 2 is lost while it downloads itself. Removed, and 6 joins with the old version. The update is stopped, and
                   4 minutes later `nca update` is run
    moving-one     controller 3 is lost while it downloads itself, and 2 has moved. Removed, and 6 joins with the old version
    kills          the new version turns off every machine on which it starts. Nobody does anything: both workers may become controllers.
                   The update is stopped after the first one. At the end `nca update` is run and takes one more machine
    one            controller 2 is lost when it is the only one that has moved. Removed, and 6 joins with the new version
    leader         the leader is lost while the first one downloads. Removed, and 6 joins with the old version
    two            controller 2 is lost when 2 and 3 have moved. Removed, and 6 joins with the new version
    worker         worker 4 is off before the update starts, worker 5 is lost while it runs. Both removed, and 6 joins as a worker
    remove-before  as before, and nothing but the removal
    remove-one     as one, and nothing but the removal
    mixed          the leader is lost when controller 2 is the only one that has moved. Removed, and 6 joins with the old version. For VUPD-009
    change         as before, and the leader's daemon is restarted while machine 6 is being made a voter
    outside        the same losses with no update at all: what the others are compared with. It judges nothing

JUDGE=count prints PASS and FAIL. JUDGE=control is the negative control: a version from before the fix has to get stuck. After that the
script WAY_OUT, if there is one, runs on the machines. Otherwise the run judges nothing. EASY=1, for trials with a version from before the
fix: the update starts only when the lost controller is replaced, so that the whole check runs."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "1.3.1/daemon/helpers/VUPD-006"))
from live import (BUILD, CONTROLLERS, FROM, OUT, PREFIX, SUBNET, TARGET, ALL, Load, client, containers, downloads, events, invoke,  # noqa: E402
                  machine, now, number, same_tables, source, until)
import before  # noqa: E402

CASE, JUDGE = os.environ["CASE"], os.environ.get("JUDGE", "")
EASY = not JUDGE and os.environ.get("EASY")
SIZE = (BUILD / TARGET / "nca-linux-amd64").stat().st_size
TURN = CASE in ("moving", "moving-one", "kills")  # the lost controller had been given its turn
# s from the loss, or from the start of the update, until a person acts. In `mixed` a machine with the old version can only join
# while another one still has it.
WAIT = 270 if TURN else 210 if CASE != "mixed" else 10
PLAN = {  # when it is lost, which one, what a person does, the version on machine 6
    "before": ("before", 2, "remove join", FROM), "daily": ("before", None, "remove join", TARGET),
    "none": (0, 3, "", None), "moving": (0, 2, "remove join", FROM), "moving-one": (1, 3, "remove join", FROM), "kills": ("turn", 2, "", None),
    "one": (1, 2, "remove join", TARGET), "leader": (0, 1, "remove join", FROM),
    "two": (2, 2, "remove join", TARGET), "worker": ("before", 4, "remove join", TARGET),
    "remove-before": ("before", 2, "remove", None), "remove-one": (1, 2, "remove", None), "change": ("before", 2, "remove join", FROM), "mixed": (1, 1, "remove join", FROM)}
CUT = ("daily", "one", "leader", "mixed")  # the log is cut before, so machine 6 gets a snapshot
# What to do. In `none` nobody has to do anything, and it is enough to say what the update waits for.
DO = re.compile(r"\b(remove|join|add|replace|invite)" if CASE != "none" else r"\w+ \w+ \w+", re.I)
REMOVE = re.compile(r"\bremove\b", re.I)
ids, off, led, results = {}, {}, set(), []  # number: machine ID; number: when it was lost; those that led then
cli = 1  # the machine where `nca` is signed in


def say(*words):
    print(f"[{now() - began:6.1f} s]", *words)


def check(point, what, ok, detail=""):
    yes, no = ("PASS", "FAIL") if JUDGE else ("seen", "NOT seen")
    print(yes if ok else no, f"({point}) {what}" + (f": {detail}" if detail != "" else ""))
    results.append((point, what, bool(ok)))
    return bool(ok)


def step(point, what, run, *args):
    """A step that breaks is a sentence that was not observed."""
    try:
        return run(*args)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        check(point, what, False, f"{type(exc).__name__} {str(exc)[:600]}")
        return None


# ── what the cluster says ───────────────────────────────────────────────────────────────────────

class Voices:
    """Asks each controller four times a second who votes and whether there is a majority, and every 2 s what the update does."""

    def __init__(self, numbers):
        self.rows, self.updates, self.over = [], [], threading.Event()
        self.heard = set()
        for n in numbers:
            self.listen(n)

    def listen(self, n):
        if n not in self.heard:
            self.heard.add(n)
            threading.Thread(target=self.run, args=(n,), daemon=True).start()

    def run(self, n):
        c, late = client(n, "2s"), 0
        while not self.over.is_set():
            at = time.time()
            try:
                self.rows.append((time.time(), n, c._transport.request("GET", "/v3/cluster/status")))
                if at >= late:
                    self.updates.append((time.time(), n, c._transport.request("GET", "/v3/update")))
                    late = at + 2
            except Exception:  # noqa: BLE001
                self.rows.append((time.time(), n, None))
            self.over.wait(max(.02, at + .25 - time.time()))

    def gaps(self, since, until, least=1.0):
        """[(from, seconds)] without an answer that there is a majority, from any controller."""
        good = sorted(t for t, _, a in list(self.rows) if a and a["quorum_available"] and since <= t <= until)
        edges = [since] + good + [until]
        return [(a, b - a) for a, b in zip(edges, edges[1:]) if b - a >= least]


def ask(path):
    """The answer of the first controller that gives one."""
    for n in sorted(CONTROLLERS - set(off), key=lambda n: (n != anchor, n)):
        try:
            return client(n, "3s")._transport.request("GET", path)
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise last


def look(last=[None]):
    """Prints the state when it has changed, and returns it: (update, cluster, machines)."""
    try:
        update, cluster, machines = ask("/v3/update"), ask("/v3/cluster/status"), ask("/v3/machines")["items"]
    except Exception as exc:  # noqa: BLE001
        row = ("no answer", type(exc).__name__, str(exc)[:140])
        if row[:2] != (last[0] or ())[:2]:
            say(*row)
        last[0] = row
        return None
    numbers = {i: n for n, i in ids.items()}
    short = lambda i: numbers.get(i, i)
    row = (update["state"], update["reason"], "voters", sorted(map(short, cluster["voter_ids"])), "leader", short(cluster["leader_id"]),
           f"ready {cluster['voters_ready']} of {cluster['voters_target']}", cluster["voter_action"], cluster["voter_blocker"],
           {short(m["id"]): (m["daemon_version"], m["state"], m.get("raft_role") or m["role"]) for m in machines},
           {short(m["machine_id"]): (m["state"], m["reason"]) for m in update["machines"]})
    if row != last[0]:
        say(*row)
    last[0] = row
    return update, cluster, machines


def ended(voters):
    """The update is over, every machine runs the target and exactly these vote."""
    def over(update, cluster, machines):
        return (update["state"] == "idle" and not update["target"] and {m["daemon_version"] for m in machines} == {TARGET}
                and all(m["state"] == "active" for m in machines) and set(cluster["voter_ids"]) == {ids[n] for n in voters}
                and cluster["voters_ready"] == len(voters))
    return over


def moved_all(voters):
    """Every machine that is there runs the target and exactly these vote. The lost one keeps the update open."""
    def over(update, cluster, machines):
        here = [m for m in machines if m["id"] not in {ids[n] for n in off}]
        return ({m["daemon_version"] for m in here} == {TARGET} and all(m["state"] == "active" for m in here)
                and set(cluster["voter_ids"]) == {ids[n] for n in voters} and cluster["voters_ready"] == len(voters))
    return over


def watch(seconds, over):
    """Until `over`, at most so long. Returns when it was, or None."""
    end = now() + seconds
    while now() < end:
        seen = look()
        if seen and over(*seen):
            return time.time()
        time.sleep(1)
    return None


def advice(value, machine_id, what=DO):
    """Every text of an answer that says what to do about this machine, with its ID in it or beside it."""
    if isinstance(value, dict):
        mine = value.get("machine_id") == machine_id
        return [t for v in value.values() for t in ([v] if mine and isinstance(v, str) and what.search(v) else advice(v, machine_id, what))]
    if isinstance(value, list):
        return [t for v in value for t in advice(v, machine_id, what)]
    return [value] if isinstance(value, str) and machine_id in value and what.search(value) else []


def reason(update):
    """Why it is stopped, if that names the lost machine and says how to try again."""
    why = update["reason"] or ""
    return [why] if update["state"] == "stopped" and ids[lost] in why and "nca update" in why else []


def shown():
    """What a person reads."""
    return {what: machine(cli, what) for what in ("nca update status", "nca cluster status")}


# ── what happens to the machines ────────────────────────────────────────────────────────────────

def lose(n):
    if ask("/v3/cluster/status")["leader_id"] == ids[n]:
        led.add(n)
    invoke("docker", "update", "--restart", "no", f"{PREFIX}-m{n}")
    invoke("docker", "stop", "-t", "0", f"{PREFIX}-m{n}")
    off[n] = time.time()
    say(f"machine {n} is off:", invoke("docker", "inspect", "-f", "{{.State.Status}}", f"{PREFIX}-m{n}"))


def turn_off_with(version):
    """A version that ends the machine on which it starts: the service of each machine turns it off just before."""
    script = f"""#!/bin/sh
/usr/local/bin/nca version | grep -qF "nca {version} " && systemctl --force --force poweroff
exit 0
"""
    for n in sorted(ALL):
        invoke("docker", "update", "--restart", "no", f"{PREFIX}-m{n}")
        machine(n, "mkdir -p /etc/systemd/system/nca.service.d; printf %s \"$1\" >/usr/local/bin/turn-off; chmod 755 /usr/local/bin/turn-off; "
                   "printf '[Service]\\nExecStartPre=/usr/local/bin/turn-off\\n' >/etc/systemd/system/nca.service.d/turn-off.conf; systemctl daemon-reload", script)
        threading.Thread(target=turned_off, args=(n,), daemon=True).start()


def turned_off(n):
    subprocess.run(["docker", "wait", f"{PREFIX}-m{n}"], capture_output=True)
    off_ever.setdefault(n, time.time())
    off.setdefault(n, off_ever[n])
    say(f"machine {n} has turned itself off:", invoke("docker", "inspect", "-f", "{{.State.Status}}", f"{PREFIX}-m{n}"))


def back(n):
    say(f"machine {n} comes back with its data")
    invoke("docker", "start", f"{PREFIX}-m{n}")
    until("systemd", lambda: subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "systemctl", "is-active", "docker"], capture_output=True).returncode == 0, 60)


def remove(n):
    say(f"nca machine remove {ids[n]} --force:", machine(cli, f"nca machine remove {ids[n]} --force") or "done")
    CONTROLLERS.discard(n)


def invited(version, role="controller"):
    """The program on machine 6, and a token for it."""
    invoke("docker", "cp", BUILD / version / "nca-linux-amd64", f"{PREFIX}-m6:/root/nca-linux-amd64")
    machine(6, "install -m 755 /root/nca-linux-amd64 /usr/local/bin/nca")
    return json.loads(machine(cli, f"nca --json machine invite --role {role}"))["value"]


def join(version, role="controller", token=None):
    """Machine 6, which has never been in the cluster."""
    token = token or invited(version, role)
    done = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m6", "nca", "--json", "join", "--peer", f"{SUBNET}.{10+anchor}:7400", "--token-stdin",
                           "--advertise", f"{SUBNET}.16:7400"], input=token + "\n", capture_output=True, text=True, timeout=240)
    until("machine 6 in the list", lambda: [ids.update({6: m["id"]}) for m in ask("/v3/machines")["items"] if number(m["address"]) == 6], 60)
    say(f"machine 6 joined as {role} with {version}, exit {done.returncode}:", done.stderr.strip()[-300:])
    ALL.add(6)
    if role == "controller":
        CONTROLLERS.add(6)
        voices.listen(6)


def cut_log():
    """More entries than the 10,000 after which a controller writes a snapshot and cuts its log."""
    at = now()

    def write(k):
        with client(anchor, "60s") as c:
            for i in range(960):
                c.quotas.set({"load": f"v{k}"}, pods=i + 1)
    threads = [threading.Thread(target=write, args=(k,)) for k in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    say(f"11,520 entries written in {now() - at:.0f} s")


def moved():
    return {n for n, rows in downloads(TARGET).items() if any(r["phase"] == "end" and r["complete"] for r in rows)}


def hold(k, seconds):
    """Until k machines have the target and the next one downloads slowly."""
    until(f"{k} downloads", lambda: len(moved()) == k, 200, .1)
    source("rate", SIZE // seconds)
    until("the next download", lambda: len(downloads(TARGET)) > k, 200, .1)
    say("have it", sorted(moved()), "| downloads slowly", sorted(set(downloads(TARGET)) - moved()))


def sign_in(n):
    """`nca` on machine n with the sign-in of the first machine."""
    files = subprocess.run(["docker", "exec", f"{PREFIX}-m{cli}", "tar", "c", "-C", "/root", ".config/nca"], capture_output=True, check=True).stdout
    subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m{n}", "tar", "x", "-C", "/root"], input=files, check=True)
    machine(n, f"sed -i 's/{SUBNET}[.]{10+cli}:/{SUBNET}.{10+n}:/g' /root/.config/nca/*.json; nca update status >/dev/null")


def restart_in_the_change(n):
    """The daemon of machine n restarts as soon as it begins to copy its state to a new voter."""
    invoke("docker", "exec", "-d", f"{PREFIX}-m{n}", "sh", "-c", """journalctl -fu nca -n 0 -o cat | while read -r line; do
case $line in *"members: AddNodes("*) date +%s.%N >/run/restarted; systemctl restart nca; break ;; esac; done""")


def restarted(n):
    """When that was, or None."""
    text = machine(n, "cat /run/restarted 2>/dev/null || true")
    return float(text) if text else None


# ── afterwards: the votes and the restarts, from the journals of raft and systemd ───────────────

def history():
    """Every change of the voting group, every restart of a daemon and every move, with their times."""
    adds, asked, settled, stops = [], [], [], []
    by_raft = {int(i): n for n, i in ids.items()}
    for n in sorted(set(ids) - set(off)):
        for line in machine(n, "journalctl -q -u nca -o short-unix --no-pager").splitlines():
            t = line.split(" ", 1)[0]
            if "ChangeMembership" in line and (m := re.search(r"members: AddNodes\(\{(\d+):", line)):
                adds.append((float(t), by_raft.get(int(m[1]))))
            elif "ChangeMembership" in line and (m := re.search(r"members: ReplaceAllVoters\(\{([\d, ]*)\}\)", line)):
                asked.append((float(t), frozenset(by_raft.get(int(v)) for v in m[1].split(","))))
            elif m := re.search(r"voting group confirmed .*?proposed=\{(.*?)\} ", line):
                settled.append((float(t), frozenset(by_raft.get(int(v)) for v in re.findall(r"\d+", m[1]))))
            elif m := re.search(r"second step of change_membership: Ok.*?membership:\{voters:\[(.*?)\], learners", line):
                settled.append((float(t), frozenset(by_raft.get(int(v)) for v in re.findall(r"(\d+):BasicNode", m[1]))))
            elif "systemd[1]: Stopping nca.service" in line:
                stops.append((float(t), n))
    for rows in (adds, asked, settled, stops):
        rows.sort()
    changes = []
    for t, voters in asked:
        old = ([v for s, v in settled if s < t] or [frozenset()])[-1]
        start = min([a for a, n in adds if n in voters - old and a <= t], default=t)
        # The raft library says so only when two members change at once, and the daemon says it in its own words. The answers of the
        # controllers are a quarter of a second late, and they are always there.
        heard = [s for s, n, a in list(voices.rows) if s >= t and a and set(a["voter_ids"]) == {ids[k] for k in voters if k}]
        end = next((s for s, v in settled if s >= t and v == voters), min(heard, default=None))
        if not any(c["voters"] == voters and c["end"] == end for c in changes):
            changes.append(dict(voters=voters, old=old, start=start, end=end))
    numbers = {i: n for n, i in ids.items()}
    done = {numbers.get(e["data"].get("machine_id")): e["timestamp"] / 1000 for e in events(client(anchor)) if e["type"] == "update.machine_updated"}
    # The leader says "updating" before the download begins. Take what came first.
    said = {}
    for t, _, answer in sorted(voices.updates, key=lambda r: r[0]):
        for m in answer["machines"]:
            if m["state"] == "updating":
                said.setdefault(numbers.get(m["machine_id"]), t)
    moves = {}
    for n, rows in downloads(TARGET).items():
        grant = min([r["t"] - r.get("seconds", 0) for r in rows] + [said.get(n, float("inf"))])
        end = done.get(n, off_ever.get(n))  # one that is lost does not move any more
        moves[n] = dict(grant=grant, stop=next((t for t, m in stops if m == n and t >= grant), None), end=end)
    return changes, moves, stops, settled


def judge_changes(loss, tester=None):
    """(3) and the half of (4) that the journals show."""
    changes, moves, stops, settled = history()
    zero = time.time() - (now() - began)
    at = lambda t: None if t is None else round(t - zero, 2)
    late = [c for c in changes if c["end"] is None or c["end"] > loss]
    for c in changes:
        print("vote:", sorted(c["old"]), "->", sorted(c["voters"], key=str), "from", at(c["start"]), "to", at(c["end"]), "s")
    controllers = {1, 2, 3} | (CONTROLLERS & {5, 6})
    for n, m in sorted(moves.items(), key=lambda x: x[1]["grant"]):
        print(f"move: machine {n}", "(controller)" if n in controllers else "(worker)", "told at", at(m["grant"]), "restarted at", at(m["stop"]), "done at", at(m["end"]), "s")
    print("restarts of daemons:", [(n, at(t)) for t, n in stops])
    far = float("inf")
    meet = [(n, sorted(c["voters"], key=str)) for c in changes for n, m in moves.items()
            if n in controllers and c["start"] < (m["end"] or far) and m["grant"] < (c["end"] or far)]
    check(3, "no controller moves while the voting group changes, and no change starts while one moves", not meet and all(c["end"] for c in changes), meet or f"{len(late)} changes after the loss")
    if tester:
        hit = [c for c in changes if c["start"] <= tester <= (c["end"] or far)]
        check(3, "control: the restart that the tester made in the middle of the change is found there", len(hit) == 1, at(tester))
        # Is this run a test of the repair? Only if the copy to machine 6 was under way, and an older controller had no turn yet.
        copying = [c for c in hit if 6 in c["voters"] - c["old"]]
        leader = next((n for t, n in stops if abs(t - tester) < 2), None)
        waiting = [n for n in sorted({1, 2, 3} - set(off_ever) - {leader}) if moves.get(n, {}).get("grant", far) > tester]
        print("MOMENT", "HIT" if copying and waiting else "MISSED", f"the leader, machine {leader}, restarted at {at(tester)} s;",
              "the copy to machine 6 was under way:", [(at(c["start"]), at(c["end"])) for c in copying], "| waiting for their turn:", {n: at(moves.get(n, {}).get("grant")) for n in waiting})
    bad = []
    for n, m in moves.items():
        if n not in controllers or not m["stop"]:
            continue
        voters = ([v for s, v in settled if s <= m["stop"]] or [frozenset({1, 2, 3})])[-1]
        left = voters - {n} - {k for k, t in off.items() if t < m["stop"]}
        if n in voters and len(left) <= len(voters) / 2 and len(voters) > 2:
            told = any(t > m["grant"] for t in off.values())
            print(f"machine {n} restarted with {sorted(left)} of {sorted(voters)} left;", "it was told before the loss" if told else "it was told AFTER the loss")
            if not told:
                bad.append(n)
    check(4, "no controller that was told to move after the loss restarts when that leaves no majority", not bad, bad)
    return moves, settled


def probed(since, until):
    """The probe's syncs that met this time: [(when, seconds, seconds of it in this time)]."""
    rows = [tuple(map(float, line.split("\t"))) for line in Path(os.environ["PROBE"]).read_text().splitlines()[1:] if line.count("\t") == 1]
    return [(t, s, min(t + s, until) - max(t, since)) for t, s in rows if t < until and t + s > since]


def judge_majority(since, until, loss, leader, moves, settled, tester):
    """(4): what the controllers said, four times a second."""
    bad, seen = [], voices.gaps(since, until)
    for start, seconds in seen:
        limit, why = 3, "nothing"
        for n, m in moves.items():
            if n in CONTROLLERS | {1, 2, 3} and m["stop"] and start - 1 <= m["stop"] <= start + seconds:
                voters = ([v for s, v in settled if s <= m["stop"]] or [frozenset({1, 2, 3})])[-1]
                if len(voters) == 2 or m["grant"] < loss < m["stop"]:
                    limit, why = 15, f"machine {n} restarted, " + ("one of two" if len(voters) == 2 else "told before the loss")
        if leader and start - 1 <= loss <= start + seconds or tester and start - 1 <= tester <= start + seconds:
            limit, why = 30, "the leader was lost" if not tester else "the tester restarted the leader"
        print(f"no majority heard for {seconds:.1f} s at {start - loss:.1f} s after the loss; explained by: {why}")
        syncs = probed(start, start + seconds)
        print("  the probe meanwhile, (s after the loss, s it took, s of that in the gap):", [(round(t - loss, 1), round(s, 2), round(i, 2)) for t, s, i in syncs if s >= .2] or f"{len(syncs)} syncs, none of 0.2 s")
        if seconds > limit:
            bad.append((round(start - loss, 1), round(seconds, 1), why))
            print("RUNNER", "PROVEN" if any(i >= 1 for _, _, i in syncs) else "NOT PROVEN", f"for the gap of {seconds:.1f} s: a sync of the probe with 1 s or more inside it")
    answers = sum(1 for _, _, a in voices.rows if a)
    check(4, "a majority is always there, but for what the loss explains", not bad and answers > 100, bad or f"{answers} answers, {len(seen)} gaps of 1 s or more")


def judge_words(loss, acted):
    """(7): from 2.5 minutes after the loss or the start, or 4 where it had its turn, until a person acts or the replacement votes."""
    gone = ids[lost]
    window = lambda rows: [(t, n, a) for t, n, a in rows if a and loss + (240 if TURN else 150) <= t < acted]
    stops = set()  # the reasons of a stopped update, which may take the place of the sentence
    for what, rows in (("GET /v3/update", window(voices.updates)), ("GET /v3/cluster/status", window(voices.rows))):
        good = [advice(a, gone) or (reason(a) if "update" in what else []) for _, _, a in rows]
        stops |= {t for _, _, a in rows if "update" in what for t in reason(a)}
        texts = sorted({t for g in good for t in g})
        check(7, f"{what} says what it waits for and what to do, on every controller", rows and sum(map(bool, good)) >= .95 * len(good),
              f"{sum(map(bool, good))} of {len(rows)} answers: {texts[:3]}")
        check(7, f"{what} says it in one sentence", texts and all(len(t) <= 300 and len(re.findall(r"[.!?](?:\s|$)", t)) <= 1 for t in texts))
    for what, text in words.items():
        lines = [line for line in text.splitlines() if gone in line and not line.startswith("voter_") and (DO.search(line) or "update" in what and any(t in line for t in stops))]
        check(7, f"`{what}` says it too", lines, lines[:2] or text[:400])


def judge_quiet(moves):
    """(7): no status asks to remove a controller that only restarts for the update, or one that was lost a moment ago."""
    spans = [(n, m["grant"], m["end"] + 60, "moves") for n, m in moves.items() if n in CONTROLLERS and n not in off_ever and m["end"]]
    spans += [(n, t, t + (140 if TURN else 50), "was just lost") for n, t in list(off_ever.items())]
    asked, bad = 0, []
    for n, since, until, why in spans:
        rows = [(t, a) for t, _, a in voices.rows + voices.updates if a and since <= t <= until]
        asked += len(rows)
        bad += [(n, why, round(t - since, 1), text) for t, a in rows for text in advice(a, ids[n], REMOVE)]
    print("nobody may ask to remove:", [(n, why, f"for {until - since:.0f} s") for n, since, until, why in spans])
    check(7, "no status asks to remove a controller that moves as it should, or a machine that was lost a moment ago", asked > 100 and not bad, bad[:3] or f"{asked} answers")


def judge_stop(loss, since, until, voters, text, moves):
    """(1) of `moving` and `kills`: the update is stopped between these times, and nobody else had a turn since the loss."""
    rows = [a for t, _, a in voices.updates if a and since <= t < until]
    good = [t for a in rows for t in reason(a)]
    check(1, "the update is stopped, and the reason names the lost machine and `nca update`", rows and len(good) >= .95 * len(rows),
          f"{len(good)} of {len(rows)} answers in {until - since:.0f} s: {sorted(set(good))[:2] or sorted({(a['state'], a['reason']) for a in rows}, key=str)[:3]}")
    check(1, "`nca update status` shows that reason", good and any(t in text for t in set(good)), "" if good else text[:400])
    votes = [set(a["voter_ids"]) == {ids[n] for n in voters} for t, _, a in voices.rows if a and since <= t < until]
    check(1, "three controllers vote in that time", len(voters) == 3 and votes and sum(votes) >= .95 * len(votes), f"{sum(votes)} of {len(votes)} answers")
    others = {n: round(m["grant"] - loss, 1) for n, m in moves.items() if n != lost and m["grant"] < until}
    check(1, "no other machine was given a turn or got the new version", not others, f"s after the loss: {others}" if others else "")


def judge_load(loss_mono, gaps):
    for name, (summary, rows) in load.stop().items():
        if name != "deploy":
            print("requests", {k: summary[k] for k in ("sent", "ok", "failures", "max_ms")},
                  "failed at s after the loss:", [round(r["mono"] - loss_mono, 1) for r in rows if not r["ok"]][:20])
            check(5, "every request is answered 200 within 2 s, 20 a second", summary["sent"] == summary["ok"] > 1000, f"{summary['ok']} of {summary['sent']}")
            continue
        print("deploys", {k: summary[k] for k in ("sent", "deploy_ok", "ready", "max_deploy_ms", "max_ready_ms", "errors")})
        waits = lambda r: any(a - 1 <= r["wall"] <= a + s for a, s in gaps)
        slow = [(r["n"], r["deploy_ms"]) for r in rows if not r["deploy_ok"] or r["deploy_ms"] > (30000 if waits(r) else 10000)]
        check(5, "every deploy is accepted within 10 s, one each 5 s", len(rows) > 20 and not slow and not summary["unfinished"], slow[:5] or f"{summary['deploy_ok']} of {summary['sent']}")
        near = lambda r: any(t - 60 <= r["wall"] <= t + 90 for t in off_ever.values())
        late = [(r["n"], r.get("ready_state"), r.get("ready_ms")) for r in rows if not (r.get("ready") and r["ready_ms"] <= 60000)]
        print("not ready within 60 s:", late, "| those sent near a loss:", [r["n"] for r in rows if near(r)][:1], "to", [r["n"] for r in rows if near(r)][-1:])
        exempt = {r["n"] for r in rows if near(r)}
        check(5, "and ready within 60 s, those near the loss aside", not [r for r in late if r[0] not in exempt], [r for r in late if r[0] not in exempt])


def kept(old, skip):
    """(6): the containers of the apps that nobody deployed, on the machines that were never lost."""
    pick = lambda rows: {b["id"]: (b["m"], b["started"], b["restarts"], b["state"]) for b in rows if b["app"] in ("web", "front") and b["m"] not in skip}
    first, last = pick(old), pick(containers())
    return len(first), [v for i, v in first.items() if last.get(i) != v]


# ── the runs ────────────────────────────────────────────────────────────────────────────────────

def prepare():
    global cli, anchor, voices, load, lost, off_ever
    off_ever = {}
    anchor = 1
    for m in ask("/v3/machines")["items"]:
        ids[number(m["address"])] = m["id"]
    leader = next(n for n, i in ids.items() if i == ask("/v3/cluster/status")["leader_id"])
    cli = next(n for n in sorted(CONTROLLERS) if subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "nca", "update", "status"], capture_output=True).returncode == 0)
    lost = PLAN.get(CASE, (0, 2))[1] or next(n for n in (2, 3) if n not in (cli, leader))
    say(f"{FROM} -> {TARGET}, case {CASE}: leader {leader}, nca is signed in on {cli}, machine {lost} will be lost")
    anchor = cli
    if CASE in CUT:
        cut_log()
        assert ids[leader] == ask("/v3/cluster/status")["leader_id"], "the lead changed"
    if lost == cli:
        anchor = 3
        sign_in(3)
        cli = 3
    with client(anchor) as c:
        c.quotas.set({"team": "blue"}, cpu=20, pods=40)
        c.deploy(before.web(), before.front()).wait_ready(timeout="180s")
    voices = Voices(CONTROLLERS)
    load = Load("gone")
    load.route("route", "web.test", 5 if CASE in ("leader", "mixed", "outside") else 1)  # an ingress machine that stays
    load.start("deploy", "deploy", "--endpoint", f"https://{SUBNET}.{10+anchor}:7400", "--interval", "5")
    time.sleep(30)
    return leader


def start():
    try:
        say("nca update:", " / ".join(machine(cli, "nca update").splitlines()[:4]))
    except Exception as exc:  # noqa: BLE001
        say("nca update was refused:", str(exc)[-400:])


def main():
    global words, first_boxes, lost
    leader = prepare()
    old = first_boxes = containers()
    voters = set(CONTROLLERS)
    assert CASE not in ("leader", "mixed") or lost == leader
    when, _, act, version = PLAN[CASE]
    begun = time.time()
    source("publish", BUILD / TARGET)
    if when == "before":
        lose(lost)
        off_ever[lost] = off[lost]
        until("it is seen", lambda: (s := look()) and any(m["state"] != "active" for m in s[2]), 60, 1)
        if CASE == "daily":
            due = ask("/v3/update")["next_check"] / 1000
            say(f"no client starts it: the daily check is due in {due - time.time():.0f} s")
            until("the daily check", lambda: ask("/v3/update")["target"], due - time.time() + 90, 1)
            check(1, "the cluster's own check starts it within 60 s of its time", time.time() - due <= 60, f"{time.time() - due:.0f} s")
        elif not EASY:
            start()
        waits_from = time.time()
        if CASE == "worker":
            until("the first download", lambda: downloads(TARGET), 60, .1)
            lose(5)
            off_ever[5] = off[5]
    elif when == "turn":
        turn_off_with(TARGET)
        start()
        until("a machine is lost", lambda: off, 200, .1)
        lost = next(iter(off))
        waits_from = off[lost]
    else:
        if when == 0:
            source("rate", SIZE // 40)
        if not EASY or TURN:
            start()
            hold(when, 40)
            assert not TURN or lost in set(downloads(TARGET)) - moved(), "another machine has its turn"
        lose(lost)
        off_ever[lost] = waits_from = off[lost]
    source("rate", 8000000)
    loss = off[lost]
    leads = lost in led
    stop = None  # since when the update has to be stopped, until when, and what `nca update status` said then
    if act:
        # The version from before the fix stops such an update after 10 minutes. A trial waits for that.
        if EASY and TURN:
            say("1.3.1 stopped it:", bool(watch(900, lambda *s: s[0]["state"] == "stopped")))
        early = watch(10 if EASY and TURN else WAIT, lambda *s: s[0]["state"] == "idle")
        say("it ended before anybody did anything" if early else "it waits")
        words = shown() if not early else {}
        for what, text in words.items():
            print(f"--- {what}\n{text}\n---")
        acted = time.time()
        tester = None
        token = None
        if CASE == "change":
            # Machine 6 has to be there before the leader gives the next turn. So all but the joining itself is done before the removal.
            token = invited(version)
            restart_in_the_change(leader)
        for n in sorted(off):
            remove(n)
        if "join" in act:
            join(version, "worker" if CASE == "worker" else "controller", token)
        if CASE != "worker":
            voters = voters - {lost} | ({6} if "join" in act else set())
        if CASE == "moving":
            joined = time.time()
            watch(240, lambda *_: False)
            stop = joined + 60, time.time(), machine(cli, "nca update status")
            start()
        elif EASY:
            say("the voters are there:", bool(watch(60, lambda u, c, m: set(c["voter_ids"]) == {ids[n] for n in voters} and c["voters_ready"] == len(voters))))
            start()
        done, limit = time.time(), 600 if JUDGE == "control" else 300
        over = watch(limit, ended(voters))
        if CASE == "change":
            tester = restarted(leader)
            check(3, "control: the leader was restarted while machine 6 was being made a voter", tester)
        check(1, "every machine runs the new version and the update is over within 3 minutes of the last command, with nobody touching a program",
              over and over - done <= 180, over and f"{over - done:.0f} s after it, {over - loss:.0f} s after the loss")
    else:
        early, tester, acted = None, None, None
        watch(WAIT, lambda *s: False)
        words = shown()
        for what, text in words.items():
            print(f"--- {what}\n{text}\n---")
        spares = {4, 5} if CASE == "kills" else {5}
        if EASY and TURN:
            # The version from before the fix stops the update after 10 minutes, and gives no worker a vote while it is open or stopped.
            say("1.3.1 stopped it:", bool(watch(900, lambda *s: s[0]["state"] == "stopped")))
            remove(lost)
            join(FROM)
            spares = {6}
        voted = watch(500 - WAIT, lambda u, c, m: {ids[n] for n in spares} & set(c["voter_ids"]) and ids[lost] not in c["voter_ids"])
        spare = next((n for n in spares if ids[n] in ask("/v3/cluster/status")["voter_ids"]), min(spares))
        acted = voted or time.time()
        check(1, "the worker votes in the place of the lost controller within 7 minutes of the loss, and nobody did anything", voted and voted - loss <= 420, voted and f"{voted - loss:.0f} s")
        voters = voters - {lost} | {spare}
        CONTROLLERS.discard(lost)
        CONTROLLERS.add(spare)
        voices.listen(spare)
        if CASE == "kills":
            watch(300, lambda *_: False)
            stop = acted, time.time(), machine(cli, "nca update status")
            check(1, "no other machine is lost", set(off_ever) == {lost}, sorted(off_ever))
        else:
            if EASY:
                start()
            over = watch(300, moved_all(voters))
            check(1, "and 3 minutes later every machine that is there runs the new version", over and voted and over - voted <= 180, over and voted and f"{over - voted:.0f} s")
    if JUDGE == "control":
        return control(waits_from, acted, early)
    if CASE != "kills":
        time.sleep(65)
    calm = time.time()
    # ── what the record asks ──
    step(2, "the voters", lambda: check(2, "exactly the controllers that are there vote", set(ask("/v3/cluster/status")["voter_ids"]) == {ids[n] for n in voters}, sorted(voters)))
    at, differ, count = same_tables()
    check(2, "every table is the same on all of them", at and not differ and count > 50, f"{count} tables at entry {at}, not the same: {differ}")
    if CASE in CUT:
        got = machine(6, "journalctl -q -u nca -o cat --no-pager | grep -c 'install full snapshot' || true")
        check(2, "the machine that joined got a snapshot, and no controller refused one", int(got) > 0 and not refused(), f"{got} times {refused()}")
    moves, settled = step(3, "the changes", judge_changes, loss, tester) or ({}, [])
    if stop:
        step(1, "the stop", judge_stop, loss, *stop[:2], voters, stop[2], moves)
    step(4, "the majority", judge_majority, begun, calm, loss, leads, moves, settled, tester)
    if CASE not in ("worker", "two", "mixed") and not early:
        step(7, "the words", judge_words, waits_from, acted)
    if CASE != "mixed":
        step(7, "the quiet", judge_quiet, moves)
    if act:
        numbers = {ids[n] for n in off_ever}
        texts = [t for a in (ask("/v3/update"), ask("/v3/cluster/status")) for i in numbers for t in advice(a, i)]
        check(7, "when it is over nothing asks for the lost machine", not texts, texts)
    if CASE == "before":
        step(8, "the return", return_removed, voters)
    if CASE == "none":
        step(8, "the return", return_kept, voters)
    gaps = voices.gaps(begun, time.time())
    step(5, "the load", judge_load, loss - time.time() + now(), gaps)
    whole, broken = kept(old, set(off_ever))
    check(6, "no pod of an app that nobody deployed stopped, moved or restarted, on the machines that were not lost", whole >= 3 and not broken, broken or f"{whole} containers")
    if CASE == "before":
        step(6, "the controls of the comparisons", spoil, old)
    if CASE == "kills":
        start()
        again = time.time()
        watch(180, lambda *_: len(off) > 1)
        time.sleep(1)
        check(1, "control: after `nca update` one more machine is lost within 3 minutes, so this version still ends machines", len(off) == 2, {n: f"{t - again:.0f} s" for n, t in off.items() if t > again})
    print("events:", [(e["type"], next((n for n, i in ids.items() if i == (e.get("data") or {}).get("machine_id")), None)) for e in events(client(anchor)) if e["type"].startswith("update.")])


def refused():
    """The controllers whose journal says that a snapshot could not be installed."""
    return [n for n in sorted(CONTROLLERS) if int(machine(n, "journalctl -q -u nca -o cat --no-pager | grep -c 'snapshot install failed' || true"))]


def spoil(old):
    _, differ, _ = same_tables(spoiled=anchor)
    check(2, "control: one changed row in a copy of one controller is found", differ == ["quota"], differ)
    box = next(b for b in containers("web") if b["m"] not in off_ever)
    machine(box["m"], 'docker restart -t 0 "$1"', box["id"])
    _, broken = kept(old, set(off_ever))
    check(6, "control: one container that is restarted by hand is found", len(broken) == 1, broken)


def told(n):
    """What the daemon of a machine that came back says of itself."""
    text = machine(n, 'nca version; systemctl show -P ActiveState -P NRestarts nca | tr "\\n" " "; docker ps -q | wc -l; journalctl -q -u nca -n 400 -o cat --no-pager')
    head, lines = text.splitlines()[:2], text.splitlines()[2:]
    return " | ".join(head), sorted({re.sub(r"^\S+Z\s+|\(request \S+\)|\d{4,}", "", line)[:200] for line in lines if re.search(r"WARN|ERROR", line)})[:6]


def return_removed(voters):
    """The machine that was removed and replaced is started again with everything it had."""
    old = set(ask("/v3/cluster/status")["voter_ids"])
    back(lost)
    time.sleep(90)
    update, cluster, machines = until("an answer", look, 20)
    say("the machine that was removed says:", *told(lost))
    check(8, "a machine that comes back after it was replaced does not get in again: it is not in the list and has no vote",
          ids[lost] not in {m["id"] for m in machines} and set(cluster["voter_ids"]) == old == {ids[n] for n in voters} and update["state"] == "idle")
    at, differ, _ = same_tables()
    check(8, "and the controllers stay the same", at and not differ, differ)


def return_kept(voters):
    """The machine that was replaced and not removed is started again with everything it had."""
    look()
    back(lost)
    at = time.time()
    del off[lost]
    over = watch(240, ended(voters))
    say("the machine that was replaced says:", *told(lost))
    check(8, "a machine that comes back after it was replaced moves too, has no vote, and the update is over within 3 minutes", over and over - at <= 180, over and f"{over - at:.0f} s")
    entry, differ, _ = same_tables()
    check(8, "and the controllers stay the same", entry and not differ, differ)


def control(waits_from, acted, early):
    """The version from before the fix."""
    judge_words(waits_from, acted)
    stuck = {
        "(1) reads FAIL: 10 minutes after the last command the update is still open": not early and any(p == 1 and not ok for p, _, ok in results) and ask("/v3/update")["state"] == "updating",
        "(7) reads FAIL: nothing says what to do": all(not ok for p, w, ok in results if p == 7),
    }
    for what, ok in stuck.items():
        print("CONTROL", "holds" if ok else "does NOT hold", what)
    if script := os.environ.get("WAY_OUT"):
        say("the way out of docs/api/v3.md")
        env = {**os.environ, "ANCHOR": str(anchor), "NEW": str(BUILD / TARGET / "nca-linux-amd64")}
        text = invoke("bash", script, env=env, timeout=600)
        print(text)
        last = float(text.split()[-1])
        over = watch(300, ended(set(CONTROLLERS)))
        over = over if over and over - last <= 300 else None
        print("WAY OUT", "holds" if over else "does NOT hold", over and f"over {over - last:.0f} s after the last command")
        at, differ, count = same_tables()
        whole, broken = kept(first_boxes, set(off_ever))
        print("WAY OUT", "holds" if at and not differ and not broken else "does NOT hold", f"{count} tables, not the same: {differ}; {whole} containers, others: {broken}")
        return all(stuck.values()) and over and at and not differ and not broken
    return all(stuck.values())


def outside():
    """The same losses with no update."""
    leader = prepare()
    old = containers()
    lose(3)
    off_ever[3] = off[3]
    voted = watch(480, lambda u, c, m: ids[5] in c["voter_ids"] and ids[3] not in c["voter_ids"])
    say("worker 5 votes in its place:", voted and f"{voted - off[3]:.0f} s after the loss")
    CONTROLLERS.discard(3)
    CONTROLLERS.add(5)
    voices.listen(5)
    back(3)
    at = off.pop(3)
    time.sleep(60)
    look()
    say("machine 3, replaced and not removed, says:", *told(3))
    say("machine 2 is lost and removed, and nobody joins")
    lose(2)
    off_ever[2] = off[2]
    time.sleep(20)
    remove(2)
    watch(60, lambda u, c, m: ids[2] not in c["voter_ids"])
    time.sleep(20)
    look()
    back(2)
    time.sleep(60)
    look()
    say("machine 2, removed, says:", *told(2))
    say("machine 6 joins, and the leader's daemon is restarted in that change. Then the leader is lost")
    restart_in_the_change(leader)
    join(FROM)
    watch(60, lambda u, c, m: ids[6] in c["voter_ids"] and c["voters_ready"] == 3)
    tester = restarted(leader)
    sign_in(6)
    globals().update(cli=6, anchor=6)
    time.sleep(20)
    leader = next(n for n, i in ids.items() if i == ask("/v3/cluster/status")["leader_id"])
    if leader == 6:
        sign_in(5)
        globals().update(cli=5, anchor=5)
    say("the leader now:", leader)
    lose(leader)
    off_ever[leader] = off[leader]
    watch(60, lambda *_: False)
    for start, seconds in voices.gaps(at - 10, time.time()):
        print(f"no majority heard for {seconds:.1f} s,", {n: round(start - t, 1) for n, t in off_ever.items()}, "s after each loss")
    changes, _, stops, _ = history()
    print("the restart of the tester is in a change:", tester, [c for c in changes if tester and c["start"] <= tester <= (c["end"] or tester)])
    for ch in changes:
        print("vote:", sorted(ch["old"], key=str), "->", sorted(ch["voters"], key=str), "took", ch["end"] and round(ch["end"] - ch["start"], 2), "s")
    print("containers that are not as before:", kept(old, set(off_ever)))
    for name, (summary, rows) in load.stop().items():
        fields = ("sent", "ok", "failures", "max_ms") if name != "deploy" else ("sent", "deploy_ok", "ready", "max_deploy_ms", "max_ready_ms", "errors")
        print(name, {k: summary[k] for k in fields})
        good = lambda r: r["ok"] if name != "deploy" else r["deploy_ok"] and r.get("ready")
        print("  not good, at s after each loss:", [{n: round(r["wall"] - t) for n, t in off_ever.items()} for r in rows if not good(r)][:12])


began = now()
first_boxes = []
try:
    if CASE == "outside":
        ok = outside() or True
    else:
        ok = main()
except Exception as exc:  # noqa: BLE001
    traceback.print_exc()
    ok = check(0, "the run came to its end", False, f"{type(exc).__name__} {str(exc)[:600]}")
missing = [f"({p}) {w}" for p, w, good in results if not good]
if JUDGE == "control":
    print("the control", "holds" if ok else "does NOT hold")
elif CASE != "outside":
    ok = not missing and len(results) > 10
    print(f"{len(results)} sentences, not observed: {missing}")
if not JUDGE:
    print("This run judges nothing.")
sys.exit(not ok)
