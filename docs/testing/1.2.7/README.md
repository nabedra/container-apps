# 1.2.7 app copies and label filters

| Metadata | Value |
| --- | --- |
| Use case | I can find my apps by their labels and change a copy of an app’s settings without affecting the original. |
| Freeze | 2026-12-25, before product code. `python check.py` validates the frozen files and verdicts. |

The two records get at most two attempts each. Each live check uses an isolated one-machine Docker cluster and its own checkout. The controls compare deliberately incorrect results locally.

| Record | Guarantee | Verdict |
| --- | --- | --- |
| PYREP-001 | [An app can be copied with selected settings replaced](sdk/python/rubrics/correctness.csv) | [SDK status](sdk/python/STATUS.md) |
| VLBL-001 | [Find apps by all their requested labels](daemon/rubrics/correctness.csv) | [Daemon status](daemon/STATUS.md) |

## Earlier records and readings

- [PYCOR-005](../sdk/python/rubrics/correctness.csv) guarantees a detached round trip through `to_dict` and `from_dict`. [PYCOR-025](../sdk/python/rubrics/correctness.csv) and [PYV-004](../1.2.0/sdk/python/rubrics/correctness.csv) cover the constructor and admission rules. PYREP-001 extends those input rules to the new `replace` method. Its comparison uses constructor inputs, including typed nested declarations, so it also catches a replacement that accepts the wrong input format. The existing declaration-only `version` rule is read from `_Resource`: "Version metadata comes from reads and is excluded from writes and equality." Consequently a retrieved source keeps its version and a new declaration from `replace` has `version is None`, even when keeping the ID.
- [COR-023 and COR-208](../daemon/rubrics/correctness.csv) concern the round trip of declarations and changes to labels without a rollout. [VUSE-001](../1.2.3/daemon/rubrics/usage_webhook.csv) and [VQUO-001](../1.2.3/daemon/rubrics/quota.csv) concern metering and quotas by labels. VLBL-001 concerns reading stored declarations with filters. These guarantees retain their earlier readings and verdicts.
- On the pre-change product, app writes accept label keys of 1–63 characters and values of at most 255 characters without control characters (`daemon/src/contract/validate/mod.rs`). The list handler instead rejects keys above 253 bytes, values above 256 bytes and both double quotes and backslashes (`daemon/src/api/admin/apps_write.rs`). The SDK list uses the declaration label validator. The record follows the existing write rules for valid filter inputs so the caller can always search for what the cluster accepted; a long Unicode value is counted in characters, not bytes. Exact matching and all-pair intersection still apply. The label fixtures concentrate on the differing read behaviour and do not revisit usage delivery or quota admission.

## Results

Both records passed on the first attempt against `07d784e20`. Each started with two attempts. Earlier records keep their historical verdicts.

- [PYREP-001](sdk/python/evidence/correctness/PYREP-001.md) compared all 20 fields, then deployed a copy and read back both apps. The original stayed at version 1.
- [VLBL-001](daemon/evidence/correctness/VLBL-001.md) compared all 12 filter cases across three interfaces. All 36 results matched, including the 255-character Unicode value.

The existing Python 3.11 suite reported 363 tests, five skips and no failures. The skipped cases required Python 3.13 or later, the suite's live fixture or its slow mode. The PYFT-012 watch control logged a background `TransportError` on client shutdown and passed. Strict mypy checks for Python 3.11 and 3.14, Rust formatting and package version checks passed.
