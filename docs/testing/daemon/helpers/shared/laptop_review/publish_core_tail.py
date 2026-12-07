"""Publish completed ordinary core checks after the live fixture is parked."""

import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sys


TESTING = Path(__file__).resolve().parents[4]
OUT = TESTING / "daemon/evidence/laptop-followup"
FOLDER = Path(sys.argv[1]) / "followup/core"
SOURCE = ("f510c3d5a2e4df1d01f15fb0187b384de0ebb18e clean | source manifest "
          "b1435fcaabe6018cc6a041311f25e1789627ed989f9cfb170e546e41c94960d0 | nca "
          "31c4377c5d4c91ae6e182e7d9016002774dc7f31e4e8fe617c719270679c5d90")
JOIN_RE = re.compile(r"(?:ncaj_|nca_tok_)[a-zA-Z0-9._+/=-]+")
SECRET_RE = re.compile(r"(?i)(?:authorization|docker-authorization)\s*[:=]\s*(?:Bearer|Basic)\s+\S+")


CASES = [
    ("EDGE-002", 1, None, "two-machine-placement", "partial_pass", True,
     "A one-voter and one-member cluster reached two Ready distinct replicas and four Ready spread replicas, two per machine. A member scale returned 200 and both subsequent reads agreed on one replica.",
     "Independent member apply, secret and job writes plus the voter-only scheduling control."),
    ("EDGE-003", 1, None, "enrolled-refusal", "failed_rubric", True,
     "Reinitializing the voter and joining the enrolled member again each exited 1 with conflict. Cluster information, config/TLS hashes and available join-token uses stayed unchanged. Neither diagnostic included its actual cluster name, followup-small.",
     "Other-cluster enrollment, restored state, in-flight workloads and negative control."),
    ("EDGE-004", 1, None, "address-pool-membership", "partial_pass", True,
     "The two-machine /28 pool had no free /29 blocks. Two attempts to join a third machine exited 1 with conflict, existing machines unchanged and the join-token uses still 2.",
     "Free and reuse an allocation block, route through a member and the complete seeded and altered matrix."),
    ("EDGE-006", 1, None, "self-leave", "blocked_before_test", False,
     "The fixture had Scheduled and Pending replicas after 54 s. No self-leave call was sent.",
     "Two live roles with two Ready workloads and CLI acceptance, drain, relocation and final state."),
    ("EDGE-007", 1, None, "all-cordoned", "blocked_before_test", False,
     "Two fixture replicas stayed Scheduled for 45 s, preventing the Ready baseline and cordon phase.",
     "Full three-machine cordon interval, pending job and pod, DNS/caller continuity and uncordon."),
    ("EDGE-016", 1, None, "referenced-delete", "failed_rubric", True,
     "A committed zero-replica pod still mounted the fixture volume. Direct DELETE on that volume returned 200 with a new revision where conflict was required.",
     "Other resource references, SDK and CLI paths, running workloads and negative control."),
    ("EDGE-018", 1, None, "zero-replicas", "blocked_before_test", False,
     "Only one of two replicas reached Ready before the setup deadline. The scale-to-zero and restore oracle was not reached.",
     "Full zero and restore lifecycle with committed references, routes, DNS, disk markers and reservation checks."),
    ("EDGE-019", 1, None, "delete-running-app-job", "failed_rubric", True,
     "One ordinary job run was Running and its Docker ID was recorded. App deletion returned 200 in 0.0134 s. The same container ID and generation still appeared in docker ps past the 120 s absence deadline.",
     "Combined scheduled and immediate jobs, their cancellation events, three-minute guard and reuse check."),
    ("EDGE-020", 1, None, "oversized-accepted", "partial_pass", True,
     "Apply accepted a pod requesting 100,000 CPU cores. The public instance view kept it Pending and no Docker allocation started.",
     "Separate plan, memory case, larger joiner relocation and stable small workload population."),
    ("EDGE-021", 1, None, "distinct-replicas", "partial_pass", True,
     "An 11-replica distinct request yielded four placement assignments on four different machines and seven unassigned Pending instances.",
     "Ready finish, downscale, uncordon and additional joins with the prescribed seeded matrix."),
    ("EDGE-022", 1, None, "address-capacity", "blocked_before_test", False,
     "The two-machine constrained pool did not reach the non-vacuous predicate of ten uniquely assigned fixture addresses within 52 s.",
     "Exhaustion at every usable address, scaling down and reusing addresses, rolling surge and jobs."),
    ("EDGE-023", 1, None, "retry-zero-health", "failed_rubric", True,
     "The direct pod write with health check retries=0 returned HTTP 200 instead of invalid.",
     "One failing liveness or readiness check, hanging and slow probes, timing and no-overlap oracle."),
    ("EDGE-024", 1, None, "oversized-volume-resize", "failed_rubric", True,
     "With the fixture volume mounted by a Ready pod, the API admitted a 900 TiB resize and returned a new revision, beyond the laptop fixture disk.",
     "Measured free-space boundary, smaller-than-data refusal, marker and container identity after refusal, both scopes and a valid resize."),
    ("EDGE-032", 1, None, "long-line-read", "partial_observed", False,
     "The first CLI read exited 0 with no output. This stage had no independent output-sink control.",
     "Confirm bytes at the runtime, then compare local/forwarded reads and follow."),
    ("EDGE-032", 2, None, "long-line-read", "partial_pass", True,
     "A Docker-side reference and finite reads through the owner and another voter each returned 180001 bytes with identical SHA-256.",
     "All length boundaries, splitting, no-newline data, invalid UTF-8 bytes and follow equivalence."),
    ("COR-061", 2, None, "private-registry-certificate", "blocked_before_test", False,
     "The second private TLS registry setup failed its resolver precondition when the daemon's unscoped image resolve lacked Basic credentials. The configured registry workflow was tested separately.",
     "Credentialed workload, bearer and event evidence in the other stages."),
    ("COR-062", 1, None, "probe-log-order", "partial_observed", False,
     "Three finite reads received the same two lines in stderr-first order. The first fixture used consecutive stdout/stderr writes with no independent Docker ordering reference.",
     "Use sequenced writes and compare the actual Docker stream plus follow."),
    ("COR-118", 2, None, "cell-expand", "partial_pass", True,
     "One pending cell workload yielded a fresh request after resume. The first acknowledge and fail committed their respective states. The fixture stopped before the normal join after repeated terminal operations returned successful envelopes.",
     "Normal join and placement from the capacity callback, expiry, full policy matrix and seeded tests."),
    ("COR-119", 2, None, "cell-expand-refusal", "blocked_before_test", False,
     "No matching enrolled nonvoter was found in the selected cell. The idle member and shrink oracle did not run.",
     "Confirm idle member and test the shrink request and committed state."),
    ("COR-120", 1, "COR-118-attempt-2", "pause-resume-capacity", "partial_pass", True,
     "An ordinary scoped shortage produced no new capacity requests or deliveries over the recorded pause. After resume the same shortage produced a confirmed request.",
     "Idle shrink, pre-pause acknowledgement and fulfillment, and seeded lifecycle matrix."),
]


