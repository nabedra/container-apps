# 1.3.0 rollouts, the two gaps of the use case

- If an update fails, my last healthy version stays online.

On 2026-12-30 the owner asked: "if the test for this covers neither gap, then rewrite the tests such that they do and give a fresh
run to these tests". [VROLL-002](../1.2.6-rollouts/daemon/rubrics/rollouts.csv) covered neither. So there is one new record,
[VROLL-005](daemon/rubrics/rollouts.csv), frozen before the run that counts. `python3 check.py` checks the freeze and the status.
Attempts are in [ATTEMPTS.md](ATTEMPTS.md).

| Gap | Why VROLL-002 did not see it | Now |
| --- | --- | --- |
| A version that never answers can take over. One slow answer or one refused connection at the old version switches the protection off for a minute | It asks for a stop only "although the old version answered everything within 1 second" | (f), (g) and (h). (e) is the case that it had |
| A version that breaks every request can take over in an app with few visitors | It sends 120 requests a second. With 2 or fewer, not three of them reach the new version in its 10 seconds | (i) and (j). (k) records an app with 6 visitors a minute |

VROLL-005 also has versions that cannot start, (a) to (d), and asks that good versions still take over, (6) to (8). New is an app
with a volume and one pod, (l) and (m): it can't run two versions at once, so the old one has to come back by itself.
VROLL-002 keeps its text and stays valid beside it.

Not run yet.
