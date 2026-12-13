# 1.2.2 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `release/1.2.1` at `48afba81` |
| Branch | `release/1.2.2` |
| Plan | [plans/1.2.2](../../../../plans/1.2.2/README.md) |
| Rubric frozen | 2026-12-13, before any product code |

The 1.2.1 records stay frozen under `docs/testing/1.2.1` and their verdicts are not carried.

## Records

Seven records, as the plan lists them: [machine_scale.csv](rubrics/machine_scale.csv), [sleep_and_wake.csv](rubrics/sleep_and_wake.csv), [private_images.csv](rubrics/private_images.csv), [removal.csv](rubrics/removal.csv) and [clients.csv](rubrics/clients.csv).

Each record gets at most two fix attempts. After the second failed attempt the record is reported as not passing, with the facts.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VMS-001 | Machine bounds | invariant | PENDING | Not run yet. |
| VMS-002 | AWS handler | use-case | PENDING | Not run yet. |
| VZERO-001 | Wake on request | liveness | PENDING | Not run yet. |
| VZERO-002 | Sleep | liveness | PENDING | Not run yet. |
| VIMG-001 | Private pulls | invariant | PENDING | Not run yet. |
| VDEL-001 | Removed surfaces | invariant | PENDING | Not run yet. |
| PYV-008 | Client agreement | use-case | PENDING | Not run yet. |

## Plan statements settled at the freeze

The plan's evidence table was loose in four places. The records follow the right-hand column.

| Plan text | Settled as |
|---|---|
| Sleep (VZERO-002) used a cooldown of 20 seconds and "reaches zero pods after 20 quiet seconds". | A cooldown of 30 seconds and a window of 30 to 120 seconds. The ingress daemon reads the proxy's counters once per autoscale interval, so the stop cannot be exact to the second. |
| Sleep (VZERO-002): "with one ingress machine's reports missing it does not sleep", observed live. | Observed in a simulated cluster. A stopped ingress daemon makes its machine unreachable, and an unreachable machine is not asked for reports, so the case cannot be produced on live machines. |
| Wake (VZERO-001): "20 concurrent requests cause one wake". | Observed as: all 20 are answered `200` and `apps.pods` never shows more than one pod. |
| Removal (VDEL-001): "a peer proposal of the old capacity command is refused". | Kept, and extended to the old autoscaling resource. A registry login write is not included: with the field removed the peer payload is an ordinary secret write. |

Private pulls are observed against a fake ECR endpoint and a fake metadata service. Nothing in this release is run against AWS.
