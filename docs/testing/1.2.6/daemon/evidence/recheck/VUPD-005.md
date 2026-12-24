# VUPD-005: a daemon killed in the middle of an update comes back whole

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b` at `a77d87c70`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 07:45 to 08:38 UTC. Three controllers and one worker as Docker machines, the
  source at 2 MB/s.
- Two legs, as `READINGS.md` has it: 1.2.5 to 1.2.6, and 1.2.6 to the same code calling itself 1.2.7.

| Scenario: what was killed | 1.2.5 to 1.2.6 | 1.2.6 to 1.2.7 |
|---|---|---|
| (a) the daemon, during the download | came back with A | came back with A |
| (b) the daemon, after the download and before the swap | B | A |
| (c) the daemon, between the swap and the restart | B | B |
| (d) the daemon, 0.22 and 0.24 s after the new version started | B | B |
| (e) the whole machine, during the download, started again after 30 s | A | A |
| (f) the leader's daemon, while another controller was downloading | A | A |

In all 12 runs:

| Sentence | Result | Numbers |
|---|---|---|
| The installed binary is A or B exactly, never a partial file, and `nca version` runs | PASS | 12 of 12; no other digest in any sample |
| The machine is active again within 2 minutes | PASS | at most 31.1 s and 31.4 s after the kill, both in (e) |
| No call after the kill; all 4 machines report B within 10 minutes of the start | PASS | 111 to 148 s, and 110 to 146 s |
| Status ends `idle` with no target | PASS | 12 of 12 |
| One `update.started`, one `update.finished`, one `update.machine_updated` for each machine | PASS | 12 of 12 |
| The app with 2 pods answers a request every 100 ms with no failure | PASS | 0 failed of 8,801 in each leg |
| Control: a build that writes the new binary in place leaves a file that is neither A nor B, and the check reports it | PASS (it failed as it should) | killed in (a): 8,126,464 of 40,739,824 bytes, and 8,060,928 of 40,739,952; `nca version` fails too |

- (b) and (c) are reached with the pause points of the fault-injection build, as the row says.
- In (f) the killed leader led again after its restart, in both legs, as on 1.2.5 (`docs/testing/1.2.5/READINGS.md`):
  the update was neither lost nor repeated, but a takeover by another controller was not observed. The pass criteria do
  not ask for one.
- Control build: the release of the leg with `docs/testing/1.2.4/daemon/helpers/VUPD-005/final/inplace.patch`.
- Timed sentences and the `date` fault of Ubuntu 26.04 (`%s.%3N` up to 0.9 s late): this run stamped the start, the
  kill and the restart of the machine with it. It can change no verdict: 31.4 s against 120, 148 s against 600. The
  30 s for which (e) leaves the machine stopped read 30.1 s in both legs; the source's clock and the journal have the
  daemon starting 31.0 and 30.9 s after the download broke. Later runs take these stamps from bash.
- Attempts: 1 of 2.
- Files: `assets/VUPD-005/`, the check's verdict lines and, for each leg, every run's result and what was killed.

## Run it again

```bash
scripts/aws/check run VUPD-005 --ref <branch>
```
