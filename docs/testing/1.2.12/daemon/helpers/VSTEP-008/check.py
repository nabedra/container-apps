"""VSTEP-008: a rollout goes on whatever happens around it.

    python3 check.py NCA OUT                   the record: 5, 20 and 50 %, 45 s each. About 18 minutes
    python3 check.py NCA OUT --only 0,1        only some parts: 0 undisturbed, 1 to 3 the sentences, 4 the control
    python3 check.py NCA OUT --wait 20 --into 5 --down 10 --cut 40 --after 20       a short try, no verdict

One cluster, and in it one rollout after another, each with its own visitors:

  0  nothing happens. What (1) is compared with
  1  the leader is killed 10 s into each step and boots 20 s later
  2  in the second step an ingress machine hears no controller for 90 s and none hears it
  3  in the second step the daemon of an ingress machine is restarted, then its ingress process gives way to the next.
     In the third the same happens to the ingress machine that leads
  4  the negative control: in the first step two of the three controllers stop until 60 s after its end

OUT is a new directory, and OUT/evidence is what the evidence keeps. Exit 0: every sentence holds, and the control
stays and then moves. 1: something does not hold. 3: the laptop was too slow for a verdict.

How the record is read here:
  The client that deployed is a process of its own that ends with the answer. The check only reads after that.
  The share is what the cluster has committed: `app.rollout` events and the status. What the visitors have is measured
  too. It falls while the pods that the share needs are dead, because the version before answers for them, and for a
  moment after a kill, because what breaks at a dead pod is asked again there. That is listed and does not decide.
  All three machines are controllers, so the machine in (2) is cut off from the two others: TCP and UDP 7400, which
  carry the API, the calls between machines and the membership. The network of the pods stays, else the machine could
  not reach the pods of both versions, whatever the product does.
  Visitors leave a killed ingress machine as behind a load balancer. Under way at a killed machine is what was sent
  to it before they had left, and what began before the kill at the other one, whose pod may have been there.
"""
import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, room_to_boot, say, stamp, timed, until  # noqa: E402

HOST, PODS, RATE = "web.test", 4, 200
# Which step the visitors are at. How exact a share is, is for VSTEP-001.
NEAR = {5: (0.02, 0.10), 20: (0.14, 0.28), 50: (0.42, 0.58)}


def client():
    """The client that deploys: `check.py --client KEY_FILE ADDRESS...`, the resources on its standard input."""
    from clients import Direct
    print(json.dumps(Direct(sys.argv[2], sys.argv[3:]).json("POST", "/v3/deploy", json.load(sys.stdin))))


if sys.argv[1:2] == ["--client"]:
    sys.exit(client())

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("nca")
parser.add_argument("out", type=Path)
parser.add_argument("--only", type=lambda text: text.split(","), default=list("01234"))
parser.add_argument("--name", default="v008")
parser.add_argument("--steps", type=lambda text: [int(s) for s in text.split(",")], default=[5, 20, 50])
parser.add_argument("--wait", type=int, default=45, help="seconds of a step")
parser.add_argument("--into", type=float, default=10, help="seconds from the start of a step to what happens in it")
parser.add_argument("--down", type=float, default=20, help="seconds a killed leader is off")
parser.add_argument("--cut", type=float, default=90)
parser.add_argument("--after", type=float, default=60, help="seconds without a majority after the end of the step")
parser.add_argument("--visitors", type=int, default=2000)
parser.add_argument("--leader", action="store_true", help="2 happens to the ingress machine that leads, else to the other")
args = parser.parse_args()
STEPS, WAIT, INTO = args.steps, args.wait, args.into
CHANGES = list(zip(STEPS, [*STEPS[1:], 100]))
SECOND = STEPS[min(1, len(STEPS) - 1)]


