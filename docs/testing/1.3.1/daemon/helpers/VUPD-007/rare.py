"""What a controller does that ran 1.3.1 for a moment, went back to 1.2.12 and later needs a snapshot from a leader on 1.2.12, and
what helps. It judges nothing. Start it with `run.sh BUILD rare OUT` of VUPD-006.

The network of the first controller that moves is cut the moment it has the new program. So 1.3.1 starts there, opens the state and
is not an active member in 2 minutes, and the guard of the update puts 1.2.12 back. The controllers write a snapshot each 200
entries instead of 10,000, so that a machine that was away needs one after a minute of writes. They keep 1,000 entries, as always."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VUPD-006"))
from live import (BUILD, CONTROLLERS, PREFIX, SUBNET, client, invoke, machine, now, number, same_tables, source,  # noqa: E402
                  tables, until)
import before  # noqa: E402

CUT = f"""table inet vupd_cut {{
    chain out {{ type filter hook output priority -10; ip daddr {SUBNET}.0/24 meta l4proto {{ tcp, udp }} th dport 7400 drop; }}
    chain in {{ type filter hook input priority -10; ip saddr {SUBNET}.0/24 meta l4proto {{ tcp, udp }} th dport 7400 drop; }}
}}"""


def say(*words):
    print(f"[{now() - began:6.1f} s]", *words)


def state_of(n):
    text = machine(n, 'echo "$(/usr/local/bin/nca version) | $(systemctl show -P ActiveState nca) | starts again $(systemctl show -P NRestarts nca)"')
    return text


def answer(n):
    try:
        with client(n, "3s") as c:
            return f"answers, leader {c.status().leader_id}"
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__} {str(exc)[:160]}"


def journal(n, since, pattern):
    text = machine(n, 'journalctl -q -u nca -o short-iso --no-pager --since "@$1"', str(int(since)))
    lines = [line for line in text.splitlines() if re.search(pattern, line)]
    return len(lines), [line[:420] for line in lines[:2] + lines[-1:]]


def lag():
    """The last applied entry of each controller."""
    return {n: t["at"] for n, t in sorted(tables().items())}


def write(c, count):
    """At least `count` entries of the log."""
    def part(k):
        with client(number_of_leader, "30s") as mine:
            for i in range(count // 6 + 1):
                mine.quotas.set({"load": f"v{k}"}, pods=i + 1)
    threads = [threading.Thread(target=part, args=(k,)) for k in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def entries():
    """How many entries the log gets per minute, on 1.2.12."""
    def rate(what, seconds, each=None):
        time.sleep(10)
        first, began_at, n = max(lag().values()), now(), 0
        while now() < began_at + seconds:
            if each:
                n += 1
                each(n)
            time.sleep(5)
        say(f"{what}: {(max(lag().values()) - first) * 60 / (now() - began_at):.0f} entries a minute")
    with client() as c:
        rate("nothing deployed", 180)
        c.deploy(before.web(), before.front()).wait_ready(timeout="180s")
        rate("7 pods, no deploys", 180)
        from nabedra_container_apps import Secret, UsageWebhook
        c.secrets.set("usage-key", "dummy-live-secret")
        c.deploy(UsageWebhook(url=f"https://{SUBNET}.41:8443/", secret=Secret("usage-key")))
        rate("7 pods, a usage webhook with its default window", 300)
        c.deploy(UsageWebhook(url=f"https://{SUBNET}.41:8443/", secret=Secret("usage-key"), every="10s"))
        rate("7 pods, a usage webhook every 10 s", 180)
        rate("and a changed app with one pod every 5 s", 180, lambda n: c.deploy(before.page(f"rolling-{n % 5}", f"v{n}")))


def main():
    global number_of_leader
    with client() as c:
        nodes = {m.id: number(m.address) for m in c.machines.list()}
        ids = {n: i for i, n in nodes.items()}
        for n in sorted(CONTROLLERS):
            machine(n, """sed -i 's/"snapshot_logs_since_last": *[0-9]*/"snapshot_logs_since_last": 200/' /etc/nca/config.json
