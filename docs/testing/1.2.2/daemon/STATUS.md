# 1.2.2 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `release/1.2.1` at `48afba81` |
| Branch | `release/1.2.2` |
| Plan | [plans/1.2.2](../../../../plans/1.2.2/README.md) |
| Rubric frozen | 2026-12-13, before any product code. Not changed since. |
| Verdicts set | 2026-12-13 |

The 1.2.1 records stay frozen under `docs/testing/1.2.1` and their verdicts are not carried.

## Records

Seven records, as the plan lists them: [machine_scale.csv](rubrics/machine_scale.csv), [sleep_and_wake.csv](rubrics/sleep_and_wake.csv), [private_images.csv](rubrics/private_images.csv), [removal.csv](rubrics/removal.csv) and [clients.csv](rubrics/clients.csv).

Each record gets at most two fix attempts. After the second failed attempt the record is reported as not passing, with the facts. No record needed a second attempt.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VMS-001 | Machine bounds | invariant | PASS | [Evidence](evidence/machine_scale/VMS-001.md). No fix needed. Three scenario tests on a simulated cluster, last run on `a725db55` (`3 passed`). |
| VMS-002 | AWS handler | use-case | PASS | [Evidence](evidence/machine_scale/VMS-002.md). No fix needed. 29 tests against moto, each record sentence once plain and once with `MIN_MACHINES` and `MAX_MACHINES` set. For a repeated floor event the handler subtracts its own launches that have not joined; with nothing outstanding that is `needed`, as the record says. |
| VZERO-001 | Wake on request | liveness | PASS | [Evidence](evidence/sleep_and_wake/VZERO-001.md). One fix attempt (PR #120). The burst of 20 requests failed in one of two runs on `8115600a` and passed once on the fixed binary, with the ingress machine that does not host the pod answering within 0.03 s of the other. One pass after one failure is not a statistical proof; see below. |
| VZERO-002 | Sleep | liveness | PASS | [Evidence](evidence/sleep_and_wake/VZERO-002.md). No fix needed. Live sentences on three machines at `8115600a`; the missing-report sentence in `silent_ingress_machine` of `daemon/tests/v3_wake.rs`. |
| VIMG-001 | Private pulls | invariant | PASS | [Evidence](evidence/private_images/VIMG-001.md). One fix attempt: a plain string `image` was refused by every deploy (PR #119). Rerun on `a725db55`: `6 passed`. Against a stand-in ECR endpoint and metadata service; nothing ran against AWS. |
| VDEL-001 | Removed surfaces | invariant | PASS | [Evidence](evidence/removal/VDEL-001.md). One attempt, on test targets only: fifteen test files that need `integration-faults` now say so, which lets `cargo check --locked --all-targets` compile with no features (PR #124). |
| PYV-008 | Client agreement | use-case | PASS | [Evidence](evidence/clients/PYV-008.md). No fix needed. Seven tests against two machines and a registry with basic auth. Not observed: the daemon's read-back of the `IAM` forms, which needs ECR. |

### What the VZERO-001 verdict rests on

- Every sentence except the burst was observed true on `8115600a`, in the one full live run.
- The burst was run three times in all: it failed once and passed once on `8115600a`, and passed once on `a725db55`, after the fix. The failed run left no daemon log, so the cause (a voter answering a view poll from an endpoint book that was behind, `daemon/src/machine/view.rs`) was found by reading the code and fits the client-side record of that run; it was not proven against it.
- On the fixed binary the pod was placed on the first ingress machine, so the second was the machine the fix concerns. It learned of the pod and answered its ten requests at the same moment as the first. Both machines logged ten wake calls with `outcome="woken"`.
- A short confirmation on `a725db55` (one `GET` from zero pods through each ingress machine, then asleep again within 120 s) passed. The other live sentences were not rerun on `a725db55`.

The run limits allow one rerun of a failed observation and no repeat runs, so the burst was not repeated to gather statistics.

## Release gates

| Gate | State |
|---|---|
| `cargo fmt --all -- --check` | Passes on the release head. |
| `cargo check --locked --all-targets`, with no features and with `integration-faults,legacy-v1` | Both exit 0 on the release head. |
| Fixed tests, `daemon/tests/v3_machine_scale.rs` | `3 passed; 0 failed` on `a725db55`. |
| Fixed tests, `daemon/tests/v3_private_image.rs` | `6 passed; 0 failed` on `a725db55`. |
| Fixed tests, `daemon/tests/v3_wake.rs` | Four tests, all passed on `8115600a`: three in one run, the fourth alone after a mistake in the test was corrected. An earlier run failed all four on the string-image defect, and the tests then declared images in the object form. Not rerun on `a725db55`. |
| Fixed tests, `aws-handler/tests/test_capacity_and_idle.py` | 29 of 29 pass. |
| Fixed tests, `sdk/python/tests/test_release_1_2_2.py` | 7 of 7 pass against a live cluster on the binary of `a725db55`. |
| Named live check, VZERO-001 then VZERO-002 on three Docker machines | Run once in full on `8115600a`; the one failed observation rerun once on `a725db55`, where it passed. |
| Full `cargo test --locked` | Not run, and not green since 1.2.0. The shared helper `Cluster::wait_serving` still polls `/v2/local/status`, which 1.2.0 retired, so every older test that starts a cluster through it times out. The 1.2.2 tests use `tests/support/v3.rs`. No CI run exists for `release/1.2.2`. |
| Older Python and handler suites | Still fail as on the 1.2.0 base: the SDK suite and the other handler test files talk to a `/v2` stub. `mypy --strict` reports one error, at `specs.py:1737`, in code 1.2.2 did not change. |
| AWS | Nothing ran against AWS. |

The release head's product code (`daemon/src`, `sdk/python/src`, `aws-handler/aws_handler.py`) is identical to `a725db55`. Later merges changed tests, evidence and documents.

## Found and not fixed

None of these is a sentence of a record.

| Where | What |
|---|---|
| Wake | While the ingress daemon is stopped, a request to a sleeping app gets the proxy's own error and no pod starts. With a ready pod the route keeps being served. |
| Wake | If a machine's loaded routes still list a pod that is already gone, the wake listener answers at once and the request fails after the proxy's 5 second retry window. Not seen in any run. |
| Wake | If the task that makes the peer wake call panics, later requests for that app wait 30 seconds. |
| Wake | A wake took 6 to 10 seconds on the test machines. In the slowest run the pod stayed `running` for about 8 seconds before it was listed ready. Not investigated. |
| Sleep | The last-request time is the ingress machine's clock, compared with the voter's clock. |
| Machine scale | At the ceiling, an unmet floor stays unmet when some workers are unreachable or draining: no floor event is emitted. |
| Private images | A secret named by `credentials` that does not exist fails the deploy with `503 unavailable`, "the registry is unreachable". |
| Private images | The SDK allows a `Login` username of 256 characters and with `:`; the daemon allows 255 and refuses `:`. |
| Deploy | An infrastructure job whose image no registry can answer gives `503 unavailable` before the rule about `capacity.needed` and `MachineScale` is checked. |
| Tests | `machine_event_multiset.rs` was trimmed with the removal and now relies on the idle task for its `machine.idle` event. It has not been run since. |

## Plan statements settled at the freeze

The plan's evidence table was loose in four places. The records follow the right-hand column.

| Plan text | Settled as |
|---|---|
| Sleep (VZERO-002) used a cooldown of 20 seconds and "reaches zero pods after 20 quiet seconds". | A cooldown of 30 seconds and a window of 30 to 120 seconds. The ingress daemon reads the proxy's counters once per autoscale interval, so the stop cannot be exact to the second. |
| Sleep (VZERO-002): "with one ingress machine's reports missing it does not sleep", observed live. | Observed in a simulated cluster. A stopped ingress daemon makes its machine unreachable, and an unreachable machine is not asked for reports, so the case cannot be produced on live machines. |
| Wake (VZERO-001): "20 concurrent requests cause one wake". | Observed as: all 20 are answered `200` and `apps.pods` never shows more than one pod. |
| Removal (VDEL-001): "a peer proposal of the old capacity command is refused". | Kept, and extended to the old autoscaling resource. A registry login write is not included: with the field removed the peer payload is an ordinary secret write. |

Private pulls are observed against a fake ECR endpoint and a fake metadata service. Nothing in this release is run against AWS.

## Changes to the plan's package table

- `nca machine-scale` was built with the daemon side of machine scale, and `nca registry` was removed with the registries collection, not in the clients package.
- The shared types the plan placed in the first package were written by the package that owns each of them.
