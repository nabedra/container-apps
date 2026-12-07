#!/usr/bin/env python3
"""Reconcile the frozen laptop follow-up cohort against its cumulative execution ledger."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re


TESTING = Path(__file__).resolve().parents[2] / "docs/testing"
VERDICTS = ("PASS", "FAIL", "UNVERIFIED")
PROFILE_ROW = re.compile(r"^\| \[(PERF-\d+)\]\([^)]*\) \| (PASS|FAIL|UNVERIFIED) \| (PASS|FAIL|UNVERIFIED) \|")
LANES = {
    "CLI and core daemon": "core.jsonl",
    "Defensive daemon and SDK": "defensive.jsonl",
    "Daemon fault tolerance": "fault.jsonl",
    "Additional daemon idempotency": "idempotent.jsonl",
    "Additional daemon lifecycle": "lifecycle.jsonl",
    "Performance, recovery and resources": "perf-scale.jsonl",
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    result = {row["record_id"]: row for row in rows}
    if len(result) != len(rows):
        raise ValueError(f"{path} contains duplicate record IDs")
    return result


def profile_overlay():
    path = TESTING / "daemon/PERFORMANCE-PROVISIONAL-V1.md"
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = PROFILE_ROW.match(line)
        if match:
            record, strict, provisional = match.groups()
            records[record] = (strict, provisional)
    if len(records) != 24:
        raise ValueError("The provisional profile must cover exactly 24 performance records")
    return records


def state_of(record, stages):
    if not stages:
        return "Not started"
    if any(stage.get("product_assertion") == "yes" for stage in stages):
        return "Assertion reached"
    if record == "COR-076" and any(stage["local_outcome"] == "partial_observed" for stage in stages):
        return "Result capture failed"
    narrower = any(stage["local_outcome"] == "partial_observed" for stage in stages)
    if narrower and record.startswith(("SEC-", "PYSEC-")):
        return "Safe baseline only"
    if narrower:
        return "Prerequisite or narrower baseline"
    if all(stage.get("product_assertion") == "no" or
           stage["local_outcome"] == "blocked_before_test" for stage in stages):
        return "Setup or tooling blocked"
    return "Assertion unconfirmed"


def counts(values):
    totals = Counter(values)
    return tuple(totals[key] for key in VERDICTS)


def cells(values):
    return " | ".join(str(value) for value in values)


def assertions(rows, record):
    return [stage for stage in rows.get(record, ()) if stage.get("product_assertion") == "yes"]


def stage_time(stage):
    value = stage.get("started_utc")
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def evidence_stage(stages):
    if not stages:
        return None
    decisive = [stage for stage in stages if stage["local_outcome"] in ("passed_full", "failed_rubric")]
    reached = [stage for stage in stages if stage.get("product_assertion") == "yes"]
    # Show the freshest measured candidate if a repair followed a baseline failure.
    candidate = [stage for stage in reached if stage.get("phase") == "candidate"]
    return max(candidate or decisive or reached or stages, key=stage_time)


def current_pass_support(stages, profile, verdict):
    if verdict == "UNVERIFIED":
        return "Open"
    fallback = {"passed_full": "PASS", "failed_rubric": "FAIL"}
    ordered = sorted(stages, key=lambda item: (item.get("phase") != "baseline", stage_time(item)),
                     reverse=True)
    for stage in ordered:
        if stage.get("product_assertion") != "yes":
            continue
        outcome = stage.get(f"{profile}_verdict")
        if outcome is None and (profile == "strict" or not stage["id"].startswith("PERF-")):
            outcome = fallback.get(stage["local_outcome"])
        if outcome == verdict:
            return "This follow-up baseline" if stage.get("phase") == "baseline" else "This follow-up"
    return "Concurrent or earlier evidence"


def safe_cell(value):
    return " ".join(str(value).replace("|", "\\|").split())


def update_system_review(ledger, strict, active, profile, record_count, coverage):
    review = TESTING / "SYSTEM-CODE-PERFORMANCE.md"
    text = review.read_text(encoding="utf-8")
    projects = {
        project: counts(strict[record] for record, row in ledger.items() if row["project"] == project)
        for project in ("daemon", "sdk/python")
    }
    strict_total = counts(strict.values())
    active_total = counts(active.values())
    kickoff = counts(row["previous_verdict"] for row in ledger.values())
    current_table = [
        "## Review totals", "",
        "| Scope | Reviewed | PASS | FAIL | UNVERIFIED |",
        "| --- | ---: | ---: | ---: | ---: |",
        f"| Daemon and CLI, strict | 384 | {cells(projects['daemon'])} |",
        f"| Python SDK, strict | 62 | {cells(projects['sdk/python'])} |",
        f"| **System total, strict** | **446** | {cells(strict_total)} |",
        f"| **System total, provisional performance overlay** | **446** | {cells(active_total)} |",
        f"| Strict change since kickoff | 446 | {cells(f'{current - old:+d}' for current, old in zip(strict_total, kickoff))} |",
        f"| Provisional change since kickoff | 446 | {cells(f'{current - old:+d}' for current, old in zip(active_total, kickoff))} |",
        "",
        "The provisional system total replaces the strict verdicts for the 24 daemon performance records with their profile counterparts. "
        "Canonical totals combine evidence across the revisions named in the linked record. "
        "[Daemon status](daemon/STATUS.md) · [SDK status](sdk/python/STATUS.md)",
        "",
        f"The follow-up reached a product assertion for **{coverage['Assertion reached']}** of its **{record_count}** target records. "
        f"**{coverage['Setup or tooling blocked']}** stopped at setup or tooling and "
        f"**{coverage['Not started']}** were not started. The linked report separates measured baselines and capture failures. "
        "[Follow-up result and source attribution](LAPTOP-FOLLOWUP-RESULTS.md)",
        "", "## First laptop pass", "",
    ]
    left = text.index("## Review totals")
    boundary = "## First laptop pass\n\n"
    right = text.index(boundary) + len(boundary) if boundary in text else text.index("Fresh laptop execution reached")
    text = text[:left] + "\n".join(current_table) + "\n" + text[right:]
    perf_strict = counts(strict[record] for record in profile)
    perf_active = counts(active[record] for record in profile)
    perf_description = (
        f"The strict daemon performance review records **{perf_strict[0]} PASS, {perf_strict[1]} FAIL and "
        f"{perf_strict[2]} UNVERIFIED**. Provisional latency profile v1 yields **{perf_active[0]} PASS, "
        f"{perf_active[1]} FAIL and {perf_active[2]} UNVERIFIED**, including the one-time 5% tolerance."
    )
    text = re.sub(r"The strict daemon performance review records .*?including the one-time 5% tolerance\.",
                  lambda _: perf_description, text, count=1)
    review.write_text(text, encoding="utf-8", newline="\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument("--update-system-review", action="store_true")
    parser.add_argument("--output", type=Path, default=TESTING / "LAPTOP-FOLLOWUP-RESULTS.md")
    args = parser.parse_args()
    cohort = read_csv(TESTING / "LAPTOP-FOLLOWUP.csv")
    ledger = read_csv(TESTING / "EXECUTION-LEDGER.csv")
    profile = profile_overlay()
    if len(cohort) != 194 or len(ledger) != 446 or set(cohort) - set(ledger):
        raise ValueError("The frozen 194-record cohort must be a subset of the 446-record ledger")
    if any(row["fresh_coverage"] != "no_fresh_attempt" or row["baseline_active_verdict"] != "UNVERIFIED"
           for row in cohort.values()):
        raise ValueError("The frozen cohort must use previous active UNVERIFIED with no fresh attempt")
    for record, (strict, _) in profile.items():
        if ledger[record]["current_verdict"] != strict:
            raise ValueError(f"Strict performance summary disagrees with canonical evidence for {record}")
    followup = defaultdict(list)
    lane_records = {}
    followup_path = TESTING / "daemon/evidence/laptop-followup"
    for lane, name in LANES.items():
        path = followup_path / name
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()
                if line.strip()] if path.exists() else []
        targets = {stage["id"] for stage in rows} & set(cohort)
        lane_records[lane] = targets
        for stage in rows:
            if stage["id"] in cohort:
                followup[stage["id"]].append(stage)
    missing = set(cohort) - set(followup)
    if args.require_complete and missing:
        raise ValueError(f"{len(missing)} frozen follow-up records are missing attempts: {', '.join(sorted(missing))}")
    for record, row in ledger.items():
        preserved = [a for a in json.loads(row["local_attempts"] or "[]")
                     if a.get("execution_provenance") == "followup_local"]
        if record in cohort and len(preserved) != len(followup[record]):
            raise ValueError(f"{record} review stages are absent from the cumulative ledger")
    strict = {record: row["current_verdict"] for record, row in ledger.items()}
    active = {record: profile.get(record, ("", value))[1] for record, value in strict.items()}
    coverage = Counter(state_of(record, followup[record]) for record in cohort)
    reached = coverage["Assertion reached"]
    blocked = coverage["Setup or tooling blocked"]
    uncertain = coverage["Assertion unconfirmed"]
    initial_strict = counts(row["current_verdict"] for row in cohort.values())
    target_strict = counts(strict[record] for record in cohort)
    target_active = counts(active[record] for record in cohort)
    strict_support = Counter(current_pass_support(followup[record], "strict", strict[record]) for record in cohort)
    active_support = Counter(current_pass_support(followup[record], "provisional", active[record]) for record in cohort)
    lines = [
        "# Laptop follow-up review",
        "",
        f"The follow-up covers **{len(cohort) - len(missing)} of {len(cohort)}** previously unattempted records selected using the active provisional performance profile. "
        f"**{reached}** reached a product assertion and **{len(missing)}** were not started. "
        "[Frozen cohort](LAPTOP-FOLLOWUP.csv) · [Cumulative execution ledger](EXECUTION-LEDGER.csv)",
        "",
        f"Among the other attempted records, **{blocked}** stopped at setup or tooling, "
        f"**{coverage['Prerequisite or narrower baseline']}** measured a prerequisite or narrower baseline, "
        f"**{coverage['Safe baseline only']}** stayed within the safe defensive scope, "
        f"**{coverage['Result capture failed']}** lost the result at capture, and **{uncertain}** lack a confirmed assertion.",
        "",
        "A product assertion may be narrower than the rubric. A setup result, source review or a stage that never reached its oracle receives no assertion credit. "
        "Canonical verdicts include qualifying evidence from the source versions listed in each record. "
        "The active overlay changes eligible latency ceilings for daemon performance only. "
        "[Provisional performance](daemon/PERFORMANCE-PROVISIONAL-V1.md)",
        "",
        "| Scope | PASS | FAIL | UNVERIFIED |",
        "| --- | ---: | ---: | ---: |",
        f"| Frozen cohort at follow-up kickoff, strict | {cells(initial_strict)} |",
        f"| Frozen cohort at follow-up kickoff, active | 0 | 0 | 194 |",
        f"| Frozen cohort after follow-up, strict | {cells(target_strict)} |",
        f"| Frozen cohort after follow-up, active | {cells(target_active)} |",
        f"| Cumulative system, strict | {cells(counts(strict.values()))} |",
        f"| Cumulative system, active | {cells(counts(active.values()))} |",
        "",
        f"Direct qualifying observations from this follow-up support "
        f"**{strict_support['This follow-up'] + strict_support['This follow-up baseline']}** strict and "
        f"**{active_support['This follow-up'] + active_support['This follow-up baseline']}** active verdicts within the cohort. "
        "Concurrent or earlier qualifying evidence "
        f"supports **{strict_support['Concurrent or earlier evidence']}** strict and "
        f"**{active_support['Concurrent or earlier evidence']}** active verdicts. The per-record links identify the source and retained baseline discrepancies.",
        "",
        "| Follow-up evidence | IDs with stages | IDs with assertions |",
        "| --- | ---: | ---: |",
    ]
    for lane, records in lane_records.items():
        log = f"daemon/evidence/laptop-followup/{LANES[lane]}"
        label = f"[{lane}]({log})" if (TESTING / log).exists() else lane
        lines.append(f"| {label} | {len(records)} | {sum(bool(assertions(followup, record)) for record in records)} |")
    lines.extend(["", "## Outcome by record", "",
                  "| Record | Fresh execution | Strict | Active | Strict / active verdict source | Measured scope and evidence |",
                  "| --- | --- | --- | --- | --- | --- |"])
    for record, row in cohort.items():
        stages = followup[record]
        picked = evidence_stage(stages)
        detail = "No local stage recorded."
        if picked:
            detail = f"{safe_cell(picked['detail'])} [Trace]({picked['evidence']})"
            baseline = next((stage for stage in stages if stage.get("phase") == "baseline"
                             and stage["local_outcome"] == "failed_rubric"
                             and stage["evidence"] != picked["evidence"]), None)
            if baseline:
                detail += f" · [Clean-build counterexample]({baseline['evidence']})"
        strict_source = current_pass_support(stages, "strict", strict[record])
        active_source = current_pass_support(stages, "provisional", active[record])
        origin = strict_source if strict_source == active_source else f"{strict_source} / {active_source}"
        lines.append(f"| [{record}]({row['evidence']}) | {state_of(record, stages)} | {strict[record]} | {active[record]} | {origin} | {detail} |")
    payload = "\n".join(lines) + "\n"
    args.output.write_text(payload, encoding="utf-8", newline="\n")
    if args.update_system_review:
        update_system_review(ledger, strict, active, profile, len(cohort), coverage)
    print(f"Follow-up stages cover {len(cohort)-len(missing)}/194, {reached} confirmed assertions, "
          f"{blocked} blocked, {uncertain} unconfirmed. "
          f"Cumulative strict {counts(strict.values())}, active {counts(active.values())}.")


if __name__ == "__main__":
    main()
