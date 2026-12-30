# 1.2.12 rollouts, corrected records

- If an update fails, the last healthy version keeps serving requests.
- I deploy with one call and wait until the app is ready.

On 2026-12-29 the owner asked to fix the tests that failed on 1.2.12, "including the ones that had outdated tests". Two records
failed there because of their text, not because of the program. Each gets a successor here with a new ID. The old rows, verdicts
and evidence stay as they are. Frozen on the same day, before any check of these records ran. `python3 check.py` checks the
freeze and the status. Attempts are in [ATTEMPTS.md](ATTEMPTS.md).

## VROLL-003 replaces COR-082

[COR-082](../daemon/rubrics/correctness.csv) and [its last run](../1.2.12/daemon/evidence/recheck/COR-082.md): 0 of 20,040 requests failed.

| | Before | After | Why |
| --- | --- | --- | --- |
| A new pod's first request | "only after it is ready and has stayed healthy for 10 s" | Only after it passed its ready check | 1.2.6 replaced the wait on purpose. A new version gets a tenth of the requests at once and all of them 2 s later ([v3.md](../../api/v3.md#rollouts)) |
| An old pod's last request before its SIGTERM, and only the new version from 5 s after the end | In the specification only | Also sentences to pass, (5) and (3) | So that a run has to show them |
| The control | Kills "the old container with SIGKILL as soon as its replacement starts" | The same for all old containers, "while the ingress still sends them requests" | Since 1.2.6 old pods stay for the trial. The old patch fails no request any more, so it shows nothing |

The client's rate, its timeout, the number of requests and runs, and the last 25 s are unchanged.

**Result on 1.2.12:** [PASS](daemon/evidence/rollouts/VROLL-003.md). COR-082 is replaced and is not run again. Its verdicts stay as they are.

## VROLL-004 replaces VROLL-001

[VROLL-001](../1.2.6-rollouts/daemon/rubrics/rollouts.csv) and [its last run](../1.2.12/daemon/evidence/recheck/VROLL-001.md): the program
met all seven sentences.

| | Before | After | Why |
| --- | --- | --- | --- |
| The control | "the release build of 1.2.5 fails (1) and (6)" | A build of the same version that sends a new pod its first request only 10 s after its ready check, in an app with one pod too, fails (1) and (6) | 1.2.5 waits only when an app has two pods or more, so it meets (6). No later version can change that |

Everything else is VROLL-001 word for word.

**Result on 1.2.12:** [PASS](daemon/evidence/rollouts/VROLL-004.md). VROLL-001 is replaced and is not run again.

## VROLL-002 keeps its record

[Its text](../1.2.6-rollouts/daemon/rubrics/rollouts.csv) is right, and its check was not: the check allows 3 requests that find no pod,
which was a guess from one machine, and the program rightly [counted 6](../1.2.12/daemon/evidence/recheck/VROLL-002.md). The corrected
check is in this folder, in [`daemon/helpers/VROLL-002/`](daemon/helpers/VROLL-002/EXPECTED.md). The record stays in its own ledger, so it has no row in STATUS.md here.

**Result:** [FAIL on 1.2.12](daemon/evidence/VROLL-002.md), which stopped one good version of 20. With the rule corrected,
[PASS on 1.3.0](daemon/evidence/VROLL-002-1.3.0.md).