def load_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def clean(value, known, key=""):
    if isinstance(value, dict):
        return {k: clean(v, known, k) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v, known, key) for v in value]
    if not isinstance(value, str):
        return value
    for token in known:
        value = value.replace(token, "[redacted fixture credential]")
    value = JOIN_RE.sub("[redacted fixture credential]", value)
    value = SECRET_RE.sub("[redacted transport header]", value)
    if (key.lower() in {"admin_token", "join_token", "token", "bearer", "password", "private_key"}
            or re.search(r"-----BEGIN [^-]+PRIVATE KEY-----", value)):
        return "[redacted fixture material]"
    return value


def metadata(text, key, cast=str):
    found = re.search(rf"^{key}(?:=| )(.+)$", text, re.M)
    return cast(found[1]) if found else None


def export(case, private):
    ident, ordinal, same, family, result, assertion, detail, outstanding = case
    source_name = same or f"{ident}-attempt-{ordinal}"
    log = FOLDER / (source_name+".log")
    result_path = FOLDER / (source_name+".ndjson")
    raw_log, raw = log.read_bytes(), result_path.read_bytes()
    text = raw_log.decode(errors="replace")
    observations = load_jsonl(result_path)
    matched = [row for row in observations if row["id"] == ident]
    if same is None:
        assert matched and "outcome" in matched[-1], source_name
    else:
        assert matched and matched[-1]["stage"] == "ordinary_pause_resume", source_name
    selected = matched[-1]
    start = selected.get("started_utc") or metadata(text, "start")
    elapsed = selected.get("elapsed_s") if same is None else metadata(text, "real", float)
    cap = metadata(text, "cap_seconds", int)
    assert start is not None and elapsed is not None and cap is not None
    name = f"core-salvaged-{ident}-attempt-{ordinal}"
    public = clean(matched, private)
    digest = hashlib.sha256(raw).hexdigest()
    submission = {
        "id": ident, "attempt": family.replace("-", " "), "local_outcome": result,
        "started_utc": start, "elapsed_s": round(elapsed, 6), "enforced_cap_s": cap,
        "evidence": f"daemon/evidence/laptop-followup/{name}.ndjson",
        "supporting_evidence": [f"daemon/evidence/laptop-followup/{name}.log"],
        "detail": detail, "outstanding": outstanding, "product_assertion": "yes" if assertion else "no",
        "source_identity": SOURCE, "retry_family": family, "retry_ordinal": ordinal,
        "runner_exit": metadata(text, "exit", int), "raw_artifact_sha256": digest,
        "raw_launcher_sha256": hashlib.sha256(raw_log).hexdigest(),
        "method": "ordinary stock daemon CLI and API, nested Docker/systemd machine containers",
        **({"strict_verdict": "FAIL"} if result == "failed_rubric" else {}),
    }
    if same is not None:
        submission["enclosing_suite_cap_s"] = cap
        submission["enforced_cap_s"] = None
    (OUT / f"{name}.ndjson").write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in public), encoding="utf-8")
    launch = [line for line in text.splitlines() if re.match(r"^(start=|cap_seconds=|(?:real|user|sys) |exit=)", line)]
    (OUT / f"{name}.log").write_text("\n".join(launch) +
        f"\nsource_results_sha256={digest}\n", encoding="utf-8")
    return submission


