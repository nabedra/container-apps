#!/usr/bin/env python3
"""Verify that a live infrastructure attempt answers only its own volume request."""

import json
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from callbacks import OPS, VOTERS, open_operation, poll
from v3_fixture import Http, IMAGE, code, emit, local, sdk, spec, start_fixture


def current_attempt(job):
    template = '{{json (index .Config.Labels "nca.alloc")}} {{.Id}}'
    for node in VOTERS:
        ids = local(node, "docker", "ps", "-q", "--filter", "label=nca.alloc").stdout.decode().split()
        if not ids:
            continue
        labels = local(node, "docker", "inspect", "-f", template, *ids).stdout.decode().splitlines()
        for line in labels:
            label, container = line.rsplit(" ", 1)
            instance = json.loads(label)
            if not instance.startswith(f"_crons/{job}."):
                continue
            # Keep the attempt key inside this process. Record only the public request ID.
            raw = local(node, "docker", "inspect", "-f", "{{json .Config.Env}}", container).stdout
            env = dict(item.split("=", 1) for item in json.loads(raw))
            event = json.loads(env["NCA_EVENT"])
            return node, env["NCA_API_KEY"], event


def main():
    poll(lambda: all(Http(node).ok("GET", "cluster/status")["quorum_available"] for node in VOTERS))
    start_fixture()
    prefix = f"vvol-job-{uuid4().hex[:8]}"
    http = Http("m2")
    names = [f"{prefix}-{i}" for i in [1, 2]]
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    job = Job(prefix, on=[f"volume.{op}" for op in OPS], infrastructure=True, timeout="45s",
              command=["sleep", "15"], **workload)
    apps = [App(name, port=None, command=["sleep", "900"],
                volumes={"/data": Volume("shared", type="shared", size="32Mi")}, **workload)
            for name in names]
    cold = App(f"{prefix}-cold", port=None, scale=0, command=["sleep", "900"],
               volumes={"/data": Volume("shared", type="shared", size="32Mi")}, **workload)
    with sdk() as cluster:
        cluster.deploy(job, cold, *apps)
        requests = {name: open_operation(http, name, "create")[1] for name in names}
        try:
            node, key, event = poll(lambda: current_attempt(prefix))
            source = event["data"]["app_id"]
            target = next(app for app in names if app != source)
            row = requests[source]
            assert row["request_id"] == event["data"]["request_id"]
            probe = Http(node, key, tls_key=http.key)
            other = requests[target]
            status, reply, api_request = probe.call(
                "POST", f"volumes/{other['request_id']}:failed", {"message": "crossed synthetic request"},
            )
            assert status == 403 and code(reply) == "forbidden"
            assert http.ok("GET", f"volumes/{other['volume_id']}") == other
            emit("job refused for crossed request", host=node, scoped_request=row["request_id"],
                 crossed_request=other["request_id"], status=status, api_request=api_request)
            reply = probe.ok("POST", f"volumes/{row['request_id']}:failed", {"message": "fixture scope confirmed"})
            assert reply == {"applied": True}
            status = http.ok("GET", f"volumes/{row['volume_id']}")
            assert status["state"] == "failed"
            assert http.ok("GET", f"volumes/{other['volume_id']}") == other
            emit("job accepted for its current request", host=node, scoped_request=row["request_id"],
                 state=status["state"], other_unchanged=True)
        finally:
            for name, row in requests.items():
                http.ok("DELETE", f"apps/{name}")
                if http.call("GET", f"volumes/{row['volume_id']}")[0] == 200:
                    http.call("POST", f"volumes/{row['request_id']}:failed", {"message": "fixture cleanup"})
                poll(lambda: not http.ok("GET", f"volumes?app_id={name}")["items"])
            assert not http.ok("GET", f"volumes?app_id={cold.id}")["items"]
            http.ok("DELETE", f"apps/{cold.id}")
            assert http.call("GET", f"apps/{cold.id}")[0] == 404
            emit("zero-scale shared app removed before provisioning", app=cold.id)
            deleted = poll(lambda: http.ok("DELETE", f"jobs/{prefix}"), 45)
            assert deleted["removed"] and http.call("GET", f"jobs/{prefix}")[0] == 404
            emit("provider removed after failed and zero-scale apps", job=prefix)


if __name__ == "__main__":
    main()
