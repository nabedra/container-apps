#!/usr/bin/env python3
"""The course of VTLS-002, the same against a cluster and against the stand-in.

  scenario.py --dir RUN --adapter "python3 cluster.py" --domain a --domain b --machine m1 --machine m2 ...

RUN holds handshakes.jsonl (client.py, already running) and authority.jsonl and control.json (tap.py). The
adapter is a command that takes: leader | kill-leader M | start-daemon M | off M | on M | daemon-back M.
`leader` prints a machine's name (or nothing), `daemon-back` waits and prints the unix time the daemon of M
became active. What the scenario does goes to RUN/actions.jsonl. It decides nothing: judge.py does.

Phases: one renewal left alone; one during which the leader is killed between order and finalize; one with
a machine off; then ARI off until every domain has renewed `--without-ari` certificates that had no window.
"""
import argparse, json, os, shlex, subprocess, sys, threading, time

ap = argparse.ArgumentParser()
ap.add_argument("--dir", required=True)
ap.add_argument("--adapter", required=True)
ap.add_argument("--domain", action="append", required=True)
ap.add_argument("--machine", action="append", required=True)
ap.add_argument("--lifetime", type=int, required=True, help="seconds a certificate lasts, as Pebble is set")
ap.add_argument("--without-ari", type=int, default=2)
a = ap.parse_args()
L = a.lifetime
PERIOD = L * 0.75  # no renewal is later than this in either mode


def say(*words):
    print(time.strftime("%H:%M:%S", time.gmtime()), *words, flush=True)


def act(action, **more):
    line = {"t": more.pop("t", time.time()), "action": action, **more}
    with open(os.path.join(a.dir, "actions.jsonl"), "a") as f:
        f.write(json.dumps(line) + "\n")
    say(action, {k: v for k, v in more.items()})
    return line


def adapter(*args, timeout=180):
    done = subprocess.run(shlex.split(a.adapter) + list(args), capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        say("adapter", args, "failed:", done.stderr.strip()[-300:])
    return done.stdout.strip()


def lines(name):
    try:
        with open(os.path.join(a.dir, name)) as f:
            return [json.loads(x) for x in f if x.endswith("\n")]
    except OSError:
        return []


def authority(op=None):
    return [x for x in lines("authority.jsonl") if op is None or x["op"] == op]


def control(**values):
    path = os.path.join(a.dir, "control.json")
    try:
        with open(path) as f:
            now = json.load(f)
    except OSError:
        now = {}
    now.update(values)
    with open(path + ".new", "w") as f:
        json.dump(now, f)
    os.replace(path + ".new", path)


def certs(domain):
    return [c for c in authority("cert") if domain in c["domains"]]


def wait(what, seconds, condition):
    """Wait, and say for how long at most. A wait that ends without its condition is written down."""
    say("wait for", what, f"(at most {seconds:.0f} s)")
    end = time.time() + seconds
    while time.time() < end:
        got = condition()
        if got:
            return got
        time.sleep(0.1)
    act("timeout", what=what)
    return None


def recent():
    """The end of the client's lines: enough to know what each machine serves now."""
    path = os.path.join(a.dir, "handshakes.jsonl")
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 200_000))
            data = f.read().decode(errors="replace").split("\n")[1:-1]
    except OSError:
        return []
    return [json.loads(x) for x in data]


def serving(machines):
    """{(machine, domain): serial} of the last good handshake of the past two seconds."""
    got = {}
    for h in recent():
        if h["ok"] and h["t"] > time.time() - 2 and h["machine"] in machines:
            got[(h["machine"], h["domain"])] = h["serial"]
    return got


def all_serve_newest(machines):
    got = serving(machines)
    for d in a.domain:
        issued = certs(d)
        if not issued:
            return False
        if any(got.get((m, d)) != issued[-1]["serial"] for m in machines):
            return False
    return True


