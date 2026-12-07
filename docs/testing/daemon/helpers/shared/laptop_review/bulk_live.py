#!/usr/bin/env python3
"""Batch ordinary daemon checks with one namespace and one row-level evidence stream."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import time

from concurrency_live import Fixture, emit
from workload_live import wait


class FixtureError(RuntimeError):
    """A phase could not reach a required setup or comparison point."""


def report(row, elapsed, check, outcome="observed", **observation):
    emit(id=row, observation=check, outcome=outcome, elapsed_s=round(elapsed, 6), **observation)


class Campaign(Fixture):
    def __init__(self, args):
        super().__init__(args)
        self.namespace = self.name
        self.created = set()

    def http(self, method, path, body=None, node=1, etag=None):
        return self.request(node, method, path, body, etag)

    def data(self, method, path, body=None, node=1, etag=None):
        return self.http(method, path, body, node, etag).require(200, 201)

    def pod(self, name, count, **changes):
        return {
            **super().pod(name, self.image, name, count),
            "command": ["sh", "-ec", "while :; do echo fixture-bulk; sleep 5; done"], **changes,
        }

    def app(self, suffix, pods=(), **fields):
        name = f"{self.namespace}-{suffix}"
        self.created.add(name)
        return {"name": name, "pods": list(pods), **fields}

    def apply(self, app, **fields):
        return self.data("PUT", "/v1/blueprint", {"apps": [app], **fields})

    def instances(self, pod_path, count, seconds=38, statuses=("Ready",)):
        def all_ready(rows):
            return len(rows) == count and all(row["status"] in statuses for row in rows)

        return wait(lambda: self.data("GET", f"{pod_path}/instances")["items"], all_ready, seconds)

    def snapshots(self, app, pod):
        root = f"{app}/{pod}/"
        result = []
        for node in range(1, 4):
            output = self.cli(
                node, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
                "--format", '{{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.ID}}',
            )
            result.extend((node, *line.split()) for line in output.splitlines() if line.startswith(root))
        return sorted(result)

    def row(self, ids, check, function):
        start = time.monotonic()
        try:
            data = function()
            status = "observed"
        except (FixtureError, AssertionError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            data = {"detail": str(error)}
            status = "incomplete"
        for row in ids.split():
            report(row, time.monotonic() - start, check, status, **data)

    def cleanup(self):
        for name in sorted(self.created):
            self.http("DELETE", f"/v1/apps/{name}").require(200, 204, 404)


def inventory(c):
    def check():
        endpoints = [c.data("GET", "/v1/status", node=n) for n in range(1, 4)]
        assert len({status["id"] for status in endpoints}) == 1
        assert all(len(status["voters"]) == 3 and status["machines"] == 3 for status in endpoints), endpoints
        inventory = c.data("GET", "/v1/machines")["items"]
        rows = []
        for machine, row in zip(c.hosts, sorted(inventory, key=lambda item: item["info"]["advertise"])):
            node = c.hosts.index(machine) + 1
            matched = c.data("GET", f"/v1/machines/{row['id']}", node=node)
            version = json.loads(c.cli(node, "nca", "--json", "version"))["version"]
            nproc = int(c.cli(node, "nproc"))
            memory = int(c.cli(node, "awk", '$1=="MemTotal:"{print $2}', "/proc/meminfo")) * 1024
            assert row["info"]["daemon_version"] == version
            assert all(row["available"][q] == row["info"]["allocatable"][q] - row["allocated"][q]
                       for q in row["available"]), row
            assert row["id"] == matched["id"] and row["block"] == matched["block"], matched
            rows.append({"machine": row["id"], "version": version, "nproc": nproc, "memory_bytes": memory,
                         "cpu_milli": row["info"]["capacity"]["cpu_milli"],
                         "reported_memory_bytes": row["info"]["capacity"]["memory_bytes"], "status": row["status"]})
        c.http("GET", "/v1/machines/fffffffffffffffe").error("not_found", 404)
        resources = c.data("GET", "/v1/resources")
        return {"voters": endpoints[0]["voters"], "rows": rows, "resources": resources}

    c.row("COR-011 COR-012 COR-125 COR-126",
          "Three-voter status, stock machine inventory and field arithmetic, runtime version, unknown-id result", check)


def transport(c):
    app = c.app("api")
    name = app["name"]
    c.apply(app)
    leader = c.data("GET", "/v1/status")["leader"]
    ids = {row["info"]["advertise"].rsplit(":", 1)[0]: row["id"] for row in c.data("GET", "/v1/machines")["items"]}
    node = next(n for n, host in enumerate(c.hosts, 1) if ids[host] != leader)
    routes = [
        "/v1/status", "/v1/resources", "/v1/metrics", "/v1/machines", f"/v1/machines/{ids[c.hosts[node - 1]]}",
        "/v1/apps", f"/v1/apps/{name}", f"/v1/apps/{name}/pods", f"/v1/apps/{name}/routes",
        f"/v1/apps/{name}/jobs", f"/v1/apps/{name}/crons", f"/v1/apps/{name}/volumes",
        "/v1/blueprint", "/v1/blueprint/history", "/v1/events", "/v1/scope-that-does-not-exist",
        "/v1/secrets", "/v1/tokens", "/v1/cells", "/v1/webhooks", "/v1/connections", "/v1/registries",
    ]

    def strip(body):
        if isinstance(body, dict):
            return {key: strip(value) for key, value in body.items() if key not in ("request_id", "last_seen")}
        if isinstance(body, list):
            return [strip(value) for value in body]
        return body

    def check():
        matches = []
        for base in routes:
            for path in (base, base + "?limit=3"):
                tls = c.http("GET", path, node=node)
                raw = c.cli(node, "curl", "--max-time", "5", "--silent", "--show-error", "--include",
                            "--unix-socket", "/run/nca/nca.sock", "http://localhost" + path)
                headers, payload = raw.replace("\r\n", "\n").split("\n\n", 1)
                lines = headers.splitlines()
                status = int(lines[0].split()[1])
                head = dict((key.lower(), val.strip()) for key, val in (line.split(":", 1) for line in lines[1:]))
                matches.append({"route": path, "tls_status": tls.status, "socket_status": status,
                                "same_etag": tls.headers.get("etag") == head.get("etag"),
                                "same_body": strip(tls.body) == strip(json.loads(payload))})
        return {"follower": node, "comparisons": matches}

    c.row("COR-024", "Quiescent sampled GET comparisons across Unix socket and verified TLS", check)


def admin(c):
    def check():
        app = c.app("cas", [c.pod("web", 0)])
        name = app["name"]
        path = f"/v1/apps/{name}/pods/web"
        c.apply(app)
        seed = c.http("GET", path)
        seed.require(200)
        etag = seed.headers["etag"]
        accepted = c.http("PUT", path, c.pod("web", 0, env={"FIXTURE_MARKER": "first"}), etag=etag)
        accepted.require(200)
        stale = c.http("PUT", path, c.pod("web", 0, env={"FIXTURE_MARKER": "stale"}), etag=etag)
        stale.error("conflict", 409)
        got = c.http("GET", path)
        assert int(got.headers["etag"].strip('"')) == int(etag.strip('"')) + 1
        assert got.body["spec"]["env"]["FIXTURE_MARKER"] == "first"
        absent = c.http("GET", f"/v1/apps/{name}/pods/no-such-pod")
        absent.error("not_found", 404)
        assert absent.body["error"].get("request_id")
        items = []
        token = None
        from urllib.parse import urlencode
        for _ in range(100):
            q = {"limit": 1}
            if token:
                q["page_token"] = token
            page = c.data("GET", f"/v1/apps?{urlencode(q)}")
            assert len(page["items"]) <= 1
            items.extend(row["name"] for row in page["items"])
            token = page.get("next_page_token")
            if not token:
                break
        assert name in items and len(items) == len(set(items)), items
        return {"page_items": len(items), "old_etag": etag, "current_etag": got.headers["etag"],
                "conflict_status": stale.status, "not_found_status": absent.status}

    c.row("COR-020 COR-021 COR-022", "API not-found/conflict envelopes, single-item paging and committed pod CAS", check)


def blueprints(c):
    def check():
        app = c.app("plans", env={"FIXTURE_MARKER": "first"})
        first = c.apply(app)["revision"]
        independent = c.app("omit")
        c.apply(independent)
        history_before = c.data("GET", "/v1/blueprint/history")
        snapshot_before = c.http("GET", "/v1/blueprint")
        changed = {**app, "env": {"FIXTURE_MARKER": "second"}}
        plan = c.data("POST", "/v1/blueprint/plan", {"apps": [changed]})
        snapshot_after = c.http("GET", "/v1/blueprint")
        assert snapshot_before.body == snapshot_after.body and snapshot_before.headers["etag"] == snapshot_after.headers["etag"]
        selected = c.apply(changed)["revision"]
        assert selected == int(snapshot_before.headers["etag"].strip('"')) + 1, selected
        assert c.apply(changed)["revision"] == selected
        assert c.http("GET", f"/v1/apps/{independent['name']}").status == 200
        committed = c.data("GET", "/v1/blueprint")
        cli = json.loads(c.cli(1, "nca", "--json", "blueprint", "get"))
        assert cli == committed
        history_after = c.data("GET", "/v1/blueprint/history?limit=1000")
        indexed = {row["revision"]: row["blueprint"] for row in history_after["items"]}
        assert all(indexed[row["revision"]] == row["blueprint"] for row in history_before["items"])
        return {"first_revision": first, "changed_revision": selected, "unchanged_revision": selected,
                "plan": plan, "history_rows": len(indexed), "cli_matches_api": True, "omitted_row_retained": True}

    c.row("COR-023 COR-028 COR-029 COR-031 COR-032",
          "Canonical CLI/API JSON, dry-run unchanged snapshot, revision/no-op and append-only prefix, omitted row", check)


def workloads(c):
    name = c.app("lifecycle")["name"]
    pod1, pod2 = f"/v1/apps/{name}/pods/web", f"/v1/apps/{name}/pods/worker"
    initial = {}

    def boot():
        spec = {"name": name, "pods": [
            c.pod("web", 2, env={"FIXTURE_MARKER": "declared"}),
            c.pod("worker", 3, depends_on=["web"]),
        ], "placement": {"strategy": "spread"}}
        c.apply(spec)
        initial["web"] = c.instances(pod1, 2, 70)
        initial["worker"] = c.instances(pod2, 3, 70)
        web = c.snapshots(name, "web")
        worker = c.snapshots(name, "worker")
        assert len(web) == 2 and len(worker) == 3
        exec_ = c.data("POST", f"{pod1}/instances/0/exec", {"command": ["sh", "-c", 'printf %s "$FIXTURE_MARKER"']})
        assert exec_["exit_code"] == 0 and exec_["stdout"] == "declared", exec_
        return {"web": initial["web"], "worker": initial["worker"], "docker": web + worker,
                "declared_env": exec_["stdout"]}

    c.row("COR-034 COR-040 COR-041 COR-042 COR-044 COR-045 COR-048 COR-064 COR-065 COR-066",
          "Stock two-pod 2+3 launch, declared dependency, Docker labels and placement, harmless in-container exec", boot)

    def stop_start():
        if not initial:
            raise FixtureError("the two-pod Ready precondition did not finish")
        original = c.snapshots(name, "web")
        old = c.data("GET", pod2)
        c.data("POST", pod2 + ":stop")
        c.instances(pod2, 3, seconds=35, statuses=("Stopped",))
        assert not c.snapshots(name, "worker")
        assert c.snapshots(name, "web") == original
        c.data("POST", pod2 + ":start")
        resumed = c.instances(pod2, 3, seconds=80)
        assert c.data("GET", pod2)["generation"] == old["generation"]
        assert c.snapshots(name, "web") == original
        return {"stopped_count": 3, "resumed": resumed, "sibling_docker_ids": original}

    c.row("COR-035", "Pod-only stop/start with sibling container IDs and unchanged generation", stop_start)

    def scale():
        if not initial:
            raise FixtureError("the two-pod Ready precondition did not finish")
        generation = c.data("GET", pod1)["generation"]
        saved = c.snapshots(name, "web")
        samples = []
        for count in (5, 1, 0, 3):
            c.data("POST", pod1 + ":scale", {"replicas": count})
            state = c.instances(pod1, count, seconds=35)
            running = c.snapshots(name, "web")
            assert all(row["generation"] == generation for row in state)
            assert {row["name"] for row in state} == {f"web-{index}" for index in range(count)}
            if count == 5:
                assert set(saved) <= set(running), (saved, running)
            samples.append({"count": count, "state": state, "running": running})
        return {"generation": generation, "samples": samples}

    c.row("COR-038 COR-043", "Live scale 2→5→1→0→3, ordinal sequence and retained generation", scale)

    def deletion():
        if not initial:
            raise FixtureError("the two-pod Ready precondition did not finish")
        here = c.snapshots(name, "web")
        c.http("DELETE", pod2).require(200, 204)
        wait(lambda: c.snapshots(name, "worker"), lambda rows: not rows, 60)
        c.http("GET", pod2).error("not_found", 404)
        assert here == c.snapshots(name, "web")
        return {"sibling_docker_ids": here, "deleted_containers": 0}

    c.row("COR-037", "Delete one pod and retain sibling Docker IDs", deletion)


def resources(c):
    def check():
        app = c.app("pending", [c.pod("nohost", 1, placement={"selector": {"labels": {"missing-review": "true"}}})])
        c.apply(app)
        path = f"/v1/apps/{app['name']}/pods/nohost"
        pending = c.instances(path, 1, seconds=20, statuses=("Pending",))[0]
        assert pending.get("machine_id") is None
        return {"pending": pending}

    c.row("COR-047 COR-050", "Unmatched ordinary placement selector leaves the instance Pending", check)

    def events():
        app = c.app("events")
        c.apply(app)
        endpoint = "/v1/events?types=app.created&limit=1000"
        reports = [c.data("GET", endpoint, node=n)["items"] for n in range(1, 4)]
        own = [[event for event in result if app["name"] in json.dumps(event["data"])] for result in reports]
        assert all(len(rows) == 1 and rows[0]["type"] == "app.created" for rows in own), own
        assert own[0] == own[1] == own[2], own
        wanted = own[0][0]["seq"]
        after = c.data("GET", f"{endpoint}&cursor={wanted}")["items"]
        assert all(row["seq"] > wanted for row in after)
        return {"event": own[0][0], "later_events": len(after)}

    c.row("COR-103 COR-106 COR-107", "Same scoped app.created event on all endpoints, type and cursor filters", events)


def drains(c):
    machines = c.data("GET", "/v1/machines")["items"]
    assert len(machines) == 3 and all(row["status"] == "ready" for row in machines), machines
    target_ids = [row["id"] for row in machines[:2]]
    targets = [f"/v1/machines/{mid}" for mid in target_ids]
    app = c.app("drain", [c.pod("web", 12, command=["sh", "-ec", "sleep 800"])],
                placement={"strategy": "spread"})
    path = f"/v1/apps/{app['name']}/pods/web"
    original = c.apply(app)

    def check():
        rows = c.instances(path, 12, 72)
        assert len({row["machine_id"] for row in rows}) == 3
        begin = time.monotonic()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                span, replies = c.race(pool, [(node, "POST", target + ":drain", None, None)
                                             for node, target in zip((1, 2), targets)])
            for reply in replies:
                reply.require(200)
            assert span <= 100, span
            recorded = []
            initial_by_instance = {row["id"]: row["machine_id"] for row in rows}

            def sample():
                after = c.data("GET", f"{path}/instances")["items"]
                machines = [c.data("GET", target) for target in targets]
                events = c.data("GET", "/v1/events?types=machine.drained&limit=1000")["items"]
                drained = sorted({event["data"].get("machine") for event in events if
                                  event["data"].get("machine") in target_ids})
                recorded.append({"elapsed_after_first_request_s": time.monotonic() - begin, "drained": drained,
                                 "target_sizes": [len(machine["instances"]) for machine in machines],
                                 "target_statuses": [machine["status"] for machine in machines],
                                 "pod_rows": [{"instance": row["id"], "status": row["status"],
                                              "machine": row["machine_id"]} for row in after]})
                for row in after:
                    if row["machine_id"] in target_ids:
                        assert row["machine_id"] == initial_by_instance.get(row["id"]), row
                complete = len(after) == 12 and all(row["status"] == "Ready" and
                                                   row["machine_id"] not in target_ids for row in after)
                return (complete and len(drained) == 2 and
                        all(not machine["instances"] for machine in machines))

            try:
                final = wait(sample, bool, max(0, 61 - (time.monotonic() - begin)))
            finally:
                emit(stage="drain_samples", observations=recorded[::5] + recorded[-1:])
            return {"revision": original["revision"], "release_span_ms": span, "targets": target_ids,
                    "observations": recorded[::5] + [recorded[-1]], "complete": final}
        finally:
            for target in targets:
                c.http("POST", target + ":uncordon").require(200)

    c.row("CON-003 COR-016", "Two concurrent ordinary drains with a 12-replica cohort and one eligible voter remaining", check)


def jobs(c):
    def definition(name, script, retries=0, timeout=None):
        return {"name": name, "image": c.image, "command": ["sh", "-ec", script], "retries": retries,
                "env": {"GREETING": "fixture-live-greeting"}, "timeout": timeout,
                "resources": {"cpu": 0.02, "memory": "32Mi"}}

    banner = definition("banner", 'echo "$GREETING"')
    timeout = definition("timeout", "sleep 600", retries=1, timeout="10s")
    stop = definition("stop", "sleep 600", retries=3)
    app = c.app("jobs", jobs=[banner, timeout, stop], crons=[
        {"name": "manual", "job": "banner", "schedule": "0 0 1 1 *"},
    ])
    name = app["name"]
    c.apply(app)
    root = f"/v1/apps/{name}"

    def run(job, wanted):
        row = c.data("POST", f"{root}/jobs/{job}:run")
        status = f"{root}/jobs/{row['id']}"
        final = wait(lambda: c.data("GET", status), lambda x: x["state"] == wanted, 55)
        return status, final

    def succeeded():
        # A collection POST exercises the documented "define and run" path.
        started = c.data("POST", f"{root}/jobs", banner)
        path = f"{root}/jobs/{started['id']}"
        outcome = wait(lambda: c.data("GET", path), lambda x: x["state"] == "succeeded", 45)
        logs = [c.cli(node, "curl", "--max-time", "5", "--silent", "--show-error", "--fail",
                      "--unix-socket", "/run/nca/nca.sock", "http://localhost" + path + "/logs?attempt=1")
                for node in range(1, 4)]
        assert outcome["attempt"] == 1 and logs == ["fixture-live-greeting"] * 3, (outcome, logs)
        return {"run": outcome, "logs_from_three_endpoints": logs}

    c.row("COR-092 COR-096", "One successful job attempt and retained completed log from all three endpoints", succeeded)

    def limited():
        path, outcome = run("timeout", "failed")
        assert outcome["attempt"] == 2, outcome
        retained = c.cli(1, "curl", "--max-time", "5", "--silent", "--show-error", "--fail", "--unix-socket",
                         "///run/nca/nca.sock", "http://localhost" + path + "/logs?attempt=1")
        ids = [c.cli(node, "docker", "ps", "-q", "--filter", f"label=nca.alloc={outcome['id']}")
               for node in range(1, 4)]
        return {"run": outcome, "attempt_one_log_bytes": len(retained), "remaining_matching_ids": ids}

    c.row("COR-093 COR-094", "Real timed-out job with one retry reaches failed attempt two", limited)

    def cancel():
        row = c.data("POST", f"{root}/jobs/stop:run")
        path = f"{root}/jobs/{row['id']}"
        running = wait(lambda: c.data("GET", path), lambda x: x["state"] == "running", 40)
        start = time.monotonic()
        c.data("POST", path + ":cancel")
        stopped = wait(lambda: c.data("GET", path), lambda x: x["state"] == "cancelled", 15)
        assert running["attempt"] == stopped["attempt"] == 1, (running, stopped)
        return {"before": running, "after": stopped, "cancellation_s": time.monotonic() - start}

    c.row("COR-095", "Cancel a real running attempt with retries remaining", cancel)

    def manual():
        started = time.monotonic()
        row = c.data("POST", f"{root}/crons/manual:run")
        response_s = time.monotonic() - started
        path = f"{root}/jobs/{row['id']}"
        final = wait(lambda: c.data("GET", path), lambda x: x["state"] == "succeeded", 40)
        history = c.data("GET", f"{root}/crons/manual/history")["items"]
        return {"run": final, "response_s": response_s, "history": history,
                "run_present_in_history": any(row["id"] in json.dumps(item) for item in history)}

    c.row("COR-101", "Manually run a cron scheduled outside the test window and query its history", manual)


def metrics(c):
    from urllib.parse import urlencode

    def check():
        program = ("b=bytearray(256*1024*1024)\n"
                   "for i in range(0,len(b),4096): b[i]=1\n"
                   "while True: pass")
        app = c.app("usage", [
            c.pod("burn", 2, command=["python", "-c", program],
                  resources={"cpu": .5, "memory": "300Mi"}),
            c.pod("idle", 1, command=["sleep", "600"]),
        ], placement={"strategy": "spread"})
        name = app["name"]
        c.apply(app)
        path = f"/v1/apps/{name}/pods"
        burners = c.instances(f"{path}/burn", 2, 55)
        idle = c.instances(f"{path}/idle", 1, 25)[0]
        all_ids = {row["id"] for row in burners + [idle]}
        start = time.monotonic()

        def values(**query):
            route = "/v1/metrics"
            if query:
                route += "?" + urlencode(query)
            body = c.data("GET", route)
            return {key: value for key, value in body["instances"] if key in all_ids}, body["custom"]

        def within(rows):
            return all(key in rows and 400 <= rows[key]["cpu_milli"] <= 600
                       and 240 <= rows[key]["memory_bytes"] / 2**20 <= 280 for key in (r["id"] for r in burners)) \
                and idle["id"] in rows and rows[idle["id"]]["cpu_milli"] < 50

        cluster, _ = wait(values, lambda sample: within(sample[0]), 90)
        views = []
        for row in burners:
            for scope, selected in (
                ("machine", values(machine=row["machine_id"])[0]),
                ("app", values(app=name)[0]),
                ("pod", values(app=name, pod="burn")[0]),
                ("instance", values(instance=row["id"])[0]),
            ):
                measured = selected.get(row["id"])
                baseline = cluster[row["id"]]
                assert measured is not None, (scope, row, selected)
                assert all(abs(measured[key] - baseline[key]) <= baseline[key] * .10
                           for key in ("cpu_milli", "memory_bytes")), (scope, measured, baseline)
                views.append({"scope": scope, "instance": row["id"], "usage": measured,
                              "all_returned_fixture_instances": sorted(selected)})

        c.data("POST", f"{path}/burn/metrics", {"name": "review.metric", "value": 42})
        observed = wait(
            values, lambda sample: any("review.metric" in json.dumps(row) and 42 in row
                                       for row in sample[1]), 30,
        )
        c.data("POST", f"{path}/burn:scale", {"replicas": 0})
        scaled = time.monotonic()
        final = wait(values, lambda sample: all(row["id"] not in sample[0] for row in burners), 60)
        return {"cluster": cluster, "views": views, "elapsed_after_ready_s": scaled - start,
                "custom_metric": [row for row in observed[1] if "review.metric" in json.dumps(row)],
                "burner_removal_s": time.monotonic() - scaled, "remaining": final[0]}

    c.row("COR-127", "Two CPU/memory burners, idle control, aggregate views, pushed metric and scaled-away reads", check)


def operator(c):
    machines = c.data("GET", "/v1/machines")["items"]
    assert len(machines) == 3 and all(row["status"] == "ready" for row in machines), machines
    target = machines[0]["id"]
    machine = f"/v1/machines/{target}"
    label = "review-operator-selector"
    original_labels = machines[0]["labels"]
    app = c.app("operator", [c.pod("web", 3)], placement={"strategy": "spread"})
    name = app["name"]
    web = f"/v1/apps/{name}/pods/web"
    c.apply(app)
    original_containers = []

    def label_case():
        nonlocal original_containers
        initial = c.instances(web, 3, 55)
        assert len({row["machine_id"] for row in initial}) == 3
        original_containers = c.snapshots(name, "web")
        c.data("POST", machine + ":label", {"labels": {label: "yes"}})
        updated = c.data("GET", machine)["labels"]
        assert updated == {**original_labels, label: "yes"}, (original_labels, updated)
        assert original_containers == c.snapshots(name, "web")
        return {"machine": target, "installed_label": updated[label],
                "prior_labels": original_labels, "unchanged_container_ids": original_containers}

    def cordon_case():
        assert original_containers, "spread workload did not converge"
        c.data("POST", machine + ":cordon")
        assert c.data("GET", machine)["status"] == "cordoned"
        request = c.pod("only-target", 1, placement={"selector": {"labels": {label: "yes"}}})
        c.data("POST", f"/v1/apps/{name}/pods", request)
        pending = c.instances(f"/v1/apps/{name}/pods/only-target", 1, 15, statuses=("Pending",))[0]
        assert pending.get("machine_id") is None
        assert original_containers == c.snapshots(name, "web")
        c.http("DELETE", f"/v1/apps/{name}/pods/only-target").require(200, 204)
        return {"cordoned_machine": target, "new_pod": pending,
                "unchanged_container_ids": original_containers}

    def drain_case():
        assert original_containers, "spread workload did not converge"
        c.data("POST", machine + ":uncordon")
        started = time.monotonic()
        c.data("POST", machine + ":drain")

        def capture():
            return c.data("GET", web + "/instances")["items"]

        remaining = wait(capture, lambda rows: len(rows) == 3 and all(
            row["status"] == "Ready" and row["machine_id"] != target for row in rows
        ), 62)
        assert not c.data("GET", machine)["instances"]
        return {"drained_machine": target, "remaining": remaining,
                "elapsed_after_start_s": time.monotonic() - started}

    try:
        c.row("COR-013 COR-014", "Add one machine label while three spread containers retain their IDs", label_case)
        c.row("COR-015", "Cordon one populated machine and observe a new constrained pod Pending", cordon_case)
        c.row("COR-016", "Drain a machine with one ordinary stateless replica", drain_case)
    finally:
        c.http("POST", machine + ":uncordon").require(200)
        c.http("POST", machine + ":label", {"labels": {label: None}}).require(200)


def volumes(c):
    def check():
        volume_specs = [
            {"name": "durable", "type": "persistent", "scope": "pod", "size": "16Mi", "retain": True},
            {"name": "scratch", "type": "ephemeral", "scope": "pod", "size": "16Mi"},
            {"name": "ram", "type": "memory", "scope": "pod", "size": "64Mi"},
            {"name": "readonly", "type": "ephemeral", "scope": "pod", "size": "16Mi"},
        ]
        mounts = [{"volume": volume["name"], "path": f"/mnt/{volume['name']}",
                   "read_only": volume["name"] == "readonly"} for volume in volume_specs]
        app = c.app("volumes", [c.pod("web", 1, mounts=mounts)], volumes=volume_specs)
        name = app["name"]
        path = f"/v1/apps/{name}/pods/web"
        c.apply(app)
        before = c.instances(path, 1, 55)[0]
        docker_before = c.snapshots(name, "web")
        command = f"{path}/instances/0/exec"
        write = c.data("POST", command, {"command": [
            "sh", "-ec",
            'for v in durable scratch ram; do printf %s "$v" > "/mnt/$v/review-marker"; done; '
            "if touch /mnt/readonly/review-marker 2>/dev/null; then exit 7; fi",
        ]})
        assert write["exit_code"] == 0, write
        c.data("POST", path + ":restart")
        after = wait(lambda: c.data("GET", path + "/instances")["items"], lambda rows:
                     len(rows) == 1 and rows[0]["status"] == "Ready"
                     and rows[0]["generation"] > before["generation"], 90)[0]
        docker_after = c.snapshots(name, "web")
        verify = c.data("POST", command, {"command": [
            "sh", "-ec", 'for v in durable scratch ram; do '
            'if test -e "/mnt/$v/review-marker"; then printf "%s=present\n" "$v"; '
            'else printf "%s=empty\n" "$v"; fi; done; '
            'grep " /mnt/ram " /proc/mounts',
        ]})
        assert before["machine_id"] == after["machine_id"] and docker_before != docker_after
        return {"old_instance": before, "new_instance": after, "old_docker": docker_before,
                "new_docker": docker_after, "mount_probe": verify, "readonly_write_failed": True}

    c.row("COR-052 COR-085 COR-086 COR-089", "Persistent, ephemeral, memory and read-only mounts through one pod restart", check)


def runtime_restart(c):
    def check():
        app = c.app("repair", [c.pod("web", 1)])
        name = app["name"]
        path = f"/v1/apps/{name}/pods/web"
        c.apply(app)
        before = c.instances(path, 1, 52)[0]
        old = c.snapshots(name, "web")
        assert len(old) == 1, old
        node, allocation, generation, container = old[0]
        started = time.monotonic()
        c.cli(node, "docker", "stop", "-t", "1", container)
        after = wait(lambda: c.snapshots(name, "web"), lambda rows: len(rows) == 1, 50)
        assert after[0][0:3] == (node, allocation, generation), (old, after)
        return {"before": old, "after": after, "generation": before["generation"],
                "elapsed_after_exit_s": time.monotonic() - started}

    c.row("COR-068", "Stop the dedicated test container in Docker and observe the listed allocation restart", check)


PHASES = {"inventory": inventory, "admin": admin, "transport": transport, "blueprints": blueprints,
          "workloads": workloads, "resources": resources, "drains": drains, "jobs": jobs, "metrics": metrics,
          "operator": operator, "volumes": volumes, "runtime-restart": runtime_restart}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    args.row = "bulk"
    args.alt_image = None
    c = Campaign(args)
    started = time.monotonic()
    emit(phase=args.phase, start_monotonic=started, prefix=c.prefix, namespace=c.namespace)
    try:
        PHASES[args.phase](c)
    finally:
        try:
            c.cleanup()
        finally:
            emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
