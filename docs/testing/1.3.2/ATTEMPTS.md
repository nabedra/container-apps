# Attempts

At most two judged attempts, and here a third that the owner allowed. An attempt is one run of every case at one commit. Tries that judge nothing do not count, and are
listed too.

| Record | Used | What happened |
| --- | --- | --- |
| VUPD-008 | 3 of 3 | First, on commit ed1da9183: FAIL in one sentence of (7), in `kills`. Second, on fb1c9b348: FAIL in (3) and (4), in `change`. Third, on 5d19a70d0: FAIL in (5), in `leader` |
| VUPD-009 | 3 of 3 | First, on commit ed1da9183: every sentence and the control observed. Second, on fb1c9b348, and third, on 5d19a70d0: the same |

The first two were one round of 20 GitHub runs each, side by side, on 2026-12-31. The third had 24, on 2027-01-01. Each was run whole, also for
VUPD-009, which had nothing left to repair.

**What failed in the first.** In `kills` the update stops 308 s after the loss, and the worker votes after 369 s. In the 61 s between,
`GET /v3/cluster/status` named no machine and said only `waiting for sustained loss or recovery`. So 534 of 1,032 answers had the
sentence, and (7) asks for 19 of 20. The other 22 sentences of `kills` and all those of the other cases were observed.

**What failed in the second.** In `change` the leader gave controller 3 its turn while machine 6 was being added, which is the product's.
And no controller heard a majority for 4.9 s after the update had ended, which is probably the runner's. The first round passed `change`
without testing this, because controller 3 had moved before the copy to machine 6 began. `change` was not started again. The times are in
[the note](daemon/evidence/lost_controllers/VUPD-008.md).

**What failed in the third.** In `leader` one deploy of 70, sent 103.6 s after the loss, was not ready when the load replaced it 25 s later. (5) allows
60 s and makes an exception only up to 90 s after a loss. All five runs of `change` hit the moment and passed. No run was void or repeated.

**Between the first two.** Commit fb1c9b348 differs from ed1da9183 in `daemon/src/api/admin/update.rs`, `daemon/src/state/update.rs` (that
sentence), `daemon/src/install.rs` (the purge below) and `docs/api/v3.md`. The records and the check are the same.

**Starts that judged nothing**, as no sentence had begun:

