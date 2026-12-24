# VAWS-001

## Attempt 3

**PASS.** The owner-authorized final diagnostic passed every assertion for the initial minimum
of one worker. The remaining criteria and the negative control carry forward their successful
observations from attempts 1 and 2 below.

Tested commit `95cdf434fe381adfbf781d8399b7cc91ca5ad51b` on 24 December 2026, run
`1224-125307-966975`, with harness commit `d955493ab24fbaa6f26553ee642450df9c1d51de`.
A single EC2 `m7i.xlarge` Spot controller had four CPUs and 15 GB RAM. Its binary SHA-256 was
`d39c181885e02d8e37f2c319b6c5681e742fd21d5e59e3a26c811bfd3c2b472a`.
The check completed in 222 s and the harness exited 0 after about six minutes.

| Criterion | Observation |
| --- | --- |
| Preconditions | Ubuntu 24.04, metadata allowed one network hop, and the role's actions matched the two shipped policies after excluding the fixture S3 actions. |
| 1 | **PASS.** One worker was active 45 s after deploy (limit 300 s). Thirty seconds later EC2 had started exactly one instance and NCA listed exactly one worker. It was `m7i.large`, Ubuntu 24.04, with the controller's subnet and its one security group, and an encrypted 50 GiB disk. |
| 2 | From attempt 2, three 1-CPU pods ran on three workers in 85 s (limit 360 s). |
| 3 | From attempt 2, the 3-CPU pod ran on the new `m7i.xlarge` in 80 s. |
| 4 | From attempt 2, the 80 GiB pod ran in 85 s on the new 94 GiB machine disk. Exactly one instance started, observed through the 180 s window after the pod ran. |
| 5 | From attempt 2, EC2 showed a maximum of four pending or running instances over 68 polls in the 10-minute maximum test and four across the full run. Eight waiting pods each reported the cluster was at its maximum of four machines. |
| 6 | From attempt 2, 80 s after removing the apps (limit 900 s), NCA and EC2 showed one matching worker. All seven other instances were terminated 30 s later. |
| 7 | Attempt 1 observed the Ubuntu 26.04 overrides in 84 s. Attempt 2 observed the explicit Debian 13 AMI worker in 79 s and the Ubuntu 24.04 launch-template worker in 77 s. All requested settings, the AMI, the template script and options were observed as detailed below. |
| 8 | Attempt 1 observed all four Ubuntu choices and Ubuntu 24.04 on ARM. Attempt 2 observed all three Debian and both Amazon Linux choices. Each joined, ran a pod and reported the intended OS and architecture. The release-style stripped binaries were built for both processors in attempt 2 in 1,243 s. The fixture omitted hashes for those separately built worker binaries. |
| 9 | Attempt 2 reached zero EC2 and NCA workers in 80 s in part A and 130 s for the last OS group in part S. Both tag filters found zero instances and zero disks, and every observed instance carried the cluster tag. |
| Negative control | Attempt 1 observed three pods waiting the full 600 s without `aws.Machines()`. All 61 EC2 polls showed zero instances and NCA had zero workers. |

The same registration-to-readiness race occurred again in criterion 1. At 12:55:43.211 UTC event
6 requested one worker for the minimum while reporting `machines=1`, `joining=0`, `room=3`
and no pending pods. The worker joined and became ready 709 ms later, at 12:55:43.920 UTC.
The helper handling event 6 reported zero machines wanted at 12:55:44.499 UTC. EC2's
ten-second polls saw at most one instance through the 30 s observation window and teardown.

Fixture cleanup stopped NCA and ended the worker. The harness completed with PASS and no
automatic Spot retry. A scoped read-only check after completion confirmed the controller had
terminated, and both the controller-run and worker-run tags had zero nonterminated instances
and zero volumes. The [retained final assertion output](assets/VAWS-001/attempt-3.txt) contains
the selected evidence, the source-log hashes and the completion. Earlier observations and the
negative control remain recorded below.

