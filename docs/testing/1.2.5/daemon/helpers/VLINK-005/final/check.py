#!/usr/bin/env python3
"""VLINK-005 on the commit that ships (EXPECTED.md beside this file).

The committed ../check.py runs unchanged: its scenarios, preconditions, gate, measures and bounds. This
wrapper imports it and replaces one thing, its request client: `cluster.sh load start|stop app` becomes
the client of the diagnosis run (../diagnose/client.py) with that run's recorders around it
(../diagnose/check.py). It also notes when each scenario began and ended. It records; it decides nothing.

  check.py --out DIR [--only 1,3]        (the arguments of ../check.py)
"""
import importlib.util
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


check = module("vlink005_committed", os.path.join(HERE, "..", "check.py"))
diag = module("vlink005_diagnose", os.path.join(HERE, "..", "diagnose", "check.py"))

OUT = os.path.abspath(sys.argv[sys.argv.index("--out") + 1])
PREFIX, WORK = diag.PREFIX, diag.WORK
MACHINES = diag.MACHINES
STATE = {}
HALT = threading.Event()
RECORDED = {}


def note():
    with open(os.path.join(OUT, "recorded.json"), "w") as f:
        json.dump(RECORDED, f, indent=1)


def pods():
    """Each pod of `web`: its ID, machine and addresses, as the API names them."""
    machines = check.direct.json("GET", "/v3/machines", timeout=10)["items"]
    by_id = {m["id"]: check.machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    listed = check.direct.json("GET", "/v3/apps/web/pods", timeout=10)["items"]
    return [{"id": p["id"], "machine": by_id.get(p["machine_id"]), "addresses": p.get("addresses"),
             "ready": p.get("ready")} for p in listed]


def firmware(when):
    """What each daemon sees of the firmware, and what it logged about it."""
    out = []
    for m in MACHINES:
        view = diag.inside(m, "sh", "-c", 'p=$(systemctl show nca -P MainPID); echo "daemon pid $p, entries of '
                           '/sys/class/dmi/id as it sees it: $(ls -A /proc/$p/root/sys/class/dmi/id | wc -l)"')
        journal = diag.inside(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise").stdout
        lines = journal.splitlines()
        out.append(f"{when} {m}: {view.stdout.strip()}; lines with firmware_cloud: "
                   f"{sum('firmware_cloud' in x for x in lines)}, of them naming no supported cloud: "
                   f"{sum('names no supported cloud' in x for x in lines)}; lines naming 169.254: "
                   f"{sum('169.254' in x for x in lines)}")
    with open(os.path.join(OUT, "firmware.txt"), "a") as f:
        f.write("\n".join(out) + "\n")
    diag.say("\n".join(out))


def watching():
    return diag.inside("m1", "pgrep", "-f", "/root/watch.sh").returncode == 0


def keep_watching():
    """`watch.sh` dies when `m1` restarts (scenario 5); start it again, it appends to the same file."""
    while not HALT.wait(5):
        try:
            if diag.inside("m1", "true").returncode == 0 and not watching():
                diag.detach("m1", "exec bash /root/watch.sh /root/pods.jsonl 2>>/root/watch.err")
                RECORDED.setdefault("watch_restarted_at", []).append(diag.iso(time.time()))
        except Exception as error:
            diag.say("watcher:", str(error)[:200])


def rehearse_restart():
    """Rehearsal only: a restart of `m1`, to see the firmware stay hidden and the watcher come back."""
    time.sleep(10)
    diag.say("rehearsal: docker restart m1")
    diag.run("docker", "restart", "-t", "20", f"{PREFIX}-m1", timeout=180)
    time.sleep(45)
    healthy = check.wait_healthy()
    RECORDED["rehearsal"] = {"healthy_after_restart": healthy, "watching": watching()}
    diag.say("rehearsal after the restart:", json.dumps(RECORDED["rehearsal"]))
    firmware("after the restart of m1")


def start():
    STATE["started"] = time.time()
    RECORDED["limits"] = diag.limits()
    RECORDED["pods_at_start"] = pods()
    diag.say("limits", json.dumps(RECORDED["limits"]))
    firmware("before the client starts")
    _, RECORDED["recorders_after_8s"] = diag.recorders_start()
    RECORDED["client_ip"] = diag.client_start()
    RECORDED["client_started_at"] = time.time()
    STATE["watcher"] = threading.Thread(target=keep_watching, daemon=True)
    STATE["watcher"].start()
    note()
    if os.environ.get("VL5_REHEARSE"):
        rehearse_restart()
    return f"client of the diagnosis run started at {RECORDED['client_ip']}\n"


def stop():
    HALT.set()
    STATE["watcher"].join(timeout=60)
    for name, function in (("client", diag.client_stop),
                           ("pods", lambda: RECORDED.update(pods_at_end=pods())),
                           ("firmware", lambda: firmware("at the end"))):
        diag.step(name, function)
    diag.STOP.set()
    diag.collect(STATE["started"])
    note()
    try:
        with open(os.path.join(WORK, "out", "app.jsonl.summary.json")) as f:
            return "== app\n" + f.read() + "\n"
    except OSError as error:
        return f"== app: no summary ({error})\n"


committed_cluster = check.cluster


def cluster(*args, **kwargs):
    if args[:2] == ("load", "start"):
        return start()
    if args[:2] == ("load", "stop"):
        return stop()
    return committed_cluster(*args, **kwargs)


enter, leave = check.Scenario.__enter__, check.Scenario.__exit__


def entered(self):
    self.data["entered"] = time.time()
    return enter(self)


def left(self, *exc):
    self.data["ended"] = time.time()
    return leave(self, *exc)


def main():
    os.makedirs(OUT, exist_ok=True)
    diag.OUT = OUT
    step = diag.step
    # The whole capture as text is for the diagnosis run's own analysis; summary.py does not need it.
    diag.step = lambda name, function, *args: None if name == "capture text" else step(name, function, *args)
    check.cluster = cluster
    check.Scenario.__enter__, check.Scenario.__exit__ = entered, left
    check.main()


if __name__ == "__main__":
    main()
