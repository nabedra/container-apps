#!/usr/bin/env python3
"""Build a one-record schedule and local execution ledger from canonical rubrics."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import audit_review as audit

ROOT = Path(__file__).resolve().parents[2]
TESTING = ROOT / "docs/testing"

# Long phases stated in the acceptance criteria. These are scheduling inputs,
# separate from per-operation assertions and measured sample latency.
WINDOWS = {
    "COO-002": (600, "50 one-minute flapping windows in ten waves of five seeds"),
    "COO-010": (1320, "20 one-minute seed windows serially plus 120 s live; independent control budgeted separately"),
    "COO-015": (700, "two cohorts of 25 seeds, five concurrent per wave, each with a 60 s fault and 10 s forced-leave bound"),
    "COO-016": (600, "100 one-minute windows in the no-standby cohort, at 10 seeds per wave"),
    "COO-018": (600, "50 one-minute checks after voter removal, with five independent seed fixtures per wave"),
    "COR-005": (600, "10 min instrumented live cluster"),
    "COR-006": (600, "10 min deny-and-log live cluster"),
    "COR-014": (120, "120 s placement observation"),
    "COR-017": (120, "120 s stateful volume observation"),
    "COR-019": (1440, "12 min simulated topology with seeds parallel plus 12 min live; control must overlap or use its own fixture"),
    "COR-053": (600, "one 300 s observation for each of two failing images"),
    "COR-062": (60, "60 s live follow stream"),
    "COR-070": (300, "5 min verification of no mutation after deletion"),
    "COR-084": (420, "60 s event fixture plus 5 min idle and post-idle event"),
    "COR-094": (120, "at least one full 120 s no-timeout job run in addition to other cohorts"),
    "COR-097": (720, "real-clock 12 min, parallel seeds; timezone control runs in a separate fixture"),
    "COR-098": (510, "6 min observation plus up to 150 s for final-run completion"),
    "COR-099": (840, "9 min parallel-seed observation plus 5 min live"),
    "COR-100": (720, "separate 6 min simulated and live firing windows"),
    "COR-102": (600, "two initial firings then 5 min paused and 3 min resumed"),
    "COR-108": (660, "60 s produces events then 10 min no-event watch interval"),
    "COR-114": (360, "5 min periodic metric pushes plus 60 s idle"),
    "COR-115": (180, "3 min metric flips"),
    "EDGE-019": (180, "3 min post-deletion observation"),
    "EDGE-027": (1200, "20 min real job; 72 h logical clock advances separately"),
    "EDGE-028": (600, "10 min live cron; 180 min simulation clock is logical"),
    "FT-001": (3720, "15 sequential 120 s live kills, 15 install-smoke kills if run serially, and one 120 s engine-restart control"),
    "FT-006": (600, "10 min disk-pressure heartbeat witness"),
    "FT-010": (300, "5 min registry-denial baseline"),
    "FT-011": (300, "5 min live runtime window"),
    "FT-012": (600, "10 min live traffic"),
    "FT-013": (120, "120 s blocked runtime"),
    "FT-014": (360, "up to 6 min to witness abandonment and retry"),
    "FT-015": (1200, "two 10 min live phases"),
    "FT-017": (600, "10 min hold while isolated"),
    "FT-023": (600, "50 two-minute clock-step windows, scheduled in ten independent seed lanes"),
    "FT-024": (1200, "two 10 min isolation/quorum phases"),
    "FT-025": (1200, "two 10 min isolation/quorum phases"),
    "FT-026": (1200, "two 10 min isolation/quorum phases"),
    "FT-030": (600, "10 min injected-cron clock per seed; use coordinated simulated clock or parallel seed batches"),
    "FT-031": (600, "10 min injected-cron clock per seed; use coordinated simulated clock or parallel seed batches"),
    "FT-036": (600, "two 5 min live phases"),
    "IDM-006": (1100, "100 histories with a final retry at 110 s, arranged in ten seed lanes"),
    "IDM-010": (1500, "50 five-minute steady-state windows budgeted across ten seed lanes"),
    "PERF-002": (1260, "3 products × (120 s warm-up + 300 s sampling)"),
    "PERF-003": (1260, "3 products × (120 s warm-up + 300 s sampling)"),
    "PERF-006": (840, "two (120 s warm-up + 300 s sampling) windows budgeted with fast-period control"),
    "PERF-008": (580, "open-loop warm-ups and timed read/write populations across both products; setup separate within cap"),
    "PERF-009": (200, "both products × five 20 s send windows; allow convergence per trial inside cap"),
    "PERF-015": (570, "six replacement waits × 95 s before rejoin, stale-container checks and teardown"),
    "PERF-016": (930, "three product/control arms × two stream-count modes × (5 s warm-up + five 30 s windows) before ping-pongs"),
    "PERF-017": (420, "three product arms × two query populations × (10 s warm-up + 60 s query window)"),
    "PERF-018": (640, "2 proxy configurations × 2 load modes × (10 s warm-up + five 30 s windows)"),
    "PERF-020": (600, "3 products × 200 timed jobs at 1/s, before warm-ups and completion checks"),
    "PERF-021": (1320, "2 products × (1 min warm-up + 10 min scheduled runs)"),
    "PERF-022": (770, "150 s baseline plus warm-up and conservative queue-drain time for 300 delayed deliveries"),
    "PERF-023": (720, "2 products × 6 trials × 60 s low-CPU precondition before scale reaction"),
    "REC-022": (840, "two fresh 7 min complete live outages, plus simulated repeats"),
    "RES-005": (60, "60 s shortened-expiry trial; 24 h branch advances clock"),
    "RES-014": (420, "7 min post-rollout housekeeping"),
    "RES-018": (120, "2 min concurrent stateful-file observations"),
    "RES-020": (90, "90 s receiver outage while 10,000 events are committed over 60 s"),
    "SCA-005": (240, "four 60 s measurements across grow/shrink"),
    "SCA-006": (480, "three pre-backup waits and one post-cycle wait, each 120 s"),
    "SCA-007": (80, "20 s churn window × 3 seeds plus one negative-control replay, before converge"),
    "SCA-012": (80, "20 s churn window × 3 seeds plus one negative-control replay, before converge"),
    "SCA-013": (200, "three 20 s churn and 30 s hold windows plus control; allow convergence separately"),
    "SCA-014": (60, "60 s unrelated churn"),
    "SCA-015": (840, "two sizes × (5 min steady + 2 min mutation), before control"),
    "SCA-017": (900, "two 5 min measured backlogs plus a 5 min control window budgeted"),
    "SEC-008": (600, "10 min live resource-pressure window"),
    "SEC-012": (300, "5 min live resource-pressure window"),
    "SEC-017": (60, "60 s traffic capture"),
    "SEC-019": (120, "120 s three-machine live traffic capture"),
    "SEC-038": (0, "injected renewal and expiry clock, no 24-hour wall-time wait"),
    "SEC-043": (210, "30 s plus 180 s distinct request windows"),
    "PYCMP-003": (0, "1,200 scripted TLS/fault calls plus local validation and escape-error control; use parallel lanes or short per-case timeout"),
    "PYCOR-002": (80, "60 s separated daemon stops plus 20 s unavailable-path timeout"),
    "PYCOR-004": (300, "5 min of shared-client load"),
    "PYCOR-022": (300, "50 executions over 5 min"),
    "PYFT-002": (0, "48 cases in up to 8 parallel lanes; 300 s per-case watchdog is separate"),
    "PYFT-007": (500, "20 floor-bounded waits plus changed/paused/deletion witnesses and ignored-timeout control"),
    "PYFT-009": (300, "300 events over 5 min with live restarts"),
}

# A record with a rubric deadline retains that deadline even if it is expensive to
# set up. Batches requiring a separate per-seed deadline are planned sequentially
# so the four-core fixture is not oversubscribed.
LIMITS = {
    "COR-019": (1800, "rubric fits 30 min"),
    "FT-015": (1800, "rubric under 30 min"),
    "FT-024": (1800, "rubric under 30 min"),
    "FT-025": (1800, "rubric under 30 min"),
    "FT-026": (1800, "rubric under 30 min"),
    "PYFT-002": (1800, "rubric under 30 min with parallel cases"),
    "PYCMP-003": (1800, "estimate for 1,200 scripted calls with controlled short timeouts, 50 invalid specs and independent control"),
    "PYCMP-004": (2400, "estimate for eight clean venvs, full live suite and import-control reruns"),
    "PYCMP-005": (1800, "estimate for four live WSL suites, Python 3.10 rejection and strict-TLS control"),
    "PYCMP-006": (2400, "estimate for native Windows, WSL and macOS suites, round trip and platform control"),
    "PYCMP-007": (1200, "estimate for clean artifact install, both strict type checkers, complete reference callers and controls"),
    "PYCMP-008": (2100, "estimate for four Python versions times two artifacts, offline build and live status"),
    **{f"PERF-{i:03d}": (1800, "rubric under 30 min for the whole paired benchmark")
       for i in range(2, 25)},
    **{f"SCA-{i:03d}": (1800, "rubric limits the complete case to 30 min")
       for i in (1, 2, 3, 5, 6, 8, 9, 10, 11, 14, 15)},
    **{f"SCA-{i:03d}": (7200, "rubric 1800 s per seed; three sequential baseline seeds plus one same-cap control")
       for i in (7, 12, 13)},
}
LIMITS["PERF-001"] = (1800, "planning estimate for release asset comparison, denial install and two ready-footprint measurements")
LIMITS["PERF-015"] = (1800, "rubric under 30 min for the absolute-only benchmark")
LIMITS["RES-001"] = (5400, "rubric 90 min soak, including 40 complete churn cycles, all samples and bounded independent leak control")
LIMITS["SCA-004"] = (1800, "planning estimate for 80 I/O-free seed runs and control")
LIMITS["SCA-016"] = (2700, "planning estimate for 203-node fake, independent live network and negative control")
LIMITS["SCA-017"] = (2400, "planning estimate for backdrop seeding, two memory measurements and control")

LOCAL_OUTCOMES = {
    "blocked_before_test", "timed_out", "partial_pass", "partial_fail", "failed_rubric",
    "passed_full", "partial_observed", "in_progress",
}
FULL_RESULTS = {"failed_rubric", "passed_full"}
PRODUCT_RESULTS = FULL_RESULTS | {"partial_pass", "partial_fail"}

def plan(record):
    ident = record["id"]
    criteria = record["pass_criteria"]
    sustained, window = WINDOWS.get(ident, (0, ""))
    if ident in LIMITS:
        cap, basis = LIMITS[ident]
        return cap, basis + (f" | {window}" if window else "")
    stages = []
    def add(seconds, description):
        stages.append((seconds, description))
    add(120, "preflight and evidence collection")
    if re.search(r"TLC|(?<!No )\b[Dd]esign check.*(?:witness|mutant)", criteria):
        add(900, "bounded TLC witness/baseline and controls")
    seeds = [int(value) for value in re.findall(r"\b(\d+)\s+(?:seed|scenario)s\b", criteria)]
    max_seeds = max(seeds, default=0)
    if max_seeds or re.search(r"\bsimulat(?:ed|ion|or)\b|I/O-free", criteria, re.I):
        add(480 if max_seeds >= 20 else 240, "seeded harness setup, runs and result checks")
    if re.search(r"\blive\b|real (?:cluster|docker|systemd)|install smoke|ubuntu runner|WSL and|native install", criteria, re.I):
        add(480, "live provisioning, operations and teardown")
    if not any("harness" in tag or "live" in tag for _, tag in stages):
        add(180, "scripted fixtures and positive verification")
    if re.search(r"negative control|variant|\bmutant\b|broken build|control:", criteria, re.I):
        add(240, "independent negative/control build or fixture")
    if sustained:
        add(sustained, window)
    elif window:
        add(0, window)
    if ident in ("FT-030", "FT-031"):
        add(1200, "reserve for slow simulated-clock seed waves")
    estimate = sum(seconds for seconds, _ in stages)
    cap = ((estimate + 59) // 60) * 60
    basis = "Planning estimate | " + " + ".join(f"{n} s {reason}" for n, reason in stages)
    return cap, basis

def rubric_records():
    for project in audit.PROJECTS:
        base = TESTING / project
        index = {entry.id: entry for entry in audit.read_project(base)}
        for path in sorted((base / "rubrics").glob("*.csv")):
            with path.open(encoding="utf-8-sig", newline="") as file:
                records = sorted(csv.DictReader(file), key=lambda record: record["id"])
                for record in records:
                    ident = record["id"]
                    record_path = Path(project) / "evidence" / path.stem / (ident + ".md")
                    cap, basis = plan(record)
                    yield {
                        "record_id": ident, "project": project, "rubric": path.stem,
                        "test_name": record["name"], "planned_full_cap_s": cap,
                        "cap_basis": basis, "current_verdict": index[ident].verdict,
                        "evidence": record_path.as_posix(),
                    }

def historical_verdicts(rows, baseline):
    requests = [f"{baseline}:{(Path('docs/testing') / row['evidence']).as_posix()}" for row in rows]
    git = ["git"]
    marker = ROOT / ".git"
    if os.name != "nt" and marker.is_file():
        _, _, gitdir = marker.read_text(encoding="utf-8").partition("gitdir: ")
        gitdir = gitdir.strip()
        if re.match(r"^[A-Za-z]:[/\\]", gitdir):
            directory = subprocess.check_output(["wslpath", "-u", gitdir], text=True).strip()
            git.extend(("--git-dir", directory))
    output = subprocess.run(
        [*git, "cat-file", "--batch"], cwd=ROOT, check=True,
        input=("\n".join(requests) + "\n").encode(),
        stdout=subprocess.PIPE,
    ).stdout
    offset = 0
    for row in rows:
        stop = output.index(b"\n", offset)
        header = output[offset:stop]
        offset = stop + 1
        if header.endswith(b" missing"):
            yield "NO EVIDENCE"
            continue
        length = int(header.rsplit(b" ", maxsplit=1)[1])
        historical = output[offset:offset + length].decode("utf-8")
        offset += length + 1
        evidence = historical.split("\n## Code and performance review\n", 1)
        if len(evidence) == 2:
            fresh = evidence[1].split("\n## ", 1)[0]
            m = re.search(r"^- Verdict: (PASS|FAIL|UNVERIFIED)$", fresh, re.M)
            yield m[1] if m else "UNVERIFIED"
        else:
            yield ("PASS" if "## PR1 implementation review\n\n**Full rubric status** PASS" in historical
                   else "UNVERIFIED")

def attempt_time(attempt):
    raw = attempt.get("started_utc")
    if not raw:
        return datetime.max.replace(tzinfo=timezone.utc)
    started = datetime.fromisoformat(raw)
    return started if started.tzinfo else started.replace(tzinfo=timezone.utc)


def fresh_coverage(attempts):
    if not attempts:
        return "no_fresh_attempt"
    if any(attempt.get("product_assertion") == "yes" or
           (attempt.get("product_assertion") != "no" and attempt["local_outcome"] in PRODUCT_RESULTS)
           for attempt in attempts):
        return "reached_product_assertion"
    if all(attempt["local_outcome"] == "blocked_before_test" or attempt.get("product_assertion") == "no"
           for attempt in attempts):
        return "blocked_before_product_assertion"
    return "attempted_assertion_unconfirmed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, help="review commit before the local review")
    parser.add_argument("--attempts", nargs="*", type=Path, default=())
    parser.add_argument("--existing-ledger", type=Path, help="preserve attempts from a frozen earlier ledger")
    parser.add_argument("--followup", nargs="*", type=Path, default=(), help="append follow-up JSONL stages")
    parser.add_argument("--output", type=Path, default=TESTING / "EXECUTION-LEDGER.csv")
    args = parser.parse_args()
    rows = list(rubric_records())
    ids = {row["record_id"] for row in rows}
    assert len(rows) == len(ids), "record IDs must uniquely identify ledger rows"
    attempts = defaultdict(list)
    existing = args.existing_ledger or (args.output if not args.attempts else None)
    if existing is not None and existing.exists():
        with existing.open(encoding="utf-8-sig", newline="") as file:
            for saved in csv.DictReader(file):
                ident = saved["record_id"]
                if ident in ids and saved["local_attempts"]:
                    previous = json.loads(saved["local_attempts"])
                    if args.followup:
                        previous = [stage for stage in previous
                                    if stage.get("execution_provenance") != "followup_local"]
                    attempts[ident].extend(previous)
    for path in args.attempts:
        with path.open(encoding="utf-8-sig", newline="") as file:
            for attempt in csv.DictReader(file, delimiter="\t"):
                ident = attempt.pop("id")
                assert ident in ids, (path, ident)
                assert attempt["local_outcome"] in LOCAL_OUTCOMES, (path, ident, attempt["local_outcome"])
                attempts[ident].append({key: value for key, value in attempt.items() if value})
    for path in args.followup:
        with path.open(encoding="utf-8-sig") as file:
            for line_number, line in enumerate(file, start=1):
                if not line.strip():
                    continue
                stage = json.loads(line)
                ident = stage.pop("id")
                if ident not in ids or stage["local_outcome"] not in LOCAL_OUTCOMES:
                    raise ValueError(f"{path}:{line_number}: invalid follow-up stage for {ident}")
                evidence = stage.get("evidence", "").split("#", 1)[0]
                if not evidence or not (TESTING / evidence).is_file():
                    raise ValueError(f"{path}:{line_number}: missing durable follow-up evidence for {ident}")
                stage["execution_provenance"] = "followup_local"
                attempts[ident].append({key: value for key, value in stage.items() if value is not None and value != ""})
    for row, historical in zip(rows, historical_verdicts(rows, args.baseline), strict=True):
        ident = row["record_id"]
        observed = sorted(attempts[ident], key=attempt_time)
        fresh = [attempt for attempt in observed if attempt.get("execution_provenance") != "retained_prior_local"]
        candidate = [attempt for attempt in fresh if attempt.get("phase") == "candidate"]
        relevant = candidate or fresh or observed
        full = [attempt for attempt in relevant if attempt["local_outcome"] in FULL_RESULTS]
        classified = [stage for stage in relevant if stage["local_outcome"] != "partial_observed"]
        result = (full or classified or relevant or [{}])[-1]
        outcome = result.get("local_outcome", "not_started")
        row.update(
            previous_review_revision=args.baseline, previous_verdict=historical, local_status=outcome, local_attempt_count=len(observed),
            first_local_attempt_utc=next((attempt["started_utc"] for attempt in observed if attempt.get("started_utc")), ""),
            first_fresh_attempt_utc=next((attempt["started_utc"] for attempt in fresh if attempt.get("started_utc")), ""),
            fresh_attempt_count=len(fresh), fresh_coverage=fresh_coverage(fresh),
            local_attempts=json.dumps(observed, ensure_ascii=False, separators=(",", ":")) if observed else "",
            explanation=result.get("detail", (
                "" if observed else "Fresh local witness was not reached during the laptop budget. See linked evidence for the earlier review.")),
        )
    columns = (
        "planned_order", "record_id", "project", "rubric", "test_name", "planned_full_cap_s", "cap_basis",
        "first_local_attempt_utc", "first_fresh_attempt_utc", "fresh_coverage", "fresh_attempt_count",
        "local_status", "local_attempt_count", "local_attempts",
        "previous_review_revision", "previous_verdict", "current_verdict", "evidence", "explanation",
    )
    with args.output.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, columns, lineterminator="\n")
        writer.writeheader()
        for order, row in enumerate(rows, start=1):
            writer.writerow(dict(row, planned_order=order))
    print("local scope", len(rows), dict(Counter(row["local_status"] for row in rows)))
    print("fresh coverage", dict(Counter(row["fresh_coverage"] for row in rows)))
    print("canonical current verdict", dict(Counter(row["current_verdict"] for row in rows)))
    print("estimated full cap range", min(r["planned_full_cap_s"] for r in rows), max(r["planned_full_cap_s"] for r in rows))

if __name__ == "__main__":
    main()