The final diagnostic command was:

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSM-001 --ref 95cdf434fe381adfbf781d8399b7cc91ca5ad51b
```

## Attempt 2

**FAIL.** With a minimum of one worker, two EC2 instances started before the first placement test. All other sentences, including the negative control carried forward from attempt 1, were observed. One additional diagnostic round was authorized by the owner after this attempt. The remaining check is sentence (1), including its default properties and the exact instance count. Keep the observations below.

Tested commit `9d02bf0cc16705123f2ba77f856f785d32ee6a67` on 24 December 2026, run `1224-115716-528707`, with harness commit `7dd29dcde63b7559a3c5d25233e5c39db934b919`. The uploaded harness box script matches that commit. All three controllers were separate EC2 `m7i.xlarge` Spot machines (4 CPUs, 15 GB RAM). All three controller binaries had SHA-256 `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`; the hash is the same as in attempt 1 because the daemon and toolchain used by the harness were unchanged between these tested refs. Parts A, R and S ran for 1,607 s, 474 s and 1,753 s respectively.

| Criterion | Observation |
| --- | --- |
| Preconditions | Part A read Ubuntu 24.04, a one-hop EC2 metadata limit and the same actions in the controller policy and the two shipped policies after excluding the fixture S3 actions. |
| 1 | **FAIL.** One worker joined in 50 s (limit 300 s), was `m7i.large`, said Ubuntu 24.04, agreed with EC2 on the controller subnet and its one security group, and had an encrypted 50 GiB disk. But EC2 first saw `m1` at 11:59:12 UTC and a second `m7i.large`, `m2`, at 12:00:02. At the 12:00:27 assertion (30 s after the join), EC2 had seen two instances and NCA listed one worker. The pre-agreed check requires exactly one instance by this point. Event 3 first requested one for reason `min` at 11:59:08.705; event 6 requested one again at 11:59:53.706 (`machines=1`, `joining=0`, `pending_pods=0`). Events 7 and 8 reported the first worker joined and ready at 11:59:54.047, 341 ms after the second request. Event 9 started the machine helper at 11:59:54.230, and the helper reported that it started the second instance for event 6. |
| 2 | Part A ran three 1-CPU pods on three workers in 85 s (limit 360 s). |
| 3 | The 3-CPU pod ran on the newly started `m7i.xlarge` in 80 s. |
| 4 | The 80 GiB pod ran in 85 s on the new machine, whose disk was 94 GiB. One new instance started, with the check watching for 180 s after the pod ran. |
| 5 | EC2 showed at most four pending or running instances over 68 polls in the 10-minute maximum test, and at most four over the whole run. Eight pods waited, each with a message that the cluster was at its maximum of four machines. |
| 6 | 80 s after removing the apps (limit 900 s), NCA had one worker and EC2 one matching instance. Every other one of the eight instances in A's history was confirmed terminated 30 s later. |
| 7 | Attempt 1 observed every Ubuntu 26.04 override (84 s). Part R observed the explicit Debian 13 AMI worker (79 s) and the Ubuntu 24.04 launch-template worker (77 s). Each had the requested encrypted 60 GiB disk, alternate subnet, both security groups, profile in EC2 and on the machine, Spot lifecycle, owner's start script marker, and instance and disk tags. EC2 matched the specified Debian AMI; the template script marker was present, template `t3.small` lost to `m7i.large`, disk throughput stayed 150 MB/s and tags in instance metadata remained enabled. |
| 8 | Attempt 1 already observed all four Ubuntu choices and Ubuntu 24.04 on ARM. Part S built stripped binaries for both processors on Ubuntu 22.04 as the release does in 1,243 s. Then all three Debian options (`debian`, `debian:12`, `debian:13`) and both Amazon Linux options (`amazon-linux`, `amazon-linux:2023`) joined, ran pods and reported the intended OS and `x86_64`. Hashes for separately built worker binaries were absent from the fixture output. |
| 9 | After removing the minimum in part A, EC2 and NCA both reached zero workers in 80 s. Both tag filters found zero instances and zero disks; every observed instance carried `nca-cluster`. In part S the last OS group reached zero workers after 130 s, with no remaining instance or disk under either tag filter and every one of its seven observed instances tagged `nca-cluster`. |
| Negative control | Carried forward from attempt 1, part D. Without `aws.Machines()`, three pods waited the full 600 s, EC2 reported zero instances across all 61 polls and NCA listed zero workers. |

Part A exited 1, parts R and S exited 0. Part S completed at 12:27 UTC and uploaded its completion, assertions and diagnostics to the harness S3 prefix before controller shutdown. The local harness process stopped collecting before that result, so the existing files were recovered read-only from S3. EC2 identified the terminated controller as a Spot instance with reason `Client.InstanceInitiatedShutdown`. There was no indication that a Spot interruption cut this check short.

The [retained assertion output](assets/VAWS-001/attempt-2.txt) includes the observed failures, the carried-forward successful assertions, the exact source-log hashes and each diagnostic runner's completion. Raw diagnostic files are preserved privately.

Diagnostic command used for attempt 2 (historical, no rerun):

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSA-001 VAWSR-001 VAWSS-001 --ref 9d02bf0cc16705123f2ba77f856f785d32ee6a67
```

