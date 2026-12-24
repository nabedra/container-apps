# VTLS-002: A certificate is renewed for ever and no visitor notices

**PASS**, 2026-12-24. All six sentences held and the control failed sentence 1. One attempt of two.

| | |
|---|---|
| Product | `71880554a`, `nca 1.2.6`. Run from `check/VTLS-002` at `1348c002e`, where `daemon/src`, `daemon/Cargo.*` and `sdk/python/src` are equal to it. SHA-256 `6e72e3367928b66c347371e2fbfe8186261708112785ab752fe1521a3446c801` |
| Control | The same with [control.patch](../../helpers/VTLS-002/control.patch): a certificate that is there is never renewed. SHA-256 `27a3d00a7e9b167145bdbbf3ed8b4b685542778d585d72e1a7a6e4adb8521553` |
| Machine | AWS m7i.2xlarge (8 CPUs, 30 GB). 3 machine containers, all controllers and ingress. 07:29 to 07:56 UTC |
| Authority | Pebble, one profile of 360 s (control: 120 s), with a recording proxy in front |
| Expectations | [EXPECTED.md](../../helpers/VTLS-002/EXPECTED.md), committed before the run |
| Run again | `scripts/aws/check run VTLS-002 --ref check/VTLS-002` |
| Output | [judged.txt](assets/VTLS-002/judged.txt), [control-judged.txt](assets/VTLS-002/control-judged.txt), [numbers.txt](assets/VTLS-002/numbers.txt) (from [numbers.py](../../helpers/VTLS-002/numbers.py)), [actions.jsonl](assets/VTLS-002/actions.jsonl), [authority.jsonl](assets/VTLS-002/authority.jsonl) |

## Sentence by sentence

| # | Observed |
|---|---|
| 1 | Each of the two domains was replaced 6 times. Each successor was first shown 99 to 172 s before the old certificate ended |
| 2 | 0 of 40356 handshakes failed or showed an expired certificate, from when all machines served both domains, at 5 a second for each machine and domain. Excused: 2274 failures on `m3` while it was off for 228 s, the last ended 0.41 s before `nca` was active again |
| 3 | The leader `m1` was killed with `kill -9` 0.37 s after the order for `a.nca.test`, while its finalize was held back and never reached the authority. `m2` finalized it 5.4 s after the order; it was served 122 s before the old end |
| 4 | `m3` was off for a whole renewal of both domains. It showed the newest certificate 0.2 s after its `nca` was active |
| 5 | With ARI, 8 renewals: each named the right certificate in `replaces` and started at 62 to 72% of the life, in the window given. A 9th order request was one of them sent again after the authority refused its nonce. Without ARI, 4 renewals: each started at 52% of the life, 48% left |
| 6 | No key in 12 files (344901 bytes of journals, events and API answers), looked for by shape and by the bytes of the 2 keys the ingress had stored |
| Control | 0 replacements, and 1008 of 4500 handshakes showed an expired certificate. Sentence 1 failed, as it has to |

Before all machines served, 123 handshakes were refused with `access_denied`: there was no certificate yet.

## A reading settled after a trial

A trial came first: the same product on the same kind of machine, `m3` switched off and on three times, nothing judged ([trial.txt](assets/VTLS-002/trial.txt), script in commit `f463a1c44`). Each time 4 connections, begun 3.1 to 3.3 s before the machine was started, were given up by the client 0.04 to 0.26 s after `nca` was active. None was refused after that, and all 124 begun later succeeded. The client waits 4 s for each, so a machine that is back within a second leaves some of the off time still waiting.

[READINGS.md](../../../READINGS.md), row VTLS-002 (2), (4), settled it then: such a connection belongs to the off time. It was settled after the trial had been seen and before this run.

This run had **no** such connection, so its verdict is the same under the stricter reading (every connection that ends after `nca` is active counts).

The [stand-in](../../helpers/VTLS-002/standin/selftest.sh) shows that the judge still fails sentence 2 when the returned machine refuses, stays silent or serves a wrong certificate on connections begun after its daemon is back, and when it refuses, drops or never answers the handshake of one begun before.

## Attempts

This run is the first and only attempt. Not counted, because they judged nothing: two smoke runs while the check was written (one on the release before 1.2.6, one on `29edcf03`) and the trial.
