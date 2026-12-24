# VUPD-004: a machine whose new version does not start goes back to the old one

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b` at `a77d87c70`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 07:45 to 08:53 UTC. Three controllers and two workers as Docker machines;
  each scenario and the control on a fresh cluster.
- Two legs, as `READINGS.md` has it: 1.2.5 to 1.2.6, and 1.2.6 to the same code calling itself 1.2.7.
- "Every deploy succeeds within 10 s": the call returns success within 10 s, the reading recorded in 1.2.4
  (`docs/testing/1.2.4/daemon/helpers/VUPD-004/EXPECTED.md`); whether the pods became Ready is reported.

| Sentence | Result | 1.2.5 to 1.2.6 | 1.2.6 to 1.2.7 |
|---|---|---|---|
| No request fails, to the route or to a pod address | PASS | 0 in 5 runs | 0 in 5 runs |
| Every deploy succeeds within 10 s | PASS | every call, 24 ms at most | every call, 24 ms at most |
| (1) exits at start: back on the old version and active within 4 minutes | PASS | 6.6 s | 7.7 s |
| (1) the other 4 never change their binary; status `stopped`, names the machine and that the new version did not start; both events | PASS | yes | yes |
| (2) hangs before joining: the same | PASS | 122.5 s | 123.8 s |
| (3) download cut off on the second controller: the first stays new, the second old, both active, status names the second and the failed download | PASS | yes | yes |
| (3) deploys succeed with both versions for 5 minutes | PASS | 62 of 62 and Ready, 312 s | 62 of 62 and Ready, 313 s |
| (3) with the rule removed, `start` finishes on all 5 | PASS | 5 of 5 | 5 of 5 |
| (4) read-only binary directory on a worker: the reason names the file, the update stops, the old version runs | PASS | `/usr/local/bin/.nca.new` | the same |
| Control: without the guard the machine of (1) is still not active 4 minutes after the start | PASS (it failed as it should) | unreachable at 250 s | unreachable at 250 s |

- Pods not Ready, reported: in (2) 12 of the 61 deploys of each leg, and 11 and 12 in the control, were replaced by the
  next deploy of the same app before their pods were Ready. These are the runs in which a machine stays away for
  minutes. In (1), (3) and (4) every deploy's pods became Ready.
- Control build: the release of the leg with `docs/testing/1.2.4/daemon/helpers/VUPD-004/noguard.patch`.
- Timed sentences and the `date` fault of Ubuntu 26.04 (`%s.%3N` up to 0.9 s late): this run stamped the start with it.
  It can change no verdict: 123.8 s against 240, 312 s against 300, 250 s against 240, where the cluster also reports
  the machine 242 and 246 s behind. Later runs take these stamps from bash.
- Attempts: 1 of 2.
- Files: the analysis of every scenario and control, [1.2.5 to 1.2.6](assets/VUPD-004/from125-analysis.tar.xz) and
  [1.2.6 to 1.2.7](assets/VUPD-004/to127-analysis.tar.xz).

## Run it again

```bash
scripts/aws/check run VUPD-004 --ref <branch>
```