## Attempt 1

**FAIL.** Multiple supported OS variants reached their full join wait without joining and ran no pods. The next check needs controller CPU headroom, worker diagnostics captured before termination, and enough time to observe the last teardown.

Tested commit `87d7e5d0980edb9172c83dd851d94ef05d75eea3` on 24 December 2026 using harness commit `7dd29dcde`. The test controller binary had SHA-256 `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`. Each of the four parts ran on its own `m7i.xlarge` test controller on EC2.

| Criterion | Observation |
| --- | --- |
| Preconditions | Part A read Ubuntu 24.04 from the controller and a one-hop EC2 metadata limit. The stack template and the two shipped policies listed the same actions after excluding the two S3 actions used by the fixture. |
| 1 | No worker join or default settings observed. The controller had 0.2 CPU available and rejected the first helper deployment because responders needed another 100 millicores (0.1 CPU) and zero extra memory. |
| 2 | The three-worker placement was not reached. |
| 3 | The larger-instance placement was not reached. |
| 4 | The 80 GiB placement and launch count were not reached. |
| 5 | The four-worker maximum and waiting pod messages were not reached. |
| 6 | The scale-down from four workers to one was not reached. |
| 7 | The Ubuntu 26.04 worker joined and ran its pod in 84 s. EC2 and the worker agreed on the alternate subnet, both security groups, the given profile, Spot lifecycle and a 60 GiB disk. EC2 confirmed disk encryption and supplied instance and disk tags. The start script marker was present. The explicit Debian 13 AMI worker booted the requested image, ran the owner's start script and reported Spot, the requested subnet, groups and profile, and a 60 GiB disk. Its console reached the join step, NCA remained inactive in worker reports, and no pod ran in the 600 s wait. EC2 saw it terminate about 510 s after first sighting. The check then queried volumes with no attached volume IDs, so the resulting account-wide list could not establish the worker disk settings. It stopped when the terminated instance lacked a subnet field. The remaining EC2 settings and launch-template variant were not verified. |
| 8 | The fixture built stripped x86-64 and ARM binaries on Ubuntu 22.04 in 1,371 s. The four Ubuntu options (Ubuntu unversioned, 22.04, 24.04 and 26.04) each joined with the expected OS and ran a pod. An Ubuntu 24.04 ARM worker also joined and ran a pod. The three Debian options and unversioned Amazon Linux booted the expected OS but did not join in their 600 s waits or run a pod. Explicit Amazon Linux 2023 also booted without joining or running a pod before the fixture cut its join wait to 200 s. The non-Ubuntu consoles reached Docker installation, Docker startup and the join step, with no join-success marker. Worker reports showed Docker 20.10.24 on Debian 12, below NCA's API requirement, and 25.0.18 on Amazon Linux 2023. Debian 13 and Amazon Linux 2023 consoles indicated missing nft. The fixture did not record hashes for the separately built worker binaries. |
| 9 | Part A did not reach teardown. In C every observed instance carried the cluster tag. At the fixture deadline NCA had zero workers and EC2 showed one remaining instance and one disk under both tag filters. The deadline left only 0–2 s for the final waits, so the 15-minute teardown criterion was not observed. After the harness cleanup, read-only EC2 checks found zero instances and zero disks under the batch's controller and worker tags. |
| Negative control | Without `aws.Machines()`, three pods still waited for capacity after 600 seconds. Across 61 polls EC2 showed zero instances. NCA reported zero workers. |

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSA-001 VAWSB-001 VAWSC-001 VAWSD-001 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```
