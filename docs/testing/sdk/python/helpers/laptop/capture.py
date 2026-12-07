"""Capture the public portions of the December 7 laptop run evidence."""

import json
from pathlib import Path
import re
import sys


def redact(text):
    text = re.sub(r"nca_tok_[A-Fa-f0-9]+_[A-Za-z0-9_-]+", "[fixture credential]", text)
    text = re.sub(r"(?i)(Authorization\s*[:=]\s*Bearer\s+)[A-Za-z0-9._~+/=-]+",
                  r"\1[fixture credential]", text)
    text = re.sub(r"t8-value-[0-9]+", "[fixture value]", text)
    text = re.sub(r"C:\\Users\\(?:MIAUTI~1|mi autista)", r"C:\\Users\\<user>", text, flags=re.I)
    text = re.sub(r"/mnt/c/Users/(?:MIAUTI~1|mi autista)", r"/mnt/c/Users/<user>", text, flags=re.I)
    return text


def collect(source, target, files):
    for entry in files:
        from_name, to_name = entry if isinstance(entry, tuple) else (entry, entry)
        path = source / from_name
        if path.is_file():
            (target / to_name).write_text(redact(path.read_text(encoding="utf-8-sig")), encoding="utf-8")


def main():
    source, windows, sdk_evidence, daemon_evidence = map(Path, sys.argv[1:])
    sdk_evidence.mkdir(parents=True, exist_ok=True)
    daemon_evidence.mkdir(parents=True, exist_ok=True)
    sdk = source / "sdk"
    collect(sdk, sdk_evidence, [
        "live-results.jsonl", "live-observations.jsonl", "wire-results.jsonl", "wire-observations.jsonl",
        "restart-results.jsonl", "restart-observations.jsonl", "focused-observations.jsonl",
        ("live.log", "live.txt"), ("wire-retry.log", "wire.txt"), ("restart.log", "restart.txt"),
        ("typing/typing-retry.log", "typing.txt"), ("install-python3.10.log", "python3.10-install.txt"),
        ("focused-jobs.log", "jobs-before.txt"), ("focused-paging.log", "paging.txt"),
        ("cron-history.log", "cron-history.txt"), "cron-history-observations.jsonl",
        ("job-runs-upgrade.log", "jobs-upgrade.txt"), ("job-runs-after-retry.log", "jobs-after.txt"),
        "job-runs-after-observations.jsonl",
        "paging-boundaries-observations.jsonl", ("paging-boundaries.log", "paging-boundaries.txt"),
        ("controls/no-marker/log", "no-marker-control.txt"),
        ("controls/runtime-dep/log", "runtime-dependency-control.txt"),
        ("strict-leaf.log", "python3.13-strict-leaf.txt"),
        "focused-other-exact-observations.jsonl", "focused-other-retry-observations.jsonl",
        "focused-expanded-observations.jsonl", "matched-controls-observations.jsonl",
        "blueprint-observations.jsonl", "log-observations.jsonl", "control-metrics.jsonl",
        "blueprint-wire-exact-observations.jsonl",
        ("log-large.log", "log-large.txt"),
        ("concurrency-threads.log", "concurrency-threads.txt"),
        ("concurrency-processes.log", "concurrency-processes.txt"),
        ("concurrency-wire.log", "concurrency-wire.txt"),
        "spec-observations.jsonl", "concurrency-observations.jsonl",
        "spec-matched-controls.jsonl",
        "concurrency-wire-observations.jsonl", "concurrency-wire-negative-observations.jsonl",
        "fault-live-observations.jsonl", "idle-scripted-observations.jsonl",
        ("idle-scripted.log", "idle-scripted.txt"),
        "follow-cases-observations.jsonl", ("follow-cases.log", "follow-before.txt"),
        "retry-observations.jsonl", ("retry.log", "retries.txt"),
        ("exception-matrix.log", "exception-matrix.txt"),
        "validation-observations.jsonl",
    ])
    collect(sdk, sdk_evidence, [
        (f"t8-wsl-3.{version}-full-results.jsonl", f"t8-wsl-3.{version}.jsonl")
        for version in range(11, 15)
    ])
    collect(sdk, sdk_evidence, [
        (f"t8-wsl-3.{version}-observations.jsonl", f"strict-live-3.{version}.jsonl")
        for version in (13, 14)
    ])
    collect(sdk, sdk_evidence, [
        (f"sdist-python3.{version}.log", f"distribution-python3.{version}.txt")
        for version in range(11, 15)
    ])
    collect(sdk, sdk_evidence, [
        (f"controls/{name}/run.log", f"control-{name}.txt")
        for name in ("job-name", "profile", "lifecycle", "plan-writes", "apply-old-revision",
                     "rollback-requested-revision", "drop-empty-log-v2", "buffered-log-v2", "empty-v2",
                     "retry-new-key", "retry-conflict-v2", "spec-network", "drop-drain-timeout",
                     "reuse-dead-connection-v2", "unlocked-requests", "last-write-outcome", "sdk-cache")
    ])
    collect(sdk, sdk_evidence, [
        ("controls/reuse-dead-connection-v2/observations.jsonl", "control-idle-observations.jsonl"),
    ])
    fixed = sdk / "chunk-fixed"
    collect(fixed, sdk_evidence, [
        ("integrated-fleet.log", "chunk-fixed-integrated-fleet.txt"),
        ("artifacts.sha256", "chunk-fixed-artifacts.txt"),
        ("sdk-tree.sha256", "chunk-fixed-sdk-tree.txt"),
        ("typing.log", "chunk-fixed-typing.txt"),
        "queue-live-observations.jsonl", "codec-live-observations.jsonl", "final-jobs-observations.jsonl",
        ("live-large.log", "chunk-fixed-live-large.txt"), ("live-live-stop.log", "chunk-fixed-live-stop.txt"),
        ("codec-live.log", "chunk-fixed-codec-live.txt"),
        ("final-jobs.log", "chunk-fixed-final-jobs.txt"),
        ("audit-t8.log", "chunk-fixed-audit-t8.txt"), ("audit-cache.log", "chunk-fixed-audit-cache.txt"),
        "audit-t8-results.jsonl", "audit-cache-results.jsonl",
        ("audit-inventory.log", "chunk-fixed-audit-inventory.txt"), "audit-inventory-results.jsonl",
        ("updated-wire-baseline.log", "chunk-regression-before.txt"),
        ("updated-wire-fixed.log", "chunk-regression-and-exceptions.txt"),
        "updated-wire-fixed-observations.jsonl", "updated-wire-fixed-results.jsonl",
        ("live-break.log", "chunk-fixed-live-break.txt"), "live-break-observations.jsonl",
        ("large-clean.log", "chunk-fixed-large-clean.txt"), "large-clean-observations.jsonl",
        ("codec-exact.log", "chunk-fixed-codec-exact.txt"), "codec-exact-observations.jsonl",
        ("codec-entire.log", "chunk-fixed-codec-entire.txt"), "codec-entire-observations.jsonl",
        ("wait-revoke.log", "wait-revoke.txt"), ("wait-control.log", "wait-control.txt"),
        ("wait-control-build.log", "wait-control-build.txt"), "wait-for-extra-observations.jsonl",
        ("final-wire.log", "final-wire.txt"), "final-wire-results.jsonl", "final-wire-observations.jsonl",
        ("jobs-held-response.log", "jobs-held-response.txt"), "jobs-held-response-observations.jsonl",
        ("sdk-cells-readiness.log", "sdk-cells-readiness.txt"),
        ("partial-pod-writes.log", "partial-pod-writes.txt"), "partial-pod-writes-observations.jsonl",
        ("stale-blueprint-writes.log", "stale-blueprint-writes.txt"), "stale-blueprint-writes-observations.jsonl",
        ("final-job-regression.log", "final-job-regression.txt"), "final-job-regression-results.jsonl",
        ("watch-live-sequence.log", "watch-live-sequence.txt"), "watch-live-sequence-observations.jsonl",
    ])
    collect(fixed, sdk_evidence, [
        (f"stream-python3.{version}.log", f"chunk-fixed-python3.{version}.txt")
        for version in range(11, 15)
    ] + [f"stream-3.{version}-observations.jsonl" for version in range(11, 15)])
    collect(fixed, sdk_evidence, [
        (f"{case}/run.log", f"control-{case}.txt")
        for case in ("watch-skips-trim", "overwrite-damaged-profile", "whole-pod-scale", "drop-blueprint-if-match")
    ])
    collect(sdk, sdk_evidence, [("controls/plan-writes/live.log", "control-plan-writes-live.txt")])
    collect(windows, sdk_evidence, [
        (f"t8-win-3.{version}.log", f"windows-python3.{version}.txt")
        for version in range(11, 15)
    ])
    collect(windows, sdk_evidence, [
        ("win-14-blueprint.json", "windows-blueprint.json"),
        ("profile-acl.log", "windows-profile-acl.txt"), "profile-acl-observations.jsonl",
        ("profile-acl-first.log", "windows-profile-acl-first.txt"),
        ("profile-acl-retry.log", "windows-profile-acl-retry.txt"),
    ])
    collect(source, daemon_evidence, [
        ("breadth/edge-stock.jsonl", "edge-setup-first.jsonl"),
        ("breadth/edge-stock-retry.jsonl", "edge-stock.jsonl"),
        ("breadth-on-shared/plans.jsonl", "edge-plans.jsonl"),
    ])
    live = sdk / "live-observations.jsonl"
    if live.is_file():
        sdk_boundary = {"PYEDGE-006", "PYEDGE-007"}
        rows = [json.loads(line) for line in live.read_text(encoding="utf-8").splitlines() if line.strip()]
        boundary = [{**row, "id": "EDGE-014", "sdk_record": row["record"], "record": "EDGE-014"}
                    for row in rows if row.get("record") in sdk_boundary]
        (daemon_evidence / "edge-admin-boundaries.jsonl").write_text(
            "".join(redact(json.dumps(row)) + "\n" for row in boundary), encoding="utf-8")


if __name__ == "__main__":
    main()

