# VRLT-007 · PARTIAL_PASS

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
