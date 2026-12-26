# VRLT-007 live AWS check

The original `run.sh` exercises local certificate renewal and private proxy readiness. The AWS check uses a real internal Network Load Balancer (NLB) and ten runner-allocated EC2 machines, with one NCA controller and one ingress target in each of three real zones.

| Machine | Role | Zone |
| --- | --- | --- |
| m1 | HTTPS client and node command transport | A |
| m2–m4 | Voting controllers | A, B, C |
| m5–m7 | Original ingress workers | A, B, C |
| m8–m10 | Replacement ingress workers | A, B, C |

The gated runner creates the job's ephemeral internal NLB, an instance target group listening on TCP 443, and HTTP health checks on private port 7401 `/ready`. Registration preserves the client IP and uses a 40-second deregistration delay. The existing inside-only security group is used by the NLB and all ten machines. The machines can have public IPv4 addresses for package and image downloads, and the group has no Internet-sourced ingress. The client uses private addresses and the NLB's regional and three zonal DNS names.

`controller.py` imports the shipped `aws-handler/stacks/lifecycle.py` unchanged. The check runs the provider's `group`, `attach`, `health`, `healthy`, `coverage`, `detach`, `drain_connections`, `stop`, and `rotate` methods. EC2 instance descriptions and terminations, along with target registration, health and deregistration, use real AWS API calls. The runner allocates and prepares the ten hosts in advance, so launch, preparation and enrollment use those fixed hosts. The adapter persists the provider state to a synced private file. The SSH node-command transport takes the place of SSM, and uses the actual `node.py` readiness and capacity functions and the NCA CLI for the live cluster. This check covers the ingress lifecycle and restart of its replacement workflow. CloudFormation custom-resource callbacks and the DynamoDB/SSM transport are covered separately.

The provider's capacity gate uses a worker bound of three to six. The fixed runner fleet supplies the worker and controller placement. The check verifies the actual EC2 zones, NCA's reported machine identities and AWS target coverage for all three zones. No autoscaling helper runs on this fixed fleet.

The runner passes `controller.py` a private JSON file with `bucket`, `prefix`, `run`, `commit`, `deadline`, `target_group`, `load_balancer`, `inside_group`, and the ordered ten `instances`. The host runs `aws_check.py` with information in `NCA_MACHINES` and `NCA_TEST_CONTROL`. The control mailbox contains only fixed workflow command requests and sanitized node replies. The local adapter verifies the exact target group, NLB and EC2 identities and their run tags before AWS effects. It receives no AWS target identity or arbitrary action from the client. The EC2 client uses its own instance role for the mailbox. The check generates ephemeral invitation and certificate material in the cluster and private disposable client workspace.

The check performs these observations in order.

1. Establish three live agreeing voters and one ready ingress worker per zone. Show HTTP 200 on the private readiness endpoint before deploying any app. Confirm that the real target group is empty before registration and that the actual provider accepts its attributes.
2. Deploy three app replicas with the first uploaded certificate. Start independent HTTPS streams through the regional and three zonal NLB DNS paths. Use a fresh, CA-verified TLS connection and validate status and response content for each request.
3. Join the zone A replacement and stop its daemon. Invoke the actual provider readiness check, expect refusal and verify the original targets remain healthy, with no registration of the unready replacement. Restart the same proxy and resume.
4. Run each real provider rotation in A, B, C order. Record the proxy readiness acknowledgement, actual AWS register and health transitions, coverage before deregistration, completed drain and instance termination. At the first completed persistent detach checkpoint, exit the controller process. Resume in a fresh process from the saved state. During this interruption renew the certificate and verify its serial on each old and replacement proxy path and each NLB path. Verify the renewed serial on all serving targets after every rotation.
5. Check the real state transitions for ordered, single enrollment, registration, deregistration, drain, removal and termination effects. Verify the two controller process IDs differ, the old target was still running after interruption, and the three original EC2 instances terminate. The four continuous streams must report zero failed requests and samples throughout the entire replacement and renewal sequence.

Artifacts are `observations.aws.json`, `traffic.json`, `binary.aws.sha256`, `commit.txt`, and the sanitized `control/trace.json`. Keep the job's private mailbox, configuration and saved state outside the evidence tree.

Run only using the gated AWS runner on the approved immutable check commit, after its account, budget, identity and fixture checks.

```sh
scripts/aws/check run VRLT-007 --ref <pushed-ref> --network <full-commit>
```
