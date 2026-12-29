# daemon 1.2.12

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VSTEP-001 | A new version reaches the visitors step by step | use-case | PASS | [4.5, 18.8 and 49.3% of the visitors, each share for 60 s, and 0 of 56,677 requests failed](evidence/rollouts/VSTEP-001.md) |
| VSTEP-002 | A visitor keeps one version | invariant | PASS | [None of 2,000 visitors went back and none of 1,000 users got two versions at the two ingress machines. Without the cookie and the header 1,954 went back](evidence/rollouts/VSTEP-002.md) |
| VSTEP-003 | I try a new version before anybody sees it | use-case | PASS | [0 of 12,000 answers from the new version in 60 s at 0%, 100 of 100 with the link, everybody there and back within 0.01 s of each command, 0 of 48,527 failed. (5) by an agreed reading: by the letter 4 containers had started within 1 s of going back](evidence/rollouts/VSTEP-003.md) |
| VSTEP-004 | A version that breaks during a long rollout goes back | invariant | PASS | [Five broken versions got their last request after 1.2 to 5.9 s, and 11 of 46,826 requests failed, no `GET`. Good ones went on](evidence/rollouts/VSTEP-004.md) |
| VSTEP-005 | A good version survives a rollout of a day | invariant | PASS | [0 of 600 good versions stopped in 24 hours, 300 of 600 by the rule of 1.2.6, every broken one in time](evidence/rollouts/VSTEP-005.md) |
| VSTEP-006 | I move a rollout or go back by hand at any moment | use-case | PASS | [The next step 0.02 s after the command, back at four moments without one wrong answer from 1 s on, and 0 of 151,412 requests failed](evidence/rollouts/VSTEP-006.md) |
| VSTEP-007 | The version before stays whole for as long as it is needed | invariant | PASS | [4 pods again 66.5 s after a machine was killed, never fewer than 4 while one was drained, 8 after 1.9 s, each with its own image and variable, and 0 of 82,422 requests failed. (4) by an agreed reading: a version that failed keeps 1 pod](evidence/rollouts/VSTEP-007.md) |
| VSTEP-008 | A rollout goes on whatever happens around it | liveness | PASS | [0.44 s later with the leader killed in each step, held at 20% for a cut of 90 s and on 2.0 s after it, 0 of 114,692 requests failed apart from 85 sent to a killed machine](evidence/rollouts/VSTEP-008.md) |
| VSTEP-009 | I ship the newest latest with one command | use-case | PENDING | Not run yet |
| VSTEP-010 | The update to 1.2.12 disturbs nothing | invariant | PASS | [0 of 22,536 requests failed around an update of 41.7 s, and an older ingress process gave the new version to nobody. By readings: machines still on 1.2.11 answer 400 and 404 instead of a conflict, and one `POST` failed when the check killed a machine later](evidence/rollouts/VSTEP-010.md) |
