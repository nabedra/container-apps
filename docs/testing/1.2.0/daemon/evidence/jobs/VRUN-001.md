# VRUN-001 manual run smoke

Using the four-node WSL Docker fixture, Python issued a manual job run through a follower. The same run ID was returned by wait, get and list. The one attempt had a distinct pod ID, an exit code of zero and a succeeded state. The SDK read the tagged stdout through the explicit attempt selector.

An earlier daemon build returned null for the run's image and job incarnation. Candidate `466ea21743af` reported job incarnation `1` and a resolved BusyBox digest in terminal reads. The short run returned null for immediate usage.

- [SDK smoke and linked raw results](../lifecycle/VLIFE-001.md)

## Manual runs on the three-controller fixture

The WSL Docker fixture ran three voting controllers and one worker on executable SHA-256 `477451bd883872c998b0c7794bba20bf9d06ebec4f54340a5ca6451bf25cc679`.

- In seeds 289613–289632, a TLS peer discarded ten successful upstream responses per seed by disconnecting before writing any downstream response. Every retry used the original key on a different controller and returned the same run ID and receipt. The durable run table and matching Raft entries held ten admissions per seed. The SDK exhausted five such lost responses, raised `UnknownOutcomeError` and found exactly one run in history. A simultaneous batch of 20 distinct requests admitted 20 distinct runs. The control changed the original key on a retry and produced a second run and admission, failing the equality and count checks. [Replay trace](assets/VRUN-001/replay.jsonl)
- Retry settings 0, 1 and 3 produced 1, 2 and 4 attempts with exit code 23. Every attempt had a different pod ID. Docker's destroy event for each attempt preceded the next start. A queued run and a run awaiting retry kept the old job revision, image digest and secret canary through redeploy, a tag move and secret rotation. A fresh run used the new inputs. Trigger records consistently identified a manual invocation with no event or scheduled instant. The input check rejected the new declaration marker and canary fingerprint when applied to the old retry. [Attempt and input traces](assets/VRUN-001/attempts.jsonl)
- With timeout and retries omitted on the wire, a run spent 3,700,113 ms queued. It then pinned the one-hour attempt timeout and zero retries. An NCA-service-only clock advanced separately across queue time and running time. Docker recorded SIGTERM 713 ms after the attempt deadline. In the explicit 3 s cases, SIGTERM arrived 823 ms and 105 ms after the respective deadlines. The first process exited zero after 235 ms of cleanup and the run retained the timeout result. The second stopped with exit 137 after 4,154 ms of a configured 4 s grace. The fixture clock was restored. [Controlled clock trace](assets/VRUN-001/clock.jsonl), [Explicit timeout trace](assets/VRUN-001/attempts.jsonl)
- With the worker daemon suspended and another machine eligible, the attempt stayed `unknown` through 4,149 ms past its explicit 75 s deadline. The original container remained present and the history showed one attempt. After restoring the owner, the first container was destroyed before Docker started the replacement. Nine concurrent cancellation calls while a failed attempt retained its container and three repeat calls produced one cancellation event and no later container starts through five seconds after release. Repeated cancellation of a separate succeeded run preserved its terminal history. [Ownership trace](assets/VRUN-001/ownership.jsonl), [Cancellation trace](assets/VRUN-001/attempts.jsonl)
- After both containers were destroyed, each controller returned exactly 2,010 lines from each stream for each explicit attempt, with matching payload hashes and exact per-stream order. The default selector returned attempt two. The live-container-only control yielded zero lines after removal. A machine read attributed the pod to its job and run ID, and an app of the same name listed only its app pod. State filters agreed with the live and completed runs. Removal conflicted while the run was active. After removal and recreation, the two runs had different incarnations and the original logs and history remained readable. The SDK wait returned 846 ms after the first terminal read. The initial 60 s usage probe expired, and the later read returned complete usage for both attempts. Their closed meters were recorded 136.15 s after termination. [Attempt trace](assets/VRUN-001/attempts.jsonl), [First attempt logs](assets/VRUN-001/attempt-1.jsonl.gz), [Second attempt logs](assets/VRUN-001/attempt-2.jsonl.gz), [Settled usage](assets/VRUN-001/usage.jsonl)
- Replaying the original invocation key after recreation returned the original run ID and incarnation. This repeat's 180 s usage probe ended before the daemon's configured 300 s settle interval. At that point the owner had both closed local meters. The next settle tick published complete usage 274.324 s after termination. A scheduled occurrence created with timeout and retries omitted also pinned one hour and zero retries. [Repeat history and replay trace](assets/VRUN-001/recreate-replay.jsonl), [Repeat settled usage](assets/VRUN-001/usage-repeat.jsonl), [Scheduled defaults](assets/VRUN-002/leader-crash.jsonl)

Run in WSL using the [four-machine fixture](../../helpers/shared/README.md). The clock case temporarily restarts the fixture's NCA services with a realtime interposer, then removes it and restores their normal service configuration.

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0
export PYTHONPATH=sdk/python/src:$suite/daemon/helpers/coordination:$suite/sdk/python/helpers
helper=$suite/daemon/helpers/jobs/VRUN-001
output=$suite/daemon/evidence/jobs/assets/VRUN-001
python3 "$helper/replay.py"
python3 "$helper/attempts.py" --assets "$output"
python3 "$helper/clock.py"
```