class Watch:
    """Reads the status some seven times a second, from the machines in `cluster.api.endpoints`, and never asks twice:
    a count that is wrong for a moment is one that somebody can read."""

    def __init__(self, cluster, deployment):
        self.cluster, self.deployment = cluster, deployment
        self.rows, self.silent, self.over = [], [], threading.Event()
        self.leaders = []  # (when it was seen, machine), one for each change
        self.thread = threading.Thread(target=self.follow, daemon=True)
        self.thread.start()

    def read(self, path):
        answer = self.cluster.api.request("GET", path, timeout=3)
        if answer["status"] != 200:
            raise RuntimeError(f"{answer['status']} {answer['body'][:120]}")
        return answer["json"]

    def follow(self):
        while not self.over.wait(0.1):
            asked = time.time()
            try:
                status = self.read("/v3/apps/web/status")
                state = self.read(f"/v3/deployments/{self.deployment}")["state"]
                lead = self.cluster.names.get(self.read("/v3/cluster/status")["leader_id"])
                if lead and (not self.leaders or self.leaders[-1][1] != lead):
                    self.leaders.append((time.time(), lead))
            except Exception as error:  # noqa: BLE001  it says for how long nobody answered
                self.silent.append((asked, time.time(), repr(error)[:160]))
                continue
            now = status.get("rollout") or {}
            new, old = now.get("new") or {}, now.get("old") or {}
            self.rows.append({"asked": asked, "told": time.time(), "deployment": state, "message": status.get("message"),
                              "state": now.get("state"), "share": now.get("share"), "next_at": now.get("next_at"),
                              "new_ready": new.get("ready_pods"), "old_ready": old.get("ready_pods"),
                              "new_requests": new.get("requests"), "old_requests": old.get("requests"),
                              "new_errors": new.get("errors")})

    def first(self, predicate):
        return next((row for row in list(self.rows) if predicate(row)), None)

    def stop(self):
        self.over.set()
        self.thread.join(20)


def sleep_until(moment):
    time.sleep(max(0.0, moment - time.time()))


def listen(cluster, without=(), first=None):
    """Which machines the check asks: those that can answer, and `first` before the others."""
    cluster.api.endpoints = [cluster.ip(m) for m in sorted(cluster.machines, key=lambda m: m != first) if m not in without]


def answers(cluster, machine):
    """Whether an ingress machine answers for the app, as the health check of a load balancer sees it."""
    request = urllib.request.Request(f"http://{cluster.ip(machine)}/", headers={"Host": HOST})
    try:
        with urllib.request.urlopen(request, timeout=1) as answer:
            return answer.status == 200
    except (OSError, urllib.error.URLError):
        return False


def leader(cluster):
    """The leader, as soon as there is one. The names of the machines are asked once, while all of them are there."""
    if not hasattr(cluster, "names"):
        cluster.names = {number: m for m, number in cluster.ids().items()}
    number = until("a leader", 45, lambda: cluster.get("/v3/cluster/status")["leader_id"], 0.05)
    return cluster.names[number]


def lead_from_ingress(cluster):
    """The third machine gives the lead away, so that one ingress machine leads and the other does not."""
    while leader(cluster) == "m3":
        cluster.on("m3", "systemctl", "stop", "nca")  # a restart is so fast that it leads again
        listen(cluster, ["m3"])
        until("another leader", 30, lambda: leader(cluster) != "m3")
        cluster.on("m3", "systemctl", "start", "nca")
        until("the daemon of m3", 60, lambda: cluster.on("m3", "nca", "status").returncode == 0, 0.2)
        listen(cluster)


def step(watch, share):
    """Waits for a step and returns when it began: when the status first said that the share is in effect."""
    row = until(f"the step of {share} %", WAIT * 3 + 120, lambda: watch.first(
        lambda r: r["share"] == share and r["state"] == "waiting" or r["deployment"] == "failed"))
    if not row or row["deployment"] == "failed":
        raise RuntimeError(f"no step of {share} %: {row or watch.rows[-1:]}")
    return row["told"]


# ── what happens in a rollout ──


def nothing(cluster, load, watch):
    return []


