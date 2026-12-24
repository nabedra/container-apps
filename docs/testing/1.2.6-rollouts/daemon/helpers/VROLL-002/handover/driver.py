"""Exercise the supplementary VROLL-002 overlap and keep attributable observations."""
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver import Api, IP, OUT, PREFIX, WORK, Pods, containers, machine, say, sleep_until, until
from driver import App, Route, IMAGE

HOST = "web.test"
BODY = b"VROLL-002 handover upload\n" * 1024
WRITE_HASH = hashlib.sha256(BODY).hexdigest()
MODE = sys.argv[2]
TERMINAL = {"ready", "failed", "superseded"}
FAILURES = []


def note(event, **details):
    row = {"e": event, "t": time.time(), **details}
    with (OUT / "handover.jsonl").open("a") as output:
        output.write(json.dumps(row) + "\n")
    return row


def require(condition, description):
    if not condition:
        raise RuntimeError(description)
    return condition


def observe(condition, description):
    print(f"{'PASS' if condition else 'FAIL'} {description}", flush=True)
    if not condition:
        FAILURES.append(description)


def send(api, version, mode, app="web"):
    spec = App(app, image=IMAGE, port=8080, health="/health", scale=3,
               routes=[Route(f"{app}.test", https=False)], env={"APP": app, "VERSION": version, "MODE": mode},
               reserved_cpu=0.1, reserved_memory="64Mi", max_memory="128Mi", stop_timeout="25s").to_dict()
    answer = api.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}]}, retry=False)
    require(answer["status"] < 300, f"deploy request of {version} failed: HTTP {answer['status']}")
    ident = answer["json"]["id"]
    note("deployed", version=version, mode=mode, deployment=ident)
    return ident


def requests(start, end, filename="load.jsonl"):
    rows = (WORK / "out" / filename).read_text().split("\n")
    return [r for line in rows[:-1] if (r := json.loads(line)) and start <= r["s"] < end]


def rates(rows, seconds):
    return {method: round(sum(r["m"] == method for r in rows) / seconds, 2) for method in ("G", "P")}


def has_load(rates_per_method):
    return rates_per_method["G"] >= 95 and rates_per_method["P"] >= 19


def count_replies(rows):
    groups = {}
    for r in rows:
        key = f"{r.get('v')}/{r['st']}/{r['m']}"
        groups[key] = groups.get(key, 0) + 1
    return groups


def reply_window(start, end, version):
    rows = requests(start, end)
    sent_rates = rates(rows, end - start)
    note("reply-window", start=start, end=end, expected=version, rates=sent_rates, replies=count_replies(rows))
    return has_load(sent_rates) and all(r["st"] == 200 and r.get("v") == version for r in rows)


def stabilize(version):
    since = time.time()
    say(f"collecting 65 s of healthy baseline from {version}")
    sleep_until(since + 65)
    require(reply_window(since + 3, since + 63, version), "healthy baseline had wrong version, status or load")


def running_generation():
    read = machine(1, "cat", "/run/nca-ingress.serving", timeout=3)
    require(read.returncode == 0, "could not read serving ingress generation")
    return int(read.stdout)


def generation_snapshot(old, moment):
    def unit(number):
        results = machine(1, "systemctl", "show", f"nca-ingress@{number}", "-p", "MainPID", "-p", "ActiveState",
                          timeout=5)
        properties = dict(line.split("=", 1) for line in results.stdout.splitlines())
        return {"pid": int(properties.get("MainPID", "0")), "state": properties.get("ActiveState")}

    return note("processes", moment=moment, serving=running_generation(), old=unit(old), successor=unit(old + 1))


def pod_rows(pods, version, event):
    with pods.lock:
        return [r for r in pods.lines if r["v"] == version and r["e"] == event]


def direct_error(ready_row):
    command = ("import urllib.request,urllib.error; "
               "url='http://127.0.0.1:8080/direct-observation'\n"
               "try: response=urllib.request.urlopen(url,timeout=2)\n"
               "except urllib.error.HTTPError as error: response=error\n"
               "print(response.status,response.headers['X-Version'])")
    checked = machine(ready_row["m"], "docker", "exec", ready_row["id"], "python3", "-c", command, timeout=5)
    note("direct-response", response=checked.stdout.strip(), rc=checked.returncode)
    return checked.returncode == 0 and checked.stdout.strip() == f"500 {ready_row['v']}"


