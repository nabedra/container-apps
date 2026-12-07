#!/usr/bin/env python3
"""Reproduce the two paired timing verdicts and publish sanitized attempt evidence."""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import shutil


ROOT = Path(__file__).resolve().parents[4]
EVIDENCE = ROOT / "daemon/evidence/laptop-followup"
COHORTS = {
    "PERF-011": ("nca", "k3s"),
    "PERF-017": ("nca", "swarm", "coredns"),
}
SOURCE = "f510c3d5a2e4df1d01f15fb0187b384de0ebb18e"
BINARY_SHA = "31c4377c5d4c91ae6e182e7d9016002774dc7f31e4e8fe617c719270679c5d90"


def percentile(samples, fraction):
    return sorted(samples)[math.ceil(len(samples) * fraction) - 1]


def statistics(samples):
    if not samples:
        return {}
    return {
        "samples": len(samples),
        "minimum": min(samples),
        "p50": percentile(samples, .50),
        "p99": percentile(samples, .99),
        "maximum": max(samples),
    }


def matching_limits(log, product):
    observed = re.findall(rf"^PERF machine_limits product={product} machine=(m[123]) "
                          r"nano_cpus_bytes=4000000000 4294967296$", log, re.M)
    return sorted(observed) == ["m1", "m2", "m3"]


def startup(folder, log):
    pools = {}
    metrics = {}
    for product in COHORTS["PERF-011"]:
        files = folder / "work" / f"{product}-workload.log"
        data = files.read_text() if files.exists() else ""
        trials = re.findall(r"^PERF-011 (?:product=k3s )?run=(\d+) ready_s=([.\d]+)$", data, re.M)
        pools[product] = Counter(int(i) for i, _ in trials)
        metrics[product] = statistics([Decimal(value) for _, value in trials])
    nca_cache = len(re.findall(r"^PERF workload=startup machine=m[123] image_pulls=0$", log, re.M)) == 3
    k3s_cache = "k3s_cache_repetitions=75 container_uids=225 pulling_events=0" in log
    nca_images = re.findall(r"^cached_image=(sha256:[a-f0-9]{64}) ", log, re.M)
    k3s_images = re.findall(r"^k3s cached_image=(sha256:[a-f0-9]{64})$", log, re.M)
    same_image = len(nca_images) == len(k3s_images) == 3 and len(set(nca_images + k3s_images)) == 1
    nca_complete = "product=nca warmup_repetitions=5 tested_repetitions=70 final_fixture=removed" in log
    k3s_complete = any(line.startswith("PERF-011 product=k3s n=210 ") for line in log.splitlines())
    verified = {
        "three_results_per_trial": all(pool == Counter({i: 3 for i in range(70)}) for pool in pools.values()),
        "nca_cache_and_zero_pulls": nca_cache, "k3s_cache_and_zero_pulling_events": k3s_cache,
        "both_complete_drivers": nca_complete and k3s_complete,
        "same_pinned_image": same_image and bool(
            re.search(r"PERF workload=startup refs=.*@sha256:[a-f0-9]{64}", log)
        ),
        "pinned_k3s": "v1.33.6+k3s1" in log,
        "matched_machine_limits": all(matching_limits(log, product) for product in pools),
    }
    numbers = []
    if all(metrics[product] and metrics[product]["p99"] > 0 for product in pools):
        numbers = [
            metrics["nca"]["p50"],
            metrics["nca"]["p99"],
            metrics["nca"]["p99"] / metrics["k3s"]["p99"],
        ]
    return metrics, verified, [numbers] if numbers else []