def kill_leaders(cluster, load, watch):
    done = []
    for share in STEPS:
        began = step(watch, share)
        sleep_until(began + INTO)
        victim, ingress = leader(cluster), ("m1", "m2")
        pods = [(c["alloc"], c["image"]) for c in cluster.containers("web") if c["machine"] == victim]
        asked = time.time()
        gone = cluster.kill(victim)
        left = load.away(victim) if victim in ingress else gone
        listen(cluster, [victim])
        entry = {"what": "kill", "machine": victim, "step": share, "into_the_step_s": round(gone - began, 2),
                 "asked": asked, "gone": gone, "visitors_left": left, "pods": pods,
                 "died": stamp(cluster_inspect(cluster, victim, "{{.State.FinishedAt}}"))}
        done.append(entry)
        entry["next_leader"] = until("another leader", 30, lambda: next(
            (m for m in [leader(cluster)] if m != victim), None))
        entry["next_leader_after_s"] = round(time.time() - gone, 2)
        sleep_until(gone + args.down)
        entry["started_after_s"] = round(time.time() - gone, 2)
        entry["failed_boots"] = cluster.start(victim)
        entry["daemon_back_after_s"] = round(time.time() - gone, 2)
        if victim in ingress:
            until(f"{victim} answers visitors", 60, lambda: answers(cluster, victim), 0.2)
            entry["visitors_back"] = load.away()
            entry["visitors_back_after_s"] = round(entry["visitors_back"] - gone, 2)
        listen(cluster)
        say(f"{share} %: leader {victim} killed {entry['into_the_step_s']} s into the step with {pods}, then "
            f"{entry['next_leader']} after {entry['next_leader_after_s']} s, back after {entry['daemon_back_after_s']} s")
    return done


def cluster_inspect(cluster, machine, form):
    return subprocess.run(["docker", "inspect", "-f", form, f"{cluster.prefix}-{machine}"], capture_output=True,
                          text=True, check=True).stdout.strip()


def cut_off(cluster, load, watch):
    began = step(watch, SECOND)
    sleep_until(began + INTO)
    lead = leader(cluster)
    machine = next(m for m in ("m2", "m1") if (m == lead) == args.leader)
    others = [m for m in cluster.machines if m != machine]
    rules = [f"{chain} {side} {cluster.ip(m)} -p {kind} -m multiport --ports 7400 -j DROP"
             for m in others for kind in ("tcp", "udp") for chain, side in (("INPUT", "-s"), ("OUTPUT", "-d"))]

    def set_rules(action):
        result = cluster.on(machine, "sh", "-ec", "\n".join(f"iptables -{action} {rule}" for rule in rules))
        if result.returncode:
            raise RuntimeError(f"iptables on {machine}: {result.stderr[-300:]}")
        return time.time()

    def reaches():
        """What the machine gets from the others at port 7400: the status of an answer, 000 for none."""
        return {m: cluster.on(machine, "curl", "-sk", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}",
                              f"https://{cluster.ip(m)}:7400/v3/info").stdout for m in others}

    entry = {"what": "cut", "machine": machine, "leader": lead, "step": SECOND, "reached_before": reaches(),
             "pods": [(c["machine"], c["alloc"], c["image"]) for c in cluster.containers("web")]}
    listen(cluster, [machine])
    entry["cut"] = set_rules("I")
    entry["into_the_step_s"] = round(entry["cut"] - began, 2)
    say(f"{SECOND} %: {machine} cut off {entry['into_the_step_s']} s into the step, leader {lead}")
    entry["reached_during"] = reaches()
    number, states = next(n for n, m in cluster.names.items() if m == machine), []
    while time.time() < entry["cut"] + args.cut - 2:
        found = next((m for m in cluster.get("/v3/machines")["items"] if m["id"] == number), {})
        said = {k: found.get(k) for k in ("state", "reachable", "ready", "message") if k in found}
        if not states or states[-1][1] != said:
            states.append((round(time.time() - entry["cut"], 1), said))
        time.sleep(1)
    entry["machine_in_the_api"] = states
    entry["dropped"] = sum(int(line.split()[0]) for line in cluster.on(
        machine, "sh", "-c", "iptables -vnxL INPUT; iptables -vnxL OUTPUT").stdout.splitlines()
        if "multiport ports 7400" in line)
    sleep_until(entry["cut"] + args.cut)
    entry["back"] = set_rules("D")
    listen(cluster)
    entry["seconds"] = round(entry["back"] - entry["cut"], 2)
    entry["reached_after"] = reaches()
    say(f"{machine} was cut off for {entry['seconds']} s, {entry['dropped']} packets dropped, {states}")
    return [entry]


def replace_ingress(cluster, load, watch):
    return [replace_on(cluster, watch, share, leads) for share, leads in ((SECOND, False), (STEPS[-1], True))]


