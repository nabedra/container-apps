# VRLT-007 · PASS

## Original local check

Product commit `c4f731583`, check commit `2616ddc83`, identical daemon tree `9fd8b0f400ccc8833f4fd7f03038ba816aebe378`. GitHub Actions [run 51958187795](https://github.com/nabedra/container-apps/actions/runs/51958187795) succeeded on 26 December 2026. Binary SHA-256 `f1f48ab06ec97b6d1875b0c966ada6ae8ceac64b0c750485e4279fe7ef0523eb`. The Linux fixture had four machine containers, one controller, two enrolled ingress workers and one ordinary worker. It used the real daemon and a BusyBox HTTP server with a locally generated CA and app certificates. The check took 31 seconds, including fixture preparation. All 17 checks passed. [Observations](assets/VRLT-007/observations.json), [binary hash](assets/VRLT-007/binary.sha256).

| Observation | Result |
| --- | --- |
| Private proxy readiness without apps | Both ingress workers returned HTTP 200 with an empty body from GET `/ready` before app deployment. The only observed port 7401 bindings were `172.31.207.12:7401` and `172.31.207.13:7401`, respectively. POST and GET `/` returned 404. |
| Invalid and absent readiness | A wildcard bind was refused (exit 1), readiness without `--ingress` was refused (exit 2), and the same invitation subsequently enrolled the ingress worker. The ordinary worker had no reachable readiness listener. |
| HTTPS and local interruption | Each of the controller and two ingress workers returned HTTPS status 200, the expected `ok` response and trusted certificate serial 1. Stopping the daemon on the first ingress worker made its readiness endpoint unreachable. At that point the other ingress worker still returned the expected HTTPS response. |
| Certificate renewal and resume | While the first worker daemon was stopped, a new uploaded certificate from the same test CA was added. The surviving ingress returned HTTPS 200 and serial 2. After restarting the stopped daemon, its readiness returned 200, and all three serving ingress paths returned the expected HTTPS response with serial 2. |
| Credential check | The four retained journals contained 79, 60, 31 and 18 lines. Scans detected none of the generated credentials or their components. |

The private endpoint and app-independent readiness sentence was directly observed. Certificate propagation and local interruption were also observed, with discrete requests. The [VRLT-008 provider evidence](VRLT-008.md) (commit `236b846e8`) reports a simulator that refused both an unready and an ELB-unhealthy replacement without displacing a healthy target, and simulated drain before termination. The AWS transport and health actions in that evidence were simulated. No live AWS negative control or real replacement interruption was exercised here.

The frozen criteria also specify a real resilient AWS cluster and one replacement in each of three zones while continuously sending HTTPS GETs. Those observations remain open: zero failed requests, readiness before target registration health, surviving coverage before deregistration, completed drain before stop, interruption and resumption without premature or duplicate actions, renewed certificate through every serving path during real replacements, and retaining the healthy target when a replacement proxy remains unready. The runner's permitted AWS APIs do not cover the necessary CloudFormation and ELBv2 operations. No AWS resources were created. The next check is the live three-zone sequence and negative control once the runner has permission, cost and cleanup coverage. Attempt 1 completed. Verdict PARTIAL_PASS.

Reproduce the local part on a Linux host prepared for the `scripts/live/` machine containers, with the release binary built:

```sh
bash docs/testing/1.2.9/daemon/helpers/VRLT-007/run.sh daemon/target/release/nca "$RECORD_OUT"
```

## Round 2, real AWS fixture attempt 1

Check and runner commit `ea04111f44188408c3df4988f56f9ab339a10314`. The prescribed local IAM user, account and region were verified from matching AWS fields of the owner's two settings files. The existing test VPC, three zones and inside-only security group passed preflight. CloudFormation `ValidateTemplate` accepted the bounded internal NLB fixture. The gated runner admitted the check with a worst-case budget of $4.43.

At real creation, CloudFormation refused `HttpsTargets` because the health check interval must be greater than the timeout. The fixture rolled back before any EC2 host started. The runner exited 1 and observed `ROLLBACK_COMPLETE`, `DELETE_COMPLETE`, and zero remaining load balancers, target groups or disks. This failure occurred before the product scenario, so there is no new product binary hash or HTTPS, readiness, certificate, replacement or negative-control observation. The earlier local observations still support PARTIAL_PASS. The [screened fixture outcome](assets/VRLT-007/round2-network-attempt1-screened.json) includes the observed cleanup and validation reason.

The next check is the same real three-zone HTTPS replacement sequence with a target health interval and timeout accepted by ELBv2, through the gated runner. The frozen product criteria are unchanged.

## Round 2, real AWS attempt 2 · PASS

Product and check commit `2c566044fc9a264368d40bbda4096837b213d011`; binary SHA-256 `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`. The gated runner used ten `m7i.xlarge` EC2 instances with Ubuntu 24.04 in `us-east-1a`, `us-east-1b` and `us-east-1c`, an internal NLB listening on TCP 443, and an instance target group with HTTP health checks on port 7401 `/ready`, interval 5 seconds and timeout 3 seconds. The target group's deregistration delay was 40 seconds. Every instance used the inside-only security group. The EC2 check took 17 minutes. All 35 client assertions and the actual AWS provider assessment passed. [Binary hash](assets/VRLT-007/round2-network-attempt2-binary.sha256), [commit](assets/VRLT-007/round2-network-attempt2-commit.txt), [observations](assets/VRLT-007/round2-network-attempt2-observations.json), [provider trace](assets/VRLT-007/round2-network-attempt2-provider-trace.json), [runner result](assets/VRLT-007/round2-network-attempt2-done.json).

The three real voting controllers agreed on quorum and membership. All three original ingress workers and subsequent replacements reported their actual AWS zones and instance identities. Before any app was deployed, each original ingress accepted GET `/ready` with HTTP 200 and an empty body on its private interface only. POST `/ready` and GET `/` both returned 404.

The fixture preallocated the old and replacement EC2 hosts and used a fixed worker bound. The actual provider replacement, readiness, registration, coverage, deregistration, drain and stop logic ran with real AWS ELBv2 and EC2 calls. Its node-command transport in this check used SSH and the gated S3 mailbox, and the restart resumed its provider state from a synced private file. The actual NCA membership and certificate operations ran on the real cluster. This check covers the ingress lifecycle and restart of its replacement workflow through that adapter.

| Actual replacement | Readiness completed to new registration (s) | New registration to healthy (s) | Healthy to old deregistration (s) | Old deregistration to completed drain (s) | Completed drain to old stop (s) | Stop to EC2 termination (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A, m5 → m8 | 0.662 | 31.515 | 4.748 | 91.805 | 29.449 | 21.931 |
| B, m6 → m9 | 0.666 | 31.580 | 4.933 | 93.268 | 19.114 | 21.877 |
| C, m7 → m10 | 0.739 | 31.548 | 4.520 | 93.171 | 18.568 | 21.875 |

Before each deregistration, actual target health showed all three surviving zones healthy. Each old target was observed in AWS state `draining`, subsequently absent from target health while its EC2 instance remained running, and still absent when the provider requested termination. The three old NCA memberships were drained and removed before their EC2 instances terminated.

In rotation A, the controller process was forcibly exited after saving the detach checkpoint and restarted in a new process 2.419 seconds later. The resumed process observed the old target draining with its instance still running and the replacement healthy. The final trace showed one replacement enrollment, registration, old deregistration and old stop per zone, with all actions ordered. During this interruption the certificate was renewed from serial 1 to 2. The new trusted certificate returned HTTP 200 and the expected content through the regional NLB, all three zonal NLB paths, and all four live direct proxies including the old m5 and new m8. After each of the three rotations, the renewed certificate was also observed through every remaining serving path.

The four independent continuous HTTPS streams ran for approximately 795 seconds across the entire replacement, interruption, renewal and negative-control sequence. They established a new trusted TLS connection per GET and validated both status 200 and response content. [Traffic observations](assets/VRLT-007/round2-network-attempt2-traffic.json).

| NLB client path | HTTPS GETs | Failed | Longest gap between requests (s) |
| --- | ---: | ---: | ---: |
| Regional | 3,810 | 0 | 0.2223 |
| A | 3,810 | 0 | 0.2262 |
| B | 3,791 | 0 | 0.2274 |
| C | 3,787 | 0 | 0.2270 |
| Total | 15,198 | 0 | 0.2274 |

The actual negative control enrolled m8, stopped its daemon and invoked the provider's private readiness check. It refused with exit 1 and the private probe remained unreachable. The target group still had healthy coverage from all three original ingress workers; m8 was absent from registration and m5 remained running with no detach. The same replacement identity recovered and the subsequent rotation completed.

Cleanup confirmed zero of the ten allocated EC2 instances remaining, CloudFormation `DELETE_COMPLETE`, zero load balancers, target groups and disks remaining, and controller exit 0. [Cleanup report](assets/VRLT-007/round2-network-attempt2-network.json).

Every sentence of the frozen record was observed, including the negative control. Verdict **PASS**. Round 2 complete, no further attempt.

Reproduce on the reviewed gated runner commit:

```sh
scripts/aws/check run VRLT-007 --ref 2c566044fc9a264368d40bbda4096837b213d011 --network 2c566044fc9a264368d40bbda4096837b213d011
```