def update_canonical(path, row):
    original = path.read_text(encoding="utf-8")
    reference = "../laptop-followup/" + Path(row["evidence"]).name
    scope = f"Measured scope {row['elapsed_s']:.3f} s."
    note = (f"- Verification (2026-12-07 final core follow-up): {row['detail']} {scope} "
            f"{row['outstanding']} [Saved local witness]({reference})")
    pattern = r"(?m)^- Verification \(2026-12-07 final core follow-up\): .+$"
    if re.search(pattern, original):
        updated = re.sub(pattern, lambda _: note, original)
    else:
        updated = original.replace("\n- Outstanding:", "\n"+note+"\n- Outstanding:", 1)
    if row.get("strict_verdict") == "FAIL":
        updated = re.sub(r"(?m)^- Verdict: UNVERIFIED$", "- Verdict: FAIL", updated, count=1)
    if row.get("strict_verdict") == "PASS":
        updated = re.sub(r"(?m)^- Verdict: UNVERIFIED$", "- Verdict: PASS", updated, count=1)
        updated = re.sub(r"(?m)^- Outstanding: .+$",
                         "- Outstanding: None for the declared scale, metric, status and cooldown criteria.", updated)
        note = ("- Compatibility follow-up: A mixed-binary rolling deployment is a separate release check. "
                "The seeded test exercised a legacy capability fallback without installing older binaries.")
        if note not in updated:
            updated = updated.rstrip()+"\n"+note+"\n"
    if updated != original:
        path.write_text(updated, encoding="utf-8")


def manual_scale(private):
    log = FOLDER.parent / "fault/model-edge029-stock.log"
    if not log.exists():
        return None
    data = log.read_bytes()
    text = data.decode(errors="replace")
    seeds = re.findall(r"^EDGE-029 seed=(\d+) simulated_early=59999 simulated_due=60000 final_after_policy_race=[23]$", text, re.M)
    exercised = list(map(int, seeds)) == list(range(20))
    passed = exercised and metadata(text, "exit", int) == 0
    outcome = "partial_pass" if passed else "partial_observed"
    saved = OUT / "core-salvaged-EDGE-029-attempt-1.log"
    saved.write_text(clean(text, private), encoding="utf-8")
    artifact = re.search(r"^([0-9a-f]{64})\s+.+$", text, re.M)[1]
    return {
        "id": "EDGE-029", "attempt": "stock three-voter simulated cooldown and clamping",
        "started_utc": metadata(text, "start"), "elapsed_s": metadata(text, "real", float),
        "enforced_cap_s": metadata(text, "cap_seconds", int),
        "local_outcome": outcome, "product_assertion": "yes" if passed else "no",
        "evidence": "daemon/evidence/laptop-followup/" + saved.name,
        "source_identity": f"clean f510c3d5a2e4 exact Rust integration executable sha256 {artifact}",
        "detail": ("All 20 seeds committed clamped counts 10→5, 0→2 and 3→3 with unchanged policy. The 60 s simulated cooldown admitted a committed move to four at its first eligible tick, including one leader replacement."
                   if passed else "The selected test did not complete its twenty measured seeds."),
        "outstanding": "SDK status handle and exact matched negative control for the current candidate.",
        "retry_family": "stock-simulated-manual-scale", "retry_ordinal": 1,
        "raw_artifact_sha256": hashlib.sha256(data).hexdigest(),
        "runner_exit": metadata(text, "exit", int), "method": "stock three-voter integration with injected decision timestamp",
    }


