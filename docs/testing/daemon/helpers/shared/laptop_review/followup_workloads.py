#!/usr/bin/env python3
"""Ordinary workload and cluster API observations for the December 7 follow-up."""

import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path
import shlex
import socket
import subprocess
import time

from concurrency_live import emit
from followup_core import Lab, signature, wait


class TestedCondition(AssertionError):
    pass


def expect(condition, observed):
    if not condition:
        raise TestedCondition(observed)


class Campaign(Lab):
    def setup(self):
        self.leader = self.endpoint_for(self.status(1)["leader"])
        self.members = self.machine_list(self.leader)
        self.voters = [self.endpoint_for(row["id"]) for row in self.members if row["voter"]]
        self.endpoints = [self.endpoint_for(row["id"]) for row in self.members]
        self.owned_apps = set()

    def api(self, method, path, body=None, *, statuses=(200,), node=None):
        return self.request(self.leader if node is None else node, method, path, body).require(*statuses)

    def apply(self, name, pods=(), **app):
        self.owned_apps.add(name)
        return self.api("PUT", "/v1/blueprint", {"apps": [{"name": name, "pods": list(pods), **app}]})

    def ready(self, path, count, seconds=38, generation=None):
        return wait(lambda: self.api("GET", path + "/instances")["items"],
                    lambda rows: len(rows) == count and all(row["status"] == "Ready" and
                    (generation is None or row["generation"] == generation) for row in rows), seconds)

    def sleeping_pod(self, replicas=1, **change):
        return {**self.pod("web", self.image, self.tag, replicas),
                "command": ["sh", "-ec", "echo followup-start; exec sleep 900"],
                "placement": {"strategy": "spread"}, **change}

    def serving_pod(self, replicas=1, **change):
        return self.sleeping_pod(replicas, ports=[8080], command=["sh", "-ec",
            "mkdir -p /tmp/fixture; printf 'followup-ready\\n' > /tmp/fixture/index.html; "
            "exec httpd -f -p 8080 -h /tmp/fixture"], **change)

    def container_rows(self, app):
        found = []
        for node in self.endpoints:
            output = self.cli(node, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
                              "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}')
            for record in output.splitlines():
                if f" {app}/" in record:
                    container, key, generation = record.split()
                    found.append({"node": node, "container": container, "instance": key, "generation": int(generation)})
        return sorted(found, key=lambda row: (row["instance"], row["generation"], row["node"]))

    def bash(self, node, text, *args):
        return self.cli(node, "sh", "-ec", text, "fixture", *args)

    def remove_apps(self):
        for app in sorted(self.owned_apps):
            self.cleanup(app, self.leader)


def no_python(f, name):
    checks = {}
    for node in f.voters:
        cmd = f.process(node, "sh", "-ec", "command -v python3 || true; ldd /usr/local/bin/nca")
        cmd.check_returncode()
        checks[node] = cmd.stdout.splitlines()
    expect(all(not any("python" in line.lower() for line in lines) for lines in checks.values()), checks)
    emit(id="COR-005", stage="interpreter_and_dynamic_link_observation", machines=checks)
    pod = f.serving_pod()
    f.apply(name, [pod], jobs=[{"name": "job", "image": f.image, "command": ["echo", "local-runtime"]}],
            crons=[{"name": "annual", "job": "job", "schedule": "0 0 1 1 *"}])
    base = f"/v1/apps/{name}"
    observed = f.ready(base + "/pods/web", 1)
    emit(id="COR-005", stage="pod_ready_without_python", instances=observed)
    job = f.api("POST", f"{base}/jobs/job:run")
    complete = wait(lambda: f.api("GET", f"{base}/jobs/{job['id']}"), lambda row: row["state"] == "succeeded", 30)
    backup = f.cli(f.leader, "nca", "--json", "cluster", "backup", f"/tmp/{name}.nca")
    return {"interpreters_and_dynamic_links": checks, "ready": observed, "job": complete, "backup": backup}


def no_cloud(f, name):
    routes = {}
    try:
        for node in f.voters:
            text = f.cli(node, "ip", "route", "show", "default")
            lines = text.splitlines()
            if len(lines) != 1:
                raise RuntimeError(f"expected one restorable Docker guest default route on node {node}: {lines}")
            default = shlex.split(lines[0])
            f.cli(node, "ip", "route", "delete", *default)
            routes[node] = default
        expect(all(not f.cli(node, "ip", "route", "show", "default") for node in routes), routes)
        emit(id="COR-006", stage="offline_routes_installed", voters=list(routes))
        f.apply(name, [f.serving_pod(2)], jobs=[{"name": "job", "image": f.image, "command": ["echo", "offline"]}])
        base = f"/v1/apps/{name}"
        ready = f.ready(base + "/pods/web", 2)
        job = f.api("POST", f"{base}/jobs/job:run")
        complete = wait(lambda: f.api("GET", f"{base}/jobs/{job['id']}"), lambda row: row["state"] == "succeeded", 40)
        return {"voters_without_default_route": list(routes), "ready": ready, "job": complete}
    finally:
        for node, route in routes.items():
            f.cli(node, "ip", "route", "replace", *route)


def restart(f, name):
    path = f"/v1/apps/{name}/pods/web"
    f.apply(name, [f.sleeping_pod(3)])
    f.ready(path, 3)
    old = f.api("GET", path)
    containers = f.container_rows(name)
    expect(len(containers) == 3, containers)
    f.api("POST", path + ":restart")
    new = f.api("GET", path)
    expect(new["generation"] == old["generation"] + 1 and new["spec"] == old["spec"], new)
    emit(id="COR-036", stage="restart_committed", generation_from=old["generation"], generation_to=new["generation"])
    f.ready(path, 3, 60, new["generation"])
    current = f.container_rows(name)
    expect(len(current) == 3 and not ({r["container"] for r in current} & {r["container"] for r in containers}), current)
    return {"before": containers, "after": current, "unchanged_spec": True}


def rollback(f, name):
    base = f"/v1/apps/{name}"
    pod = f.sleeping_pod(0, env={"FIXTURE": "first"})
    first = f.apply(name, [pod])["revision"]
    one = f.api("GET", base + "/pods/web")
    sibling = f.sleeping_pod(0, name="sibling")
    f.apply(name, [{**pod, "env": {"FIXTURE": "later"}}, sibling])
    separate = f.api("GET", base + "/pods/sibling")
    f.api("POST", base + "/pods/web:rollback", {"revision": first})
    restored = f.api("GET", base + "/pods/web")
    expect(restored["spec"] == one["spec"] and f.api("GET", base + "/pods/sibling") == separate,
           {"first": one, "restored": restored})
    return {"first_revision": first, "restored_spec": restored["spec"], "unchanged_sibling": separate}


def unready_rollout(f, name):
    path = f"/v1/apps/{name}/pods/web"
    pod = f.serving_pod(3)
    f.apply(name, [pod])
    f.ready(path, 3)
    original = f.container_rows(name)
    readiness = {"type": "exec", "command": ["sh", "-c", "exit 1"], "interval": "1s"}
    f.api("PUT", path, {**pod, "env": {"FIXTURE_UPDATE": "blocked"}, "readiness": readiness})
    generation = f.api("GET", path)["generation"]
    runtime = wait(lambda: f.container_rows(name), lambda rows: any(row["generation"] == generation for row in rows), 32)
    for _ in range(10):
        runtime = f.container_rows(name)
        slots = [r for r in runtime if r["generation"] == generation]
        expect(len(slots) == 1 and all(row in runtime for row in original), runtime)
        time.sleep(0.7)
    return {"original": original, "active_after_failed_readiness": runtime, "observation_s": 7}


def startup(f, name):
    path = f"/v1/apps/{name}/pods/web"
    checking = {"type": "exec", "command": ["test", "-e", "/tmp/release-start"], "interval": "1s"}
    diagnostic = {"type": "exec", "command": ["sh", "-c", "touch /tmp/liveness-ran"], "interval": "1s"}
    f.apply(name, [f.sleeping_pod(startup=checking, liveness=diagnostic)])
    rows = wait(lambda: f.container_rows(name), bool, 30)
    row = rows[0]
    time.sleep(4)
    status = f.api("GET", path + "/instances")["items"]
    ran = f.process(row["node"], "docker", "exec", row["container"], "test", "-e", "/tmp/liveness-ran")
    expect(ran.returncode == 1 and status and status[0]["status"] != "Ready",
           {"status": status, "liveness_marker_exit": ran.returncode})
    f.cli(row["node"], "docker", "exec", row["container"], "touch", "/tmp/release-start")
    f.ready(path, 1, seconds=24)
    return {"before_startup_release": status, "container_after": f.container_rows(name), "contained": row}


def prober(f, name):
    checked = []
    for index, (kind, good, bad) in enumerate((
        ("exec", {"command": ["sh", "-c", "exit 0"]}, {"command": ["sh", "-c", "exit 1"]}),
        ("tcp", {"port": 8080}, {"port": 8081}),
        ("http", {"port": 8080, "path": "/"}, {"port": 8080, "path": "/not-here"}),
    )):
        for suffix, definition, should_pass in (("good", good, True), ("bad", bad, False)):
            app = f"{name}-{index}{suffix}"
            pod = f.serving_pod(readiness={"type": kind, "interval": "1s", **definition})
            f.apply(app, [pod])
            path = f"/v1/apps/{app}/pods/web"
            if should_pass:
                rows = f.ready(path, 1, seconds=32)
            else:
                wait(lambda: f.container_rows(app), bool, 26)
                time.sleep(2)
                rows = f.api("GET", path + "/instances")["items"]
                expect(rows and rows[0]["status"] != "Ready", rows)
            checked.append({"kind": kind, "should_pass": should_pass, "rows": rows})
            emit(id="COR-057", stage="probe_result", **checked[-1])
    return {"checked": checked}


def image_resolve(f, name):
    tag = "172.31.229.29:5000/busybox:stable"
    revision = f.status(f.leader)["revision"]
    expected = f.image.rsplit("@", 1)[-1]
    results = [f.api("POST", "/v1/images:resolve", {"image": tag}, node=node) for node in f.voters]
    expect(all(expected in json.dumps(row) for row in results) and f.status(f.leader)["revision"] == revision, results)
    return {"tag": tag, "expected_digest": expected, "answers": results, "revision_unchanged": revision}


def logs(f, name):
    f.apply(name, [f.sleeping_pod(command=["sh", "-ec",
        "printf 'fixture-stdout\\n'; printf 'fixture-stderr\\n' >&2; sleep 6; echo fixture-follow; exec sleep 900"] )])
    path = f"/v1/apps/{name}/pods/web"
    f.ready(path, 1)
    reads = [f.cli(node, "nca", "pod", "logs", f"{name}/web/0") for node in f.voters]
    expect(all("fixture-stdout\nfixture-stderr" in output for output in reads), reads)
    proc = subprocess.Popen(["docker", "exec", f"{f.prefix}-m{f.voters[-1]}", "timeout", "9",
                             "nca", "pod", "logs", f"{name}/web/0", "--follow"],
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tail, error = proc.communicate(timeout=13)
    expect("fixture-follow" in tail, {"follow": tail, "error": error})
    return {"finite": reads, "follow": tail, "follow_exit": proc.returncode}


def unmanaged(f, name):
    node = f.voters[-1]
    id = f.cli(node, "docker", "run", "--detach", "--name", name, f.image, "sleep", "210")
    try:
        before = f.cli(node, "docker", "inspect", "--format", "{{.State.StartedAt}} {{json .Config.Labels}}", id)
        f.apply(f"{name}-managed", [f.sleeping_pod()])
        f.ready(f"/v1/apps/{name}-managed/pods/web", 1)
        f.api("POST", f"/v1/apps/{name}-managed/pods/web:restart")
        time.sleep(8)
        after = f.cli(node, "docker", "inspect", "--format", "{{.State.StartedAt}} {{json .Config.Labels}}", id)
        expect(before == after and "nca." not in after, {"before": before, "after": after})
        return {"node": node, "unlabelled_container": id, "initial_and_final": after}
    finally:
        f.cli(node, "docker", "rm", "-f", id)


def orphan(f, name):
    node = f.voters[-1]
    id = f.cli(node, "docker", "run", "--detach", "--name", name,
               "--label", f"nca.alloc={name}/web/0", "--label", "nca.generation=1",
               "--label", "nca.allocated_at=1", "--label", "nca.op=instance", f.image, "sleep", "210")
    start = time.monotonic()
    wait(lambda: f.process(node, "docker", "inspect", id).returncode, lambda value: value != 0, 40)
    return {"node": node, "removed_orphan_id": id, "elapsed_after_start_s": time.monotonic() - start}


CASES = {"COR-005": no_python, "COR-006": no_cloud, "COR-036": restart, "COR-039": rollback,
         "COR-053": unready_rollout, "COR-056": startup, "COR-057": prober, "COR-060": image_resolve,
         "COR-062": logs, "COR-067": unmanaged, "COR-069": orphan}


def main(cases=CASES):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checks", nargs="+", choices=cases)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", required=True, nargs="+")
    parser.add_argument("--ca", required=True, type=Path)
    parser.add_argument("--admin-file", required=True, type=Path)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    args.alt_image = args.image
    for id in args.checks:
        args.row = id
        f = Campaign(args)
        start = time.monotonic()
        timestamp = datetime.now(timezone.utc).isoformat()
        try:
            f.setup()
            result = cases[id](f, f"{f.tag}-{id.lower()}")
        except TestedCondition as error:
            result = {"outcome": "partial_fail", "observation": repr(error)}
        except Exception as error:
            result = {"outcome": "incomplete", "observation": repr(error)}
        finally:
            if hasattr(f, "owned_apps"):
                try:
                    f.remove_apps()
                except Exception as error:
                    emit(id=id, stage="cleanup_incomplete", error=repr(error))
        outcome = result.pop("outcome", "observed")
        emit(id=id, outcome=outcome, started_utc=timestamp, elapsed_s=time.monotonic() - start, **result)


if __name__ == "__main__":
    main()
