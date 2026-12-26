# VRLT-008 · PASS

The [live AWS check](VRLT-008-live.md) passed for the installer and customer NLB paths. Both held the same HTTPS connection through more than 30 seconds of drain. The unrelated target stayed healthy after NCA detached. The full live observations and cleanup report are linked there.

## Earlier offline check · BLOCKED

Product commit `c4f731583`. The standalone `resilient.yaml` provider was extracted from its actual compressed Lambda payload, SHA-256 `62e982123dbe1275c21459137600616128cb723e397523537b59508bbc61816b`. Executed with Python 3.14 and boto3 1.45.8 in an isolated Ubuntu clone on the laptop. The simulator validates request shapes with botocore's real EC2, ELBv2, SSM, DynamoDB and Secrets Manager service models. AWS transport, Linux machines, NCA CLI responses and elapsed time are simulated. No live daemon binary was involved.

| Observation | Result |
| --- | --- |
| Installer-created and existing app target groups | Both simulated paths created six baseline machines, repeated the create request, rotated one worker and deleted the cluster. The provider registered controllers only in the private API group and enrolled workers in both app groups after the readiness operation. |
| Private readiness and replacement | Three NCA targets remained healthy in each app group after rotation. In both paths, an unready or ELB-unhealthy replacement was refused and no previous target was detached. |
| Drain and old worker stop | The simulation held both app targets in draining state for 35 virtual seconds. The provider waited for both registrations to disappear before termination. The fixture rejected any termination while a target remained registered. |
| Existing settings and foreign targets | Group properties and attributes were identical before attach and after detach. On deletion both customer groups retained their original healthy foreign target. Both installer groups were empty. |
| Admin privacy | The generated template configures public app ports and an internal API NLB with private-group readiness. The real provider's customer network validation refused a worker security group exposing TCP 7400 publicly before any simulated instance launch. |
| boto3 on installed hosts | Actual embedded preparation script installs `python3-boto3` and verifies `import boto3`. The real SDK was available in the test runtime. Host installation itself remains untested. |

Attempt 1 stopped at the simulator's SSM preparation dispatch because a nested Python snippet was mistaken for a node operation. This was a fixture error. Attempt 2 corrected that dispatch and completed the lifecycle scenarios with the lead's authorization. The record's two attempts are used. [Attempt 1 output](assets/VRLT-008/attempt1.txt), [attempt 2 output](assets/VRLT-008/attempt2.txt).

The frozen criteria specify real AWS. This check obtained offline lifecycle evidence, but no real NLB, private readiness traffic, HTTPS response, 30-second held connection or external administration connection result. The test-runner setup does not grant the required CloudFormation and ELBv2 permissions, so no AWS resource was created. Verdict BLOCKED. The next check is the two live paths with a runner whose permissions, budget and cleanup cover the required NLB and stacks, recording both HTTPS and private health probes, the held connection, actual target health, and refused external administration access.

Reproduce the offline check from the product commit with the helper present in a Linux checkout and boto3 installed:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-008/check.py
```
