"""Index current laptop attempts separately from historical rubric verdicts."""

import csv
import json
from pathlib import Path
import re
import sys


SDK_CAPS = {
    "live-results.jsonl": 650,
    "wire-results.jsonl": 700,
    "restart-results.jsonl": 150,
    "focused-observations.jsonl": 250,
    "focused-expanded-observations.jsonl": 200,
    "job-runs-after-observations.jsonl": 260,
    "cron-history-observations.jsonl": 120,
    "paging-boundaries-observations.jsonl": 140,
    "blueprint-wire-exact-observations.jsonl": 65,
    "blueprint-observations.jsonl": 115,
    "fault-live-observations.jsonl": 415,
    "concurrency-observations.jsonl": 420,
    "concurrency-wire-observations.jsonl": 900,
    "idle-scripted-observations.jsonl": 650,
    "updated-wire-fixed-results.jsonl": 40,
    "updated-wire-fixed-observations.jsonl": 40,
    "live-break-observations.jsonl": 145,
    "large-clean-observations.jsonl": 480,
    "codec-exact-observations.jsonl": 110,
    "codec-entire-observations.jsonl": 110,
    "audit-t8-results.jsonl": 90,
    "audit-cache-results.jsonl": 90,
    "audit-inventory-results.jsonl": 90,
    "final-jobs-observations.jsonl": 180,
    "edge-admin-boundaries.jsonl": 650,
    "final-wire-observations.jsonl": 90,
    "final-wire-results.jsonl": 90,
    "jobs-held-response-observations.jsonl": 210,
    "partial-pod-writes-observations.jsonl": 85,
    "stale-blueprint-writes-observations.jsonl": 85,
    "watch-live-sequence-observations.jsonl": 145,
}

STAGE_LOGS = {
    "live-observations.jsonl": "live.txt",
    "wire-observations.jsonl": "wire.txt",
    "restart-observations.jsonl": "restart.txt",
    "concurrency-wire-observations.jsonl": "concurrency-wire.txt",
    "idle-scripted-observations.jsonl": "idle-scripted.txt",
    "job-runs-after-observations.jsonl": "jobs-after.txt",
    "large-clean-observations.jsonl": "chunk-fixed-large-clean.txt",
    "codec-entire-observations.jsonl": "chunk-fixed-codec-entire.txt",
    "live-break-observations.jsonl": "chunk-fixed-live-break.txt",
    "updated-wire-fixed-observations.jsonl": "chunk-regression-and-exceptions.txt",
    "final-jobs-observations.jsonl": "chunk-fixed-final-jobs.txt",
    "audit-inventory-results.jsonl": "chunk-fixed-audit-inventory.txt",
    "final-wire-observations.jsonl": "final-wire.txt",
    "jobs-held-response-observations.jsonl": "jobs-held-response.txt",
    "partial-pod-writes-observations.jsonl": "partial-pod-writes.txt",
    "stale-blueprint-writes-observations.jsonl": "stale-blueprint-writes.txt",
    "watch-live-sequence-observations.jsonl": "watch-live-sequence.txt",
    "profile-acl-observations.jsonl": "windows-profile-acl.txt",
}

BLOCKED = {
    "PYCMP-004": "Native Windows live setup stopped during TLS verification after the presented chain changed.",
    "PYCMP-006": "Native Windows live setup stopped during TLS verification after the presented chain changed.",
    "PYCOR-020": "Expanded live fixture was unreachable at authenticated setup after the main SDK campaigns.",
}

DIRECT_WITNESSES = {
    "PYCMP-002": ["t8-wsl-3.14.jsonl"],
    "PYCMP-003": ["exception-matrix.txt"],
    "PYCMP-004": ["README.md", "windows-python3.14.txt", "runtime-dependency-control.txt"],
    "PYCMP-005": ["README.md", "python3.13-strict-leaf.txt", "python3.10-install.txt"],
    "PYCMP-006": ["README.md", "windows-blueprint.json", "windows-python3.14.txt"],
    "PYCMP-007": ["typing.txt"],
    "PYCMP-008": ["README.md", "no-marker-control.txt", "distribution-python3.14.txt"],
    "PYCOR-020": ["t8-wsl-3.14.jsonl", "watch-live-sequence.txt"],
    "PYCOR-021": ["jobs-before.txt", "jobs-upgrade.txt"],
    "PYSEC-001": ["python3.13-strict-leaf.txt", "strict-live-3.13.jsonl", "strict-live-3.14.jsonl"],
    "PYSEC-007": ["codec-entire-observations.jsonl"],
}

