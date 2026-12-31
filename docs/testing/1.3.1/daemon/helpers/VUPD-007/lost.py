"""A machine that is lost for good before or during an update from 1.2.12 to 1.3.1, and the ways out. It judges nothing.
Start it with `run.sh BUILD lost OUT` of VUPD-006 and CASE:

  before-hand    controller 2 is off before the update starts. Replaced, then 1.3.1 by hand on controllers 3 and 1
  daily          controller 2 is off, and the cluster's own daily check starts the update. Then as before-hand
  before-back    controller 2 is off before the update starts, and comes back with its data
  before-first   controller 2 is off and replaced with automatic updates off, and only then the update starts
  early          controller 3 is lost while the first one, 2, still downloads
  one            controller 2 is lost when it is the only one that has moved
  two            controller 2 is lost when 2 and 3 have moved
  workers        worker 4 is off before the update starts, worker 5 is lost while the controllers move"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VUPD-006"))
from live import (ALL, BUILD, CONTROLLERS, PREFIX, SUBNET, Load, client, downloads, invoke, machine, now, number, same_tables,  # noqa: E402
                  source, until)
import before  # noqa: E402

CASE, TARGET = os.environ["CASE"], "1.3.1"
SIZE = (BUILD / TARGET / "nca-linux-amd64").stat().st_size
names = {}  # machine ID: number, also of removed ones
cli = 1  # the machine that was set up first: `nca` is signed in there


def say(*words):
    print(f"[{now() - began:6.1f} s]", *words)


def look(c, last=[None]):
    """Prints the state when it has changed: (update, voters ready, versions by machine)."""
    try:
        status, cluster, machines = c.updates.status(), c.status(), c.machines.list()
    except Exception as exc:  # noqa: BLE001
        row = ("no answer", type(exc).__name__, str(exc)[:140])
        if row[:2] != (last[0] or ())[:2]:
            say(*row)
        last[0] = row
        return None
    for m in machines:
        names.setdefault(m.id, number(m.address))
    row = (status.state, status.reason, f"voters {cluster.voters_ready} of {cluster.voters_target}", cluster.voter_action, cluster.voter_blocker,
           {names[m.id] if names[m.id] == number(m.address) else m.id: (m.daemon_version, m.state, m.raft_role or m.role) for m in machines},
           {names[m.machine_id]: m.state for m in status.machines})
    if row != last[0]:
        say(*row)
    last[0] = row
    return status, cluster, machines


def updated(status, _, machines):
    return status.state == "idle" and {m.daemon_version for m in machines} == {TARGET}


def well(status, cluster, machines):
    """The update is over and three controllers vote."""
    return updated(status, cluster, machines) and cluster.voters_ready == 3 and sum(m.raft_role in ("leader", "follower") for m in machines) == 3


def watch(c, seconds, over=updated):
    """Until `over`, at most so long. Returns whether it was."""
    end = now() + seconds
    while now() < end:
        seen = look(c)
        if seen and over(*seen):
            return True
        time.sleep(1)
    return False


def lose(n):
    invoke("docker", "update", "--restart", "no", f"{PREFIX}-m{n}")
    invoke("docker", "stop", "-t", "0", f"{PREFIX}-m{n}")
    say(f"machine {n} is off:", invoke("docker", "inspect", "-f", "{{.State.Status}}", f"{PREFIX}-m{n}"))


def replace(c, n):
    """The commands that a person gives. The new machine is the container of the lost one without its data."""
    old, = [i for i, k in names.items() if k == n]
    began_at = now()
    say(f"nca machine remove {old} --force:", machine(cli, f"nca machine remove {old} --force") or "done")
    invoke("docker", "start", f"{PREFIX}-m{n}")
    until("systemd", lambda: subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "systemctl", "stop", "nca"], capture_output=True).returncode == 0, 60)
    invoke("docker", "exec", f"{PREFIX}-m{n}", "sh", "-c", "nca uninstall --purge >/dev/null 2>&1; ls -A /var/lib/nca")
    until("Docker in it", lambda: subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "docker", "info"], capture_output=True).returncode == 0, 60)
    token = json.loads(machine(cli, "nca --json machine invite --role controller"))["value"]
    done = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m{n}", "nca", "--json", "join", "--peer", f"{SUBNET}.11:7400", "--token-stdin",
                           "--advertise", f"{SUBNET}.{10+n}:7400"], input=token + "\n", capture_output=True, text=True, timeout=240)
    names.pop(old)
    say(f"a new controller joined at its address, exit {done.returncode}, {now() - began_at:.0f} s:", done.stderr.strip()[-300:])


def by_hand(c, n):
    say(f"1.3.1 by hand on controller {n}")
    invoke("docker", "cp", BUILD / f"{TARGET}/nca-linux-amd64", f"{PREFIX}-m{n}:/root/nca-linux-amd64")
    at = now()
    machine(n, "install -m 755 /root/nca-linux-amd64 /usr/local/bin/nca; systemctl restart nca")

    def back():
        with client(n, "2s") as mine:
            mine.updates.status()
            return mine.status().quorum_available
    gone = None
    while now() < at + 90:
        try:
            if back():
                break
        except Exception as exc:  # noqa: BLE001
            gone = type(exc).__name__
        time.sleep(.2)
    say(f"it answers again with a majority after {now() - at:.1f} s", gone or "")
    time.sleep(5)


def way_out(c):
    """The new program by hand on each controller that still runs 1.2.12 and is up, the leader last."""
    leader = names.get(c.status().leader_id)
    old = [number(m.address) for m in c.machines.list() if m.role == "controller" and m.state == "active" and m.daemon_version != TARGET
           and m.raft_role]
    say("still on 1.2.12, up and a voter:", old, "leader", leader)
    for n in sorted(old, key=lambda n: n == leader):
        by_hand(c, n)
        look(c)
    say("it goes on to the end by itself:", watch(c, 240))


def moved():
    return {n for n, rows in downloads(TARGET).items() if any(r["phase"] == "end" and r["complete"] for r in rows)}


def hold(k, seconds):
    until(f"{k} downloads", lambda: len(moved()) == k, 200, .1)
    source("rate", SIZE // seconds)
    until("the next download", lambda: len(downloads(TARGET)) > k, 200, .2)
    say("moved", sorted(moved()), "| downloads slowly", sorted(set(downloads(TARGET)) - moved()))


def main():
    global cli
    with client() as c:
        look(c)
        cli = next(n for n in CONTROLLERS if subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "nca", "update", "status"],
                                                            capture_output=True).returncode == 0)
        gone = next(n for n in (2, 3) if n not in (cli, names[c.status().leader_id]))
        print(c.deploy(before.web(), before.front()).wait_ready(timeout="180s").state)
        load = Load("lost")
        load.route("route", "web.test", 1)
        load.start("deploy", "deploy", "--endpoint", f"https://{SUBNET}.11:7400", "--interval", "5")
        time.sleep(10)
        source("publish", BUILD / TARGET)
        start = lambda: say("nca update:", " / ".join(machine(cli, "nca update").splitlines()[:4]))
        stuck = 180
        if CASE.startswith("before") or CASE == "daily":
            lose(gone)
            until("it is seen", lambda: (s := look(c)) and any(m.state != "active" for m in s[2]), 60, 1)
            if CASE == "before-first":
                c._transport.request("POST", "/v3/deploy", {"resources": [{"kind": "updates", "spec": {"automatic": False, "source": c.updates.status().source}}]}, write="repeatable")
                say("automatic updates:", c.updates.status().automatic)
                replace(c, gone)
                say("three controllers ready:", watch(c, 240, lambda s, cluster, m: cluster.voters_ready == 3))
            if CASE == "daily":
                due = c.updates.status().next_check.timestamp()
                say(f"no client starts it: the daily check is due in {due - time.time():.0f} s")
                until("the daily check", lambda: c.updates.status().target, due - time.time() + 60, 1)
                say(f"found {time.time() - due:.0f} s after that:", c.updates.status().last_check.message)
            else:
                start()
            stuck = 660 if CASE == "before-hand" else 180
        elif CASE == "early":
            source("rate", SIZE // 30)
            start()
            until("the first download", lambda: downloads(TARGET), 60, .1)
            lose(3)
        elif CASE in ("one", "two"):
            start()
            hold({"one": 1, "two": 2}[CASE], 30)
            lose(2)
        elif CASE == "workers":
            lose(4)
            until("it is seen", lambda: (s := look(c)) and any(m.state != "active" for m in s[2]), 60, 1)
            start()
            until("the first download", lambda: downloads(TARGET), 60, .1)
            lose(5)
            watch(c, 90)
            for n in (4, 5):
                old, = [i for i, k in names.items() if k == n]
                say(f"nca machine remove {old} --force:", machine(cli, f"nca machine remove {old} --force") or "done")
        source("rate", 8000000)
        ended = watch(c, stuck)
        say("the update ends by itself:", ended)
        if CASE == "before-back":
            say("the lost controller comes back with its data")
            invoke("docker", "start", f"{PREFIX}-m2")
            ended = watch(c, 300)
            say("the update ends by itself then:", ended)
        elif CASE in ("before-hand", "daily", "early", "one", "two"):
            lost = 3 if CASE == "early" else gone
            replace(c, lost)
            ended = watch(c, 180, well)
            say("replaced, and all is well by itself:", ended)
            if not ended:
                way_out(c)
        still = invoke("docker", "ps", "-a", "--filter", "status=exited", "--filter", f"name={PREFIX}-m", "--format", "{{.Names}}").split()
        say("machines that are off:", still)
        say("the end: update over and 3 controllers vote:", watch(c, 120, well))
        print(machine(cli, "nca update status; nca machines"))
        for name, (summary, rows) in load.stop().items():
            if name == "deploy":
                say("deploys", {k: summary[k] for k in ("sent", "deploy_ok", "ready", "max_deploy_ms", "max_ready_ms", "errors")})
                say("not accepted or not ready, at s:", [round(r["mono"] - began) for r in rows if not (r["deploy_ok"] and r.get("ready"))][:20])
            else:
                say("requests", {k: summary[k] for k in ("sent", "ok", "failures", "max_ms")})
        time.sleep(10)
        at, differ, count = same_tables()
        say(f"{count} tables at entry {at}, not the same: {differ}")


began = now()
try:
    main()
except Exception as exc:  # noqa: BLE001
    traceback.print_exc()
    print("the run broke:", type(exc).__name__, str(exc)[:900])
    sys.exit(1)
print("This run judges nothing.")
