# VUPD-009: PASS

On 2026-12-31 every sentence and the control were observed, in the first judged round and again in the second, which ran on
the program meant for the release. A cluster on the published 1.3.1 and one on the published 1.2.12 found 1.3.2 at their own daily check and
moved all five machines to it. No request, deploy or data was lost and no pod restarted. On that way a lost controller still makes a
cluster with an older leader wait, and what `docs/api/v3.md` says to do then worked.

[Outputs of the second round](assets/VUPD-009/round-2.txt.gz) ·
[Outputs of the first round](assets/VUPD-009/round-1.txt.gz) ·
[Commands](../../helpers/VUPD-008/README.md) ·
[Attempts](../../../ATTEMPTS.md)

## What ran

The published 1.3.1 (SHA-256 `d02255cb…`) and 1.2.12 (`fec46243…`), their signatures checked, and 1.3.2 from `release/1.3.2` at
fb1c9b348 (daemon tree `72e874377b91`, SHA-256 `9ed4fd1ca67b316948bf6f2859b2ca32bf5c2047150e5a3df0876364c3bec196`), signed with the list of `scripts/release/updates_from.json`. In all of them only
the release key was replaced by the run's own. Each cluster ran on a GitHub runner of its own and cost nothing.

## What was seen

| Cluster | Observed | Run |
| --- | --- | --- |
| (1) From 1.2.12 | 53 of 53 sentences. The update began 1.2 s after the time of the daily check and took 178.4 s, of which 150 s are two downloads that the test held back. 15,289 of 15,289 requests were answered and none failed, the slowest after 24.4 ms. 51 of 51 deploys were ready, the slowest after 13.1 s | [53040199453](https://github.com/nabedra/container-apps/actions/runs/53040199453) |
| (2) From 1.3.1 | 53 of 53 sentences. It began 0.2 s after that time and took 174.7 s, with the same 150 s. 15,019 of 15,019 requests were answered and none failed, the slowest after 18.3 ms. 50 of 50 deploys were ready, the slowest after 12.1 s. A limit on what pods reserve and an app without maximums were accepted by updated and older controllers | [53040201433](https://github.com/nabedra/container-apps/actions/runs/53040201433) |
| (3) From 1.2.12, the leader lost when one controller has moved | Removed, and a controller with 1.2.12 joined and got a snapshot from a leader on 1.3.2. Over 66 s after the join, 79 s after the loss. No majority for 3.5 s at the loss. 3,744 of 3,744 requests, 38 of 38 deploys | [53040204040](https://github.com/nabedra/container-apps/actions/runs/53040204040) |
| (4) From 1.3.1, controller 2 lost before the update | Removed and replaced, it still waited after 10 minutes. Then 1.3.2 was installed by hand on the leader, as the page says. It still led afterwards, so that was all. Over 30 s later, with three voters, the same 115 tables and no container restarted | [53040206063](https://github.com/nabedra/container-apps/actions/runs/53040206063) |
| Control | (a) 1.3.2 signed for updates from 1.3.0 only was refused at the daily check. (b) The build that removes containers and counts 30 s twice was reported for failed requests, other containers and too much usage | [53040208148](https://github.com/nabedra/container-apps/actions/runs/53040208148) |

The page also says what to do if another older controller leads after the first one was updated by hand. That did not come up.

The first round, on ed1da9183, took 176.0 s from 1.2.12 and 178.2 s from 1.3.1. All 15,093 and 15,217 requests were answered, and 51 of 51
deploys in each.
