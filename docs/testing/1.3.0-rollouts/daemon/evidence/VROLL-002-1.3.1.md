# VROLL-002 on 1.3.1

**PASS**, 2026-12-31, in one run: 49 PASS, 0 FAIL, 0 NOT OBSERVED ([output](assets/VROLL-002-1.3.1/result.txt)). The negative control that
the record names held, with a patch that had to be extended. **The judge's own control did not hold:** it missed 1 of 37 wrong numbers,
in (5) of the version that never answers. The judge takes wrong numbers there, so **that sentence rests on the packets, read after the
run**. [What that means](#the-judges-own-control-did-not-hold).
[Record](../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv) · [The check](../../../1.2.12-rollouts/daemon/helpers/VROLL-002/EXPECTED.md) ·
[The run on 1.3.0](VROLL-002.md)

- **Program:** `nca 1.3.1`, release build of `5b58884b9`, SHA-256
  `e8c8dbbc8d72310ea0fc08ae17599bddf0f99841ea83da90161f22ff8f155871`, the file of [VROLL-005](rollouts/VROLL-005-1.3.1.md).
  That test commit has the same `daemon/` (tree `d8efbbec9`) and toolchain as `868b8f34d` on `release/1.3.1`. The result is for this
  program only.
- **Check:** the one of the runs before, unchanged. New are only [the start on AWS](../helpers/VROLL-002/aws.sh) and the control's patch.
- **Machine:** one of AWS, `m7i.2xlarge` with 8 CPUs, with three containers as machines. 03:34 to 04:10 UTC, load 1.3 at the start
  ([environment](assets/VROLL-002-1.3.1/environment.txt)).

| | GET failed | POST failed (limit) | From the old version, for 60 s | The message, and on the wire at that moment | The next good version |
| --- | ---: | ---: | ---: | --- | ---: |
| (a) 500 to all | 0 of 8,692 | 0 of 1,738 (10) | 7,199 of 7,199 | 5 of 5, and 6 of 6 | 12.3 s |
| (b) 500 to 30% | 0 of 8,923 | 2 of 1,785 (10) | 7,201 of 7,201 | 7 of 14, and 7 of 14 | 12.3 s |
| (c) closes the connection | 0 of 8,797 | 2 of 1,760 (10) | 7,200 of 7,200 | 5 of 5, and 6 of 6 | 13.3 s |
| (d) exits after 3 s | 0 of 8,950 | 0 of 1,790 (10) | 7,200 of 7,200 | 3 of 147, and 3 of 147 | 12.8 s |
| (e) never answers | 0 of 9,096 | 2 of 1,818 (15) | 7,200 of 7,200 | 5 of 5, and 7 of 7 (the output says 8 of 8, [see below](#the-judges-own-control-did-not-hold)) | 13.3 s |
| (f) 500 after 5 s | 0 of 9,241 | 2 of 1,849 (10) | 7,200 of 7,200 | 11 of 393, and 18 of 400 | 12.8 s |

The message may be up to 0.35 s behind the wire, as the check says. [Each request](assets/VROLL-002-1.3.1/wire.jsonl.gz).

| | Wanted | Seen |
| --- | --- | --- |
| 4. Old containers stopped or restarted | 0 | 0 of 18 |
| 8. Good versions that take over | 20 of 20 | 20 of 20, in 11.0 to 11.9 s |
| 9. The leader killed 0.05 s after (a) is ready | (a) gets nothing 3 s after its first 500 | last request after 0.34 s at both |
| 9. One ingress cut off from the controller, 0.07 s after | the same | last request after 0.68 and 0.66 s |
| 10. A third version during the trial of (a) | old, then third | 2,755 of 2,755, no container of (a) left |

k3s beside it, without a limit: 6,723 of 7,200 requests failed in 60 s ([numbers](assets/VROLL-002-1.3.1/k3s.json)).

## The negative control held, with a new patch

The record asks for "a build whose trial never fails". The old patch no longer makes one, because since 1.3.1 a version that has answered
nothing well does not pass its trial, and the trial fails after 10 minutes.

| Patch | What it does | (a), the build with it |
| --- | --- | --- |
| [Old](../../../1.2.12-rollouts/daemon/helpers/VROLL-002/control.patch), of 1.2.12 | Neither answers nor an exit end a trial | On two candidates of 1.3.1 the bad version stayed on trial, and **the control did not hold**. `4e77565a8`: 0 of 9,100 GETs failed. `c1435fb09`: 0 of 8,761 GETs and 148 of 1,752 POSTs |
| [New](../helpers/VROLL-002/control.patch), SHA-256 of the build `45e6238f392b3c77b4f7abb6f7239f0e771972d8d693e3269c044a2b718208ec` | The same, and a trial without a good answer passes after its ten seconds | **Held** on `868b8f34d`: 6,550 of 8,692 GETs and 1,315 of 1,738 POSTs failed, 945 of 7,199 answers came from the old version. (1), (2) and (3) FAIL ([output](assets/VROLL-002-1.3.1/control-result.txt)) |

The old patch stays where it is, for the versions up to 1.3.0.

## The judge's own control did not hold

[EXPECTED.md](../../../1.2.12-rollouts/daemon/helpers/VROLL-002/EXPECTED.md#the-controls) asks that (5) of every case fails when the message
has other numbers. The frozen result is 36 of 37 ([output](assets/VROLL-002-1.3.1/others.txt)). The one that it missed:

```text
(e) all twice, 10 of 10: PASS
```

The message was "5 of 5", and by then 7 requests had broken on the wire. So the run on AWS ended with exit 1.

**Why it missed it.** When the trial of (e) failed, the ingress took the 34 GETs that were still open back from the bad version and sent them to
the old pods, 0.195 to 0.202 s before the message. The judge takes the visitor's answer as the end of a request, and counted those 34 as
broken before their 3 s were over. So it took every pair from 5 of 5 to 41 of 41. In the runs on 1.2.12 and 1.3.0 it took 4 pairs.

**Why it is so since 1.3.1.** `aa2cc65d6` gave `silence()` in `daemon/src/ingress/trial.rs` one more branch: when a trial fails, a `GET` that is
still open goes to an old pod at once and is not counted. In 1.3.0 only rollouts with steps did that, and any other `GET` waited for its own
3 s. The commit came before #1115. This is read from the code and the packets. No experiment has shown it.

**What (5) of (e) rests on: the packets, read after the run.** Seven requests had been open for their full 3 s when the message came
([each request](assets/VROLL-002-1.3.1/open-requests.txt), [script](assets/VROLL-002-1.3.1/open-requests.py)):

| | Their 3 s were over, before the message |
| --- | --- |
| m1 | 0.527, 0.367, 0.203 s |
| m2 | 0.537, 0.357, 0.196, 0.032 s |

Between 0.203 and 0.196 s before the message that was 3 at m1 and 2 at m2, so "5 of 5" was true then. 0.35 s are allowed. The eighth
request in the output, 82439, is none: the ingress took it back after 2.83 s.

**The same judge, by the packets:** when a request ends no earlier than after its 3 s, (5) is PASS in all six cases and all 37 wrong numbers
are FAIL. It still counts 82439, so it takes 4 pairs for (e), and 3 without it ([script](assets/VROLL-002-1.3.1/by-hand.py),
[output](assets/VROLL-002-1.3.1/by-hand.txt)). Both scripts need raw files that are not in the repository.

**Why the verdict is PASS all the same.** The texts pull both ways:

- [AGENTS.md](../../../../../AGENTS.md): "PASS means every sentence of the pass criteria was observed, the negative control included."
- [EXPECTED.md of 1.2.6](../../../1.2.6-rollouts/daemon/helpers/VROLL-002/EXPECTED.md): "The record passes when every line says PASS and the control says
  "held"." The control there is the build.
- [EXPECTED.md of 1.2.12](../../../1.2.12-rollouts/daemon/helpers/VROLL-002/EXPECTED.md#the-controls) lists the judge's control under "The controls",
  beside the build. `judge.py OUT others` ends with exit 1 when a wrong number is not seen, and so did the run.

It is PASS because the record names one negative control, "a build whose trial never fails", and that one held. Who counts the judge's
control as part of it has to read this as PARTIAL_PASS, with the numbers in (5) of (e) open. The owner decides. The check was not changed.

## Not observed

- **#1116**, that a machine refuses a view with older pods or endpoints. (9) kills the leader and cuts an ingress machine off, but no
  controller was made to lag on purpose, so this PASS does not prove it.
- Real machines and a real network, and how often 1.3.1 stops a good version.

## Again

```bash
scripts/aws/check run VROLL-002      # as here, 38 minutes and $0.26
docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh NCA OUT product      # or on one quiet computer
docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh CONTROL OUT2 control
```
