# VUPD-001: an update started by hand moves every machine while apps and deploys keep working

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b` at `a77d87c70`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 07:45 to 08:07 UTC. Three controllers and two workers as Docker machines.
- Two legs, as `READINGS.md` has it: from 1.2.5 (`5deee38c`) to the product, and from the product to the same code
  calling itself 1.2.7. Both releases of a leg carry the check's own signing key.

| Sentence | Result | 1.2.5 to 1.2.6 | 1.2.6 to 1.2.7 |
|---|---|---|---|
| Every request to the route is answered 200 during the update | PASS | 3467 of 3467, slowest 7.3 ms | 3483 of 3483, slowest 6.7 ms |
| Every request to a pod address is answered 200 | PASS | 3468 of 3468, slowest 10.6 ms | 3483 of 3483, slowest 6.2 ms |
| Every deploy returns success within 10 s and its pods become Ready | PASS | 35 of 35, slowest call 16 ms, Ready 12.6 s | 35 of 35, 15 ms, 11.6 s |
| All 5 machines report the new version within 10 minutes | PASS | 142 s | 142 s |
| No two controllers restart at the same time | PASS | no overlap | no overlap |
| The leader of the start is the last controller to move | PASS | m2, m3, m1 (led) | m2, m3, m1 (led) |
| Each machine starts only after the one before is active | PASS | 5 of 5 | 5 of 5 |
| The 4 pods keep their container ID and start time | PASS | 4 of 4 | 4 of 4 |
| `update.started`, one `update.machine_updated` for each machine, `update.finished`, in order | PASS | 7 events | 7 events |
| Status then shows the new version everywhere, `idle`, no target | PASS | 5 of 5 | 5 of 5 |
| A daemon of the old version is refused as a peer | PASS | `incompatible_api` | `incompatible_api` |
| A second `start` changes nothing and says the cluster is up to date | PASS | nothing changed | nothing changed |
| `nca update status` prints the same state as the SDK | PASS | no difference | no difference |
| Control: without the one-at-a-time wait, two controllers restart together | PASS (it failed as it should) | m2 and m3 overlap 0.14 s | 0.10 s |

- Control build: the product of the leg with `docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch`. It failed
  no request and no deploy; the timeline check is the one of the row's two controls that shows the difference.
- As in 1.2.4 (`docs/testing/1.2.4/daemon/helpers/VUPD-001/EXPECTED.md`): the row gives no time for a pod to become
  Ready, so the check allows 60 s, and the deploys take turns over five apps.
- Timed sentences and the `date` fault of Ubuntu 26.04 (`%s.%3N` can be up to 0.9 s late): none rests on it. This check
  takes times from Python and `%s.%N`, and no margin here is as small as 0.9 s.
- Attempts: 1 of 2.
- Files: `assets/VUPD-001/`, the analysis of the four runs and the digests of the binaries.

## Run it again

```bash
scripts/aws/check run VUPD-001 --ref <branch>
```