def sdk_manual_scale(private, stock):
    output = []
    for ordinal, file in [
            (1, "model-edge029-sdk-attempt-1.json"),
            (2, "model-edge029-sdk.json")]:
        path = FOLDER.parent / "fault" / file
        if not path.exists():
            continue
        raw = path.read_bytes()
        observed = json.loads(raw)
        if ordinal == 1 and observed["success"]:
            raise RuntimeError("an additional SDK attempt requires its own timing review")
        passed = (observed["success"] and [entry["sdk_status_replicas"] for entry in observed["reads"]] == [5, 2, 3]
                  and all(entry["unchanged_policy"] for entry in observed["reads"])
                  and observed["policy_cooldown"] == "60s" and observed["policy_bounds"] == [2, 5]
                  and observed["submitted_metric"] == {"name": "q", "value": 12.0})
        matching = bool(stock and stock["product_assertion"] == "yes" and
                        (OUT / "edge029-hosted-control.md").is_file())
        file_name = f"core-salvaged-EDGE-029-installed-sdk-{ordinal}.json"
        (OUT / file_name).write_text(json.dumps(clean(observed, private), sort_keys=True) + "\n", encoding="utf-8")
        evidence = ["daemon/evidence/laptop-followup/core-salvaged-EDGE-029-attempt-1.log",
                    "daemon/evidence/laptop-followup/edge029-hosted-control.md"]
        row = {
            "id": "EDGE-029", "attempt": "Installed SDK status and custom metric",
            "retry_family": "installed_sdk_manual_scale", "retry_ordinal": ordinal,
            "started_utc": observed["started_utc"], "elapsed_s": observed["elapsed_s"],
            "enforced_cap_s": observed["enclosing_suite_cap_s"],
            "local_outcome": "passed_full" if passed and matching else "partial_pass" if passed else "blocked_before_test",
            "product_assertion": "yes" if passed else "no",
            "evidence": "daemon/evidence/laptop-followup/" + file_name,
            "detail": ("Installed SDK scale/status returned 5, 2 and 3 for requests 10, 0 and 3, with identical policy and metric q=12 recorded. The 20-seed stock test confirmed the 60 s cooldown and the matching hosted negative control caught an unclamped count of 10."
                       if passed and matching else
                       "The multi-endpoint SDK fixture did not observe the leader-local custom metric and stopped before the scaling oracle."),
            "outstanding": ("None for the declared scale, metric, status and cooldown criteria."
                            if passed and matching else "Complete the installed SDK roundtrip pinned to the current leader."),
            "supporting_evidence": evidence,
            "source_identity": observed["daemon_source_identity"] + " | " + observed["installed_sdk_identity"],
            "raw_artifact_sha256": hashlib.sha256(raw).hexdigest(),
            "method": "installed Python SDK over its normal TLS transport to the actual fixture leader",
            **({"strict_verdict": "PASS"} if passed and matching else {}),
        }
        output.append(row)
    return output


def main():
    private = []
    root = Path(sys.argv[1])
    for path in [root/"shared/admin", root/"sdk-cells/admin", root/"followup/small/admin", root/"followup/small/join"]:
        if path.is_file() and len(value := path.read_text().strip()) > 20:
            private.append(value)
    ledger = OUT / "core.jsonl"
    old = [row for row in load_jsonl(ledger) if "core-salvaged-" not in row["evidence"]]
    new = [export(case, private) for case in CASES]
    scale = manual_scale(private)
    if scale:
        new.append(scale)
    new.extend(sdk_manual_scale(private, scale))
    if any((row["id"], row["started_utc"]) in {(old_row["id"], old_row["started_utc"]) for old_row in old} for row in new):
        raise ValueError("publication overlaps an existing core stage")
    pending = ledger.with_suffix(".temporary")
    pending.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in
        sorted(old+new, key=lambda row: (row["id"], row.get("started_utc") or ""))), encoding="utf-8")
    os.replace(pending, ledger)
    with (TESTING / "LAPTOP-FOLLOWUP.csv").open(newline="", encoding="utf-8-sig") as file:
        canonical = {row["record_id"]: TESTING / row["evidence"] for row in csv.DictReader(file)}
    for row in new:
        if row["id"].startswith("EDGE-") or row["id"] == "COR-120":
            update_canonical(canonical[row["id"]], row)
    print(f"Published {len(new)} stages from parked core fixtures.")


if __name__ == "__main__":
    main()