def replace_on(cluster, watch, share, leads):
    began = step(watch, share)
    machine = next((m for m in ("m2", "m1") if (m == leader(cluster)) == leads), "m1")
    listen(cluster, first=machine)  # who reads the status reads it at any machine, also at this one
    sleep_until(began + INTO)
    lead = leader(cluster)

    def processes():
        """The ingress processes and the daemon of the machine: {unit: process ID}."""
        text = cluster.on(machine, "sh", "-c", "for u in nca.service $(systemctl list-units --plain --no-legend "
                          "--state=active,deactivating 'nca-ingress@*' | cut -d' ' -f1); do "
                          "echo $u $(systemctl show -p MainPID --value $u); done").stdout
        return {unit: int(pid) for unit, _, pid in (line.partition(" ") for line in text.splitlines()) if pid}

    def restart(unit):
        at = time.time()
        result = cluster.on(machine, "systemctl", "restart", unit)
        if result.returncode:
            raise RuntimeError(f"restart of {unit}: {result.stderr[-300:]}")
        until(f"the daemon of {machine}", 60, lambda: cluster.on(machine, "nca", "status").returncode == 0, 0.2)
        return at, time.time()

    entry = {"what": "replace", "machine": machine, "leader": lead, "step": share, "before": processes()}
    entry["daemon"] = restart("nca")
    time.sleep(3)
    entry["after_the_daemon"] = processes()
    entry["ingress"] = restart("nca-ingress")
    entry["after_the_ingress"] = processes()
    entry["leader_after"] = leader(cluster)
    listen(cluster)
    entry["into_the_step_s"] = [round(t - began, 2) for t in (*entry["daemon"], *entry["ingress"])]
    say(f"{share} %: {machine} (leader {lead}, then {entry['leader_after']}), {entry['into_the_step_s']} s into the step: "
        f"{entry['before']} -> {entry['after_the_daemon']} -> {entry['after_the_ingress']}")
    return entry


def without_majority(cluster, load, watch):
    began = step(watch, STEPS[0])
    sleep_until(began + INTO)
    lead = leader(cluster)
    stopped = [lead, next(m for m in ("m3", "m2") if m != lead)]
    entry = {"what": "stop", "machines": stopped, "leader": lead, "step": STEPS[0]}
    cluster.each(lambda m: cluster.on(m, "systemctl", "stop", "nca"), stopped)
    entry["stopped"] = time.time()
    entry["into_the_step_s"] = round(entry["stopped"] - began, 2)
    entry["active_during"] = {m: cluster.on(m, "systemctl", "is-active", "nca").stdout.strip() for m in cluster.machines}
    say(f"{STEPS[0]} %: the daemons of {stopped} stopped {entry['into_the_step_s']} s into the step")
    sleep_until(began + WAIT + args.after)
    entry["started"] = time.time()
    cluster.each(lambda m: cluster.on(m, "systemctl", "start", "nca"), stopped)
    for m in stopped:
        until(f"the daemon of {m}", 60, lambda: cluster.on(m, "nca", "status").returncode == 0, 0.2)
    entry["back"] = time.time()
    entry["after_the_end_of_the_step_s"] = round(entry["started"] - began - WAIT, 2)
    # The next step, and long enough in it for every visitor to ask.
    until("the next step", 90, lambda: watch.first(lambda r: (r["share"] or 0) > STEPS[0]))
    time.sleep(12)
    return [entry]


# ── what was seen ──


def pods_of(cluster, version, kills):
    """[(ready, ended or None)] of the version's pods, by their own logs. The death of a machine ends its pods, and
    no log says so."""
    lines = [*cluster.pods_log.find(), *({"t": k["asked"], "e": "power", "machine": k["machine"], "container": None}
                                         for k in kills)]
    out, open_ = [], {}
    for x in sorted(lines, key=lambda x: x["t"]):
        ends = [c for c, (_, machine) in open_.items() if machine == x["machine"]] if x["e"] == "power" else (
            [x["container"]] if x["e"] in ("term", "die", "exit", "start") and x["container"] in open_ else [])
        out += [(open_.pop(c)[0], x["t"]) for c in ends]
        if x["e"] == "ready" and x.get("version") == version:
            open_[x["container"]] = (x["t"], x["machine"])
    return sorted([*out, *((ready, None) for ready, _ in open_.values())])


def ready_at(pods, moment):
    return sum(ready <= moment and (end is None or moment < end) for ready, end in pods)


def within(share, wanted):
    low, high = NEAR.get(wanted, (wanted / 100 - 0.08, wanted / 100 + 0.08))
    return low <= share <= high


