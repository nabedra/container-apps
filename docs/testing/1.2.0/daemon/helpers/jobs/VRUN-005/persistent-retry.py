#!/usr/bin/env python3
"""Measure consecutive persistent responder retries from committed attempt timestamps."""

import argparse
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from callbacks import open_operation, poll, rows
from job_cleanup import remove_job
from v3_fixture import Http, IMAGE, VOTERS, WORK, emit, spec


DELAYS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300)
DISPATCH_AND_TOLERANCE_MS = 2000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--family", choices=("provision", "volume"), default="provision")
    args = parser.parse_args()
    http = Http("m2")
    cluster = http.ok("GET", "cluster/status")
    assert cluster["machine_count"] == 4 and len(cluster["voter_ids"]) == len(VOTERS)
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=cluster["voter_ids"], expected_seconds=DELAYS, family=args.family)
    name = f"vrun5-{uuid4().hex[:8]}-retry"
    volume_work = args.family == "volume"
    job = Job(name, image=IMAGE, infrastructure=True,
              on=["volume.*" if volume_work else "capacity.needed"], timeout="8s",
              stop_timeout="1s", reserved_cpu=0.1, reserved_memory="128Mi",
              command=["sh", "-ec", "exit 42"])
    app = App(name, image=IMAGE, port=None, command=["sleep", "1800"],
              stop_timeout="1s", reserved_cpu=0.1, reserved_memory="32Mi",
              volumes={"/data": Volume("disk", type="shared", size="32Mi")} if volume_work else None,
              requires=None if volume_work else {name: "unavailable"})
    volume = None
    latest = rows("m2", "SELECT COALESCE(MAX(seq),0) AS head FROM event")[0]["head"]
    try:
        http.ok("POST", "deploy", {"resources": [spec("job", job), spec("app", app)]})
        if volume_work:
            event, volume = open_operation(http, name, "create")
            subject = volume["request_id"]
        else:
            event = poll(lambda: next((e for e in http.ok("GET",
                                  f"events?types=capacity.needed&cursor={latest}")["items"]
                                       if name in e["data"].get("requires", {})), None), 90)
            subject = event["data"]["shortage_id"]
        runs = poll(lambda: http.ok("GET", f"runs?job_id={name}")["items"])
        assert len(runs) == 1
        run = runs[0]["id"]
        measured = []
        violations = []
        for index, seconds in enumerate(DELAYS, 1):
            def read():
                detail = http.ok("GET", f"runs/{run}")
                attempts = detail["attempts"]
                if detail["state"] == "skipped" and volume_work:
                    return detail
                if len(attempts) >= index + 1 and attempts[index]["started_at"]:
                    return detail

            detail = poll(read, seconds + 35)
            if detail["state"] == "skipped" and volume_work:
                emit("new volume notice superseded older retry envelope", run=run, request=subject,
                     first_envelope=event["id"], attempts=detail["attempts"])
                return
            attempts = detail["attempts"]
            before, after = attempts[index - 1:index + 1]
            assert before["attempt"] == index and before["exit_code"] == 42, before
            delay = after["created_at"] - before["finished_at"]
            measured.append(delay)
            within_bound = seconds * 1000 <= delay <= seconds * 1000 + DISPATCH_AND_TOLERANCE_MS
            emit("persistent retry", run=run, request=subject, event=event["id"],
                 previous=before, retry=after, expected_ms=seconds * 1000,
                 measured_ms=delay, within_bound=within_bound)
            if volume_work:
                assert http.ok("GET", f"volumes/{volume['volume_id']}") == volume
            else:
                assert rows("m2", f"SELECT closed_at FROM shortage WHERE 'sh-'||id='{subject}'") == [
                    {"closed_at": None}
                ]
                duplicates = [r for r in http.ok("GET", f"runs?job_id={name}")["items"] if r["id"] != run]
                for duplicate in duplicates:
                    assert not duplicate["attempts"]
                    assert rows("m2", f"SELECT subject FROM run_trigger WHERE id='{duplicate['id']}'") == [
                        {"subject": subject}
                    ]
            if not within_bound:
                violations.append((index, seconds, delay))
        emit("persistent retry summary", run=run, request=subject, measured_ms=measured,
             attempts=len(DELAYS) + 1, interval_violations=violations)
        assert not violations, violations
    finally:
        http.call("DELETE", f"apps/{name}")
        if volume and http.call("GET", f"volumes/{volume['volume_id']}")[0] == 200:
            http.call("POST", f"volumes/{volume['request_id']}:failed", {"message": "fixture cleanup"})
            poll(lambda: http.call("GET", f"volumes/{volume['volume_id']}")[0] == 404)
        status = remove_job(http, name)
        emit("cleanup", namespace=name, responder_removal=status)
        assert status in (200, 404)


if __name__ == "__main__":
    main()
