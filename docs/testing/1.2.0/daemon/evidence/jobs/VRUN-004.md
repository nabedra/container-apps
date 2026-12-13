# VRUN-004 designated responder coverage

On three voting Docker controllers with candidate SHA-256 `477451bd883872c998b0c7794bba20bf9d06ebec4f54340a5ca6451bf25cc679`, an admin batch registered the designated responder, an ordinary observer and a persistent app. The responder and observer independently ran for the same committed create event. The local provider retained the disk through detachment and completed deletion.

A storage declaration alone, a batch with only an observer and a batch with one missing volume action each returned `409`. A webhook claiming `volume.attach` collided with a job claiming `volume.*` and returned `409`. Concurrent `capacity.needed` claims through m1 and m4 produced one `200` and one `409`. All voters observed only the winning claim and no run. Infrastructure declarations with `requires`, `connects_to` or a non-actionable subscription returned `400`.

With an outstanding create, a live attached volume and a retained volume, every sole-responder pause and removal returned `409`. A snapshot on each voter compared the fixture's declarations, identities, pause state, volumes, requests, runs, allocations and events around each rejection. Each comparison found zero changed tables. Replacing the job's wildcard with the same five explicit subscriptions committed while the volume stayed live. The first run completed the assertions. Cleanup initially received `409` while the observer processed the final delete notice, and removing the observer after it finished succeeded.

The registration suite passed again with clean teardown on SHA-256 `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3`. On the same build, a designated external webhook delivered signed create, detach and delete events to an HTTPS receiver on the local Docker bridge. The receiver verified each event ID and operation request ID using its signing secret. The outgoing requests contained no Authorization header. An independently issued infrastructure API key authenticated each completion, and the final volume inventory returned 404 for the removed ID.

The registration and signed-delivery checks leave the full role and protected-input matrix, metadata and pod environment checks, exit/timeout/crash revocation timelines and the credential-canary scanner control open.

- [Three-controller coverage helper](../../helpers/jobs/VRUN-004/coverage.py)
- [Registration and lifecycle trace](assets/VRUN-004/coverage.jsonl)
- [Corrected candidate registration trace](assets/VRUN-004/coverage-candidate.jsonl)
- [Signed HTTPS fixture and authenticated callback helper](../../helpers/jobs/VRUN-004/signed-responder.py)
- [Signed delivery and callback trace](assets/VRUN-004/signed-responder.jsonl)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination:$suite/helpers/storage/VVOL-003
python3 -B "$suite/helpers/jobs/VRUN-004/coverage.py"
python3 -B "$suite/helpers/jobs/VRUN-004/signed-responder.py"
```
