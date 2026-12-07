"""Ordinary idempotency checks using the owned laptop fleet."""

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import time

from fault_followup import HERE, HOSTS, ROOT, SOURCE, TARGET, cutoff, RowTimeout
from fault_member import engine_instances
from followup import CA, FLEET, MACHINES, PREFIX, connect, redacted, stamp, vm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared/laptop_review"))
from followup_core import signature, wait
from followup_workloads import Campaign, TestedCondition, expect
from urllib.parse import urlencode

ATTEMPT = int(os.environ.get("NCA_IDM_ATTEMPT", "1"))


class OwnedCampaign(Campaign):
    def machine_list(self, node):
        return [row for row in super().machine_list(node)
                if row["info"]["advertise"].rsplit(":", 1)[0] in self.hosts]


def emit(ident, attempt, started, elapsed, cap, outcome, detail, outstanding, observation):
    row = {"id": ident, "attempt": attempt, "retry_family": "ordinary_idempotency", "retry_ordinal": ATTEMPT,
           "started_utc": started, "elapsed_s": round(elapsed, 4), "enforced_cap_s": cap,
           "local_outcome": outcome, "product_assertion": "yes" if outcome.startswith("partial_p") else "no",
           "source_identity": SOURCE, "detail": detail, "outstanding": outstanding,
           "method": "ordinary authorized operations on the three owned Docker/systemd voters",
           "evidence": "daemon/evidence/laptop-followup/idempotent-observations.jsonl"}
    for path, data in [("idempotent.jsonl", row), ("idempotent-observations.jsonl", {**row, "observation": observation})]:
        with (TARGET / path).open("a", encoding="utf-8") as file:
            print(redacted(json.dumps(data)), file=file)
    print(ident, outcome, round(elapsed, 4), flush=True)


def events(fixture, cursor=0):
    query = {"cursor": cursor, "limit": 1000}
    checks = []
    while True:
        page = fixture.api("GET", f"/v1/events?{urlencode(query)}")
        checks.extend(page["items"])
        if not page.get("next_page_token"):
            return checks
        query = {"page_token": page["next_page_token"], "limit": 1000}


def last_event(fixture):
    return max((event["id"] for event in events(fixture)), default=0)


def workload(fixture, name):
    return [engine_instances(machine, name) for machine in MACHINES]


def repeat_machine(fixture, _):
    spare = next(row for row in fixture.members if row["voter"] and not row["instances"]
                 and fixture.endpoint_for(row["id"]) != fixture.leader)
    path = f"/v1/machines/{spare['id']}"
    other = next(node for node in fixture.voters if node != fixture.leader)
    original_labels = spare["info"].get("labels", {})
    label = {"labels": {**original_labels, "idempotency-fixture": fixture.tag}}
    original_voters = fixture.status(fixture.leader)["voters"]
    cases = []
    try:
        for action, body, expected in [
                ("cordon", None, "cordoned"), ("uncordon", None, "active"),
                ("label", label, "active"), ("drain", None, "draining")]:
            first = fixture.request(fixture.leader, "POST", path+":"+action, body)
            first.require(200)
            original = fixture.api("GET", path)
            cursor = last_event(fixture)
            repeated = [fixture.request(node, "POST", path+":"+action, body)
                        for node in [other, fixture.leader, other]]
            final = fixture.api("GET", path)
            row = {
                "action": action, "state": final["state"], "transition_timestamp_unchanged":
                    original["changed_at"] == final["changed_at"],
                "labels_unchanged": original["info"].get("labels") == final["info"].get("labels"),
                "instances_unchanged": original["instances"] == final["instances"],
                "responses": [signature(reply) for reply in repeated],
                "new_machine_events": [event["type"] for event in events(fixture, cursor)
                                       if event["type"].startswith("machine.") and spare["id"] in json.dumps(event)],
            }
            cases.append(row)
            expect(all((row["state"] == expected, row["transition_timestamp_unchanged"],
                        row["labels_unchanged"], row["instances_unchanged"], not row["new_machine_events"],
                        all(reply.status == 200 for reply in repeated))), row)
        expect(fixture.status(fixture.leader)["voters"] == original_voters, "voters changed")
        return {"repeated_actions": cases, "voter_list_unchanged": True, "cross_voter_endpoints": 2}
    finally:
        fixture.request(fixture.leader, "POST", path+":uncordon").require(200)
        fixture.request(fixture.leader, "POST", path+":label", {"labels": original_labels}).require(200)


