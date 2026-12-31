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

**Result on 1.3.0:** [FAIL](daemon/evidence/rollouts/VROLL-005.md), 40 sentences PASS and 22 FAIL. This was expected: the check is there
to show the gaps, and the program was not changed.

| | Bad versions that took over |
| --- | --- |
| Never answers, after one slow answer or one refused connection at the old version (f), (g), (h) | **15 of 15** |
| Never answers, and the old version was quick (e) | 0 of 5 |
| Breaks every request, 2 requests a second or fewer (i), (j) | **10 of 10** |
| Cannot start (a) to (d) | 0 of 4 |

**An app with a volume has no way back by itself.** The old version stops before the new one starts, because both can't write to one
disk. When the new one failed, the old one did not come back in 6 of 6 deploys, and visitors got errors until somebody asked for a
rollback. That brought it back in 2 to 4 s, with its files. If the new one starts and then breaks every request, the deploy even reads
as `ready`.

VROLL-002 ran once more on the same program: [PASS](daemon/evidence/VROLL-002.md), 49 of 49 sentences.
It can't see these faults, as the first table says.

**Result on 1.3.1**, `868b8f34d`, with the same frozen check: [PASS](daemon/evidence/rollouts/VROLL-005-1.3.1.md), 62 of 62 sentences.

| | 1.3.0 | 1.3.1 |
| --- | ---: | ---: |
| Bad versions that took over in (f) to (j) | 25 of 25 | **0 of 25** |
| GETs that failed in (f) to (j) | 4,420 | **0** |
| The old version of an app with a volume came back by itself | 0 of 6 | **6 of 6** |

VROLL-002 on the same program: [PASS](daemon/evidence/VROLL-002-1.3.1.md), 49 of 49. **In both, the judge's own control missed wrong numbers,**
2 and 1, while the negative control of the record held. The notes say which sentences that touches and what else was not observed.

## For the next version of these checks

Nothing was changed for the runs above. The notes of [VROLL-005](daemon/evidence/rollouts/VROLL-005-1.3.1.md#the-judges-own-control-did-not-hold)
and [VROLL-002](daemon/evidence/VROLL-002-1.3.1.md#the-judges-own-control-did-not-hold) say what each one hides.

- **VROLL-005, `others.py`:** move every status line that says "failed" to after the limit, not only the last.
- **VROLL-005, `judge.py`:** reject a deploy that leaves "failed" again.
- **VROLL-002, `judge.py`:** leave out requests that the ingress took back from the new version before their 3 s were over.