# Who leads, every half second, for sentence (3).
def watch_leader():
    while True:
        who = adapter("leader", timeout=30)
        with open(os.path.join(a.dir, "leader.jsonl"), "a") as f:
            f.write(json.dumps({"t": time.time(), "leader": who or None}) + "\n")
        time.sleep(0.5)


control(ari=True, hold_finalize=False, drop=False)
act("start", lifetime=L, machines=a.machine, domains=a.domain)
threading.Thread(target=watch_leader, daemon=True).start()

wait("every machine to serve every domain", 180, lambda: all_serve_newest(a.machine))
act("all_serving")
wait("the first renewal of every domain on every machine", PERIOD + 60,
     lambda: all(len(certs(d)) >= 2 for d in a.domain) and all_serve_newest(a.machine))
if not any(len(certs(d)) >= 2 for d in a.domain):
    # Nothing renews: the certificates are past their end by now, and no later phase could be observed.
    act("end", why="no renewal at all")
    sys.exit()

# (3) The leader dies between the order and the finalize of a renewal.
for attempt in (1, 2):
    before = len(authority("finalize_held"))
    control(hold_finalize=True, drop=False)
    act("kill_armed", attempt=attempt)
    held = wait("a finalize of a renewal", PERIOD + 60, lambda: authority("finalize_held")[before:])
    who = adapter("leader")
    if not held or not who:
        control(hold_finalize=False)
        continue
    adapter("kill-leader", who)
    order = next(o for o in authority("order") if o["order"] == held[0]["order"])
    act("leader_killed", machine=who, order=order["order"], domains=order["domains"], ordered=order["t"])
    control(drop=True, hold_finalize=False)
    other = wait("another leader", 60, lambda: (lambda x: x if x and x != who else None)(adapter("leader", timeout=30)))
    if other:
        act("leader_now", machine=other)
    adapter("start-daemon", who)
    act("daemon_started", machine=who, t=float(adapter("daemon-back", who) or time.time()))
    time.sleep(1)
    control(drop=False)
    domain = order["domains"][0]
    wait("the renewal to finish", L, lambda: any(c["not_before"] >= int(order["t"]) - 1 or c["t"] > order["t"]
                                                  for c in certs(domain)))
    break
wait("every machine to serve the newest", PERIOD, lambda: all_serve_newest(a.machine))


# (4) A machine is off for a whole renewal. Not the leader: that is sentence (3).
def young():
    """Every certificate is new enough that no renewal of it has started."""
    return all(certs(d) and time.time() - certs(d)[-1]["not_before"] < 0.4 * L for d in a.domain) \
        and all_serve_newest(a.machine)


wait("young certificates", PERIOD + 60, young)
leader = adapter("leader")
off = [m for m in a.machine if m != leader][-1]
up = [m for m in a.machine if m != off]
count = {d: len(certs(d)) for d in a.domain}
act("off_begin", machine=off)
adapter("off", off)
act("off_done", machine=off)
wait("a renewal of every domain with the machine off", L,
     lambda: all(len(certs(d)) > count[d] for d in a.domain) and all_serve_newest(up))
act("on_begin", machine=off)
adapter("on", off)
back = float(adapter("daemon-back", off) or 0) or time.time()
act("daemon_back", machine=off, t=back)
time.sleep(max(0.0, back + 15 - time.time()))  # sentence (4) gives 10 s
wait("the returned machine to serve the newest", 60, lambda: all_serve_newest(a.machine))

# (5) Without ARI. The certificates that had a window are renewed by it; the ones after have none.
control(ari=False)
act("ari_off")


def renewed_without():
    for d in a.domain:
        issued = certs(d)
        no_window = [i for i, c in enumerate(issued) if not c["ari"]]
        if len(no_window) < a.without_ari + 1:
            return False
    return all_serve_newest(a.machine)


wait("renewals of certificates issued without ARI", (a.without_ari + 2) * PERIOD + 60, renewed_without)
act("end")
