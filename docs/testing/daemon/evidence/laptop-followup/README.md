# Laptop follow-up evidence

## Defensive security

This campaign covered the 37 daemon security records and five Python SDK security records selected by the frozen follow-up manifest. It used the three nca-dec07-sdk-cells systemd machine containers, each with its own Docker engine, on the laptop's WSL 2 kernel. The daemon was built from clean f510c3d5a2e4 with SHA-256 31c4377c5d4c91ae6e182e7d9016002774dc7f31e4e8fe617c719270679c5d90. The installed Python wheel SHA-256 was 615c89e1259a9e76c138cf1491b144d260ec7d5dbcaeb064cfab84a556a985d7.

The fixture used ordinary lifecycle operations with its enrolled CA, intentional local sample credentials, owned app endpoints, and passive inspection of its listeners, policies, and stored metadata. Measurements apply to the observed clauses. Attack-shaped stimuli, simulated exploit controls, and the unexecuted full rubric clauses remain listed per record. The observations contain counts, selected safe metadata, hashes and timings. Fixture credentials, keys, raw response bodies and packet captures stay out of the evidence files.

The [observation file](defensive-observations.jsonl) gives the measured inputs and result for each stage. The [ledger input](defensive.jsonl) carries the same row IDs, attempt ordinals and watchdog limits. The [harness](../../helpers/security/followup.py) uses the retained local fixture. Its [publisher](../../helpers/security/publish_followup.py) maps those raw observations to individual rubric records.

## Fault tolerance and idempotency

The [fault stages](fault.jsonl) and [live observations](fault-observations.jsonl) cover the 29 fault-tolerance records in the frozen manifest. The sources include the same enrolled WSL machine containers, their actual nested Docker and systemd services, and independently compiled Rust integration fixtures with real Raft, SQLite, loopback and fake host adapters. A private 64 MiB mount supplied the bounded voter ENOSPC measurement. The Ubuntu/WSL host filesystem and other review clusters stayed outside that fault. The [additional idempotency stages](idempotent.jsonl) and [live observations](idempotent-observations.jsonl) use the same source identity and watchdog conventions.

The [fault publisher](../../helpers/fault_tolerance/publish_fault.py) indexes each selected stock and additional case. When an observation spans multiple records, each entry links to the common measurement. Whole-campaign caps appear separately from enforced per-stage watchdogs. The .227 and .229 test machines were stopped with volumes preserved before the paired timing runs.

## Core checks and edge cases

The [core stages](core.jsonl) include the offline publication of ordinary daemon and CLI results from the parked laptop fixtures. The [final core publisher](../../helpers/shared/laptop_review/publish_core_tail.py) retains output digests, launcher timing and redacted observation records for the recovered checks.

## Replica lifecycle and health checks

The [lifecycle stages](lifecycle.jsonl) record ordinary operations on the three owned Docker/systemd voters using the clean f510 daemon. The [live harness](../../helpers/shared/laptop_review/followup_lifecycle.py) records per-ordinal replacement events, startup timing, readiness cases, and scaling through zero. The [HTTP control harness](../../helpers/shared/laptop_review/followup_http_negative.py) replayed HTTP 404 in a disposable one-machine fixture using a separately built daemon with the [altered HTTP status check](lifecycle-COR-057-http-4xx-control.patch). The retained logs identify the running binaries and images and record the scoped fixture cleanup.
