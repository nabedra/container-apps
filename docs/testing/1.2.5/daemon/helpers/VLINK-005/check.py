#!/usr/bin/env python3
"""VLINK-005. Runs on the WSL host against the cluster run.sh brought up. It records; the bounds are in
EXPECTED.md, and every number it prints there is measured here.

  check.py --out DIR [--only 1,3]
"""
import argparse
import concurrent.futures
import datetime
import gzip
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../shared"))
sys.path.insert(0, SHARED)
from clients import PACKET, Direct, app, deploy, scan, wait_ready  # noqa: E402
from website import Website  # noqa: E402

PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
WORK = os.environ["FIX_WORK"]
PLATFORM = os.environ["FIX_OUT"] + ".10"
CONTROLLERS = ["m1", "m2", "m3"]
TEMPLATE = [{"method": "GET", "path": "/v3/apps"}]

web = Website(os.environ["WEB"])
direct = None
OUT = None
RESULTS = {"scenarios": {}}
BASE = {}


def now():
    return time.time()


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


def say(*a):
    print(iso(now()), *a, flush=True)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1)


def cluster(*args, timeout=300, check=True):
    done = subprocess.run(["bash", os.path.join(SHARED, "cluster.sh"), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        raise RuntimeError(f"cluster.sh {args}: {done.returncode} {done.stdout[-500:]} {done.stderr[-500:]}")
    return done.stdout


def load1():
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def compiling():
    done = subprocess.run(["pgrep", "-af", "cargo|rustc"], capture_output=True, text=True)
    return len(done.stdout.splitlines())


def own_build():
    return subprocess.run(["pgrep", "-f", "nca127/bin/build .*/rel/t-l5/"], capture_output=True).returncode == 0


def gate():
    started = now()
    while (load1() >= 8 or own_build()) and now() - started < 1800:
        time.sleep(30)
    return {"waited_s": round(now() - started, 1), "load1": load1(), "uptime": uptime(),
            "compile_processes": compiling(),
            "own_build_running": own_build()}


def link_list():
    done = subprocess.run(["bash", os.path.join(SHARED, "cluster.sh"), "mx", "m1", "nca", "link", "list"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return {"t": now(), "exit": done.returncode, "text": (done.stdout + done.stderr).strip()}


def links():
    return [{k: x.get(k) for k in ("id", "scope", "state", "reason")} for x in direct.json("GET", "/v3/links")["items"]]


def machine_of_ip(ip):
    return "m%d" % (int(ip.rsplit(".", 1)[1]) - 10) if ip else None


def leader():
    try:
        return cluster("leader", timeout=60).split("\t")[0]
    except Exception as error:
        return f"unknown ({str(error)[:100]})"


def caller():
    return machine_of_ip(web.state()["links"]["a"]["last_peer"])


def health():
    machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
    voters = direct.json("GET", "/v3/cluster/status", timeout=10)["voter_ids"]
    pods = direct.json("GET", "/v3/apps/web/pods", timeout=10)["items"]
    by_id = {m["id"]: machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    ready = sorted(by_id.get(p["machine_id"]) for p in pods if p["ready"])
    link = links()
    return {"machines": {by_id[m["id"]]: m["state"] for m in machines}, "voters": len(voters),
            "ready_pods_on": ready, "pod_ids": sorted(p["id"] for p in pods), "link": link,
            "ok": len(machines) == 5 and all(m["state"] == "active" for m in machines) and len(voters) == 3
                  and ready == ["m4", "m5"] and len(link) == 1 and link[0]["state"] == "connected"}


def wait_formed(timeout=300):
    """All 5 machines active and 3 voters: before that the app cannot be spread over both workers."""
    began = now()
    while now() - began < timeout:
        try:
            machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
            voters = direct.json("GET", "/v3/cluster/status", timeout=10)["voter_ids"]
            if len(machines) == 5 and all(m["state"] == "active" for m in machines) and len(voters) == 3:
                return round(now() - began, 1)
        except Exception as error:
            say("waiting for the cluster:", str(error)[:200])
        time.sleep(3)
    raise RuntimeError("the cluster did not form")


def pods_on():
    machines = direct.json("GET", "/v3/machines", timeout=10)["items"]
    by_id = {m["id"]: machine_of_ip(m["address"].rsplit(":", 1)[0]) for m in machines}
    answer = direct.request("GET", "/v3/apps/web/pods", timeout=10)
    pods = (answer["json"] or {}).get("items") or [] if answer["status"] == 200 else []
    return sorted(by_id.get(p["machine_id"]) for p in pods if p["ready"])


def deploy_on_both_workers():
    """The precondition of EXPECTED.md: one pod of `web` on each worker. A machine that has just joined takes
    no pod until the leader knows it alive, so an app that landed on one worker is deleted and deployed again."""
    deploys = []
    for attempt in range(4):
        where = pods_on()
        if where == ["m4", "m5"]:
            return deploys
        if where:
            direct.request("DELETE", "/v3/apps/web")
            while direct.request("GET", "/v3/apps/web")["status"] != 404:
                time.sleep(2)
            time.sleep(30)
        say("deploy web: 2 pods on the workers, attempt", attempt + 1)
        done = direct.json("POST", "/v3/deploy", deploy(app("web", scale=2, domain="web.test",
                                                            requires={"pool": "app"})))
        ready = wait_ready(lambda m, p: direct.request(m, p), done["id"], timeout=180)
        deploys.append({"state": ready["json"]["state"], "pods_on": pods_on()})
    if pods_on() != ["m4", "m5"]:
        raise RuntimeError(f"precondition: web is not on both workers: {deploys}")
    return deploys


def wait_healthy(timeout=300):
    began, last = now(), None
    while now() - began < timeout:
        try:
            last = health()
            if last["ok"]:
                last["after_s"] = round(now() - began, 1)
                return last
        except Exception as error:
            last = {"ok": False, "error": str(error)[:300]}
        time.sleep(3)
    last["after_s"] = round(now() - began, 1)
    return last


def answers(since):
    """Every answer the website received in calls after `since`: (arrival s, status, machine, seq)."""
    out = []
    for call in web.calls(since=since, label="a"):
        sent = call.get("sent") or {}
        if call.get("refused") or sent.get("status") not in (200, None) or call.get("fault"):
            continue
        for answer in call.get("answers") or []:
            out.append((call["t"] / 1000, answer["status"], machine_of_ip(call["peer"]), call["seq"]))
    return sorted(out)


def first_ok_after(since, after, timeout):
    """The first `200` answer that arrives after the time `after`, waited for up to `timeout` s."""
    end = now() + timeout
    while True:
        for a in answers(since):
            if a[1] == 200 and a[0] > after:
                return a
        if now() > end:
            return None
        time.sleep(1)


def longest_gap(since, begin, end):
    times = [a[0] for a in answers(since) if a[1] == 200 and begin <= a[0] <= end]
    if not times:
        return {"gap_s": round(end - begin, 3), "from": iso(begin), "answers": 0}
    points = [begin] + times + [end]
    gap, at = max((b - a, a) for a, b in zip(points, points[1:]))
    return {"gap_s": round(gap, 3), "from": iso(at), "answers": len(times)}


def calls_summary(since):
    rows = web.calls(since=since, label="a")
    keys = sorted({c["key_sha256"] for c in rows if c.get("key_sha256")})
    return {"calls": len(rows), "key_sha256": keys,
            "with_code": sum(bool(c.get("has_code")) for c in rows),
            "checks": sum(c.get("kind") == "check" for c in rows),
            "refused_by_website": sum(bool(c.get("refused")) for c in rows)}


def app_requests(begin, end):
    rows = []
    with open(os.path.join(WORK, "out", "app.jsonl")) as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    mine = [r for r in rows if begin - 2 <= r["wall"] <= end]
    bad = [r for r in mine if not r["ok"]]
    return {"sent": len(mine), "failed": len(bad),
            "failures": [{"at": iso(r["wall"]), "ms": r["ms"], "status": r["status"], "error": r["error"]}
                         for r in bad[:20]]}


class Scenario:
    def __init__(self, number, name):
        self.number, self.data = number, {"name": name}
        RESULTS["scenarios"][str(number)] = self.data

    def __enter__(self):
        say(f"--- scenario {self.number}: {self.data['name']}")
        subprocess.run([os.path.expanduser("~/nca127/bin/quiet"), "wait"], check=False)
        self.data["before"] = wait_healthy()
        if not self.data["before"]["ok"]:
            save()
            raise RuntimeError(f"precondition: the cluster is not healthy: {self.data['before']}")
        self.data["gate"] = gate()
        self.mark = web.mark()["seq"]
        web.feed("a", TEMPLATE, left_ms=3600000)
        time.sleep(12)
        warm = [a for a in answers(self.mark) if a[1] == 200]
        self.data["warmup"] = {"answers_200": len(warm)}
        self.data["leader_before"], self.data["caller_before"] = leader(), caller()
        self.data["link_list_before"] = link_list()
        self.data["uptime_start"] = uptime()
        say("before", self.data["leader_before"], self.data["caller_before"], self.data["uptime_start"])
        return self

    def __exit__(self, *exc):
        web.feed_stop("a")
        self.data["calls"] = calls_summary(self.mark)
        self.data["calls_since_setup"] = calls_summary(BASE["mark"])
        other = [a for a in answers(self.mark) if a[1] != 200]
        self.data["answers_not_200"] = {"count": len(other), "statuses": sorted({a[1] for a in other})}
        self.data["uptime_end"] = uptime()
        if "t0" in self.data:
            self.data["app"] = app_requests(self.data["t0"], now())
        healthy = wait_healthy(timeout=300 if BASE["full"] else 20)
        self.data["after"] = healthy
        self.data["link_list_after"] = link_list()
        self.data["leader_after"], self.data["caller_after"] = leader(), caller()
        save()
        say(f"scenario {self.number} done:", json.dumps({k: self.data.get(k) for k in
            ("D_s", "G", "app", "answers_not_200", "leader_before", "leader_after", "caller_before")}))
        return False


def fault_on_caller(number, name, kind):
    with Scenario(number, name) as s:
        target = s.data["caller_before"]
        s.data["target"] = target
        s.data["target_is_leader"] = target == s.data["leader_before"]
        time.sleep(1)
        t0 = now()
        if kind == "kill":
            s.data["command_output"] = cluster("daemon", target, "kill").strip()
        else:
            cluster("isolate", target)
        t1 = now()
        s.data.update(t0=t0, t0_iso=iso(t0), command_s=round(t1 - t0, 3))
        first = first_ok_after(s.mark, t1, 90)
        if first:
            s.data.update(D_s=round(first[0] - t0, 3), D_machine=first[2])
        else:
            s.data["D_s"] = None
        time.sleep(max(0, t0 + 60 - now()))
        s.data["G"] = longest_gap(s.mark, t0 - 2, t0 + 60)
        after = [a for a in answers(s.mark) if a[0] > t1]
        s.data["answering_machines_after"] = sorted({a[2] for a in after})
        s.data["leader_at_60s"] = leader()
        s.data["link_list_at_60s"] = link_list() if target != "m1" else None
        if kind == "isolate":
            s.data["app_until_rejoin"] = app_requests(t0, now())
            cluster("rejoin", target)
            s.data["rejoined_at"] = iso(now())


def scenario3():
    with Scenario(3, "the website is stopped for 10 minutes") as s:
        cluster("fw", "capture", "start", "s3", timeout=60)
        time.sleep(3)
        t_call = now()
        web.stop()
        t_stop = now()
        s.data.update(t0=t_call, t0_iso=iso(t_call), stopped_at=t_stop)
        listings = []
        for offset in range(30, 600, 60):
            time.sleep(max(0, t_stop + offset - now()))
            listings.append(dict(link_list(), after_stop_s=offset))
        s.data["listings"] = listings
        time.sleep(max(0, t_stop + 600 - now()))
        t_back = now()
        web.start()
        s.data.update(started_at=t_back, down_s=round(t_back - t_stop, 1))
        first = first_ok_after(s.mark, t_back, 150)
        s.data["D_s"] = round(first[0] - t_back, 3) if first else None
        s.data["D_machine"] = first[2] if first else None
        time.sleep(15)
        s.data["G"] = longest_gap(s.mark, t_call - 2, now())
        s.data["link_list_after_return"] = link_list()
        cluster("fw", "capture", "stop", timeout=60)
        s.data["flows"] = json.loads(cluster("fw", "flows", "s3"))["from_inside"].__len__()
        s.data["pauses"] = pauses(os.path.join(WORK, "out", "s3.packets.txt"), t_stop, t_back)


def pauses(path, t_stop, t_back):
    syns, acks, kept, last = [], {}, [], {}
    with open(path) as f:
        for line in f:
            m = PACKET.match(line.strip())
            if not m or m.group(3) != "In":
                continue
            at, src, sport, dst, dport, rest = (float(m.group(1)), m.group(4), m.group(5), m.group(6), m.group(7),
                                                m.group(8))
            if "Flags [S]" in rest and src.startswith(SUBNET + ".") and dst == PLATFORM and dport == "443":
                # A retransmitted SYN has the sequence number of the first; it is the same attempt.
                number = rest.split("seq ", 1)[1].split(",", 1)[0]
                if (src, sport, number) not in last:
                    syns.append((at, src, sport))
                    last[(src, sport, number)] = at
                kept.append(line)
            elif "Flags [S.]" in rest and src == PLATFORM and sport == "443":
                acks.setdefault((dst, dport), []).append(at)
                kept.append(line)
            elif "Flags [R" in rest and src == PLATFORM:
                kept.append(line)
    with gzip.open(os.path.join(OUT, "s3.syn-synack-rst.txt.gz"), "wt") as out:
        out.writelines(kept)
    syns.sort()

    def accepted(at, src, sport):
        # A SYN-ACK to this port right after this SYN; an earlier connection may have used the port.
        return any(at <= ack <= at + 1.0 for ack in acks.get((src, sport), []))

    down = [(at, src, sport) for at, src, sport in syns if t_stop <= at < t_back and not accepted(at, src, sport)]
    back = [(at, src, sport) for at, src, sport in syns if at >= t_back and accepted(at, src, sport)]
    seq = [at for at, _, _ in down] + ([back[0][0]] if back else [])
    between = [round(b - a, 3) for a, b in zip(seq, seq[1:])]
    accepted_down = [iso(at) for at, src, sport in syns if t_stop <= at < t_back and accepted(at, src, sport)]
    return {"refused_attempts_while_down": len(down), "accepted_while_down": accepted_down,
            "first_attempt_after_stop_s": round(down[0][0] - t_stop, 3) if down else None,
            "last_attempt_before_start_s": round(t_back - down[-1][0], 3) if down else None,
            "first_accepted_after_start_s": round(back[0][0] - t_back, 3) if back else None,
            "between_s": between, "min_s": min(between, default=None), "max_s": max(between, default=None),
            "outside_1_31": [x for x in between if not 1.0 <= x <= 31.0],
            "above_30": [x for x in between if x > 30.0],
            "attempts": [{"at": iso(at), "after_stop_s": round(at - t_stop, 3), "from": machine_of_ip(src)}
                         for at, src, _ in down]}


def scenario4():
    with Scenario(4, "the website answers 500 for 2 minutes and then 401 for 2 minutes") as s:
        t0 = now()
        s.data.update(t0=t0, t0_iso=iso(t0))
        periods = {}
        for status in (500, 401):
            switched = now()
            web.set(status=status)
            listings = []
            for offset in range(5, 120, 10):
                time.sleep(max(0, switched + offset - now()))
                listings.append(dict(link_list(), after_switch_s=offset))
            time.sleep(max(0, switched + 120 - now()))
            periods[str(status)] = {"switched_at": iso(switched), "listings": listings}
        s.data["periods"] = periods
        mark_ok = web.calls(since=s.mark, label="a")
        by_status = {}
        for c in mark_ok:
            sent = (c.get("sent") or {}).get("status")
            if sent in (500, 401):
                by_status.setdefault(str(sent), []).append(c["t"] / 1000)
        s.data["failed_calls"] = {k: {"count": len(v), "between_s": [round(b - a, 3) for a, b in zip(v, v[1:])]}
                                  for k, v in by_status.items()}
        t_ok = now()
        web.set(status=None)
        first = first_ok_after(s.mark, t_ok, 150)
        s.data.update(normal_at=iso(t_ok), D_s=round(first[0] - t_ok, 3) if first else None,
                      D_machine=first[2] if first else None)
        time.sleep(15)
        s.data["link_list_after_return"] = link_list()


def started_at(machine):
    text = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", f"{PREFIX}-{machine}"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base, _, fraction = text.rstrip("Z").partition(".")
    stamp = datetime.datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp() + float("0." + (fraction or "0"))


def scenario5():
    with Scenario(5, "the three controller machines are restarted at once") as s:
        t_cmd = now()
        s.data.update(t0=t_cmd, t0_iso=iso(t_cmd))

        def restart(m):
            done = subprocess.run(["docker", "restart", "-t", "20", f"{PREFIX}-{m}"], capture_output=True, text=True,
                                  timeout=180)
            return {"exit": done.returncode, "returned_after_s": round(now() - t_cmd, 3)}

        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            s.data["restart"] = dict(zip(CONTROLLERS, pool.map(restart, CONTROLLERS)))
        starts = {m: started_at(m) for m in CONTROLLERS}
        t0 = max(starts.values())
        s.data["started_at"] = {m: iso(t) for m, t in starts.items()}
        s.data["T0"] = iso(t0)
        first = first_ok_after(s.mark, t0, 180)
        s.data.update(D_s=round(first[0] - t0, 3) if first else None, D_machine=first[2] if first else None,
                      D_from_command_s=round(first[0] - t_cmd, 3) if first else None)
        time.sleep(30)
        s.data["G"] = longest_gap(s.mark, t_cmd - 2, now())


def main():
    global direct, OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--only", default="1,2,3,4,5")
    args = parser.parse_args()
    OUT = args.out
    os.makedirs(OUT, exist_ok=True)
    only = [int(x) for x in args.only.split(",")]
    direct = Direct.from_env()
    BASE["mark"] = 0
    BASE["full"] = len(only) > 1

    RESULTS["formed_after_s"] = wait_formed()
    RESULTS["deploys"] = deploy_on_both_workers()
    RESULTS["nca_version"] = cluster("mx", "m1", "nca", "version").strip()
    with open(os.path.join(WORK, "candidate.sha256")) as f:
        RESULTS["binary_sha256"] = f.read().split()[0]
    print(cluster("load", "start", "app", "requests", "--url", f"http://{SUBNET}.14/", "--host", "web.test",
                  "--rate", "10"), end="")
    started = now()
    time.sleep(10)
    RESULTS["baseline"] = {"health": wait_healthy(), "link_list": link_list(),
                           "key_sha256": web.state()["links"]["a"]["key_sha256"],
                           "app_first_10s": app_requests(started, now())}
    save()
    say("baseline", json.dumps(RESULTS["baseline"]["health"]), RESULTS["baseline"]["app_first_10s"])

    try:
        if 1 in only:
            fault_on_caller(1, "kill -9 of the daemon that calls the platform", "kill")
        if 2 in only:
            fault_on_caller(2, "the machine that calls loses its network", "isolate")
        if 3 in only:
            scenario3()
        if 4 in only:
            scenario4()
        if 5 in only:
            scenario5()
    finally:
        print(cluster("load", "stop", "app", timeout=200))
        with open(os.path.join(WORK, "out", "app.jsonl.summary.json")) as f:
            RESULTS["app_whole_run"] = json.load(f)
        RESULTS["app_whole_run_failures"] = app_requests(0, 1e12)
        state = web.state()
        RESULTS["website"] = {"violations": state["violations"], "key_sha256": state["links"]["a"]["key_sha256"],
                              "hits": len(state["hits"])}
        RESULTS["calls_whole_run"] = calls_summary(0)
        save()
        with gzip.open(os.path.join(OUT, "app.jsonl.gz"), "wt") as out, \
                open(os.path.join(WORK, "out", "app.jsonl")) as src:
            out.writelines(src)
        with gzip.open(os.path.join(OUT, "calls.jsonl.gz"), "wt") as out:
            # Without the answers' bodies and headers; the failed, refused and first calls of each kind and
            # every call that took over from another machine are enough to read the times again.
            previous, last_t = None, 0
            for c in web.calls(label="a"):
                status = (c.get("sent") or {}).get("status")
                key = (c.get("peer"), status, c.get("kind"), bool(c.get("refused")))
                if key != previous or c["t"] - last_t >= 1000 or status != 200:
                    slim = {k: c.get(k) for k in ("seq", "t", "end_t", "peer", "kind", "wait", "has_code",
                                                  "key_sha256", "refused", "fault", "concurrent")}
                    slim["status"] = status
                    slim["answers"] = [(a["id"][-6:], a["status"]) for a in c.get("answers") or []]
                    out.write(json.dumps(slim) + "\n")
                    last_t = c["t"]
                previous = key


if __name__ == "__main__":
    main()
