"""Reconcile locally observed defensive row evidence with its canonical record."""

import csv
import json
from pathlib import Path
import re

from followup import CASES, assertions


def load_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_jsonl(path, rows):
    pending = path.with_suffix(".temporary")
    pending.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    pending.replace(path)


def follow_up(row, result, ref):
    finding = result["observation"]
    letter = row["record_id"]
    if result["local_outcome"] in {"blocked_before_test", "timed_out"}:
        detail = "The defensive fixture or its oracle stopped before producing a product observation."
    else:
        detail = result["detail"]
    if letter == "SEC-008":
        detail += " This was a healthy-load baseline. Evaluating consensus under the required stimulus remains open."
    if "SEC-016" <= letter <= "SEC-020":
        detail += " The live Connection campaign exhausted its three attempts at workload setup or readiness. The rule inventory supplies no observed packet verdict."
    if letter in {"SEC-024", "SEC-025"} and "requested_workload_replicas" in finding:
        detail += " The workload-level attempts did not complete their Ready preconditions or the rollout oracle."
    if letter == "SEC-038" and result["local_outcome"] in {"partial_fail", "failed_rubric"}:
        detail += " The enrolled CA and observed machine certificate share their expiration date."
    if letter == "SEC-042" and result["local_outcome"] in {"partial_fail", "failed_rubric"}:
        detail += f" A post-action cursor yielded {finding['events_after_cursor_checked']} events and the checked journals yielded zero lines naming the fixture subject."
    if letter == "PYSEC-008":
        detail += (" The matched WSL control had zero audited events. The SDK import opened standard-library loader files "
                   "and read import directories. No network or profile access was observed. "
                   "Automatic approval review rejected the native Windows audit launch as blocked by policy before its process started.")
    outcome = result["local_outcome"].replace("_", " ")
    elapsed = result["elapsed_s"]
    cap = result["enforced_cap_s"]
    return (f"- Verification (2026-12-07 defensive follow-up): {detail} "
            f"The recorded scope took {elapsed:.3f} s under a {cap} s watchdog and returned {outcome}. "
            f"Remaining work includes {result['outstanding'][0].lower() + result['outstanding'][1:]} "
            f"[Targeted observation and scope]({ref}).")


def main():
    testing = Path(__file__).resolve().parents[3]
    directory = testing / "daemon/evidence/laptop-followup"
    records_file = directory / "defensive-observations.jsonl"
    stages_file = directory / "defensive.jsonl"
    observations = load_jsonl(records_file)
    if any(row["id"] not in CASES for row in observations):
        raise RuntimeError("unexpected record in defensive observations")
    if not any(row["retry_family"] == "native_sdk_import_launcher" for row in observations):
        observations.append({"id": "PYSEC-008", "attempt": "Native Windows offline installed-SDK import audit launcher",
                             "local_outcome": "blocked_before_test", "started_utc": None, "elapsed_s": None,
                             "enforced_cap_s": None, "evidence": "daemon/evidence/laptop-followup/defensive-observations.jsonl",
                             "detail": "Automatic approval review rejected the launcher before process start with reason blocked by policy.",
                             "outstanding": "Native import audit and macOS matrix.",
                             "product_assertion": "no", "source_identity": "native installed-SDK process never started",
                             "retry_family": "native_sdk_import_launcher", "retry_ordinal": 1,
                             "method": "attempted offline installed-package instrumentation",
                             "observation": {"automatic_review_rejected": True, "reason": "blocked by policy"}})
    for row in observations:
        row["product_assertion"], row["local_outcome"] = assertions(
            row["id"], row["observation"], row["local_outcome"])

    # A repeatable contradiction can settle its invariant even when the
    # remaining threat-oriented scenarios have no fresh witness.
    for row in observations:
        observed = row["observation"]
        missing_audit = (row["id"] == "SEC-042" and bool(observed.get("ordinary_positive_event_control"))
                         and not observed["committed_matching_event_types"] and observed["journal_subject_lines"] == 0)
        import_io = row["id"] == "PYSEC-008" and any(
            sample.get("no_import_audited_events") == {}
            and sample.get("audited_events", {}).get("stdlib_loader_file", 0) > 0
            for sample in observed.get("fresh_processes", [])
        )
        certificate_lifetime = row["id"] == "SEC-038" and observed.get("ca_expires_later_than_fresh_leaf") is False
        if missing_audit or import_io or certificate_lifetime:
            row["local_outcome"] = "failed_rubric"
            row["product_assertion"] = "yes"
            row["strict_verdict"] = "FAIL"

    write_jsonl(records_file, observations)
    write_jsonl(stages_file, [{k: v for k, v in row.items() if k != "observation"} for row in observations])
    scores = {"failed_rubric": 6, "passed_full": 5, "partial_fail": 4,
              "partial_pass": 3, "partial_observed": 2, "blocked_before_test": 1, "timed_out": 1}
    best = {}
    for row in observations:
        score = scores[row["local_outcome"]], row["retry_ordinal"]
        if row["id"] not in best or score > best[row["id"]][0]:
            best[row["id"]] = score, row

    if set(best) != set(CASES):
        raise RuntimeError(f"unrecorded defensive IDs: {sorted(set(CASES) - set(best))}")
    with (testing / "LAPTOP-FOLLOWUP.csv").open(newline="", encoding="utf-8-sig") as file:
        manifest = {row["record_id"]: row for row in csv.DictReader(file)}
    for ident, (_, result) in best.items():
        scope = manifest[ident]
        evidence = testing / scope["evidence"]
        href = ("../../../../daemon/evidence/laptop-followup/defensive-observations.jsonl"
                if ident.startswith("PYSEC") else "../laptop-followup/defensive-observations.jsonl")
        original = evidence.read_text(encoding="utf-8")
        update = follow_up(scope, result, href)
        if "\n- Verification (2026-12-07 defensive follow-up): " in original:
            new = re.sub(r"(?m)^- Verification \(2026-12-07 defensive follow-up\): .+$",
                         lambda _: update, original)
        else:
            new = original.replace("\n- Outstanding:", "\n" + update + "\n- Outstanding:", 1)
        if result.get("strict_verdict") == "FAIL":
            new = re.sub(r"(?m)^- Verdict: UNVERIFIED$", "- Verdict: FAIL", new, count=1)
        if new != original:
            evidence.write_text(new, encoding="utf-8")
    print(f"Published {len(best)} defensive records across {len(observations)} local stages.")


if __name__ == "__main__":
    main()