def dns(folder, log):
    metrics = {}
    verified = {
        "pinned_dnsperf": bool(re.search(r"^dnsperf\s+2\.14\.0-5$", log, re.M)),
        "pinned_swarm": "swarm_engine=26.1.5" in log,
        "pinned_k3s": "v1.33.6+k3s1" in log and "coredns_image=" in log,
        "matched_machine_limits": all(matching_limits(log, product) for product in COHORTS["PERF-017"]),
    }
    by_name = {}
    for product in COHORTS["PERF-017"]:
        summaries = re.findall(
            rf"^PERF-017 product={product} name=(\S+) .*? n=12000 .*? lost=0 non_noerror=0 ",
            log, re.M,
        )
        by_name[product] = summaries
        verified[f"{product}_two_equal_endpoint_limits"] = any(
            bool(re.match(rf"PERF-017 product={product} endpoint_cpus=1(?:\.0)? endpoint_memory_bytes=268435456 ", line))
            for line in log.splitlines()
        )
        for path in (folder / "artifacts").glob(f"perf017-{product}-*.log"):
            name = path.stem.removeprefix(f"perf017-{product}-")
            raw = path.read_text()
            samples = [Decimal(line.split()[-1])*1000 for line in raw.splitlines()
                       if line.startswith("> ") and line.split()[1]=="NOERROR"]
            counts = {key: int(value) for key, value in re.findall(
                r"Queries (sent|completed|lost):\s+(\d+)", raw
            )}
            metrics[f"{product}:{name}"] = {**statistics(samples), **counts}
            verified[f"{product}:{name}_answers"] = (
                len(samples) == 12_000
                and counts == {"sent": 12000, "completed": 12000, "lost": 0}
                and name in summaries
                and f"product={product} name={name} precondition_samples=100 " in log
            )
        verified[f"{product}_two_complete_windows"] = len(summaries) == 2
    cohorts = []
    if all(len(by_name[product]) == 2 for product in COHORTS["PERF-017"]):
        for nca_name, swarm_name, core_name in zip(*[by_name[product] for product in COHORTS["PERF-017"]], strict=True):
            nca, swarm, core = [metrics.get(f"{product}:{name}", {}) for product, name in
                                zip(COHORTS["PERF-017"], (nca_name, swarm_name, core_name), strict=True)]
            if all(series.get("p99", 0) > 0 for series in (nca, swarm, core)):
                cohorts.append([nca["p50"], nca["p99"], nca["p99"]/core["p99"], nca["p99"]/swarm["p99"]])
    return metrics, verified, cohorts


def safe_excerpt(log):
    accepted_prefix = (
        "PERF", "engine=", "swarm_engine=", "docker.io", "docker-cli", "dnsperf", "fixture_runner=",
        "dns_fixture=", "cached_image=", "k3s cached_image=", "k3s version", "nca ", "Python ",
    )
    return "\n".join(line for line in log.splitlines() if line.startswith(accepted_prefix)) + "\n"


