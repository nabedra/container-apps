#!/usr/bin/env python3
"""Measure ordinary lifecycle operations on the enrolled laptop fixture."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import signal
import time

from followup_core import wait
from followup_workloads import Campaign

IMAGE_SHA = "31c4377c5d4c91ae6e182e7d9016002774dc7f31e4e8fe617c719270679c5d90"
SOURCE = ("f510c3d5a2e4df1d01f15fb0187b384de0ebb18e clean | source manifest "
          "b1435fcaabe6018cc6a041311f25e1789627ed989f9cfb170e546e41c94960d0 | nca " + IMAGE_SHA)
EVIDENCE = Path(__file__).resolve().parents[4] / "daemon/evidence/laptop-followup"


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class ProbeEvidence(Campaign):
    def __init__(self, args, log):
        super().__init__(args)
        self.log = log
        self.assessed = False
        self.tag = f"lc-{self.tag.removeprefix('fup-')}"
        self.member_labels = {}
        self.pin = args.pin
        self.expected_cluster = args.cluster

    def machine_list(self, node):
        return [r for r in super().machine_list(node)
                if r["info"]["advertise"].rsplit(":", 1)[0] in self.hosts]

    def setup(self):
        super().setup()
        cluster = self.status(self.leader)
        assert cluster["id"] == self.expected_cluster, cluster["id"]
        assert len(cluster["voters"]) == 3 and len(self.endpoints) == 3, cluster
        for node in self.endpoints:
            daemon_hash = self.cli(node, "sha256sum", "/usr/local/bin/nca").split()[0]
            image = self.cli(node, "docker", "image", "inspect", "--format",
                             "{{.Id}} {{json .RepoDigests}}", self.image)
            self.event("source_check", node=node, cluster=cluster["id"], image=self.image,
                       docker_image=image, daemon_hash=daemon_hash)
            assert daemon_hash == IMAGE_SHA, "stock daemon digest required"

    def event(self, stage, **detail):
        print(json.dumps({"utc": timestamp(), "stage": stage, **detail}, sort_keys=True),
              file=self.log, flush=True)

    def pin_placement(self):
        node = self.pin or self.leader
        row = next(r for r in self.members if self.endpoint_for(r["id"]) == node)
        labels = row["info"].get("labels", {})
        self.member_labels[row["id"]] = labels
        self.api("POST", f'/v1/machines/{row["id"]}:label',
                 {"labels": {**labels, self.tag: "true"}})
        return {"selector": {"labels": {self.tag: "true"}}}

    def containers(self, app, stopped=False):
        found = []
        for node in self.endpoints:
            command = ["docker", "ps"]
            if stopped:
                command.append("-a")
            output = self.cli(node, *command, "--no-trunc", "--filter", "label=nca.alloc", "--format",
                              '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}')
            for item in output.splitlines():
                if f" {app}/" not in item:
                    continue
                container, instance, generation = item.split()
                found.append({"node": node, "container": container, "instance": instance,
                              "generation": int(generation)})
        return sorted(found, key=lambda row: row["instance"])

    def rows(self, app, pod):
        return self.api("GET", f"/v1/apps/{app}/pods/{pod}/instances")["items"]

    def in_container(self, row, *command):
        return self.cli(row["node"], "docker", "exec", row["container"], *command)

    def cleanup_run(self):
        try:
            self.remove_apps()
            for app in self.owned_apps:
                try:
                    wait(lambda: self.containers(app, True), lambda rows: not rows, 5)
                except TimeoutError:
                    assert self.request(self.leader, "GET", f"/v1/apps/{app}").status == 404
                    remaining = self.containers(app, True)
                    for row in remaining:
                        self.cli(row["node"], "docker", "rm", "-f", row["container"])
                    assert not self.containers(app, True)
                    self.event("cleanup_owned_residuals", app=app, removed=remaining)
        finally:
            for member, old in self.member_labels.items():
                self.api("POST", f"/v1/machines/{member}:label", {"labels": old})

    def starts(self, containers):
        started = {}
        for row in containers:
            value = self.cli(row["node"], "docker", "inspect", "--format",
                             "{{.State.StartedAt}}", row["container"])
            started[row["instance"].rsplit("/", 2)[1]] = value
        return started

    def creation_events(self, app, since):
        events = []
        for node in self.endpoints:
            output = self.cli(node, "docker", "events", "--since", str(since),
                              "--until", str(time.time()), "--filter", "type=container",
                              "--filter", "event=create", "--filter", "label=nca.alloc",
                              "--format", "{{json .}}")
            for line in output.splitlines():
                event = json.loads(line)
                actor = event["Actor"]
                alloc = actor["Attributes"]["nca.alloc"]
                if alloc.startswith(app + "/"):
                    events.append({"node": node, "instance": alloc, "container": actor["ID"],
                                   "time_ns": event["timeNano"]})
        return events


def startup(f, app):
    placement = f.pin_placement()
    command = ["sh", "-ec",
               'trap "exit 0" TERM; sleep 40 & child=$!; wait "$child"; mkdir -p /tmp/health; '
               'printf ok >/tmp/health/index.html; exec httpd -f -p 8080 -h /tmp/health']
    live = {"type": "http", "path": "/", "port": 8080, "interval": "1s", "timeout": "1s", "retries": 2}
    startup_check = {"type": "tcp", "port": 8080, "interval": "2s", "timeout": "1s", "retries": 30}
    names = ("protected", "short", "unprotected", "counted")
    pods = [f.sleeping_pod(name=name, placement=placement, command=command, ports=[8080],
                           liveness=live, lifecycle={"grace_period": "1s"}) for name in names]
    pods[0]["startup"] = startup_check
    pods[1]["startup"] = {**startup_check, "retries": 3}
    pods[3]["startup"] = {"type": "exec", "command": ["sh", "-ec",
                            "echo probe >>/tmp/startup-failures; exit 1"],
                          "interval": "2s", "timeout": "1s", "retries": 3}
    pods[3]["lifecycle"]["on_stop"] = ["sh", "-ec",
        "test -e /tmp/first-restart-count || wc -l </tmp/startup-failures >/tmp/first-restart-count"]
    f.apply(app, pods)
    containers = wait(lambda: f.containers(app), lambda rows: len(rows) == len(names), 35)
    original = f.starts(containers)
    runtime = {name: datetime.fromisoformat(value.replace("Z", "+00:00"))
               for name, value in original.items()}
    offsets = {name: round((datetime.now(timezone.utc) - value).total_seconds(), 3)
               for name, value in runtime.items()}
    f.event("startup_preconditions", initial=original, initial_sample_age_s=offsets, containers=containers)
    assert max(offsets.values()) < 4, "initial sample missed first-liveness control window"
    f.assessed = True
    restarted = {}
    seen_ready = None
    protected_restarted = False
    while True:
        now = datetime.now(timezone.utc)
        try:
            starts = f.starts(containers)
        except (RuntimeError, ValueError):
            starts = {}
        state = f.rows(app, "protected")
        elapsed = (now - runtime["protected"]).total_seconds()
        f.event("startup_sample", protected_elapsed_s=round(elapsed, 3), starts=starts,
                protected_status=[r["status"] for r in state])
        for name in names:
            if name in starts and starts[name] != original[name]:
                first_restart = datetime.fromisoformat(starts[name].replace("Z", "+00:00"))
                restarted.setdefault(name, (first_restart - runtime[name]).total_seconds())
        if elapsed < 40 and "protected" in restarted:
            protected_restarted = True
        if any(row["status"] == "Ready" for row in state) and seen_ready is None:
            seen_ready = elapsed
        if elapsed >= 46 or (seen_ready is not None and {"short", "unprotected"} <= restarted.keys()):
            break
        time.sleep(0.35 if elapsed < 16 else 0.8)
    count_probe = next(row for row in containers if "/counted/" in row["instance"])
    short_count = f.process(count_probe["node"], "docker", "exec", count_probe["container"],
                            "cat", "/tmp/first-restart-count")
    exec_failure_count = int(short_count.stdout.strip()) if short_count.returncode == 0 else None
    f.event("startup_result", first_restart_s=restarted, first_ready_s=seen_ready,
            exec_failures_before_first_restart=exec_failure_count)
    passed = (not protected_restarted and "protected" not in restarted and
              seen_ready is not None and 40 <= seen_ready <= 45 and
              4 <= restarted.get("short", float("inf")) <= 15 and
              restarted.get("unprotected", float("inf")) <= 5 and exec_failure_count == 3)
    return (
        "partial_pass" if passed else "partial_fail",
        f"Ready first sampled at {seen_ready!r} s after the protected process start. "
        f"First Docker restart delays in seconds were {restarted!r}. "
        f"The separate exec startup control counted {exec_failure_count} failing probes before its first restart.",
        "Exact failed TCP probe count and the altered daemon running liveness before startup."
    )


RESPONDER = r"""#!/bin/sh
IFS= read -r line || exit 0
request=$line
while IFS= read -r line; do
    [ "${line%?}" ] || break
