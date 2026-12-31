# Attempts

At most two judged attempts. An attempt is one run of every case at one commit. Tries that judge nothing do not count, and are
listed too.

| Record | Used | What happened |
| --- | --- | --- |
| VUPD-008 | 0 of 2 | |
| VUPD-009 | 0 of 2 | |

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
| VUPD-009, quick, from 1.3.1 and from 1.2.12 | [52979827989](https://github.com/nabedra/container-apps/actions/runs/52979827989), [52979858112](https://github.com/nabedra/container-apps/actions/runs/52979858112) | All seen but the daily check, which `quick` leaves out |
| VUPD-009, rehearse, from 1.3.1 | [52983147791](https://github.com/nabedra/container-apps/actions/runs/52983147791) | All 53 sentences seen |
| VUPD-009, control-quick, from 1.3.1 | [52983175014](https://github.com/nabedra/container-apps/actions/runs/52983175014) | The control holds |