def publish(record, folder, ordinal, preview=False):
    raw_log = folder / "test.log"
    log = raw_log.read_text() if raw_log.exists() else ""
    provenance = (folder / "provenance.log").read_text()
    cohort_parser = {"PERF-011": startup, "PERF-017": dns}[record]
    metrics, verified, series = cohort_parser(folder, log)
    stats = next((json.loads(line) for line in reversed(log.splitlines())
                  if line.startswith("{\"started_utc\"")
                  and f"\"record\": \"{record}\"" in line), {})
    overlap = folder / "overlap.log"
    verified["isolated"] = not (overlap.exists() and overlap.stat().st_size)
    bounds = [folder / f"orchestrator-{edge}-utc" for edge in ("start", "end")]
    wall_s = None
    if all(path.exists() for path in bounds):
        begin, end = [datetime.fromisoformat(path.read_text().strip()) for path in bounds]
        wall_s = round((end - begin).total_seconds(), 6)
    verified["inside_wall_cap"] = stats.get("outcome") == "exited" and wall_s is not None and wall_s < 1800
    bin_sha = re.search(r"^([a-f0-9]{64})\s+.*nca-f510c3d5a2e4$", provenance, re.M)
    verified["runtime_identity"] = bool(bin_sha and bin_sha[1] == BINARY_SHA)
    if metrics and stats.get("outcome") == "exited":
        verified["driver_exit_explained"] = stats["driver_exit"] in (0, 1)
    config = json.loads((ROOT / "daemon/rubrics/performance-provisional-v1.json").read_text())["records"][record]
    ceilings = config["absolute_latency_limits"] + config["latency_ratio_limits"]
    mismatches = {}
    for profile in ("strict", "acceptance"):
        mismatches[profile] = [
            f"{limit['metric']} {value:.6f} exceeds {limit[profile]} {limit['unit']}"
            for values in series
            for value, limit in zip(values, ceilings, strict=True)
            if value > Decimal(str(limit[profile]))
        ]
    full = all(verified.values()) and len(series) == (1 if record=="PERF-011" else 2)
    strict = "UNVERIFIED" if not full else "FAIL" if mismatches["strict"] else "PASS"
    active = "UNVERIFIED" if not full else "FAIL" if mismatches["acceptance"] else "PASS"
    measured = any(value for value in metrics.values())
    if full:
        primary_misses = mismatches["acceptance"] or mismatches["strict"]
        if record == "PERF-017":
            primary_misses = [reason for reason in primary_misses if "CoreDNS" in reason] or primary_misses
        explanation = (
            f"All paired workload, cache/precondition and isolation checks completed. The strict result is {strict} "
            f"and the provisional result is {active}. "
            + (". ".join(primary_misses) + "." if primary_misses else "All latency gates met.")
        )
    else:
        open_checks = ", ".join(key for key, result in verified.items() if not result)
        explanation = f"The paired campaign did not qualify. Unmet or unreached checks: {open_checks or 'both full metric series'}."
    setup = folder / "work/setup.log"
    setup_failure = ""
    if setup.exists() and "Pool overlaps with other one on this address space" in setup.read_text():
        setup_failure = "Docker rejected the scratch bridge subnet because an existing bridge owns the address range."
        explanation = setup_failure + " No product request was reached."
    verdict = {
        "record": record, "source": SOURCE, "nca_sha256": bin_sha[1] if bin_sha else None,
        "strict": strict, "provisional": active, "qualified": full, "product_assertion": measured,
        "measurements": metrics, "eligibility_checks": verified, "gates": ceilings,
        "misses": mismatches, "driver": stats, "total_attempt_s": wall_s, "detail": explanation,
    }
    rendered = json.dumps(verdict, default=str, indent=2) + "\n"
    print(rendered, end="")
    if preview:
        return
    durable = EVIDENCE / "assets" / f"{record}-paired-attempt-{ordinal}"
    report = durable / "result.json"
    results = EVIDENCE / "perf-scale.jsonl"
    stages = [json.loads(line) for line in results.read_text().splitlines() if line]
    if any(row["evidence"] == report.relative_to(ROOT).as_posix() for row in stages):
        raise ValueError(f"{record} attempt {ordinal} is already in the ledger")
    durable.mkdir(parents=True, exist_ok=True)
    report.write_text(rendered, encoding="utf-8")
    (durable / "selected-log.txt").write_text(safe_excerpt(log), encoding="utf-8")
    (durable / "provenance.txt").write_text(provenance, encoding="utf-8")
    if setup_failure:
        (durable / "setup-result.txt").write_text(setup_failure+"\n", encoding="utf-8")
    for name in ("overlap.log", "vmstat.log"):
        if (folder/name).exists():
            shutil.copyfile(folder/name, durable/name)
    for file in sorted((folder / "artifacts").glob("perf017-*.log")):
        with file.open("rb") as source, gzip.open(durable / (file.name+".gz"), "wb") as target:
            shutil.copyfileobj(source, target)
    for product in COHORTS[record]:
        file = folder / "work" / f"{product}-workload.log"
        if file.exists():
            (durable / f"{product}-samples.txt").write_text(safe_excerpt(file.read_text()), encoding="utf-8")
    digests = {file.name: hashlib.sha256(file.read_bytes()).hexdigest()
               for file in sorted(durable.iterdir()) if file.is_file() and file.name!="evidence-sha256.json"}
    (durable / "evidence-sha256.json").write_text(json.dumps(digests, indent=2)+"\n", encoding="utf-8")
    stage = {
        "id": record,
        "attempt": "isolated cached application startup" if record=="PERF-011" else "isolated fixed-rate service discovery",
        "local_outcome": ("passed_full" if strict == "PASS" else "failed_rubric" if strict == "FAIL" else
                          "timed_out" if stats.get("outcome") == "timed_out" else
                          "partial_observed" if measured else "blocked_before_test"),
        "product_assertion": "yes" if measured else "no",
        "started_utc": stats.get("started_utc"), "elapsed_s": stats.get("elapsed_s"),
        "enforced_cap_s": stats.get("enforced_cap_s"),
        "evidence": report.relative_to(ROOT).as_posix(), "detail": explanation,
        "phase": "candidate", "source_identity": f"{SOURCE} / {verdict['nca_sha256']}",
        "method": "Sequential matched products, fresh exclusive WSL machine containers",
        "retry_family": "eligible isolated paired run", "retry_ordinal": ordinal,
        "strict_verdict": strict, "provisional_verdict": active,
    }
    with results.open("a", encoding="utf-8") as file:
        file.write(json.dumps(stage)+"\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", choices=COHORTS)
    parser.add_argument("folder", type=Path)
    parser.add_argument("ordinal", type=int, choices=(1, 2, 3))
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    publish(args.record, args.folder, args.ordinal, args.preview)


if __name__ == "__main__":
    main()
