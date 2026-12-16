#!/usr/bin/env python3
"""SEC-001: the workload, written with the 1.2.2 SDK. Run in the client container:
    ~/nca123/bin/live client m2 python3 - MODE [ARG] < workload.py

  deploy   two apps and one job in one `cluster.deploy`: `web` (busybox httpd on 8080, 2 pods, a Route for
           web.sec001.test with https="internal", so no certificate authority is ever asked) and `client`
           (3 pods, `connects_to=["web"]`, sleeps); `report`, a manual job that sleeps 90 s.
  trigger  `cluster.jobs.run("report")` (the 1.1 record's `crons.runs.trigger`); prints the run ID
  wait ID  waits for the run and prints its state
  remove   removes `client`, `web` and `report`
Nothing here prints the API key.
"""
import os
import sys

from nabedra_container_apps import App, Cluster, Job, Route

IMG = os.environ["NCA_FIXTURE_IMAGE"]
SMALL = dict(reserved_cpu=0.1, reserved_memory="64Mi")


def main():
    mode = sys.argv[1]
    with Cluster.from_env() as cluster:
        if mode == "deploy":
            web = App("web", image=IMG, port=8080, health="/", scale=2,
                      command=["sh", "-c", "mkdir -p /www; echo SEC001-WEB > /www/index.html; exec httpd -f -p 8080 -h /www"],
                      routes=[Route("web.sec001.test", https="internal")], **SMALL)
            client = App("client", image=IMG, port=None, scale=3, command=["sleep", "3600"],
                         connects_to=["web"], **SMALL)
            report = Job("report", image=IMG, command=["sh", "-c", "echo report-start; sleep 90; echo report-done"], **SMALL)
            preview = cluster.deploy(web, client, report, dry_run=True)
            print("preview changes:", len(preview.changes))
            deployment = cluster.deploy(preview)
            status = deployment.wait_ready(timeout="5m")
            print("deployment ready:", getattr(status, "state", status))
        elif mode == "trigger":
            run = cluster.jobs.run("report")
            print("run", run.id, run.state)
        elif mode == "wait":
            run = cluster.jobs.runs.wait(sys.argv[2], timeout="3m")
            print("run", run.id, run.state)
            print("logs:", [line.message for line in cluster.jobs.runs.logs(run.id)])
        elif mode == "remove":
            cluster.apps.remove("client")
            cluster.apps.remove("web")
            cluster.jobs.remove("report")
            print("removed client, web, report")
        else:
            raise SystemExit("unknown mode " + mode)


if __name__ == "__main__":
    main()