def under_way(visit, kills):
    """Whether a killed machine had this request, as the heading says."""
    return any(visit.ingress == k["machine"] and visit.end >= k["asked"] and visit.begin < k["visitors_left"]
               or visit.begin < k["gone"] and visit.end >= k["asked"] for k in kills)


def course(cluster, new, visits, load, watch, events, happened, at):
    """What every rollout is asked, whatever happened in it."""
    kills = [h for h in happened if h["what"] == "kill"]
    pods = pods_of(cluster, new, kills)
    changed = [(e["data"].get("from"), e["data"].get("to"), e["data"].get("by"), e["timestamp"] / 1000)
               for e in events if e["type"] == "app.rollout"]
    first = visits.first(new)
    times = [first.begin if first else at] + [t for _, _, _, t in changed]
    ready = watch.first(lambda r: r["deployment"] == "ready")
    shares = [r["share"] for r in watch.rows if r["share"] is not None]
    counted = [(r["told"], r["new_requests"]) for r in watch.rows if r["new_requests"] is not None]

    steps = []
    for (share, following), start, end in zip(CHANGES, times, times[1:]):
        early, late = visits.between(start + 1, start + min(INTO, 10) - 0.5), visits.between(end - 8, end - 0.1)
        steps.append({"step": share, "seconds": round(end - start, 2),
                      "visitors_at_the_start": round(early.share(new), 4), "visitors_at_the_end": round(late.share(new), 4),
                      "reached": within(late.share(new), share)})

    # Where the visitors have less than the step says, in windows of 3 s, and how many new pods were ready then, for at
    # least 3 s: an ingress machine learns it a moment later.
    low = []
    for (share, _), start, end in zip(CHANGES, times, times[1:]):
        t, need = start + 1, max(1, -(-PODS * share // 100))
        while t + 3 < end:
            part = visits.between(t, t + 3).request_share(new)
            if part < NEAR.get(share, (share / 100 - 0.08,))[0]:
                low.append({"step": share, "after_the_deploy_s": round(t - at, 1), "part": round(part, 3), "need": need,
                            "just_killed": any(k["asked"] - 3 < t < k["gone"] + 3 for k in kills),
                            "new_ready": sorted({ready_at([(ready + 3, end) for ready, end in pods], t + s / 2)
                                                 for s in range(7)})})
            t += 3
    bad = [v for v in visits if v.status != 200 or v.version is None]
    excused = [v for v in bad if under_way(v, kills)]
    failed = [v for v in bad if not under_way(v, kills)]
    back = [s for s in visits.switches() if s[3] != new and s[2] == new]
    slowest = max(visits, key=lambda v: v.end - v.begin)
    result = {
        "changes": [[a, b, by, round(t - at, 2)] for a, b, by, t in changed],
        "in_effect_after_s": round(times[0] - at, 2), "steps": steps,
        "everybody_after_s": round(times[-1] - at, 2) if len(times) > len(STEPS) else None,
        "ready_after_s": round(ready["told"] - at, 2) if ready else None,
        "deployment": watch.rows[-1]["deployment"], "deployment_states": sorted({r["deployment"] for r in watch.rows}),
        "share_in_the_status": sorted(set(shares)), "share_went_down": [
            [a, b] for a, b in zip(shares, shares[1:]) if b < a] + [[a, b] for a, b, _, _ in changed if b <= a],
        "every_step_once": [(a, b) for a, b, _, _ in changed] == CHANGES,
        "visitors_had_less": low, "visitors_had_less_with_enough_pods": [
            x for x in low if min(x["new_ready"]) >= x["need"] and not x["just_killed"]],
        "visitors_who_went_back": len({s[1] for s in back}),
        "counted_new": {"went_down": [
            {"after_the_deploy_s": round(t - at, 2), "from": a, "to": b,
             "less_for_s": round(next((u for u, c in counted if u > t and c >= a), counted[-1][0]) - t, 2)}
            for (_, a), (t, b) in zip(counted, counted[1:]) if b < a], "last": counted[-1][1] if counted else None,
            "the_load_got": sum(v.version == new for v in visits)},
        "api_silent_s": [[round(a - at, 1), round(b - a, 1), why] for a, b, why in watch.silent][:40],
        "requests": load["requests"], "recorded": len(visits), "failed": len(failed),
        "under_way_at_a_killed_machine": len(excused),
        "of_these_sent_to_it": sum(any(v.ingress == k["machine"] and v.end >= k["asked"] and v.begin < k["visitors_left"]
                                       for k in kills) for v in excused),
        "failures": [{**{k: getattr(v, k) for k in ("ingress", "status", "reason", "version", "reused")},
                      "after_the_deploy_s": round(v.begin - at, 3), "took_s": round(v.end - v.begin, 3),
                      "after_the_last_kill_s": round(v.begin - max(
                          (k["gone"] for k in kills if k["asked"] < v.begin), default=v.begin), 3)}
                     for v in failed[:200]],
        "excused": [[v.ingress, v.status, v.reason, round(v.begin - at, 3), round(v.end - v.begin, 3)]
                    for v in excused],
        "slowest_s": round(slowest.end - slowest.begin, 3), "slower_than_3_s": sum(v.end - v.begin > 3 for v in visits),
        "leaders": [[round(t - at, 2), m] for t, m in watch.leaders], "load": load, "happened": happened}
    result["no_request_failed"] = not failed and len(visits) == load["requests"]
    return result, times


def judge_kills(result, undisturbed):
    longer = {k: round(result[k] - undisturbed[k], 2) if undisturbed and result[k] and undisturbed[k] else None
              for k in ("everybody_after_s", "ready_after_s")}
    kills = [h for h in result["happened"] if h["what"] == "kill"]
    return {"kills": [[k["step"], k["machine"], k["into_the_step_s"], k["started_after_s"]] for k in kills],
            "every_step_once": result["every_step_once"], "visitors_saw_each_step": [s["reached"] for s in result["steps"]],
            "share_went_down": result["share_went_down"], "longer_than_undisturbed_s": longer,
            "visitors_had_less": len(result["visitors_had_less"]),
            "with_enough_pods": len(result["visitors_had_less_with_enough_pods"]),
            "holds": len(kills) == len(STEPS) and result["every_step_once"] and all(s["reached"] for s in result["steps"])
            and not result["share_went_down"]
            and result["deployment"] == "ready" and all(v is not None and v <= 60 for v in longer.values())}


def judge_cut(result, visits, watch, new, at):
    cut = result["happened"][0]
    during = [r for r in watch.rows if cut["cut"] < r["asked"] and r["told"] < cut["back"]]
    windows, t = [], cut["cut"]
    while t + 10 <= cut["back"]:
        for m in ("m1", "m2"):
            part = visits.between(t, t + 10).where(ingress=m)
            windows.append({"after_the_cut_s": round(t - cut["cut"]), "ingress": m, "requests": len(part),
                            "versions": dict(part.versions()), "new": round(part.request_share(new), 3)})
        t += 10
    third = next((t for a, b, _, t in result["changes"] if a == SECOND), None)
    after = round(at + third - cut["back"], 2) if third else None
    return {"cut": [cut["machine"], cut["into_the_step_s"], cut["seconds"]],
            "reached": [cut["reached_before"], cut["reached_during"], cut["reached_after"]],
            "share_in_the_status": sorted({r["share"] for r in during}, key=str), "answers_of_the_api": len(during),
            "windows": windows, "next_step_after_it_was_back_s": after,
            "holds": bool({r["share"] for r in during} == {SECOND} and windows
                          and all(len(w["versions"]) == 2 and within(w["new"], SECOND) for w in windows)
                          and "failed" not in result["deployment_states"] and result["deployment"] == "ready"
                          and set(cut["reached_during"].values()) == {"000"}
                          and after is not None and 0 <= after <= 30 and result["every_step_once"])}


def judge_replaced(result, visits, new, times):
    parts, units = [], lambda which: {u for u in which if u.startswith("nca-ingress@")}
    for entry in result["happened"]:
        index = STEPS.index(entry["step"])
        whole = len(times) > index + 1
        inside = visits.between(times[index] + 0.5, times[index + 1] - 0.1) if whole else None
        parts.append({
            "step": entry["step"], "machine": entry["machine"], "leader": [entry["leader"], entry["leader_after"]],
            "into_the_step_s": entry["into_the_step_s"], "processes": [entry[k] for k in (
                "before", "after_the_daemon", "after_the_ingress")],
            "visitors": len(inside.visitors()) if whole else 0, "changed_version": len(inside.switches()) if whole else None,
            "holds": whole and not inside.switches() and entry["ingress"][1] < times[index + 1]
            and entry["before"].get("nca.service") != entry["after_the_daemon"].get("nca.service")
            and bool(units(entry["after_the_ingress"]) - units(entry["before"]))})
    return {"steps": parts, "went_back_in_the_rollout": result["visitors_who_went_back"],
            "counted_new_went_down": result["counted_new"]["went_down"],
            "holds": all(p["holds"] for p in parts) and not result["visitors_who_went_back"]
            and not result["counted_new"]["went_down"] and result["every_step_once"]}


def judge_control(result, visits, new, at):
    stop = result["happened"][0]
    windows, t = [], stop["stopped"]
    while t + 10 <= stop["started"]:
        windows.append(round(visits.between(t, t + 10).request_share(new), 3))
        t += 10
    moved = next((t for a, b, _, t in result["changes"] if a == STEPS[0]), None)
    after = round(at + moved - stop["back"], 2) if moved else None
    since = round(visits.between(at + moved + 1, at + moved + 9).share(new), 3) if moved else None
    return {"stopped": [stop["machines"], stop["into_the_step_s"]], "daemons": stop["active_during"],
            "started_after_the_end_of_the_step_s": stop["after_the_end_of_the_step_s"], "new_every_10_s": windows,
            "daemons_back_after_s": round(stop["back"] - stop["started"], 2), "moved_after_they_were_back_s": after,
            "visitors_after_that": since, "failed": result["failed"],
            "holds": bool(windows and all(within(w, STEPS[0]) for w in windows) and after is not None
                          and at + moved > stop["started"] and after <= 30 and within(since, CHANGES[0][1]))}


# ── the rollouts ──


def rollout(cluster, number, name, what, whole=True):
    """One rollout to image `number` with its own visitors, deployed by a process that ends at once."""
    from nabedra_container_apps import Rollout
    new = str(number)
    load = cluster.visitors(HOST, name=name, get=RATE, visitors=args.visitors)
    time.sleep(args.visitors / RATE + 2)  # every visitor has asked
    cursor = cluster.events()[-1]["cursor"]
    spec = cluster.spec("web", image=new, host=HOST, scale=PODS, rollout=Rollout(STEPS, wait=f"{WAIT}s", keep="10s"))
    at = time.time()
    left = subprocess.run([sys.executable, __file__, "--client", str(cluster.work / "api_key"), *cluster.api.endpoints],
                          input=json.dumps({"resources": [{"kind": "app", "spec": spec}]}), capture_output=True, text=True)
    if left.returncode:
        raise RuntimeError(f"the client could not deploy: {left.stderr[-500:]}")
    ended = round(time.time() - at, 2)
    say(f"{name}: image {new} deployed, its client ended after {ended} s")
    watch = Watch(cluster, json.loads(left.stdout)["id"])
    try:
        happened = what(cluster, load, watch)
        if whole:
            until(f"the end of the rollout of {new}", (WAIT + 30) * len(STEPS) + 120, lambda: watch.first(
                lambda r: r["deployment"] in ("ready", "failed", "superseded")))
            time.sleep(12)  # past the time to go back, and every visitor asks once more
    finally:
        watch.stop()
    visits = load.stop()
    events = cluster.events(after=cursor, app="web")
    result, times = course(cluster, new, visits, load.sum, watch, events, happened, at)
    result["client_ended_after_s"] = ended
    folder = args.out / "evidence" / name
    folder.mkdir(parents=True)
    (folder / "by-second.tsv").write_text(visits.table(at, 1) + "\n")
    (folder / "changes.json").write_text(json.dumps(
        [{k: e[k] for k in ("type", "timestamp", "data")} for e in events if e["type"] == "app.rollout"], indent=1) + "\n")
    with open(args.out / f"{name}-status.jsonl", "w") as file:
        file.writelines(json.dumps(row) + "\n" for row in watch.rows)
    lines, last = [], None
    for row in watch.rows:  # one line for each change of the status, apart from the counts
        said = {k: v for k, v in row.items() if k not in ("asked", "told", "new_requests", "old_requests")}
        if said != last:
            lines.append(json.dumps({"after_the_deploy_s": round(row["told"] - at, 2),
                                     **{k: v for k, v in row.items() if k not in ("asked", "told")}}))
        last = said
    (folder / "status.jsonl").write_text("\n".join(lines) + "\n")
    return new, visits, watch, result, times, at


def mend(cluster):
    """After a part that broke off: every machine runs, hears the others and has its daemon."""
    listen(cluster)
    for m in cluster.machines:
        subprocess.run(["docker", "start", f"{cluster.prefix}-{m}"], capture_output=True)
        cluster.on(m, "sh", "-c", "iptables-save | sed -n '/--ports 7400 -j DROP/s/^-A/iptables -D/p' | sh; "
                                  "systemctl start nca")


def whole_again(cluster):
    """Before the next rollout: every machine is there, and only the pods of the newest version run."""
    def calm():
        machines = cluster.get("/v3/machines")["items"]
        status = cluster.status("web")
        return (all(m["state"] == "active" for m in machines) and status["state"] == "ready" and not status.get("rollout")
                and len(cluster.containers("web")) == PODS)
    return bool(until("the cluster is whole again", 120, calm, 1))


def main():
    parts = {"0": ("undisturbed", nothing), "1": ("leaders", kill_leaders), "2": ("cut", cut_off),
             "3": ("replaced", replace_ingress), "4": ("control", without_majority)}
    result, holds, slow = {"steps": STEPS, "wait_s": WAIT}, {}, []
    room_to_boot()
    with timed(), Cluster(args.name, args.nca, args.out) as cluster:
        (args.out / "evidence").mkdir()
        (args.out / "evidence" / "version.txt").write_text((args.out / "version.txt").read_text())
        for number in range(3, len(args.only) + 2):
            cluster.image(str(number))
        first = cluster.deploy("web", image="1", host=HOST, scale=PODS)
        say(f"version 1: {cluster.ended(first)['state']}, leader {leader(cluster)}")
        for number, part in enumerate(args.only, 2):
            name, what = parts[part]
            if name in result:  # --only 3,3 does it twice
                name += f"-{number}"
            lead_from_ingress(cluster)
            before = whole_again(cluster)
            try:
                new, visits, watch, seen, times, at = rollout(cluster, number, name, what, whole=part != "4")
            except Exception as error:  # noqa: BLE001  the other sentences still get their numbers
                say(f"{name}: {error!r}")
                result[name], holds[name] = {"error": repr(error), "whole_before": before}, False
                cluster.save_logs(f"logs-{name}")
                mend(cluster)
                continue
            seen["whole_before"] = before
            result[name] = seen
            if part == "0":
                holds["undisturbed"] = seen["every_step_once"] and seen["deployment"] == "ready"
            elif part == "1":
                seen["judged"] = judge_kills(seen, result.get("undisturbed"))
                holds["1"] = seen["judged"]["holds"]
            elif part == "2":
                seen["judged"] = judge_cut(seen, visits, watch, new, at)
                holds["2"] = seen["judged"]["holds"]
            elif part == "3":
                seen["judged"] = judge_replaced(seen, visits, new, times)
                holds["3"] = seen["judged"]["holds"]
            else:
                seen["judged"] = judge_control(seen, visits, new, at)
                holds["control"] = seen["judged"]["holds"]
            if part in "123":
                holds["4"] = holds.get("4", True) and seen["no_request_failed"]
            (args.out / "evidence" / name / "result.json").write_text(json.dumps(seen, indent=1) + "\n")
            slow += [f"{name}: {h['machine']} needed {h['failed_boots'] + 1} boots" for h in seen["happened"]
                     if h.get("failed_boots", 0) > 2]
            sent = seen["load"]
            if abs(sent["rate"] / RATE - 1) > 0.02 or sent["late_p99"] > 0.1:
                slow.append(f"{name}: {sent}")
            say(f"{name}: " + json.dumps(seen.get("judged") or {k: seen[k] for k in ("changes", "ready_after_s")}))
            say(f"{name}: {seen['requests']} requests, {seen['failed']} failed, {seen['under_way_at_a_killed_machine']} "
                f"under way at a killed machine, slowest {seen['slowest_s']} s")
        summary = {"steps": STEPS, "wait_s": WAIT, "holds": holds, "slow": slow, "judged": {
            name: r.get("judged", r.get("error")) for name, r in result.items() if isinstance(r, dict)}}
        (args.out / "evidence" / "result.json").write_text(json.dumps(summary, indent=1) + "\n")
        say(f"holds: {json.dumps(holds)}{', too slow: ' + str(slow) if slow else ''}")
        say(f"evidence in {args.out / 'evidence'}")
        return 3 if slow else int(not all(holds.values()))


if __name__ == "__main__":
    sys.exit(main())