def repeat_scale(fixture, name):
    pod = fixture.sleeping_pod(3, placement={"strategy": "spread", "distinct_machines": True})
    fixture.apply(name, [pod])
    path = f"/v1/apps/{name}/pods/web"
    initial = fixture.ready(path, 3)
    before = fixture.request(fixture.leader, "GET", path)
    etag = before.headers["etag"]
    starts = workload(fixture, name)
    revision = fixture.status(fixture.leader)["revision"]
    cursor = last_event(fixture)
    with connect() as sdk:
        handle = sdk.apps.get(name).pods.get("web")
        for _ in range(3):
            handle.scale(3)
    for node in fixture.voters[:2]:
        fixture.cli(node, "nca", "pod", "scale", f"{name}/web", "--replicas", "3")
    after = fixture.request(fixture.leader, "GET", path)
    observed = {
        "spread_to_three": len({row["machine_id"] for row in initial}) == 3,
        "pod_document_unchanged": before.body == after.body, "etag_unchanged": etag == after.headers.get("etag"),
        "engine_state_unchanged": starts == workload(fixture, name),
        "configuration_revision_unchanged": revision == fixture.status(fixture.leader)["revision"],
        "new_app_events": [row["type"] for row in events(fixture, cursor) if name in json.dumps(row)],
    }
    changed = {**before.body["spec"], "env": {"FIXTURE_MARKER": "after-verified-noop"}}
    observed["write_with_previous_etag"] = fixture.request(fixture.leader, "PUT", path, changed, etag=etag).status
    expect(all(observed[field] for field in ("spread_to_three", "pod_document_unchanged", "etag_unchanged",
                "engine_state_unchanged", "configuration_revision_unchanged"))
           and not observed["new_app_events"] and observed["write_with_previous_etag"] == 200, observed)
    return {**observed, "sdk_repeats": 3, "cli_repeats": 2}


def stable_runtime(fixture, name):
    fixture.apply(name, [fixture.sleeping_pod(3,
                placement={"strategy": "spread", "distinct_machines": True})])
    path = f"/v1/apps/{name}/pods/web"
    ready = fixture.ready(path, 3)
    before = workload(fixture, name)
    cursor = last_event(fixture)
    after_ready = time.time()
    time.sleep(64)
    stop = time.time()
    runtime_events = []
    for machine in MACHINES:
        reply = vm(machine, "docker", "events", "--since", str(after_ready), "--until", str(stop),
                   "--format", "{{json .}}", "--filter", "type=container", timeout=10)
        for line in reply.stdout.splitlines():
            occurrence = json.loads(line)
            attributes = occurrence["Actor"]["Attributes"]
            if attributes.get("nca.alloc", "").startswith(name+"/") and occurrence["Action"] in {
                    "create", "start", "stop", "kill", "destroy", "die"}:
                runtime_events.append(occurrence["Action"])
    new_events = [event["type"] for event in events(fixture, cursor)
                  if name in json.dumps(event) and event["type"] in {"pod.ready", "pod.failed", "pod.stopped"}]
    return {"steady_seconds": stop-after_ready, "fixture_mutating_docker_events": runtime_events,
            "same_engine_identities": before == workload(fixture, name), "repeat_transition_events": new_events,
            "instances_unchanged": ready == fixture.api("GET", path + "/instances")["items"]}


