#!/usr/bin/env python3
"""COR-005: the work done through the SDK, from the client container (a container that is not a machine).

    live client m2 python3 - < steps.py          (reads NCA_ENDPOINT, NCA_API_KEY, NCA_FIXTURE_IMAGE, HOOK_SECRET, HOOK_URL)

Prints one line per step: `STEP <name> PASS|FAIL <detail>` and carries on after a failed step, so that the
negative control (whose health checks fail) still shows what the other steps did. The workloads are busybox
only: the health endpoint is a shell CGI script of busybox httpd, so that no machine and no workload runs Python.
"""

import base64
import os
import time

from nabedra_container_apps import App, Cluster, Job, Secret, Webhook

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]  # <registry>/live/busybox:stable
REGISTRY = IMAGE.rsplit("/live/", 1)[0]
HOOK_SECRET = os.environ["HOOK_SECRET"]
HOOK_URL = os.environ["HOOK_URL"]

# One busybox httpd per pod. `/cgi-bin/health` answers 500 on its first call and 200 on every later one;
# it logs each call with its status to /tmp/health.log. `web` answers 200 on `/index.html` from the start.
HEALTH_CGI = r"""#!/bin/sh
f=/tmp/health.count
n=$(cat $f 2>/dev/null || echo 0); n=$((n+1)); echo $n > $f
if [ "$n" -le 1 ]; then s=500; else s=200; fi
echo "$(date +%s) n=$n status=$s q=$QUERY_STRING ua=$HTTP_USER_AGENT" >> /tmp/health.log
if [ "$s" = 500 ]; then printf 'Status: 500 Internal Server Error\r\nContent-Type: text/plain\r\n\r\nfail\r\n'; else printf 'Content-Type: text/plain\r\n\r\nok\r\n'; fi
"""
HEALTH_CGI_B64 = base64.b64encode(HEALTH_CGI.encode()).decode()
SERVE = ('mkdir -p /www/cgi-bin; echo ok > /www/index.html; echo "$HEALTH_CGI_B64" | base64 -d > /www/cgi-bin/health; '
         'chmod +x /www/cgi-bin/health; exec httpd -f -p 8080 -h /www')


def say(name, ok, detail=""):
    print(f"STEP {name} {'PASS' if ok else 'FAIL'} {detail}".rstrip(), flush=True)
    return ok


def wait_for(predicate, seconds, every=2):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception:  # noqa: BLE001  the cluster may still be settling
            value = None
        if value:
            return value
        time.sleep(every)
    return None


def main():
    cluster = Cluster.from_env()
    status = cluster.status()
    say("sdk-status", True, f"revision {status.revision}")

    cluster.secrets.set("hook-key", HOOK_SECRET)
    common = dict(reserved_cpu=0.1, reserved_memory="64Mi")
    web = App("web", image=IMAGE, command=["sh", "-c", SERVE], env={"HEALTH_CGI_B64": HEALTH_CGI_B64}, port=8080,
              health="/index.html", scale=2, **common)
    flaky = App("flaky", image=IMAGE, command=["sh", "-c", SERVE], env={"HEALTH_CGI_B64": HEALTH_CGI_B64}, port=8080,
                health="/cgi-bin/health", scale=1, **common)
    report = Job("report", image=IMAGE, command=["sh", "-c", "echo report-done; sleep 1"], **common)  # no schedule
    tick = Job("tick", image=IMAGE, command=["sh", "-c", "echo tick-done"], schedule="* * * * *", **common)
    hook = Webhook("hook1", url=HOOK_URL, events=["run.*"], secret=Secret("hook-key"))

    try:
        deployment = cluster.deploy(web, flaky, report, tick, hook)
        say("deploy-accepted", True, f"{deployment.id} {deployment.action}")
        final = deployment.wait_ready(timeout="3m")
        say("deploy-ready", final.state == "ready", f"state {final.state}")
    except Exception as error:  # noqa: BLE001
        say("deploy-ready", False, f"{type(error).__name__}: {str(error)[:160]}")

    for name in ("web", "flaky"):
        got = wait_for(lambda name=name: cluster.apps.status(name).state == "ready", 30)
        s = cluster.apps.status(name)
        say(f"app-{name}-ready", bool(got), f"state {s.state} ready_pods {s.ready_pods}/{s.desired_pods}")

    try:
        run = cluster.jobs.run("report")
        done = cluster.jobs.runs.wait(run.id, timeout="2m")
        lines = [entry.message if hasattr(entry, "message") else str(entry) for entry in cluster.jobs.runs.logs(done.id)]
        say("job-manual-run", done.state == "succeeded" and any("report-done" in x for x in lines),
            f"run {done.id} trigger {done.trigger} state {done.state} exit {done.exit_code}")
    except Exception as error:  # noqa: BLE001
        say("job-manual-run", False, f"{type(error).__name__}: {str(error)[:160]}")

    try:
        result = cluster.webhooks.test("hook1")
        say("webhook-test", bool(result.ok), f"ok {result.ok}")
    except Exception as error:  # noqa: BLE001
        say("webhook-test", False, f"{type(error).__name__}: {str(error)[:160]}")

    # A failing operation: an image that does not exist (the preview already asks the registry).
    ghost = App("ghost", image=f"{REGISTRY}/live/does-not-exist:1", **common)
    try:
        deployment = cluster.deploy(ghost)
        try:
            deployment.wait_ready(timeout="60s")
            say("failing-deploy", False, "a deployment of a missing image became ready")
        except Exception as error:  # noqa: BLE001
            say("failing-deploy", True, f"refused after acceptance: {type(error).__name__}: {str(error)[:140]}")
        try:
            cluster.apps.remove("ghost")
        except Exception as error:  # noqa: BLE001
            print(f"NOTE ghost removal: {type(error).__name__}: {str(error)[:120]}", flush=True)
    except Exception as error:  # noqa: BLE001
        say("failing-deploy", True, f"refused at deploy: {type(error).__name__}: {str(error)[:140]}")

    say("sdk-status-after-failure", cluster.status().revision >= status.revision, f"revision {cluster.status().revision}")


main()