def terminal(api, ident):
    deploy = api.deployment(ident)
    return deploy if deploy["state"] in TERMINAL else None


def test(api, pods, baseline, version, mode):
    stabilize(baseline)
    initial = running_generation()
    before = generation_snapshot(initial, "before")
    old_pods = sorted((p for p in containers() if p["v"] == baseline and p["running"]), key=lambda p: p["id"])
    require(len(old_pods) == 3, "baseline must have three running pods")
    api.new_events()
    ident = send(api, version, mode)
    require(until("three ready pods", 80, lambda: len(pod_rows(pods, version, "ready")) == 3, 0.02),
            "three new pods did not get ready")
    ready = sorted(pod_rows(pods, version, "ready"), key=lambda r: r["t"])
    at = ready[-1]["t"]
    note("readiness", version=version, ready=[r["t"] for r in ready])
    require(at - ready[0]["t"] < 0.8, "the readiness wave took more than 800 ms")
    sleep_until(at + 3)
    client = http.client.HTTPConnection(IP[1], 80, timeout=12)
    switch = None
    direct_fault = None
    try:
        client.putrequest("POST", "/upload", skip_host=True)
        client.putheader("Host", HOST)
        client.putheader("X-Write-Id", version)
        client.putheader("Content-Length", str(len(BODY)))
        client.putheader("Connection", "close")
        client.endheaders(BODY[:1024])
        note("upload-client-prefix", version=version, bytes=1024)
        require(until("candidate receives the prefix", max(0, at + 3.8 - time.time()),
                      lambda: pod_rows(pods, version, "upload-prefix"), 0.01),
                "the candidate did not receive the upload prefix before the switch")
        sleep_until(at + 4)
        requested = note("switch-requested", version=version)
        switch = subprocess.Popen(["docker", "exec", f"{PREFIX}-m1", "nca", "ingress", "--switch"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sleep_until(at + 4.5)
        pending = generation_snapshot(initial, "during-upload-before-fault")
        sleep_until(at + 5.4)
        if MODE == "control":
            direct_fault = direct_error(ready[-1])
        sleep_until(at + 10.5)
        generation_snapshot(initial, "during-upload-after-trial-deadline")
        sleep_until(at + 14)
        suffix = note("upload-client-suffix", version=version, bytes=len(BODY) - 1024)
        try:
            client.send(BODY[1024:])
            response = client.getresponse()
            reply = note("upload-client-reply", status=response.status, version=response.getheader("X-Version"),
                         sha256=response.read().decode())
        except (OSError, http.client.HTTPException) as error:
            reply = note("upload-client-reply", status=0, error=type(error).__name__)
        _, errors = switch.communicate(timeout=28)
        note("switch-returned", rc=switch.returncode, error=errors.strip())
    finally:
        client.close()
        if switch and switch.poll() is None:
            switch.terminate()
            switch.wait(timeout=5)

    after = generation_snapshot(initial, "after-switch")
    result = until(f"terminal deployment state of {version}", 60, lambda: terminal(api, ident), 0.2)
    require(result, f"deployment did not reach a terminal state for {version}")
    terminal_at = note("terminal", version=version, state=result["state"], message=result.get("message"))["t"]
    if MODE == "control":
        sleep_until(terminal_at + 8)
    elif mode == "late500":
        first_fault = pods.first(version, "request", status=(500,))
        sleep_until((first_fault or at + 5) + 3 + 60 + 1)
    else:
        sleep_until(terminal_at + 7)

    fact = api.facts("web", ident)
    events = [e for e in api.new_events() if e.get("type", e.get("kind")) == "app.degraded"]
    failures = [r for r in pod_rows(pods, version, "request") if r["status"] == 500]
    starts = [r for v in (baseline, version) for r in pod_rows(pods, v, "upload-start") if r["write"] == version]
    prefixes = [r for r in pod_rows(pods, version, "upload-prefix") if r["write"] == version]
    commits = [r for v in (baseline, version) for r in pod_rows(pods, v, "upload-commit") if r["write"] == version]
    blocked_until = at + 12.5
    traffic = requests(at + 5.5, blocked_until)
    after_pods = sorted((p for p in containers() if p["v"] == baseline and p["running"]), key=lambda p: p["id"])
    old_events = [e for e in pods.events if e["v"] == baseline and e["t"] >= requested["t"]]
    note("verdict-inputs", version=version, candidate_failures=len(failures), first_candidate_500=failures[0] if failures else None,
         starts=starts, prefixes=prefixes, commits=commits, held_window_replies=count_replies(traffic),
         held_window_rates=rates(traffic, blocked_until - (at + 5.5)), deploy=fact["deployment"], status=fact["status"],
         degraded=events, old_pods_unchanged=after_pods == old_pods, old_events=old_events)
    observe(len(prefixes) == 1 and prefixes[0]["t"] < requested["t"] < suffix["t"]
            and pending["serving"] == initial and pending["old"]["pid"] == before["old"]["pid"] > 0
            and pending["successor"]["pid"] > 0 and pending["successor"]["state"] == "activating",
            f"{version}: the successor began handover while the incumbent's candidate upload was pending")
    observe(switch.returncode == 0 and after["serving"] == initial + 1
            and after["successor"]["pid"] == pending["successor"]["pid"] and after["successor"]["state"] == "active",
            f"{version}: the same successor took over as the serving ingress")
    observe(len(starts) == 1 and len(commits) == 1 and commits[0]["v"] == version and commits[0]["sha256"] == WRITE_HASH
            and commits[0]["bytes"] == len(BODY) and reply.get("sha256") == WRITE_HASH
            and reply["status"] == 200 and reply.get("version") == version,
            f"{version}: the one client POST got HTTP 200 and the full body was committed once, with no replay")
    if MODE == "control":
        after_promotion = requests(terminal_at + 2, terminal_at + 7)
        note("control-after-promotion", replies=count_replies(after_promotion))
        observe(direct_fault and has_load(rates(traffic, blocked_until - (at + 5.5)))
                and all(r["st"] == 200 and r.get("v") == baseline for r in traffic)
                and not any(requested["t"] < r["t"] < at + 13 for r in failures),
                f"{version}: directly observed a candidate 500 during handover while ingress sent load to reserve")
        observe(result["state"] == "ready" and has_load(rates(after_promotion, 5))
                and all(r["st"] == 500 and r.get("v") == version for r in after_promotion),
                f"{version}: regression control promoted the bad candidate and then served its HTTP 500s")
    elif mode == "late500":
        observe(len(failures) >= 3 and any(requested["t"] < r["t"] < suffix["t"] for r in failures),
                f"{version}: real traffic reached the faulty candidate and got HTTP 500 while the upload was held")
        observe(result["state"] == "failed" and fact["deployment"]["state"] == "failed"
                and fact["status"].get("state") == "failed" and "500" in str(result.get("message")) and len(events) == 1,
                f"{version}: the failed trial stayed failed and emitted one HTTP 500 degradation")
        observe(after_pods == old_pods and not old_events, f"{version}: all three old pods kept running")
        if failures:
            start = min(r["t"] for r in failures) + 3
            observe(reply_window(start, start + 60, baseline),
                    f"{version}: all replies returned from the old version in the 60 s recovery window")
    else:
        observe(result["state"] == "ready" and reply_window(terminal_at + 1, terminal_at + 6, version),
                f"{version}: a healthy trial took over and served five seconds of sustained load")


def main():
    api = Api([1, 2, 3])
    pods = Pods()
    try:
        baseline = "initial"
        ident = send(api, baseline, "good")
        deployed = until("the baseline deployment", 120, lambda: terminal(api, ident), 0.2)
        require(deployed and deployed["state"] == "ready", "baseline deploy did not become ready")
        if MODE == "product":
            test(api, pods, baseline, "healthy", "good")
            baseline = "healthy"
        test(api, pods, baseline, "late", "late500")
    finally:
        for process in pods.processes:
            process.terminate()
        for process in pods.processes:
            process.wait(timeout=5)
    return bool(FAILURES)


if __name__ == "__main__":
    sys.exit(main())