def repeat_cron(fixture, name):
    fixture.apply(name, [], jobs=[{"name":"work", "image":fixture.image, "command":["sleep", "6"]}],
                  crons=[{"name":"annual", "job":"work", "schedule":"0 0 1 1 *", "concurrency":"forbid"}])
    path = f"/v1/apps/{name}/crons/annual"
    runner = fixture.api("POST", path+":run")
    job = f"/v1/apps/{name}/jobs/{runner['id']}"
    wait(lambda: fixture.api("GET", job), lambda row: row["state"] == "running", 15)
    fixture.api("POST", path+":pause")
    before = fixture.api("GET", path+"/history")
    other = next(node for node in fixture.voters if node != fixture.leader)
    repeated_pause = fixture.request(other, "POST", path+":pause")
    repeated_pause.require(200)
    wait(lambda: fixture.api("GET", job), lambda row: row["state"] == "succeeded", 18)
    fixture.api("POST", path+":resume")
    cursor = last_event(fixture)
    second = fixture.request(other, "POST", path+":resume")
    second.require(200)
    after = fixture.api("GET", path+"/history")
    transient = [event["type"] for event in events(fixture, cursor) if name in json.dumps(event)]
    return {"running_job_succeeded_after_two_pauses": True, "pause_repeat": signature(repeated_pause),
            "resume_repeat": signature(second), "initial_occurrence_count": len(before.get("items", [])),
            "final_occurrence_count": len(after.get("items", [])), "events_after_second_resume": transient}


def main():
    cases = [
        (["IDM-003"], repeat_machine, 45, "Repeated cordon, uncordon, label and drain through multiple voters.",
         "Leave and standby replacement, machine with workloads and seeded matrix."),
        (["IDM-008"], repeat_scale, 85, "Checked a 3-replica live pod with three SDK and two CLI repeats and the earlier ETag.",
         "Zero replicas, volumes, mid-rollout cases and altered ETag control."),
        (["IDM-009", "IDM-010"], stable_runtime, 145, "Observed three unchanged Ready workload allocations over one normal resync period.",
         "Runtime/oracle matrix, actual report deliveries and acknowledgements or long-lived proxy sessions."),
        (["IDM-011"], repeat_cron, 55, "Repeated pause across voters with a job running, then repeated resume.",
         "Duplicate resume inside the pending scheduled-occurrence window and election overlap."),
    ]
    args = argparse.Namespace(prefix=PREFIX, hosts=HOSTS, ca=CA, admin_file=FLEET/"admin",
                              image="busybox:stable", alt_image="busybox:stable")
    signal.signal(signal.SIGALRM, cutoff)
    asked = set(sys.argv[2:])
    for ids, run, cap, detail, outstanding in cases:
        if asked and not asked.intersection(ids):
            continue
        args.row = ids[0]
        fixture = OwnedCampaign(args)
        begin, started = time.monotonic(), stamp()
        signal.setitimer(signal.ITIMER_REAL, cap)
        try:
            fixture.setup()
            observation = run(fixture, f"{fixture.tag}-{ids[0].lower()}")
            outcome = "partial_pass"
        except RowTimeout:
            observation, outcome = {"expired_watchdog": cap}, "timed_out"
        except TestedCondition as error:
            observation, outcome = {"details": redacted(str(error))[:1700]}, "partial_observed"
        except Exception as error:
            observation, outcome = {"problem": redacted(str(error))[:900]}, "blocked_before_test"
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if hasattr(fixture, "owned_apps"):
                fixture.remove_apps()
        for ident in ids:
            result = outcome
            if ident == "IDM-009" and outcome == "partial_pass" and (
                    observation["fixture_mutating_docker_events"] or not observation["same_engine_identities"]):
                result = "partial_observed"
            if ident == "IDM-010" and outcome == "partial_pass" and (
                    observation["repeat_transition_events"] or not observation["instances_unchanged"]):
                result = "partial_observed"
            emit(ident, "Owned positive idempotency scope", started, time.monotonic()-begin,
                 cap, result, detail, outstanding, observation)


if __name__ == "__main__":
    main()