done
read -r status delay < /tmp/http-control
printf '%s %s\n' "$status" "$request" >>/tmp/http-observed
sleep "$delay"
printf 'HTTP/1.1 %s Fixture\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK' "$status"
"""
EXEC_PROBE = r"""read -r code delay < /tmp/exec-control
printf '%s\n' "$code" >>/tmp/exec-observed
sleep "$delay"
exit "$code"
"""


def matrix(f, app):
    placement = f.pin_placement()
    common = {"interval": "1s", "timeout": "1s", "retries": 1}
    checks = {
        "http": {"type": "http", "path": "/probe"},
        "tcp": {"type": "tcp", "port": 8080},
        "exec": {"type": "exec", "command": ["sh", "-c", EXEC_PROBE]},
    }
    names = list(checks)
    f.apply(app, [f.sleeping_pod(name=name, replicas=3, placement=placement, ports=[8080, 8081],
                                 readiness={**common, **check}) for name, check in checks.items()])
    current = wait(lambda: f.containers(app), lambda rows: len(rows) == 9, 45)
    grouped = {kind: [r for r in current if r["instance"].rsplit("/", 2)[1] == kind]
               for kind in checks}

    def edit(row, script, *args):
        return f.in_container(row, "sh", "-ec", script, "fixture", *args)

    def prepare(row):
        edit(row, 'printf "%s" "$1" > /tmp/response; chmod 755 /tmp/response; '
                  'printf "200 0\n" >/tmp/http-control; printf "0 0\n" >/tmp/exec-control',
             RESPONDER)
    def start_server(row):
        f.cli(row["node"], "docker", "exec", "-d", row["container"],
              "sh", "-ec", "echo $$ >/tmp/listener.pid; exec nc -lk -p 8080 -e /tmp/response")

    def stop_server(row):
        edit(row, "kill $(cat /tmp/listener.pid)")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(prepare, current))
        list(pool.map(start_server, grouped["http"] + grouped["tcp"]))
        f.event("probe_preconditions", pods=names, runtime=current, readiness=checks, defaults_to=8080)

        def evaluate(kind, label, expected):
            f.assessed = True
            try:
                rows = wait(lambda: f.rows(app, kind),
                            lambda rows: len(rows) == 3 and all(
                                (r["status"] == "Ready") == expected for r in rows), 8)
            except TimeoutError:
                rows = f.rows(app, kind)
            ok = len(rows) == 3 and all((r["status"] == "Ready") == expected for r in rows)
            f.event("probe_case", kind=kind, label=label, expected_ready=expected, agreement=ok,
                    observed=[(r["name"], r["status"]) for r in rows])
            return ok

        def write_control(group, field, contents):
            list(pool.map(lambda row: edit(row, 'printf "%s\n" "$1" >"/tmp/$2-control"',
                                           contents, field), grouped[group]))

        success = []
        for kind in names:
            success.append(evaluate(kind, "initial-pass", True))
        for status, delay in [(302, 0), (399, 0), (400, 0), (404, 0), (500, 0), (200, 2)]:
            if status >= 400 or delay:
                write_control("http", "http", "200 0")
                success.append(evaluate("http", f"recovery-before-{status}-{delay}", True))
            write_control("http", "http", f"{status} {delay}")
            # Observe new checks even across consecutive successful cases.
            time.sleep(2.2)
            success.append(evaluate("http", f"{status}-delay-{delay}s", status < 400 and delay == 0))
        write_control("http", "http", "200 0")
        success.append(evaluate("http", "recovery-before-refusal", True))
        list(pool.map(stop_server, grouped["http"] + grouped["tcp"]))
        success.append(evaluate("http", "refused", False))
        success.append(evaluate("tcp", "closed", False))
        for code, delay in [(1, 0), (137, 0), (0, 2)]:
            write_control("exec", "exec", "0 0")
            success.append(evaluate("exec", f"recovery-before-{code}-{delay}", True))
            write_control("exec", "exec", f"{code} {delay}")
            success.append(evaluate("exec", f"exit-{code}-delay-{delay}s", False))
        for row in grouped["http"]:
            output = f.in_container(row, "cat", "/tmp/http-observed")
            lines = sorted(set(output.splitlines()))
            f.event("http_fixture_requests", instance=row["instance"], requests=lines)
            success.append(all(f"{status} GET /probe HTTP/1.1" in lines
                               for status in (200, 302, 399, 400, 404, 500)))
    return ("partial_pass" if all(success) else "partial_fail",
            f"{sum(success)} of {len(success)} readiness and fixture checks agreed across three replicas.",
            "Altered daemon that treats 4xx as success.")


def restart(f, app):
    assert len(f.endpoints) == 3, "three selected voters required"
    readiness = {"type": "http", "path": "/", "interval": "1s", "timeout": "1s", "retries": 1}
    f.apply(app, [f.serving_pod(3, readiness=readiness,
                  placement={"strategy": "spread", "distinct_machines": True}),
                  f.sleeping_pod(name="db")])
    base = f"/v1/apps/{app}"
    web = base + "/pods/web"
    db = base + "/pods/db"
    initial = f.ready(web, 3, seconds=45)
    f.ready(db, 1)
    assert len({r["machine_id"] for r in initial}) == 3, initial
    specs = {name: f.api("GET", base + "/pods/" + name) for name in ("web", "db")}
    initial_docker = f.containers(app, True)
    assert len(initial_docker) == 4, initial_docker
    f.event("restart_preconditions", initial=initial, docker=initial_docker,
            generations={name: row["generation"] for name, row in specs.items()})
    f.assessed = True

    def replacement(command, before, previous_specs, affected):
        f.event("restart_request", command=command, node=f.leader)
        since = time.time()
        start = time.monotonic()
        f.cli(f.leader, *command)
        after_spec = {name: f.api("GET", base + "/pods/" + name) for name in ("web", "db")}
        generation_ok = all(row["generation"] == previous_specs[name]["generation"] + (name in affected)
                            and row["spec"] == previous_specs[name]["spec"] for name, row in after_spec.items())
        f.event("restart_committed", expected=affected, unchanged_specs_and_expected_generations=generation_ok,
                generations={name: row["generation"] for name, row in after_spec.items()})
        before_ids = {row["instance"]: row["container"] for row in before}
        expected_ordinals = {"web-0", "web-1", "web-2"}
        counts = []
        seen_ids = {instance: set() for instance in before_ids}
        for tick in range(181):
            time.sleep(max(0, start + tick - time.monotonic()))
            current_web = f.rows(app, "web")
            current_db = f.rows(app, "db")
            live = f.containers(app, True)
            counts.append(sum(row["status"] == "Ready" for row in current_web))
            for row in live:
                if row["instance"] in seen_ids:
                    seen_ids[row["instance"]].add(row["container"])
            f.event("restart_sample", elapsed_s=round(time.monotonic()-start, 3),
                    web_ready=counts[-1], web_status=[(r["name"], r["generation"], r["status"])
                                                      for r in current_web],
                    db_status=[(r["name"], r["generation"], r["status"]) for r in current_db])
            if (len(current_web) == 3 and {r["name"] for r in current_web} == expected_ordinals and
                len(current_db) == 1 and all(r["status"] == "Ready" and
                    r["generation"] == after_spec[pod]["generation"] for pod, group in
                    (("web", current_web), ("db", current_db)) for r in group)):
                after_ids = {row["instance"]: row["container"] for row in live}
                unchanged_or_replaced = after_ids.keys() == before_ids.keys() and all(
                    (after_ids[key] != value) == (key.rsplit("/", 2)[1] in affected)
                    for key, value in before_ids.items()
                )
                expected_ids = all(len(ids | {before_ids[instance]}) == (
                    2 if instance.rsplit("/", 2)[1] in affected else 1)
                    for instance, ids in seen_ids.items())
                if len(live) == 4 and unchanged_or_replaced and expected_ids:
                    creations = f.creation_events(app, since)
                    expected_creations = all(
                        [event["container"] for event in creations if event["instance"] == instance]
                        == ([after_ids[instance]] if instance.rsplit("/", 2)[1] in affected else [])
                        for instance in before_ids
                    )
                    f.event("restart_converged", elapsed_s=round(time.monotonic() - start, 3),
                            min_ready=min(counts), after=live, runtime_create_events=creations,
                            one_create_per_affected_ordinal=expected_creations,
                            observed_ids={key: sorted(ids) for key, ids in seen_ids.items()})
                    return generation_ok and min(counts) >= 3 and expected_creations, live, after_spec, min(counts)
        f.event("restart_deadline", min_ready=min(counts), last_docker=live)
        return False, live, after_spec, min(counts)

    pod_pass, middle, middle_specs, pod_min = replacement(["nca", "pod", "restart", app + "/web"],
                                                         initial_docker, specs, ["web"])
    if len(middle) == 4 and all(r["status"] == "Ready" for r in f.rows(app, "web") + f.rows(app, "db")):
        app_pass, _, _, app_min = replacement(["nca", "app", "restart", app],
                                              middle, middle_specs, ["web", "db"])
    else:
        app_pass, app_min = False, None
    return ("partial_pass" if pod_pass and app_pass else "partial_fail",
            f"Pod and app restart replacement checks returned {pod_pass} and {app_pass}. "
            f"Minimum sampled web Ready counts were {pod_min} and {app_min}.",
            "Independent stop-all-first control build and any fixture conditions absent in the raw trace.")


def scale_zero(f, app):
    assert len(f.endpoints) == 3, "three selected voters required"
    path = f"/v1/apps/{app}/pods/web"
    source = app + "-client"
    connection = app + "-connection"
    destination = f"web.{app}.internal"
    domain = f"{app}.test"
    f.owned_connection = connection
    web = f.serving_pod(2, placement={"strategy": "spread", "distinct_machines": True},
                        mounts=[{"volume": "disk", "path": "/fixture-data"}])
    f.apply(app, [web], volumes=[{"name": "disk", "type": "persistent", "scope": "pod", "size": "16Mi"}],
            routes=[{"name": "public", "target": "web:8080", "domain": domain, "https": False}])
    f.apply(source, [f.sleeping_pod()])
    f.api("POST", "/v1/connections", {"name": connection, "source": source, "target": app + "/web",
                                      "ports": [8080], "protocol": "tcp"})
    before_rows = f.ready(path, 2, seconds=45)
    f.ready(f"/v1/apps/{source}/pods/web", 1, seconds=20)
    caller = f.containers(source)[0]
    before = f.containers(app)
    markers = {row["instance"]: f.tag + "-" + row["instance"].rsplit("/", 1)[1] for row in before}
    for row in before:
        f.in_container(row, "sh", "-ec", 'printf "%s" "$1" >/fixture-data/ordinal', "fixture",
                       markers[row["instance"]])
    assert len(before) == 2 and len({r["node"] for r in before}) == 2
    connected = f.api("GET", f"/v1/connections/{connection}")

    def resources():
        return json.loads(f.cli(f.leader, "nca", "--json", "cluster", "resources"))["allocated"]

    def route(node):
        result = f.process(node, "curl", "--max-time", "2", "-sS", "-o", "/dev/null", "-w",
                           "%{http_code}", "-H", f"Host: {domain}", "http://127.0.0.1", timeout=4)
        return result.stdout.strip()

    def dns():
        result = f.process(caller["node"], "docker", "exec", caller["container"], "nslookup",
                           destination, timeout=5)
        lines = result.stdout.splitlines()
        answer = False
        addresses = []
        for line in lines:
            if line.startswith("Name:"):
                answer = True
            if answer and line.startswith("Address") and ":" in line:
                try:
                    addresses.append(str(ipaddress.ip_address(line.split(":", 1)[1].strip())))
                except ValueError:
                    pass
        return {"exit": result.returncode, "output": lines, "answers": sorted(set(addresses))}

    def exchanges(rows):
        return [f.process(caller["node"], "docker", "exec", caller["container"], "wget",
                          "-T", "2", "-qO-", f'http://{row["ip"]}:8080/', timeout=5).stdout.strip()
                for row in rows]

    good_http = wait(lambda: exchanges(before_rows), lambda replies: replies == ["followup-ready"] * 2, 12)
    route_status = {node: route(node) for node in f.endpoints}
    active_routes = [node for node, status in route_status.items() if status == "200"]
    before_dns = dns()
    before_resources = resources()
    f.event("pre_scale", docker=before, marker_sha256={
        key: hashlib.sha256(marker.encode()).hexdigest() for key, marker in markers.items()},
        connection=connected["name"] if "name" in connected else connection,
        dns=before_dns, routes=route_status, allocated=before_resources, client=good_http,
        addr=[row["ip"] for row in before_rows])
    f.assessed = True
    start = time.monotonic()
    scale_command = ["nca", "pod", "scale", app + "/web", "--replicas"]
    f.event("scale_request", command=scale_command + ["0"])
    f.cli(f.leader, *scale_command, "0")
    empty = wait(lambda: (f.rows(app, "web"), f.containers(app, True)),
                 lambda observations: not any(observations), 31)
    zero_elapsed = time.monotonic() - start
    zero_route = {node: route(node) for node in active_routes}
    zero_dns = dns()
    zero_resources = resources()
    zero_connection = f.api("GET", f"/v1/connections/{connection}")
    listed = json.loads(f.cli(f.leader, "nca", "--json", "connections", "list"))["items"]
    connection_listed = any(row.get("name") == connection or row.get("spec", {}).get("name") == connection
                            for row in listed)
    f.event("zero_observations", instances_and_docker=empty, allocated=zero_resources,
            elapsed_s=round(zero_elapsed, 3), routes=zero_route, dns=zero_dns,
            unchanged_connection=zero_connection == connected, connection_listed=connection_listed)
    f.event("scale_request", command=scale_command + ["2"])
    f.cli(f.leader, *scale_command, "2")
    after_rows = f.ready(path, 2, seconds=45)
    after = f.containers(app)
    checks = [
        f.in_container(row, "cat", "/fixture-data/ordinal") == markers.get(row["instance"])
        and row["node"] == next(r["node"] for r in before if r["instance"] == row["instance"])
        for row in after
    ]
    after_http = wait(lambda: exchanges(after_rows), lambda replies: replies == ["followup-ready"] * 2, 12)
    f.apply(app + "-declared", [f.sleeping_pod(replicas=0)])
    declared = f.rows(app + "-declared", "web")
    declared_docker = f.containers(app + "-declared", True)
    f.event("scale_restore", docker=after, markers_and_home=checks, client=after_http,
            declared_zero_instances=declared, declared_zero_containers=declared_docker)
    route_ok = bool(active_routes) and all(status == "503" for status in zero_route.values())
    original_addrs = [row["ip"] for row in before_rows]
    empty_dns_reply = zero_dns["exit"] == 0 or any(
        "NXDOMAIN" in line or "No answer" in line for line in zero_dns["output"]
    )
    dns_ok = (before_dns["answers"] == sorted(original_addrs) and not zero_dns["answers"]
              and empty_dns_reply)
    reservation_ok = (before_resources["cpu_milli"] - zero_resources["cpu_milli"] == 40 and
                      before_resources["memory_bytes"] - zero_resources["memory_bytes"] == 64 * 1024**2)
    f.event("zero_oracle", route_ok=route_ok, dns_ok=dns_ok, reservation_ok=reservation_ok)
    passed = (zero_elapsed <= 31 and len(checks) == 2 and all(checks) and not declared and not declared_docker and
              zero_connection == connected and connection_listed and route_ok and dns_ok and reservation_ok)
    return ("passed_full" if passed else "partial_observed",
            f"Zero removed all allocations and Docker containers in {zero_elapsed:.2f} s. "
            f"Marker/home checks were {checks}. DNS, route 503 and reservation checks were "
            f"{dns_ok}, {route_ok} and {reservation_ok}.",
            "" if passed else "Any named clauses absent or incomplete in the raw trace.")


def main():
    cases = {"COR-056": (startup, 110, "startup and liveness marker setup"),
             "COR-057": (matrix, 205, "exec-success probe fixture setup"),
             "COR-036": (restart, 450, "stock three-replica restart fixture"),
             "EDGE-018": (scale_zero, 190, "zero-replicas")}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=cases)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", required=True, nargs="+")
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--ca", required=True, type=Path)
    parser.add_argument("--admin-file", required=True, type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--pin", type=int)
    parser.add_argument("--retry-ordinal", type=int, choices=(2, 3), default=2)
    args = parser.parse_args()
    args.alt_image = args.image
    run, cap, family = cases[args.row]
    raw = EVIDENCE / f"lifecycle-{args.row}-attempt-{args.retry_ordinal}.ndjson"
    started = timestamp()
    start = time.monotonic()

    def timed_out(_signal, _frame):
        raise TimeoutError("enforced row watchdog expired")

    signal.signal(signal.SIGALRM, timed_out)
    with raw.open("x", encoding="utf-8") as log:
        f = ProbeEvidence(args, log)
        name = f"{f.tag}-{args.row.lower()}"
        f.event("run", id=args.row, source=SOURCE, watchdog_s=cap, fixture_image=args.image,
                harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        signal.alarm(cap)
        try:
            f.setup()
            outcome, detail, outstanding = run(f, name)
        except Exception as error:
            expired = isinstance(error, TimeoutError) and str(error) == "enforced row watchdog expired"
            outcome = "timed_out" if expired else ("partial_observed" if f.assessed else "blocked_before_test")
            detail = f"{type(error).__name__}: {error}"
            outstanding = "Required lifecycle assertions beyond the recorded observations."
            f.event("run_interrupted", outcome=outcome, detail=detail)
        finally:
            elapsed = time.monotonic() - start
            signal.alarm(35)
            cleanup = True
            try:
                if hasattr(f, "owned_connection"):
                    f.api("DELETE", f"/v1/connections/{f.owned_connection}", statuses=(200, 204, 404))
                if hasattr(f, "owned_apps"):
                    f.cleanup_run()
            except Exception as error:
                cleanup = False
                f.event("cleanup_error", detail=f"{type(error).__name__}: {error}")
            finally:
                signal.alarm(0)
            f.event("run_complete", outcome=outcome, detail=detail, cleanup=cleanup)
    row = {
        "id": args.row, "attempt": "ordinary stock lifecycle checks", "retry_family": family,
        "retry_ordinal": args.retry_ordinal, "started_utc": started, "elapsed_s": round(elapsed, 4),
        "enforced_cap_s": cap,
        "runner_exit": 0, "source_identity": SOURCE, "local_outcome": outcome, "detail": detail,
        "outstanding": outstanding, "product_assertion": "yes" if f.assessed else "no",
        "method": "ordinary stock daemon CLI and HTTPS API with nested Docker runtime observations",
        "evidence": "daemon/evidence/laptop-followup/" + raw.name,
        "raw_artifact_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
    }
    with (EVIDENCE / "lifecycle.jsonl").open("a", encoding="utf-8") as ledger:
        print(json.dumps(row, sort_keys=True), file=ledger)
    print(args.row, outcome, f"{elapsed:.2f}s", flush=True)


if __name__ == "__main__":
    main()
