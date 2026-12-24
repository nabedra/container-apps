# VAWS-004 — PASS

## Attempt 3 — PASS

On 24 December 2026 the owner authorized one extra verification of criterion
7. The focused run used product and check commit
`95cdf434fe381adfbf781d8399b7cc91ca5ad51b` and AWS harness
`d955493ab`. The successful observations for criteria 1–6 and 8 and the
negative control in Attempt 2 below carry forward unchanged. Together with
the new criterion 7 observations, every sentence of the frozen record
has passed.

One spot `m7i.xlarge` host (four CPUs, 15 GB RAM) ran the same three
controller containers and the two fixture registries. The check used the
signed 1.2.5 and r1 test releases, the pinned helper images, the 2 MB/s release
source, three replicas of the routed app and a load of 20 requests/s.
It ran for 162 s and exited 0. The host reported after 225 s and the
runner completed in 4 min ($0.01). A separate lookup of the resources
with this run's tags found the one controller in state `terminated`,
no remaining disks for the run and no attached disks. The controller
had no helper worker role. No EC2 workers were needed.

| Build | SHA-256 |
| --- | --- |
| Old, 1.2.5 at `5deee38c` | `efbc296139b58ab7a51d4568c053cd2de57220876f823edd9b68a33b4fb84e31` |
| r1, 1.2.6 | `889e15da0d5d8cd4d2eb0b9ceaf8017ce55a297e21a6f328f596ba0e80ea5699` |
| Plain product also downloaded by the harness | `d39c181885e02d8e37f2c319b6c5681e742fd21d5e59e3a26c811bfd3c2b472a` |

### Criterion 7

The routed app answered all 2,466 requests with HTTP 200. The load began
20.785 s before starting the update and continued until 30.183 s after
the update reported idle with every machine on 1.2.6. The update took
72.282 s. The complete request trace has consecutive request numbers,
20 requests/s, zero failures, a p99 latency of 4.7 ms, a maximum latency
of 63.8 ms and a maximum gap between requests of 0.053 s.
[Summary](assets/VAWS-004/attempt-3/route-load.txt) and
[complete compressed trace](assets/VAWS-004/attempt-3/route-load.jsonl.gz).

Every deployment attempt received a definitive refusal. Each POST used
the exact SDK-generated deployment body, a distinct idempotency key and
a single authenticated TLS request to a named controller. The recorded
systemd main process ID and kernel process-start tick before and after each
mixed-version call show at least one continuously running 1.2.5 process
and the continuously running 1.2.6 process that received the request.
No SDK retry or failover could delay a decision to after the last update.

| Deployment interval | Attempts | Refused |
| --- | ---: | ---: |
| All three on 1.2.5 | 1 | 1, HTTP 400 |
| Two on 1.2.5, one on 1.2.6 | 11 | 11, HTTP 503 |
| One on 1.2.5, two on 1.2.6 | 19 | 19, HTTP 503 |

The all-old controller reported `resources[1].image.builtin: unknown field`.
Every mixed-version response said `resources[1]: a machine of this cluster
runs nca 1.2.5, which does not know aws_role; try again when every machine
is updated`. The first mixed-version response was at 13:05:20 UTC and
the final one at 13:06:09 UTC. The final old controller's successor started
at 13:06:10 UTC. No deployment was accepted, no outcome was ambiguous and
the post-upgrade job read returned HTTP 404 with `not_found`.
[Deployment bodies, decisions and process samples](assets/VAWS-004/attempt-3/from125.json).

The journals contain two distinct daemon launches per controller. The old
process was inspected from its initial startup through shutdown, including
its enrollment messages. Each old process had zero unreadable messages
and zero ERROR lines. Systemd reported no automatic restarts. In m1's old
journal there is one heartbeat connection refusal at m3's restart and two
canceled replication waits during leadership handover. These entries do
not indicate a command, field or state that the old daemon could not read.

| Controller | Old PID | Successor PID | Old journal lines | ERROR | Automatic restarts |
| --- | ---: | ---: | ---: | ---: | ---: |
| m1 | 1562 | 4286 | 117 | 0 | 0 |
| m2 | 1562 | 2550 | 36 | 0 | 0 |
| m3 | 1565 | 3082 | 33 | 0 | 0 |

[Complete m1 journal](assets/VAWS-004/attempt-3/m1.from125.log),
[complete m2 journal](assets/VAWS-004/attempt-3/m2.from125.log) and
[complete m3 journal](assets/VAWS-004/attempt-3/m3.from125.log).
The [check result](assets/VAWS-004/attempt-3/result.txt) contains all
three passing observations for criterion 7. The fixture and raw request
body were verified offline before the single live invocation.

