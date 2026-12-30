# Older records checked again on 1.2.12

Steps, promote and rollback touch the code of these records. Their rows are unchanged. Each ran once on the final program,
on 2026-12-29. **No FAIL is new in 1.2.12:** two are as on 1.2.6, and the third is the same on 1.2.11.

| Record | Status | Note |
|---|---|---|
| VNET-003 | PASS | [Evidence](evidence/recheck/VNET-003.md). No request of three rollouts failed (5,503), nor during a version that never got ready (6,072). |
| COR-081 | PASS | [Evidence](evidence/recheck/COR-081.md). Of 8,202 requests none went to a pod that had not been ready for 5 s or more. The control fails, as it has to. |
| COR-082 | FAIL | [Evidence](evidence/recheck/COR-082.md). As on 1.2.6: 0 of 20,040 requests failed. The text still asks for 10 s before a new pod gets requests, and the control does not apply any more. **Replaced by [VROLL-003](../../1.2.12-rollouts/daemon/evidence/rollouts/VROLL-003.md):** PASS on 1.2.12. |
| VROLL-001 | FAIL | [Evidence](evidence/recheck/VROLL-001.md). As on 1.2.6: the program meets all 7 sentences, but the control, 1.2.5, meets one that it should fail. **Replaced by [VROLL-004](../../1.2.12-rollouts/daemon/evidence/rollouts/VROLL-004.md):** PASS on 1.2.12. |
| VSC-002 | PASS | [Evidence](evidence/recheck/VSC-002.md). Missing reports and the larger rule are now shown on a live cluster. |
| VROLL-002 | FAIL | [Evidence](evidence/recheck/VROLL-002.md). As on 1.2.11 here: when a version exits, more requests find no pod than the check allows for. The number that the program names is right, and no visitor lost a request to it. Everything else holds; the control did not run. **[Second attempt](../../1.2.12-rollouts/daemon/evidence/VROLL-002.md), 2026-12-30, with the corrected check:** the numbers agree with the wire, the control fails as it has to, and k3s is recorded. Still FAIL, for another sentence: one of 20 good versions was stopped. **[On 1.3.0](../../1.2.12-rollouts/daemon/evidence/VROLL-002-1.3.0.md), 2026-12-30, with the corrected rule:** PASS, 20 of 20 good versions took over. |

Two cases of FT-202, a crash loop and a version that never gets ready in an app without `rollout`, are in
[CORE](evidence/recheck/CORE.md#number-8-two-cases-of-ft-202). That is not a new verdict of FT-202: its other cases did not
run, and its last verdict stays PARTIAL_PASS ([1.2.5](../../1.2.5/daemon/evidence/recheck/FT-202.md)).

The repository's own suites ran once on the final commit: [SUITES](evidence/recheck/SUITES.md). Three tests did not pass, and
none of the three is new in 1.2.12.
Corrected on 1.3.0 since: the program in PR #1053, the clock helper and the SDK's test in PR #1058.

Not a record: whether two machines are without a session for some seconds more often than on 1.2.11 when an app starts.
[OVERLAY](evidence/recheck/OVERLAY.md) has the numbers. They do not decide it, and nothing in them says so.

Not a record, and on 1.3.0: a run or a pod that waits for a label is assigned as soon as a machine gets it, [LABEL-WAKE](evidence/recheck/LABEL-WAKE.md).