- The first start of `daily` in the first round, [53033597742](https://github.com/nabedra/container-apps/actions/runs/53033597742). Its set-up makes clusters and purges them until one has its daily
  check soon. On ed1da9183 `nca uninstall --purge` left `/etc/nca` where `/var/lib/nca` is a mount point, which 1.3.1 does not. That was a
  fault of the product, seen again in [53035825597](https://github.com/nabedra/container-apps/actions/runs/53035825597) and repaired in fb1c9b348. In the first round `daily` then ran with a set-up that
  deletes the folder itself, in the second with the strict one.
- 20 runs at 20:25 UTC. The workflow refused their names before it built anything.

## The third round, and its rules

The owner allowed one more round, the third and last, on 5d19a70d0. It differs from fb1c9b348 only in `daemon/src/update/cluster.rs`: a
new leader gives no controller a turn until all known controllers and standbys have answered it, or for at most 5 s. Both records run
whole with their controls, and their sentences are as they were. These rules were written on 2027-01-01, before any run of the round.

1. `change` runs five times side by side, and every one counts. A run is a test of the repair only if the leader was restarted while the
   copy to machine 6 was under way **and** an older controller was still waiting for its turn at that moment. Each run prints `MOMENT HIT`
   or `MOMENT MISSED`. At least three of the five must hit it. Every run must pass, whether it hit it or not.
2. In every run `probe.py` writes and syncs a few bytes on the runner's disk about four times a second, outside the containers, and
   keeps the times. It only measures.
3. A gap in (4) is the runner's only if the probe shows a sync with 1 s or more inside that same gap (`RUNNER PROVEN`). Such a run is
   void, not passed: it is named with its numbers and run again once. Without that proof the gap is a FAIL. Nothing else makes a run
   void, and a run that fails in another sentence too is a FAIL.

There is no fourth round, and no repair in between. To hit the moment, `change` now puts the program on machine 6 and makes its token
before the removal, so that it joins at once after it. The commands of the record are the same.

## Why VUPD-008 was frozen twice

The first freeze is commit 0514405cd. On 2026-12-31, before any judged run and before the tester had read the fix, a review of the
fix changed what 1.3.2 has to do. The first rule was too wide: with a release that silently ends the machines on which it starts, each
lost controller would have been replaced and the next one given its turn, one after another.

- A controller that is lost after it was given its turn stops the update, unless one that can be reached already runs the new version.
  So `moving` now expects the stop and ends with `nca update`, and `moving-one` and `kills` are new.
- The status speaks of a loss only once a machine was unreachable for 60 s, or 150 s where it had its turn. On 1.3.1 a machine counts as
  unreachable 63 to 82 s after it is off. So (7) now starts at 2.5 and 4 minutes and not at 2, and the person acts after 4.5 minutes in
  `moving` and `moving-one`. New in (7): nothing asks to remove a controller that only restarts, or one that was lost a moment ago.

(2) now names the two cases that end with two controllers. Everything else in it is as it was, and VUPD-009 did not change.

## Tries that judged nothing

All on GitHub runners, on 2026-12-31, before the fix could be seen. The old version is the published 1.3.1 or 1.2.12, and the new one is
1.3.1 under the number 1.3.2 (`trial.patch`), so nothing here says anything about 1.3.2.

| What | Runs | What happened |
| --- | --- | --- |
| Baseline, `outside` | [52983603888](https://github.com/nabedra/container-apps/actions/runs/52983603888) | The same losses with no update, on 1.3.1. A worker votes 365 s after the loss, and in a first try 367 s. No majority for 3.1 s when the leader is lost. The bounds of the record come from here. [52979775403](https://github.com/nabedra/container-apps/actions/runs/52979775403) before it ended with a fault of the helper |
| Negative control, `before` and `remove-before` | [52981425803](https://github.com/nabedra/container-apps/actions/runs/52981425803), [52984269043](https://github.com/nabedra/container-apps/actions/runs/52984269043) | The control holds: 10 minutes after the last command the update is still open |
| `leader`, `moving`, `one`, `none` | [52981454378](https://github.com/nabedra/container-apps/actions/runs/52981454378), [52982406085](https://github.com/nabedra/container-apps/actions/runs/52982406085), [52984239526](https://github.com/nabedra/container-apps/actions/runs/52984239526), [52983747696](https://github.com/nabedra/container-apps/actions/runs/52983747696) | 1.3.1 gets stuck, also when the lost controller is the one that moves |
| `remove-before` with the command of a judged run | [52983857076](https://github.com/nabedra/container-apps/actions/runs/52983857076) | 1.3.1 gets stuck. The second build in the run works |
| `two`, `worker` | [52985538075](https://github.com/nabedra/container-apps/actions/runs/52985538075), [52985565629](https://github.com/nabedra/container-apps/actions/runs/52985565629) | All 11 sentences seen: these end on 1.3.1 too. [52983774922](https://github.com/nabedra/container-apps/actions/runs/52983774922), [52983801852](https://github.com/nabedra/container-apps/actions/runs/52983801852) before had faults of the helper |
| `mixed`, from 1.2.12 | [52985593452](https://github.com/nabedra/container-apps/actions/runs/52985593452) | All 12 sentences seen. [52983721433](https://github.com/nabedra/container-apps/actions/runs/52983721433) before had a fault of the helper |
| `before`, `remove-before`, `change` with `EASY` | [52986594384](https://github.com/nabedra/container-apps/actions/runs/52986594384), [52986625553](https://github.com/nabedra/container-apps/actions/runs/52986625553), [52986654621](https://github.com/nabedra/container-apps/actions/runs/52986654621) | The update starts after the replacement, so the whole check runs: 15, 11 and 13 sentences seen. [52981481611](https://github.com/nabedra/container-apps/actions/runs/52981481611) before: on 1.3.1 no change begins during an update, so `change` cannot run |
| `none` with `EASY` | [52986683327](https://github.com/nabedra/container-apps/actions/runs/52986683327) | All seen but the words of (7), which 1.3.1 does not have. The worker votes after 369 s, and the machine that comes back is on the new version 8 s later |
| `daily` | [52984212472](https://github.com/nabedra/container-apps/actions/runs/52984212472) | The daily check starts the update 1 s after its time, and then 1.3.1 gets stuck |
| For the second freeze: `moving`, `moving-one` with `EASY` | [53003396756](https://github.com/nabedra/container-apps/actions/runs/53003396756), [53003423398](https://github.com/nabedra/container-apps/actions/runs/53003423398) | The person acts once 1.3.1 has given the machine up after 10 minutes and stopped the update. All seen but the words of (1) and (7), which 1.3.1 does not have: 14 of 22 and 12 of 18 sentences. After `nca update` it is over in 39 and 31 s |
| For the second freeze: `kills`, plain and with `EASY` | [53003368715](https://github.com/nabedra/container-apps/actions/runs/53003368715), [53009217760](https://github.com/nabedra/container-apps/actions/runs/53009217760) | 1.3.1 stops too, after 10 minutes, and gives no worker a vote while an update is open or stopped. With `EASY` a sixth machine takes the worker's place: only one machine is lost, no other gets a turn for 5 minutes, and after `nca update` the next one is lost in 7 s. All seen but the words of (1) and (7) and the time of the vote |
| For the second freeze: `before` with `EASY` again | [53003449880](https://github.com/nabedra/container-apps/actions/runs/53003449880) | All 16 sentences seen, with the new one of (7) |
| VUPD-009, quick, from 1.3.1 and from 1.2.12 | [52979827989](https://github.com/nabedra/container-apps/actions/runs/52979827989), [52979858112](https://github.com/nabedra/container-apps/actions/runs/52979858112) | All seen but the daily check, which `quick` leaves out |
| VUPD-009, rehearse, from 1.3.1 | [52983147791](https://github.com/nabedra/container-apps/actions/runs/52983147791) | All 53 sentences seen |
| VUPD-009, control-quick, from 1.3.1 | [52983175014](https://github.com/nabedra/container-apps/actions/runs/52983175014) | The control holds |