Reproduction command for this completed verification, from the harness
commit above.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VAWSM-004 --ref 95cdf434fe381adfbf781d8399b7cc91ca5ad51b
```

## Attempt 2 — FAIL

On 24 December 2026, the final counted run used product and check commit
`b70b16588657697e4debe73f75fdd6ff4d854b9a` with harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. One spot `m7i.xlarge` host
(four CPUs, 15 GB RAM) ran the controller containers and fixture registries.
The check ran 1,690 s and exited 1. The host reported after 1,761 s, within
the 90-minute limit. The harness completed its termination and worker cleanup
path without a cleanup warning. No EC2 workers were required.

All five builds were available and the fixture passed its image verification.
These are the binary SHA-256 values recorded at release preparation.

| Build | SHA-256 |
| --- | --- |
| Old, 1.2.5 at `5deee38c` | `b6330560fd453bddd2d8130b3f2373f63a5ce900d969b34e29fc63354f2155b7` |
| r1, 1.2.6 | `5e5d006490f8f943668aafa0bb1ba049fc70b4416d42d5b4ae19fde71c0c8bfa` |
| r2, 1.2.7 | `1f215c0f43b608df60f10b3fe59d964dd630d8e5af8ca4be83ad6ae14b8fd7c1` |
| Control, 1.2.7 | `5744691f12528976bb3a066d05527d1a6011af741527ab8c460e02b90d072fca` |

The runner did not record a SHA-256 for the plain product binary in this run.

| Criterion | Observation |
| --- | --- |
| 1 | On r1, the deployed job resolved to A. A alone answered the first capacity request in 33 s. |
| 2 | After all three controllers reached r2 and the update was idle, the job moved to B in 3 s against a 300 s bound. The job version stayed 3 and B answered the next request. |
| 3 | All 12 shortages, opened every 20 s across the update, received exactly one qualifying answer each, six by A and six by B. The helper markers and recorded run digests agreed. |
| 4 | During the registry outage, A answered all 10 shortages once each. The job stayed on A and no controller had B. The job moved to B 26 s after the registry returned against a 300 s bound, and B answered the next request. |
| 5 | The leader was killed 0.13 s after the third controller pulled B. Its journal had no prior change. The job moved from A to B in 99 s after registry return, the journals contained one change, the old leader rejoined, and B answered the next request. |
| 6 | The explicit image and job version stayed the same across the update, and the next volume run recorded the explicit image digest and the `own` marker. |
| 7 | The routed app answered all 2,480 requests at 20/s, with a 24.9 ms maximum. The captured old-controller excerpt lists zero unreadable and zero ERROR lines per controller. The frozen check failed its deployment and restart predicates. Details follow. |
| 8 | The build with no embedded AWS image refused the default helper with `this build of nca has no AWS image; pass image=`. The explicit image deploy succeeded. |
| Negative control | All controllers pulled B, but the job stayed on A at 300 s and A answered the next request. Criterion 2 failed as intended. |

For (7), the single accepted SDK deployment was bracketed by a mixed
1.2.5/1.2.6 machine-list response before the call and a 1.2.6-only response
after it. The check counts an accepted call as a failure if either response
includes 1.2.5. The last controller's successor started at 10:48:25 UTC and
the check observed the update idle at 10:48:28 UTC. The deployment evidence
has no server decision time or committed entry tied to those observations.
The deployment could have succeeded after the last 1.2.5 process exited.
There were zero qualifying mixed-version refusals.

The detector counted three startup messages per machine where it expected two.
The first two messages on each machine share a process ID, and the journal
shows one successor per machine during this upgrade. Systemd reported zero
restarts on every controller. The check cuts its old-controller journal excerpt
at the second startup message, so its zero unreadable and ERROR counts cover
that excerpt. The result remains FAIL under the frozen check, with neither
acceptance nor unsafe replication during the mixed-version interval established.

Both attempts are now used. Any later authorized check would need to capture
the deployment decision while an old controller is demonstrably still running
and group startup messages by process when measuring restarts.

Reproduction command for attempt 2, from the harness commit above.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VAWS-004 --ref b70b16588657697e4debe73f75fdd6ff4d854b9a
```

## Attempt 1 — BLOCKED

First counted attempt on 24 December 2026. Product and check commit
`08020760125db7b76626bce822d9e1593b94384d`. The AWS harness at `7dd29dcde`
used one `m7i.xlarge` test host with four CPUs and 15 GB of RAM. The host
reported failure after 67 seconds and was terminated. No workers ran.

All five binaries downloaded successfully. The fixture checked the versions
and signed releases for old, r1, r2 and control. SHA-256 values follow.

| Build | Downloaded binary | Binary in signed release |
| --- | --- | --- |
| Plain product | `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618` | — |
| Old, 1.2.5 at `5deee38c` | `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a` | `6d41ac9f2d5dd3cafe251f844faf5430fe5a3ff714c802c8a3fcae07d423a2ca` |
| r1, 1.2.6 | `367fe25c16f8c4ee7f263ed846d9bf0ace97b75be6016f51d05ce4a7066e829f` | `661ad32ebf8d015c9ffd7ecda79937114cd7afd12d3068a49d72aa88ab6605fc` |
| r2, 1.2.7 | `471003798311c6838a1e48865b9801851ace0fd32034c60693691030e5c57220` | `aa9c89c5cb4c11762a39f7f174dd69516b24a4937d227dbafa6aed8485adb98b` |
| Control, 1.2.7 | `13962ef14493c70807116f88912c66d6a0dcac63459cf3edd387e9c2b80b7be6` | `f19ad2f38918699a092e329613d7f8fd1784f4b76bca120f8cfd69d84ee15249` |

The first `holds` invocation in [aws.sh](../../helpers/VAWS-004/aws.sh)
ran `images.py digests`. On line 79 it requested the pinned base image's
configuration blob. The request on line 57 followed a redirect and returned
HTTP 400. With no computed digest to compare, `holds` reported a stale patch.
The failure occurred before the cluster started. Sentences 1–8 and the negative
control remain unobserved, including signature verification by the controllers.

After this attempt, one attempt remained. The required fixture follow-up was
to verify cold-cache downloads of the pinned image and surface download errors
directly. The fixture change landed in #814 before attempt 2.

```bash
AWS_PROFILE=nca-test scripts/aws/check run VAWS-004 --ref 08020760125db7b76626bce822d9e1593b94384d
```