BENIGN_T8 = {
    "test_00_": ("PYCOR-017",),
    "test_01_": ("PYCOR-005", "PYCOR-007"),
    "test_02_": ("PYCOR-009", "PYCOR-010"),
    "test_03_": ("PYFT-007",),
    "test_04_": ("PYCOR-018",),
    "test_05_": ("PYCOR-019", "PYFT-008"),
    "test_09_": ("PYCOR-021",),
    "test_10_": ("PYCOR-021",),
    "test_11_": ("PYCOR-020", "PYFT-009"),
    "test_12_": ("PYCOR-011", "PYEDGE-005"),
    "test_13_": ("PYCOR-012", "PYCOR-015"),
    "test_14_": ("PYCOR-012",),
    "test_15_": ("PYCMP-002", "PYEDGE-009"),
}


def entries(assets, project):
    per_record = {}
    pattern = re.compile(r"(PYCMP|PYCOR|PYEDGE|PYFT|PYSEC|EDGE)-?(?:_)?([0-9]{3})")
    for path in assets.glob("*.jsonl"):
        if path.name == "attempts.jsonl":
            continue
        stage_name = STAGE_LOGS.get(path.name)
        stage = assets / stage_name if stage_name else None
        stage_fields = {}
        if stage and stage.is_file():
            log = stage.read_text(encoding="utf-8")
            start = re.search(r"^\d{4}-\d{2}-\d{2}T[^\s]+", log, re.M)
            elapsed = re.search(r"^elapsed_s=([\d.]+)", log, re.M)
            stage_fields = {"enclosing_log": stage.relative_to(project).as_posix(),
                            "enclosing_started_utc": start[0] if start else None,
                            "enclosing_elapsed_s": float(elapsed[1]) if elapsed else None}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("outcome") == "skip":
                continue
            test = row.get("test", "")
            ids = {f"{category}-{ordinal}" for category, ordinal in pattern.findall(test)}
            record = row.get("record") or row.get("id")
            if record and isinstance(record, str) and pattern.search(record):
                ids.add(record)
            for name, assigned in BENIGN_T8.items():
                if test.split(".")[-1].startswith(name):
                    ids.update(assigned)
            for record_id in ids:
                # The daemon stock helper logs a recommended row budget and
                # bounds its component commands individually.
                estimate = row.get("monitored_cap_s") if project.name == "daemon" else None
                per_record.setdefault(record_id, []).append({
                    "evidence": path.relative_to(project).as_posix(), "test": test or None,
                    "elapsed_s": row.get("elapsed_s", row.get("apply_s", row.get("oversized_rejection_s"))),
                    "started_utc": row.get("started_utc"),
                    "enforced_suite_cap_s": SDK_CAPS.get(path.name, 480 if "t8-wsl-" in path.name else None),
                    "probe_cap_s": row.get("monitored_cap_s") if estimate is None else None,
                    "monitored_probe_estimate_s": estimate,
                    "probe_estimate_basis": "Planned row budget with independent command timeouts" if estimate else None,
                    **stage_fields,
                })
    if project.name == "python":
        for ident, witnesses in DIRECT_WITNESSES.items():
            for leaf in witnesses:
                path = assets / leaf
                if path.is_file():
                    per_record.setdefault(ident, []).append({"evidence": path.relative_to(project).as_posix()})
    return per_record


def index(project):
    assets = project / "evidence/laptop-2026-12-07"
    attempts = entries(assets, project)
    result = []
    for rubric in sorted((project / "rubrics").glob("*.csv")):
        if project.name == "daemon" and rubric.stem != "edge_cases":
            continue
        with rubric.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                ident = row["id"]
                path = project / "evidence" / rubric.stem / f"{ident}.md"
                body = path.read_text(encoding="utf-8")
                active = body.split("\n## Code and performance review\n")[-1].split("\n## ")[0]
                verdict = re.search(r"^- Verdict: (\S+)", active, re.M)
                gap = re.search(r"^- Outstanding: (.+)", active, re.M)
                current = attempts.get(ident, [])
                result.append({"id": ident, "attempted_on_laptop": bool(current), "attempts": current,
                               "project": project.name,
                               "blocked_condition": BLOCKED.get(ident),
                               "rubric_verdict": verdict.group(1) if verdict else "UNVERIFIED",
                               "rubric_evidence": path.relative_to(project).as_posix(),
                               "outstanding": gap.group(1) if gap else "See the rubric evidence."})
    return result


if __name__ == "__main__":
    for directory in sys.argv[1:]:
        project = Path(directory)
        for row in index(project):
            print(json.dumps(row, ensure_ascii=False))

