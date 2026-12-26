# VRLT-003 · Replicated apps spread within verified zones

**BLOCKED** · 2026-12-26 · Two attempts used.

The AWS runner supplied one m7i.xlarge spot host for a seven-machine Docker fixture, including a controller and workers. A local IMDSv2 and EC2 Query fixture provides the three subnet zones and the outbound connectivity response. The test binary uses the integration-faults feature and a fixture image pin. A second build changes only the test release's version for the signed update. Each attempt prepared Docker infrastructure but stopped before cluster enrolment.

| Attempt | Check commit | Observation |
| --- | --- | --- |
| 1 | `dbeb159b2` | The old fleet helper called `nca install`, a subcommand that 1.2.9 no longer accepts. The runner stopped after 150 seconds. [Environment and error](assets/VRLT-003/attempt-1.txt) |
| 2 | `701989198` | The corrected machine preparation completed. The local registry returned HTTP 404 for the specific immutable manifest expected by the fixture build. The runner stopped after 94 seconds. [Environment and error](assets/VRLT-003/attempt-2.txt) |

The first attempt was updated to use the current `nca setup` and `nca join` entry points, with the fixture metadata URL and EC2 endpoint set before installation. The second stopped at the registry image preflight and produced no placement observations. Neither attempt showed the requested 1/1/1, 2/2/2, 1/1/1 distributions, the empty-zone shortage request, the worker ceiling, ready-before-retire during drain or update, or the coverage status distinctions. Neither negative control ran. There is no product verdict on these behaviours yet.

The next check needs a fixture image whose digest is established from the manifest actually served by the registry, and a binary built with that digest. The attempt budget is exhausted and the check was not run again.

## Rerun

After fixing the fixture image pin and obtaining a new attempt budget, run the record on the independent branch with the existing AWS runner.

```bash
scripts/aws/check run VRLT-003 --ref work/129-qa003
```