grep -q '"snapshot_logs_since_last": 200\\b' /etc/nca/config.json
systemctl restart nca""")
            until(f"m{n} is back", lambda: "answers" in answer(n), 60)
            time.sleep(5)
        c.deploy(before.web(), before.front()).wait_ready(timeout="180s")
        leader = nodes[c.status().leader_id]
        first = min(CONTROLLERS - {leader})
        say("leader", leader, "| the first to move is", first)
        invoke("docker", "exec", "-d", f"{PREFIX}-m{first}", "sh", "-c",
               f"while ! /usr/local/bin/nca version | grep -q 1.3.1; do sleep .05; done; echo '{CUT}' | nft -f -; touch /run/cut")
        source("publish", BUILD / "1.3.1")
        with client(leader) as at:
            at.updates.start()
            until("1.3.1 runs with its network cut", lambda: machine(first, "test -e /run/cut && nca version || true").startswith("nca 1.3.1"), 120)
            until("the guard has put 1.2.12 back", lambda: machine(first, "nca version").startswith("nca 1.2.12"), 240)
            time.sleep(5)
            machine(first, "nft delete table inet vupd_cut")
            status = until("the update has stopped", lambda: (s := at.updates.status()).state == "stopped" and s, 120)
            say("the update:", status.state, "|", status.reason)
        until("it is back on 1.2.12", lambda: "answers" in answer(first), 120)
        say(f"controller {first}:", state_of(first), "|", answer(first))
        late = {n: sorted(t) for n, t in tables().items()}
        say("tables that only this controller has:", sorted(set(late[first]) - set(late[leader])))
        time.sleep(10)
        at, differ, count = same_tables()
        say(f"at entry {at} the tables that differ (a table that is missing differs):", differ)

        say("short absence: the log is enough")
        machine(first, "systemctl stop nca")
        time.sleep(5)
        number_of_leader = nodes[client(leader).status().leader_id]
        machine(first, "systemctl start nca")
        until("it is back", lambda: "answers" in answer(first), 60)
        time.sleep(5)
        say("last entries", lag(), "|", state_of(first))

        say("long absence: it needs a snapshot")
        machine(first, "systemctl stop nca")
        write(c, 2600)
        time.sleep(3)
        say("last entries", lag())
        machine(first, "systemctl reset-failed nca || true; systemctl start nca")
        since = time.time()
        for _ in range(6):
            time.sleep(15)
            say(f"controller {first}:", state_of(first), "|", answer(first), "| last entries", lag())
        say("its log says (lines, the first two and the last):", *journal(first, since, r"snapshot|ERROR|panick"))
        say("the leader says:", *journal(number_of_leader, since, r"snapshot"))
        with client(number_of_leader) as at:
            say("the cluster meanwhile: machine", [(nodes[m.id], m.state, m.raft_role) for m in at.machines.list()])
            say("a deploy meanwhile:", at.deploy(before.front("v2")).wait_ready(timeout="60s").state)
            broken = lag()[first] < max(lag().values()) - 100
            say("it catches up by itself:", not broken)
            if not broken:
                return
            print(machine(number_of_leader, "nca update status"))
            if not REMEDY.endswith("stopped"):
                say("does another try of the update help?", at.updates.start().state)
                time.sleep(90)
                status = at.updates.status()
                say("after 90 s:", status.state, status.reason, [(nodes[m.machine_id], m.version, m.state) for m in status.machines], state_of(first))
            began_at = now()
            if REMEDY.startswith("replace"):
                say("put the program of 1.3.1 there by hand and start it")
                by_hand(first)
            else:
                say("remove the machine and let it join again")
                machine(number_of_leader, f"nca machine remove {ids[first]} --force")
                print(invoke("docker", "exec", f"{PREFIX}-m{first}", "sh", "-c", "nca uninstall --purge 2>&1 | tail -n 3; ls -A /var/lib/nca"))
                join(number_of_leader, first)

            def look():
                status, cluster = at.updates.status(), at.status()
                say(state_of(first), "| voters", cluster.voters_ready, "of", cluster.voters_target, cluster.voter_action, cluster.voter_blocker,
                    "|", [(number(m.address), m.state, m.raft_role, m.daemon_version) for m in at.machines.list()], "| update", status.state, status.reason)
                return status, cluster.voters_ready == 3 and all(m.state == "active" for m in at.machines.list()) and state_of(first).count("| active |")
            for _ in range(40):
                status, well = look()
                if well and status.state != "updating" or REMEDY == "join" and now() > began_at + 120:
                    break
                time.sleep(3)
            say(f"after {now() - began_at:.0f} s: all well", bool(well))
            if REMEDY == "join" and not well:
                # The removed one is still a voter, its replacement waits for the update, and the update for a third voter.
                say("put the program of 1.3.1 on the other controllers by hand, the leader last")
                leads = nodes[at.status().leader_id]
                for n in sorted(CONTROLLERS - {first}, key=lambda n: n == leads):
                    by_hand(n)
                    until(f"m{n} is back", lambda: "answers" in answer(n), 60)
                    time.sleep(10)
                    look()
                for _ in range(20):
                    status, well = look()
                    if well and status.state == "idle":
                        break
                    time.sleep(5)
            at_entry, differ, count = same_tables()
            say(f"{count} tables at entry {at_entry}, not the same: {differ}")
            nodes = {m.id: number(m.address) for m in at.machines.list()}
            status = at.updates.status()
            if status.state != "updating" and {m.version for m in status.machines} != {"1.3.1"}:
                say("the update again:", at.updates.start().state, f"{now() - began_at:.0f} s after the repair began")
            until("the update is over", lambda: (s := client(number_of_leader).updates.status()).state in ("idle", "stopped")
                  and {m.version for m in s.machines} == {"1.3.1"} or s.state == "stopped", 600, 2)
        with client(number_of_leader) as at:
            status = at.updates.status()
            say("the end:", status.state, status.reason, [(nodes[m.machine_id], m.version) for m in status.machines])
        time.sleep(10)
        at, differ, count = same_tables()
        say(f"{count} tables at entry {at}, not the same: {differ}")


def by_hand(n):
    invoke("docker", "cp", BUILD / "1.3.1/nca-linux-amd64", f"{PREFIX}-m{n}:/root/nca-linux-amd64")
    machine(n, "install -m 755 /root/nca-linux-amd64 /usr/local/bin/nca; systemctl restart nca")


def join(peer, n):
    invite = machine(peer, "nca --json machine invite --role controller")
    token = json.loads(invite)["value"]
    done = subprocess.run(
        ["docker", "exec", "-i", f"{PREFIX}-m{n}", "nca", "--json", "join", "--peer", f"{SUBNET}.{10+peer}:7400", "--token-stdin",
         "--advertise", f"{SUBNET}.{10+n}:7400"], input=token + "\n", capture_output=True, text=True, timeout=240)
    say("join exit", done.returncode, done.stderr.strip()[-300:])


# join, replace: with the update started again. join-stopped, replace-stopped: while it is stopped. entries: only counts.
REMEDY = os.environ.get("REMEDY", "join-stopped")
began, number_of_leader = now(), 1
try:
    entries() if REMEDY == "entries" else main()
except Exception as exc:  # noqa: BLE001
    traceback.print_exc()
    print("the run broke:", type(exc).__name__, str(exc)[:900])
    sys.exit(1)
print("This run judges nothing.")
