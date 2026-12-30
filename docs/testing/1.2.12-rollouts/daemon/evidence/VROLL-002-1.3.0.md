# VROLL-002 on 1.3.0

**PASS**, 2026-12-30, in the second of two runs: 49 PASS, 0 FAIL, 0 NOT OBSERVED ([output](assets/VROLL-002-1.3.0/result.txt)).
Sentence (8), which failed [on 1.2.12](VROLL-002.md), passes: 20 of 20 good versions took over. The first run had no FAIL either, but
the check had not recorded long enough to judge one number ([below](#the-first-run-one-number-not-observed)).
[Record](../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv) · [The check](../helpers/VROLL-002/EXPECTED.md) ·
[A later run on 1.3.0](../../../1.3.0-rollouts/daemon/evidence/VROLL-002.md)

- **Program:** `nca 1.3.0`, release build of `1c67938a9` on `release/1.3.0`, SHA-256
  `c56bd9cc5127a9a09b021d6c64a621b38b0bfc9d80ab7e961b3ba158624b448e`, the same file in both runs.
- **Check:** frozen as `064cb9cf3` before the second run. Since the run on 1.2.12 it prints FAIL for a stopped good version, and it
  records packets for 6 s after the verdict instead of 3.5 s. The judge's limits are the same.
- **Machine:** the same laptop, with three containers as machines. 04:35 to 05:09 UTC, load 1.1 at the start and at most 2.1. No
  compiler ran. One idle container of other work stayed up ([environment](assets/VROLL-002-1.3.0/environment.txt)).
- **Control:** not built again. What the control tests in the check is unchanged, and it failed on 1.2.12 the same night, as it has
  to ([output](assets/VROLL-002/control.txt)).

## (8): the rule that was corrected

20 of 20 took over in both runs, each in 11.0 to 12.5 s. **This alone says little:** the rule of 1.2.12 passes about 93 of 100 such
runs, and it would have let these 40 versions pass too. So the answers of the run on 1.2.12 went through `trial.rs` and `rule.rs` of
both programs, as they are in git. Only the clock and the types around them are stand-ins.

| Answers recorded on 1.2.12 | Rule of 1.2.12 | Rule of `1c67938a9` |
| --- | --- | --- |
| Good version fl5, machine 1 | **stopped** at 68 of 486, with 83 of 1,022 before | **passes** |
| Good version fl5, machine 2 | passes | passes |
| Good versions fl2, fl3, fl4, both machines | pass | pass |
| (a) 500 to all, both machines | stopped at 3 of 3 | the same |
| (b) 500 to 30%, machine 1 | stopped at 4 of 12 | the same |
| (b) 500 to 30%, machine 2 | not stopped, 3 of 12 | the same |
| (c) closes the connection, both machines | stopped at 3 of 3 | the same |
| (f) 500 after 5 s, both machines | stopped at 9 of 200 | the same |

The middle column is also what the program itself logged on 1.2.12. The new rule stops these bad versions no later. 3,600 to
3,700 requests in a row were good before each of them, and there the two rules hardly differ.
[Script](assets/VROLL-002-1.3.0/replay.sh), [program](assets/VROLL-002-1.3.0/replay.rs),
[answers](assets/VROLL-002-1.3.0/replay-input.txt.gz), [output](assets/VROLL-002-1.3.0/replay.txt).

## (5): how many of how many requests broke

| | The message | On the wire at that moment | |
| --- | --- | --- | --- |
| (a) 500 to all | 5 of 5 | 6 of 6 | PASS |
| (b) 500 to 30% | 6 of 13 | 6 of 14 | PASS |
| (c) closes the connection | 5 of 5 | 6 of 6 | PASS |
| (d) exits after 3 s | 4 of 146 | 4 of 146 | PASS |
| (e) never answers | 6 of 6 | 8 of 8, four in the last 0.35 s | PASS |
| (f) 500 after 5 s | 11 of 393 | 18 of 400, all in the last 0.35 s | PASS |

[Each request](assets/VROLL-002-1.3.0/wire.jsonl.gz), [messages and times](assets/VROLL-002-1.3.0/said.json). The same run judged with
37 wrong numbers: all FAIL ([output](assets/VROLL-002-1.3.0/others.txt)).

## The rest

| | GET failed | POST failed (limit) | From the old version, for 60 s | The next good version |
| --- | ---: | ---: | ---: | ---: |
| (a) | 0 of 8,778 | 2 of 1,756 (10) | 7,200 of 7,200 | 12.9 s |
| (b) | 0 of 8,929 | 1 of 1,786 (10) | 7,200 of 7,200 | 12.4 s |
| (c) | 0 of 8,786 | 2 of 1,757 (10) | 7,200 of 7,200 | 13.0 s |
| (d) | 0 of 8,930 | 0 of 1,785 (10) | 7,200 of 7,200 | 12.5 s |
| (e) | 0 of 9,075 | 7 of 1,815 (15) | 7,200 of 7,200 | 13.0 s |
| (f) | 0 of 9,282 | 2 of 1,856 (10) | 7,200 of 7,200 | 13.0 s |

No old container stopped or restarted, and each bad version stayed declared.

| | Wanted | Seen |
| --- | --- | --- |
| 9. The leader killed 0.09 s after (a) is ready | (a) gets nothing 3 s after its first 500 | last request after 0.34 and 0.33 s |
| 9. One ingress cut off from the controller, 0.08 s after | the same | last request after 0.34 and 0.50 s |
| 10. A third version during the trial of (a) | old, then third | 2,734 of 2,734, no container of (a) left |

k3s beside it, without a limit: 6,648 of 7,200 requests failed in 60 s, 5,525 of them GET
([numbers](assets/VROLL-002-1.3.0/k3s.json)). The same image as on 1.2.12.

## The first run: one number not observed

03:48 to 04:21 UTC, the same program, load 2.0 at the start. 48 PASS, 0 FAIL, 1 NOT OBSERVED
([output](assets/VROLL-002-1.3.0/first-run/result.txt)): (5) for (e), where the message said 6 of 6.

- **Cause:** a request without an answer is over 3 s after it was sent, so the check needs the packets until then. One request left
  machine 1 0.198 s before the message. The last packet recorded there came 2.64 s after the message, 0.16 s too early.
- **Correction:** the recording goes on for 6 s, in a commit of its own before the second run. The packets now end 5.2 to 6.3 s
  after the message, on all three machines and in all six cases. The recording runs beside the case, whose steps did not move: the
  next version is deployed 73 to 75 s after the message in both runs ([times](assets/VROLL-002-1.3.0/ends.txt)).
- **A side note, not a verdict:** with that request added by hand to a copy of the rows, the unchanged judge says PASS for (e) in
  the first run too ([output](assets/VROLL-002-1.3.0/first-run/by-hand.txt)).

## Seen in an uncounted try: the version that never answers took over

Before the second run (e) was tried five times alone, with only 11 to 15 s between the start of the old version and the deploy, where
the record has a full minute. Four times it was stopped at 5 of 5 or 6 of 6. **In the fifth try it took over.**

- **What happened:** (e) was ready after 0.8 s, and the old pods were stopped after 13.9 s. Neither ingress machine ended the trial.
  Until the next good version, 1,988 of 4,246 GET and 397 of 849 POST failed.
- **Cause:** the record counts silence as broken only "although the old version answered everything within 1 second". 21 s before the
  deploy, each ingress machine failed once to connect to an old pod that had just started ("no connection within 1 s"), and 41
  requests took 1.0 s. `Past::ended` in `trial.rs` notes such a failure as slow, and then no silence counts for 60 s.
- **What it means:** it is as the record specifies, so not a FAIL of VROLL-002. The code is the same in 1.2.12. But one failed
  connection to an old pod turns off the protection against a silent version for a minute. How often that happens was not measured.
  [Times and counts](assets/VROLL-002-1.3.0/try-5.json).

## Not observed

- How often 1.3.0 still stops a good version. 40 deploys and one replayed case cannot show a rate.
- Real machines and a real network: the three machines share one kernel, one disk and one clock.
- (5) in the deploys of (9) and (10). The record asks for it in (a) to (f).

**Attempts:** 2 of 2 on 1.3.0. Uncounted: a short try of (a), (d) and the cut before the first run, and the five tries of (e).

## Again

```bash
docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh NCA "$(mktemp -d)/run" product
docs/testing/1.2.12-rollouts/daemon/evidence/assets/VROLL-002-1.3.0/replay.sh
```

The first needs Docker, a quiet computer and 35 minutes. The second needs Rust and a minute.
