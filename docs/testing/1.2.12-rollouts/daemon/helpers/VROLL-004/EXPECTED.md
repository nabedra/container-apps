# How VROLL-004 is read

[Record](../../rubrics/rollouts.csv). It replaces VROLL-001, whose control could never fail (6). The sentences, their limits and the
readings below are those of [VROLL-001](../../../../1.2.6-rollouts/daemon/helpers/VROLL-001/EXPECTED.md). New are the control and that
one command runs everything on one computer.

```bash
bash docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-004/run.sh NCA OUT CONTROL
```

It exits 0 only when `NCA` passes all seven sentences and `CONTROL` fails (1) and (6) in the way below.

## The control

[control.patch](control.patch) is one statement in `daemon/src/machine/health.rs`: the machine that saw the ready check pass waits 10 s
before it tells the cluster. No other pod or ingress machine knows the pod as ready before, so its first request comes 10 s late, in
an app with one pod and a local volume too. Nothing else is changed. 1.2.5 waited 10 s as well, but only in apps with two pods or more.

```bash
git worktree add --detach ../nca-vroll004 v1.2.12
git -C ../nca-vroll004 apply "$PWD/docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-004/control.patch"
(cd ../nca-vroll004/daemon && cargo build --release --locked)     # target/release/nca is CONTROL
```

It counts as failed as the record asks when all of this is true ([verdict.py](verdict.py)):

- (1) and (6) are `FAIL`.
- In each of the 8 deploys of the 3-pod app and each of the 3 of the volume app, the new pod answers, and first 10 s or more after its
  ready check. The median of the 8 and that of the 3 are at most 11 s: the wait and the 1 s that the record gives any version. So a
  control that is broken in another way does not count, and one pause of the computer does not spoil it.

What the other five sentences say on the control is reported and not judged. (2) should fail too, because the new version gives no
answer in the second second, and (3) cannot be observed, because the first pod gives no answer before the others are ready.

## The setup

| The row says | Here |
| --- | --- |
| 3 machines, 2 of them ingress | Containers with systemd on one computer, all controllers. `m1` (`nca setup`) and `m2` (`join --ingress`) run ingress |
| An app with 3 pods and a route | `roll`, `v.test`, plain HTTP. Each pod answers with its image and slot. At SIGTERM it takes no new connection, finishes for 1 s and exits |
| Both images present | Both digests are pulled on all three machines before the deploys |
| 50 requests a second to each ingress machine | Sent on a schedule for each ingress machine. Every second request may reuse a connection. 5 s for each answer. The volume app gets the same load on its route |
| Seven deploys alternate | After the first deploy of image `a`: b, a, b, a, b, a, b. 15 s after the last ready check and until the old containers stopped, up to 90 s |
| One more deploy, second and third pod 5 s later | Image `a`, with `/health` answering 503 for 5 s in every slot but the lowest |
| A one-pod app with a local volume | `vol`, `vol.test`, one local volume of 64 MiB. Three deploys: b, a, b |

A run starts at a load below 8. `environment.txt` has the programs, the commit of the check and the load before and after each build.

## Ready and answered

A pod is ready when it first sent a 200 to `GET /health?probe=ready` of NCA's own health client. The pod writes that time down itself, so
the control's wait does not move it. NCA asks twice before it reports a pod: `result-readiness-probe.txt` judges the same data from the
second time, under 1 ms later.

An answer is a 200, at the moment its body arrived. All other statuses, a timeout, a connection error and a connection closed without a
complete answer are failed requests. All clocks are the one of this computer. Each of the four streams has to send at least 49 requests
a second over the whole time, with no pause over 0.5 s. Otherwise the run judges nothing.

## The sentences

| # | Observed as | True when |
| --- | --- | --- |
| 1 | The first answer of the new image, from the first new pod's ready check | At most 1.0 s in all 8 deploys of `roll`, and at most 0.5 s in the median of the seven that alternate |
| 2 | The new version's part of the answers from 1 to 2 s after the first ready check, and all answers from 4 s after the last one | 3% to 25% of at least 50 answers, then all of at least 50, in all 8 deploys |
| 3 | Every full second while one pod of the slow deploy is ready alone | The second pod is 4 s or more behind, the new pod answers at least once, and its part is at most 45% in each second with 50 answers or more |
| 4 | The end of each old container against the ready check of its replacement in the same slot | All 24 still run after 9.5 s, and their end is seen |
| 5 | All requests to the 3-pod app over the whole load, also while the volume app deploys | None fails |
| 6 | The first answer of the volume app's new pod, from its ready check | At most 1.0 s in all 3 deploys, and the new pod answers every request sent from 1 s after its ready check to the next deploy |
| 7 | The state that the SDK's `wait_ready` returns within 90 s | All 13 deploys end as `ready`, the two first ones too |

A sentence that is false is `FAIL`. One without the data to judge it is `NOT OBSERVED`.
