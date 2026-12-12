# Launch-set runs of 2026-12-11

Summaries of the runs behind the verdicts of the 32 launch-set records ([outcome](../../../BETA-BLOCKERS.md)). The initial runs used commit `01d8c6e` of `release/1.1.0`. The retest entries identify their source trees where those differ. The runs used one laptop with WSL 2 Ubuntu and Docker machine containers that share its kernel. REC-020 used a KVM virtual machine. No run used a cloud account.

The evidence files of the records cite these runs by their working names. The full logs (test output, daemon journals, request traces) are not in the repository; they stay on the machine that made the runs.

| File | Cited in evidence files as | What it is |
|---|---|---|
| [in-process-summary.txt](in-process-summary.txt) | `final/summary.txt`, `final/IPnn.log` | One line per in-process command (`cargo test` with the `integration-faults` and `legacy-v1` features, `NCA_FULL=1` where the record asks for the full seed count): tests named, tests passed, time. Two lines are single reruns alone (`RERUN`). |
| [live-summary.txt](live-summary.txt) | `final-live/SUMMARY.txt` | `scripts/live/blockers3.sh` and `blockers4.sh`, each run once: 133 and 32 PASS lines, 0 FAIL. |
| [live-blockers3.out](live-blockers3.out) | `final-live/blockers3-01d8c6e-full.out` | Verdict lines of `blockers3.sh`. |
| [live-blockers4.out](live-blockers4.out) | `final-live/blockers4-01d8c6e-full.out` | Verdict lines of `blockers4.sh`. |
| [live-blockers2-first-run-summary.txt](live-blockers2-first-run-summary.txt) | `final-live-b2/SUMMARY.txt` | `scripts/live/blockers2.sh`, first run, made while two other clusters and test builds ran on the same laptop. COR-082 and COR-062 have FAIL lines here. |
| [live-blockers2-rerun-summary.txt](live-blockers2-rerun-summary.txt), [live-blockers2-rerun.out](live-blockers2-rerun.out) | `final-live-rerun/` | The single rerun alone of the two failed steps (`ROLL` for COR-082, `LOGS` for COR-062): 0 FAIL lines. |
| [vm-rec020-summary.txt](vm-rec020-summary.txt) | `final-vm/SUMMARY.txt` | REC-020 in a KVM virtual machine: 10 of 10 operations, and the negative control fails as required. |
| [sdk-live-summary.txt](sdk-live-summary.txt), [sdk-live-pycmp002-summary.txt](sdk-live-pycmp002-summary.txt) | `final-sdk-live/` | The SDK live tests against a three-machine cluster, and each attempt of the PYCMP-002 retry test. |
| [live-sec204-rerun.out](live-sec204-rerun.out) | `sec204-rerun/blockers3-ev1.out` | Rerun of the SEC-204 step of blockers3.sh after the step was corrected to scan the webhook signing secret (script commit 4271a90, binary of tree 01d8c6e). |
| [live-cor212-rerun.out](live-cor212-rerun.out) | `cor212-rerun/blockers3-ev1.out` | Run of the COR212C and the new COR212N steps of blockers3.sh for sentences (4) and (7) of COR-212 (script commit 6594a59, binary of tree 01d8c6e). |
| [live-cor317-rerun.out](live-cor317-rerun.out) | `cor317-rerun/blockers3-ev1.out` | Earlier four-machine COR-317 run with an extra worker (script commit `6c95f51`, daemon tree `01d8c6e`). |
| [COR-317 release retest](live-cor317-three-controllers.txt), [per-event runs](live-cor317-three-controllers-runs.tsv) | `nca-terra-c317` | Exactly three controllers, 18 live checks passed, and a pattern-first mutant failed the in-process precedence test. |
| [COR-082 live release retest](live-cor082-rerun.txt) | `nca-terra-cor-cutoff` | Three scale-three rollouts through both ingress machines at 50 requests/s per ingress, followed by the same-slot SIGKILL control. Four assertions passed using daemon tree `f565980` and harness `d255a32`. |
| [SEC-202 release retest](../security/SEC-202.md#110-release-retest) | `nca-terra-sec-f565` | On tree `f565980`, two tests covered 20 seeds and the live run had six PASS assertions on three controllers. The evidence includes the 9,500-cell matrix. |

Also behind the verdicts, with no file here:

- The CI run 48807800347 on `01d8c6e` (jobs `install-smoke` and `sdk-package`, Python 3.11 to 3.14), green.
- The SDK unit suite: 881 tests OK (5 skipped) on Python 3.11 and on 3.14.

## Things to know when reading these files

- Some Python tracebacks appear in `live-blockers3.out`. They come from helper one-liners of the script that print a detail, not from the product. One of them matters: in the SEC-204 step the script failed to read the webhook signing secret, so the live scan of that run ran without it. The step was corrected afterwards and rerun (`live-sec204-rerun.out`).
- Four records were PARTIAL_PASS after the first pass for missing evidence. PYCOR-006 added a unit-test control, and SEC-204, COR-212 and COR-317 added live coverage. The earlier live reruns used `JOINS` and the selected record's steps. The COR-317 release retest used a separate three-controller setup.
- While `live-cor317-rerun.out` was being made, another live cluster (not part of this work) was running on the same laptop for part of the time.
- One FT-201 negative-control line prints "fails after -866 ms". The call failed (curl exit 7); the negative time is a clock artifact of the script.
- The first run of the SDK live test file crashed with a segmentation fault in the test harness's TCP proxy (`scripts/live/sdk/tcpproxy.py`), not in the SDK. The proxy was fixed afterwards (PR #58); the live file was not run again after the fix.
- `live-blockers2-first-run-summary.txt` also lists FAIL lines of three records that are not in the launch set (EDGE-003, COR-304, COR-307). They were not investigated.
- Not run: `scripts/live/blockers.sh` (five machines) and the `VOLUMES` step of `blockers2.sh`.
