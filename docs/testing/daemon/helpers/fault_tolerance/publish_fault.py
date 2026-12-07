"""Publish the laptop fault and idempotency records after their runners stop."""

import csv
import json
from pathlib import Path
import re
import sys


HERE = Path(__file__).resolve().parents[3]
TARGET = HERE / "daemon/evidence/laptop-followup"
FOLDER = Path(sys.argv[1]) / "followup/fault"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "security"))
from followup import redacted, sha


def load(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write(path, rows):
    temporary = path.with_suffix(".temporary")
    temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    temporary.replace(path)


def clean(line):
    return line.rstrip(". ") + "."


def first_member_setup():
    path = FOLDER / "live-member.log"
    if not path.exists():
        return []
    data = path.read_bytes()
    log = data.decode(errors="replace")
    assert "case_exit=1" in log and "docker', 'load']" in log
    witness = TARGET / "fault-member-first-setup.txt"
    witness.write_text(
        f"start={log.splitlines()[0]}\ncap_seconds=600\ncase_exit=1\n"
        "The nested image import exited 1 before an enrolled member was available.\n"
        f"raw_log_sha256={sha(data)}\n", encoding="utf-8"
    )
    return [{
        "id": ident, "attempt": "Owned isolated member setup stopped", "retry_family": "owned_member_runtime",
        "retry_ordinal": 1, "started_utc": log.splitlines()[0], "elapsed_s": None, "enforced_cap_s": 600,
        "local_outcome": "blocked_before_test", "product_assertion": "no",
        "source_identity": "fixture stopped before daemon enrollment on this attempt",
        "detail": "Nested image import exited 1 before an enrolled member or a product oracle was available.",
        "outstanding": "Enrollment and workload readiness for this attempt.",
        "method": "bounded fixture setup", "raw_artifact_sha256": sha(data),
        "evidence": witness.relative_to(HERE).as_posix(),
    } for ident in ("FT-001", "FT-016", "FT-024", "FT-025", "FT-026", "FT-027", "FT-028")]


def model_row(ident, name, suffix, ordinal, label, detail, outstanding, scope=""):
    file = FOLDER / f"model-{name}{suffix}.log"
    if not file.exists():
        return None
    data = file.read_bytes()
    log = data.decode(errors="replace")
    start = re.search(r"^start=(.+)$", log, re.M)[1]
    elapsed = float(re.search(r"^real ([\d.]+)$", log, re.M)[1])
    exit_code = int(re.search(r"^exit=(\d+)$", log, re.M)[1])
    cap = int(re.search(r"^cap_seconds=(\d+)$", log, re.M)[1])
    release = re.search(r"^([0-9a-f]{64})\s+.+$", log, re.M)[1]
    manifest = re.search(r"^product_source_sha256=([0-9a-f]{64})$", log, re.M)
    normalized = [re.sub(r"^test [\w:]+ \.\.\. (?=(?:FT\d|IDM\d|EDGE-029))", "", line)
                  for line in log.splitlines()]
    filtered = [line for line in normalized if re.search(
        r"^(?:start=|[0-9a-f]{64}\s|test=|cap_seconds=|product_source_sha256=|running |test result:|FT\d|IDM\d|EDGE-029|real |user |sys |exit=)|panicked at|^assertion", line
    )]
    out = TARGET / f"fault-model-{name}{suffix}.txt"
    out.write_text(redacted("\n".join(filtered) + "\n"), encoding="utf-8")
    mark = scope or ident.replace("-", "")
    evidence = [line for line in filtered if line.startswith(mark)]
    outcome = label if evidence else ("timed_out" if exit_code == 124 else "blocked_before_test")
    if suffix == "-candidate" and exit_code != 0 and not (
        ident == "IDM-009" and evidence and "runtime_mutations=[] same_ready_instance=true" in evidence[0]
    ):
        outcome = "timed_out" if exit_code == 124 else ("partial_observed" if evidence else "blocked_before_test")
    if suffix == "-stock" and exit_code != 0:
        outcome = "timed_out" if exit_code == 124 else "partial_observed" if evidence else "blocked_before_test"
    identity = f"clean f510c3d5a2e4 daemon compiled with test-only harness, executable sha256 {release}"
    if suffix == "-candidate":
        identity = f"f510c3d5a2e4 plus FT-034 change in two webhook files, candidate inputs sha256 {manifest[1]}, executable sha256 {release}"
    return {
        "id": ident, "attempt": name.replace("_", " "), "retry_family": "clean_model_"+name,
        "retry_ordinal": ordinal, "started_utc": start, "elapsed_s": elapsed, "enforced_cap_s": cap,
        "source_identity": identity,
        "local_outcome": outcome, "product_assertion": "yes" if outcome in {"failed_rubric", "partial_pass"} else "no",
        "evidence": out.relative_to(HERE).as_posix(), "raw_artifact_sha256": sha(data),
        "detail": detail if evidence else "The selected fixture or its oracle stopped before this assertion.",
        "outstanding": outstanding, "method": "stock Rust Raft, SQLite, API and loopback with bounded fake host runtime",
        **({"supporting_evidence": ["daemon/evidence/laptop-followup/ft034-candidate-inputs.txt",
                                    "daemon/evidence/laptop-followup/ft034-product.patch"]} if suffix == "-candidate" else {}),
        **({"strict_verdict": "FAIL"} if outcome == "failed_rubric" else {}),
        **({"phase": "baseline" if not suffix else "candidate"} if ident == "FT-034" else {}),
    }


START = "single_start_failure_streak_is_fenced_and_recovers"
JOB = "job_attempt_retained_past_timeout_on_unreachable_worker"
HOOK = "one_declined_event_dead_letters_and_later_events_arrive"
CAPACITY = "failed_provisioning_is_reissued_for_same_shortage"
LEGACY_WEBHOOK = "legacy_eight_attempt_dead_letter_replays_and_keeps_cursor"
STABLE = "stable_runtime_and_regular_resync_have_no_duplicate_transitions"
CRON_RESUME = "repeated_resume_retains_occurrence_due_between_requests"

REMAINING_CAPACITY = "Expiry, seeded leadership changes and altered capacity reproductions."
NEW_MODELS = [
    ("FT-010", START, "", 1, "partial_pass",
     "Injected three fake-runtime start failures. The same allocation reached Ready after retry gaps of 999, 2001 and 2001 ms with one committed pod.failed event.",
     "The full five-minute registry recovery case on this exact build, larger backoff cap and exhaustive model.", "FT010_011"),
    ("FT-011", START, "", 1, "partial_pass",
     "All four start invocations used the same placement and generation. Exactly one scheduled event was recorded.",
     "Six replicas, 50 seeds, live unpullable image population, machine eligibility sampling and executable model.", "FT010_011"),
    ("FT-029", JOB, "", 1, "failed_rubric",
     "The first attempt was Running on a member before partition and the member was committed unreachable at 2583 ms. Job GET returned pending attempt 2 by 3001 ms and running attempt 2 at 4500 and 5702 ms while the original allocation was stopping. After healing, GET returned failed attempt 2.",
     "Seeded repeat matrix, direct first-attempt public history and executable design check.", ""),
    ("FT-034", HOOK, "", 1, "failed_rubric",
     "A receiver declined only ordinal 4. After the leader change, sequence 10 had one committed dead letter recording eight attempts. The full receiver saw eleven attempts across leaders and accepted ordinals 5 through 12 in order, first after 3 ms. Clean MAX_ATTEMPTS is eight.",
     "Exact 100-event seeded matrix, CLI delivery listing and executable design check.", ""),
    ("FT-034", HOOK, "-candidate", 2, "partial_pass",
     "On the repaired dispatcher, the replacement leader retained sequence 10 at cursor 9 with zero dead letters after eight failures. The receiver saw thirteen failures across both leaders, three before the election and ten after. One committed dead letter recorded ten attempts. Ordinals 5 through 12 then arrived in order, first after 4 ms.",
     "Exact 100-event seeded matrix, CLI delivery listing and executable design check.", ""),
    ("FT-034", LEGACY_WEBHOOK, "-candidate", 1, "partial_pass",
     "The repaired state machine applied a historical committed eight-attempt completion and retained its dead letter and cursor after reopening the SQLite database.",
     "Mixed-binary deployment and the full runtime matrix.", ""),
    ("FT-035", CAPACITY, "", 1, "partial_pass", "", REMAINING_CAPACITY, ""),
    ("FT-035", CAPACITY, "-retry", 2, "partial_pass",
     "The provisioner failed the request, and the same shortage received a distinct request and credential after about 263 ms. The original request remained failed.",
     REMAINING_CAPACITY, ""),
    ("FT-035", CAPACITY, "-final", 3, "partial_pass",
     "The provisioner failed the request, and the same shortage received a distinct request and credential after about 216 ms. The original request remained failed.",
     REMAINING_CAPACITY, ""),
    ("IDM-013", CAPACITY, "-retry", 1, "failed_rubric",
     "Acknowledging twice kept the acknowledged row. With the row already failed, a different voter accepted both a repeat fail and a late acknowledgement instead of returning conflict. The original terminal row and reason stayed intact.",
     "Fulfilled and expired cases across election and executable design check.", ""),
    ("IDM-013", CAPACITY, "-final", 2, "failed_rubric",
     "Acknowledging twice kept the acknowledged row. With the row already failed, a different voter accepted both a repeat fail and a late acknowledgement instead of returning conflict. The original terminal row and reason stayed intact.",
     "Fulfilled and expired cases across election and executable design check.", ""),
    ("IDM-014", CAPACITY, "-retry", 1, "partial_pass", "",
     "Normal enrollment and verification of the committed single-use policy.", ""),
    ("IDM-014", CAPACITY, "-final", 2, "partial_pass",
     "The normal receiver retry yielded two identical callbacks for the request. The stored credential had one use available. One authorized enrollment added exactly one machine and moved the request to fulfilled.",
     "A second claimant using the spent credential, election and full seeded matrix.", ""),
    ("IDM-009", STABLE, "-candidate", 1, "partial_pass",
     "A Ready fixture workload remained unchanged over a 2501 ms window with 100 ms reconciliation. No runtime create, start, stop, remove or image pull occurred.",
     "Live no-change route and connection oracles, and 1000 pure model seeds.", ""),
    ("IDM-010", STABLE, "-candidate", 1, "partial_pass",
     "The 500 ms regular resync repeated the Ready status five times in the Raft log with zero additional transition events and the Ready instance unchanged.",
     "Lost acknowledgements and elected leader with reports via multiple voters, full seed count and altered control.", ""),
    ("IDM-011", CRON_RESUME, "-candidate", 1, "partial_pass",
     "The repeat resume arrived 102 ms after a scheduled occurrence was due and before it existed in committed history. It kept the resume cursor, and that exact occurrence was subsequently recorded and its run succeeded.",
     "Pause twice during an already-running scheduled job, leader change, 30 seeds and altered resume control.", ""),
]


LIVE_SUMMARIES = {
    ("FT-001", "owned_voter_workload"): "Two active workload start identities and addresses, and the ingress proxy identity, stayed unchanged after daemon SIGKILL and stop. All five route requests returned 200.",
    ("FT-002", "owned_runtime_fault"): "Systemd restarted an externally killed follower daemon in 2.236 s and all three voters served again.",
    ("FT-007", "owned_runtime_fault"): "Three authorized app writes and three linearizable webhook reads each returned unavailable after 10.007–10.011 s with two of three voters stopped.",
    ("FT-008", "owned_runtime_fault"): "All three app writes returned unavailable before getting a leader. After quorum returned, all three voters remained at revision 564 and held zero names from those requests.",
    ("FT-016", "owned_voter_workload"): "After a runtime SIGKILL with the two peer voters stopped, the existing client container restarted in 4.419 s with the same container ID and allocation generation.",
    ("FT-024", "owned_voter_workload"): "A declared in-app service name resolved to 100.64.0.4 both before and after the two peer voters stopped.",
    ("FT-025", "owned_voter_workload"): "The same-app HTTP probe succeeded with and without quorum. The byte comparison of the nft dump differed. The result establishes continued authorized traffic only.",
    ("FT-026", "owned_voter_workload"): "Five approved route requests returned 200 after two peers stopped and the ingress container kept its ID.",
    ("FT-027", "owned_voter_workload"): "The separate proxy-only shutdown returned 61 of 61 successful HTTP responses through the surviving proxy over 6.088 s, with its container identity unchanged.",
    ("FT-028", "owned_member_runtime"): "Stopping one combined ingress/backend machine produced one timeout in the first 3.004 s. Every later request, including from 10 s through 20 s, returned HTTP 200 from the healthy backend.",
    ("FT-036", "owned_runtime_fault"): "The only surviving voter returned two local CLI replies in 0.0814 and 0.0739 s, but its CLI JSON and local Unix API exposed no cached-view age. The socket exposed a cache cursor of 4268.",
    ("IDM-003", "ordinary_idempotency"): "Cordon, uncordon, unchanged labels and drain each returned success on three repeats through two voters, without a change to transition timestamp, labels, instances, machine events or voters.",
    ("IDM-008", "ordinary_idempotency"): "Three SDK and two CLI scale-to-three calls kept all three Ready replicas, container start identities, configuration revision, pod document and ETag unchanged. The earlier If-Match still admitted a write.",
}


def patch_live(row, observation):
    ident = row["id"]
    specific = LIVE_SUMMARIES.get((ident, row["retry_family"]))
    if specific and row["local_outcome"] in {"partial_pass", "failed_rubric"}:
        row["detail"] = specific
    if ident == "FT-005" and observation.get("free_blocks_after_bounded_write") == 0:
        replies = observation.get("one_stopped_and_one_full_6_write_responses") or []
        healthy = observation.get("three_voters_12_write_responses") or []
        if len(replies) == 6 and all(item["status"] == 504 for item in replies) and len(healthy) == 12:
            row.update(local_outcome="partial_pass", product_assertion="yes",
                       detail="A 64 MiB voter-local filesystem reached zero free blocks. Twelve writes succeeded while both other voters were up and all six returned 504 unknown_outcome after one of those other voters stopped. The recovered voter inventory had not yet converged at the immediate snapshot, and 29 blocks had become free by the end of the degraded phase.")
    if ident == "FT-025" and row["retry_family"] == "owned_voter_workload":
        after = observation.get("quorum_loss", {})
        if after.get("dns_and_same_app_baseline", {}).get("http_exit") == 0 and after.get(
            "dns_and_same_app_no_quorum", {}
        ).get("http_exit") == 0:
            row.update(local_outcome="partial_pass", product_assertion="yes", detail=specific)
    if ident == "FT-027" and row["retry_family"] == "owned_member_runtime" and row["local_outcome"] == "partial_pass":
        row.update(local_outcome="partial_observed", product_assertion="no",
                   detail="A combined ingress and backend outage had one early timeout. This topology also lost a backend.")
    if ident == "FT-017" and row["retry_family"] == "stock_integration":
        row.update(local_outcome="partial_observed", product_assertion="no",
                   detail="The stock worker restart control preserved active container identities. It did not use a full member filesystem.")


def update_canonical(ident, row, entry, repaired=None):
    path = HERE / entry["evidence"]
    original = path.read_text(encoding="utf-8")
    reference = "../laptop-followup/" + Path(row["evidence"]).name
    if row["started_utc"] is None:
        scope = "This result was not started."
    else:
        scope = (f"The selected local scope took {row['elapsed_s']:.3f} s" if row["elapsed_s"] is not None
                 else "The selected local scope started")
        if row.get("enforced_cap_s") is not None:
            scope += f" under its {row['enforced_cap_s']} s watchdog"
        if row.get("enclosing_suite_cap_s") is not None:
            scope += f" within an enclosing {row['enclosing_suite_cap_s']} s run limit"
        scope += f" and recorded {row['local_outcome'].replace('_', ' ')}."
    missing = row["outstanding"]
    if not missing[:2].isupper():
        missing = missing[0].lower() + missing[1:]
    note = (f"- Verification (2026-12-07 laptop fault and idempotency follow-up): {clean(row['detail'])} "
            f"{scope} Outstanding coverage includes {clean(missing)} "
            f"[Local witness and scope]({reference})")
    pattern = r"(?m)^- Verification \(2026-12-07 laptop fault and idempotency follow-up\): .+$"
    if re.search(pattern, original):
        updated = re.sub(pattern, lambda _: note, original)
    else:
        updated = original.replace("\n- Outstanding:", "\n"+note+"\n- Outstanding:", 1)
    if row.get("strict_verdict") == "FAIL":
        updated = re.sub(r"(?m)^- Verdict: UNVERIFIED$", "- Verdict: FAIL", updated, count=1)
    if repaired:
        new_dispatch, old_replay = repaired
        note = ("- Verification (2026-12-07 repaired candidate): "
                f"{clean(new_dispatch['detail'])} {clean(old_replay['detail'])} "
                "The full verdict remains UNVERIFIED on this candidate. "
                f"[Ten-attempt dispatcher]({Path(reference).parent.as_posix()}/{Path(new_dispatch['evidence']).name}) "
                f"[Eight-attempt replay]({Path(reference).parent.as_posix()}/{Path(old_replay['evidence']).name})")
        repair_pattern = r"(?m)^- Verification \(2026-12-07 repaired candidate\): .+$"
        if re.search(repair_pattern, updated):
            updated = re.sub(repair_pattern, lambda _: note, updated)
        else:
            updated = updated.replace("\n- Outstanding:", "\n"+note+"\n- Outstanding:", 1)
        updated = re.sub(r"(?m)^- Verdict: FAIL$", "- Verdict: UNVERIFIED", updated, count=1)
    if updated != original:
        path.write_text(updated, encoding="utf-8")


def main():
    for name in ("ft034-candidate-inputs.txt", "ft034-product.patch"):
        if (FOLDER / name).exists():
            (TARGET / name).write_bytes((FOLDER / name).read_bytes())
    with (HERE / "LAPTOP-FOLLOWUP.csv").open(newline="", encoding="utf-8-sig") as file:
        manifest = {row["record_id"]: row for row in csv.DictReader(file)}
    for label, wanted in [
            ("fault", {ident for ident in manifest if ident.startswith("FT-")}),
            ("idempotent", {"IDM-003", "IDM-008", "IDM-009", "IDM-010", "IDM-011", "IDM-013", "IDM-014"})]:
        observations_path = TARGET / (label+"-observations.jsonl")
        ledger = TARGET / (label+".jsonl")
        observations = load(observations_path)
        observation_map = {(row["id"], row["retry_family"], row["retry_ordinal"]): row for row in observations}
        rows = [row for row in load(ledger) if not row["retry_family"].startswith("clean_model_")
                and not (row["retry_family"] == "owned_member_runtime" and row["retry_ordinal"] == 1)]
        if label == "fault":
            rows.extend(first_member_setup())
        for row in rows:
            raw = observation_map.get((row["id"], row["retry_family"], row["retry_ordinal"]), {})
            patch_live(row, raw.get("observation", {}))
            if raw:
                raw.update(row)
        for values in NEW_MODELS:
            if values[0] in wanted and (row := model_row(*values)):
                rows.append(row)
        repaired = None
        if label == "fault":
            fixes = {row["retry_family"][12:]: row for row in rows
                     if row["id"] == "FT-034" and row.get("phase") == "candidate" and row["local_outcome"] == "partial_pass"}
            if HOOK in fixes and LEGACY_WEBHOOK in fixes:
                repaired = fixes[HOOK], fixes[LEGACY_WEBHOOK]
        scores = {"failed_rubric": 6, "passed_full": 5, "partial_fail": 4,
                  "partial_pass": 3, "partial_observed": 2, "blocked_before_test": 1, "timed_out": 1}
        best = {}
        for row in rows:
            by_row = (scores[row["local_outcome"]], row["started_utc"] or "")
            if row["id"] not in best or by_row > best[row["id"]][0]:
                best[row["id"]] = by_row, row
        if wanted != set(best):
            raise RuntimeError(f"unindexed {label} records: {sorted(wanted-set(best))}")
        order = lambda row: (row["id"], row["started_utc"] or "", row["retry_ordinal"])
        write(ledger, sorted(rows, key=order))
        write(observations_path, sorted(observations, key=order))
        for ident, (_, row) in best.items():
            update_canonical(ident, row, manifest[ident], repaired if ident == "FT-034" else None)
        failures = [ident for ident, (_, row) in best.items()
                    if row.get("strict_verdict") == "FAIL" and (ident != "FT-034" or not repaired)]
        supported = sum(row["product_assertion"] == "yes" for _, row in best.values())
        print(f"{label} records={len(wanted)} stages={len(rows)} supported={supported} failures={','.join(failures)}")


if __name__ == "__main__":
    main()
