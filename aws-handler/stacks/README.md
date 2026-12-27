# Optional NCA installers for AWS

```sh
aws cloudformation deploy --stack-name dev --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/small.yaml --no-fail-on-empty-changes

aws cloudformation deploy --stack-name prod --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/resilient.yaml --no-fail-on-empty-changes \
  --parameter-overrides WorkerMax=30
```

These commands create **billable resources**. Use a standard AWS region with at least
three available zones for Resilient. Budget for six baseline instances and their
encrypted EBS root disks, additional app workers, two Network Load Balancers (NLBs),
three zonal NAT gateways and their addresses, public addresses on the application
NLB, data transfer, and installation services. The defaults select x86-64 Ubuntu
24.04, t3.large and a root disk of at least 32 GiB. See [the layout and tradeoffs](../../plans/aws-deployment-architectures.md).

**Release prerequisite.** Stock machines fetch and verify the signed 1.2.10 release
from GitHub. Until that release is published, supply a trusted, clean `PreparedAmi`
built from the matching revision. Include cloud-init, a running SSM Agent, Python
3.11+ with boto3, curl, Docker, the [host prerequisites](../../README.md#requirements-and-limits)
and `/usr/local/bin/nca`. Use a single root EBS volume and no prior cluster identity.
On Resilient, build `nca` with the matching AWS helper digest in
`NCA_AWS_IMAGE=repository@sha256:...`. The zone policy requires the built-in helper.
The installer passes your prepared AMI to the same worker job that scales out the
cluster. For stock images, extra workers use their controller's release version.
The installer runs the CLI directly without downloading an SDK. Prepare private
mirrors and update sources for restricted networks.

## Choose a network

With no network parameters, Small creates a VPC and a public subnet for its single
combined host. Resilient creates one public and one private subnet per zone.
Only the application NLB and NAT gateways use the public subnets. The machines
have private addresses. One internal NLB fronts the controllers. Each network uses
`10.74.0.0/16`. Plan address space before connecting it to other networks.

```sh
aws cloudformation deploy --stack-name prod --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/resilient.yaml --no-fail-on-empty-changes \
  --parameter-overrides WorkerMax=30 VpcId="$VPC" PrivateSubnets="$SUBNETS" \
    WorkerGroups="$GROUPS_CSV" IngressTargetGroup="$HTTPS_TARGET_GROUP"
```

* For existing Small infrastructure, supply both `VpcId` and `PublicSubnet`.
  Allow a public address and outbound internet access there. Small exposes 80 and
  443 directly. Its administration endpoint uses the host's private address.
* For Resilient, supply three comma-separated private subnet IDs in **A, B, C
  order** in distinct zones in one VPC. Readiness requires RFC 1918 addresses
  (10/8, 172.16/12 or 192.168/16). Supply at least one approved worker security group.
  Permit approved outbound access in those groups. The installer adds a private
  cluster security group for TCP and UDP 7400 and UDP 51820 between machines.
  Controllers have their own outbound group. Existing groups and routes stay intact.
* Delegate only target registration in the named groups. Use one same-account NLB
  spanning those zones with a security group. Forward TCP 443 to an instance target
  group on 443. Optionally add `HttpTargetGroup` for TCP 80 on that same NLB.
  Use preserved client addresses, no proxy protocol, a deregistration delay over
  30 seconds (90 recommended), and HTTP health checks on port 7401 at `/ready`
  matching 200 or 200–399. Allow these ports from the NLB security group in
  `WorkerGroups`. Keep 7400 private. Existing settings and other targets stay in
  place. For customer-controlled registration, use the manual workflow below.
* Ensure DNS and approved outbound access to regional SSM, SSM Messages, Secrets
  Manager, EC2, package sources, release assets, registries and app dependencies.
  The installer must contact each machine through Systems Manager before enrollment.
  Set `EgressProbe=https://...` to also require a credential-free HTTPS GET from
  each baseline host. For address allowlists record source addresses on the receiving
  server and compare with `EgressAddresses` or the expected customer addresses.
  An SSM or probe failure identifies the zone. No repair route is added.

## Connect and deploy

```sh
aws cloudformation describe-stacks --stack-name prod --query 'Stacks[0].Outputs'
```

`Endpoint` and `ClusterId` identify the private cluster. Compare the ID with your
deployment inventory before writing. Attach the stack's `AdminClientGroup` to a
trusted private runner with network access. Grant its onboarding identity read
access to the **one** secret named by `AdminSecretArn`. Supply the secret value as
`NCA_API_KEY` and the endpoint as `NCA_ENDPOINT` using your secret injector.
Never echo the value. After onboarding, issue scoped credentials for normal
[SDK deployments](../../sdk/python/README.md#connect-and-deploy). They need no
CloudFormation access. Direct app DNS to `Ingress`, the Small public IP or shared
NLB DNS name. Supply your own DNS and domain ownership.

After setup, the provider asks NCA for the missing machines. Small authorizes no
additional hosts. Resilient authorizes five, two controllers in the remaining
zones and one separate ingress worker in each zone. NCA returns a reservation,
zone and launch profile for each. The provider uses the profile to choose permissions,
network groups and load balancer targets. It records the plan before launch and
uses the reservation ID as the EC2 client token so retries reuse the same instance.

The provider uses SSM Run Command with fixed scripts. A voter claims each reservation
for its EC2 instance and writes a single-use invitation straight to Secrets Manager.
Only that instance's role session can read it. The node passes it on stdin and the
provider deletes the secret after joining. Setup output and invitations stay out
of command results and DynamoDB. The table stores progress, placement details,
cluster and machine IDs, and target ownership.
Protect the provider function, table, tags, IAM roles, Run Command permissions and
stack updates as installation administrator access.

## Operate or replace a machine

```sh
aws cloudformation deploy --stack-name prod --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/resilient.yaml --no-fail-on-empty-changes \
  --parameter-overrides Replace=wB-001
```

Repeat the original deployment with identical parameters to keep the cluster and
its ID. Change `WorkerMax` through the stack. It includes the three baseline ingress
workers and excludes controllers. Use `Replace=cA-001` to replace the first voter
or `wA-001` for its zone's ingress worker. Use a fresh suffix for the next operation.
Rotate one slot at a time. Leave at least one unused worker slot for ingress overlap,
and room for app pods to move. A full cluster waits for capacity or a higher limit.
The stack owns the baseline hosts. NCA manages extra workers only. A replacement
reserves one launch against the old machine ID. On a retry after the reservation
expires, the installer checks for a completed join before requesting a fresh claim
for the same EC2 instance. It stops if it cannot verify that instance.

A voter joins with a healthy majority. The provider waits for catch-up, starts the
old voter's drain, and requires all three intended voters to agree before removal.
A new ingress worker must serve private readiness before registration. All three zones
must have healthy replacement coverage before the old target leaves the NLB. Old
connections drain before stopping the host. The new NLB bounds this at 90 seconds,
so longer sessions should reconnect. A failed operation retains its progress and
can leave a **billable** candidate alongside the previous host. Correct the cause,
wait for CloudFormation rollback to finish and redeploy with the same replacement ID.
Never delete the installation record to force progress.

Transient zone isolation does not trigger a competing EC2 replacement. Existing hosts
can return, and cluster and NLB health determine when they serve again. Permanent host
loss requires an explicit replacement request. A replacement needs surviving quorum
and cannot override a blocked drain or recover local-only data. Small has no standby.
Use a backup for loss of its host. For a network, AMI or topology change, build and
verify the new stack alongside the old, shift traffic and drain before retiring it.

## Teardown

Back up any required state and shift traffic first. Detach the client group from
external runners. Delete each stack with `aws cloudformation delete-stack --stack-name prod`
and await `aws cloudformation wait stack-delete-complete --stack-name prod`. The
provider drains only recorded registrations and terminates the baseline and its
tagged extra workers. CloudFormation removes owned infrastructure. Leave installation
and deletion permissions in place until completion. If deletion is blocked, resolve
the reported dependency and retry. Do not retain or manually remove the provider
or its table first. Keep app-owned persistent data and backups under a separate policy.

## Without CloudFormation

Use the same [setup and join workflow](../../README.md#quickstart) on your own hosts.
For Resilient, pass `--api-name` for your private controller endpoint at setup.
From a private administrator session on the first machine, request the layout.

```sh
sudo nca --json machine plan --layout resilient --zones "$ZONES_CSV" --budget 5
```

For each placement, launch one instance in the indicated zone using the requested
profile. Claim its invitation on a voter with `sudo nca --json machine claim
--reservation "$RESERVATION" --instance-id "$INSTANCE"`. Capture the result
privately. Deliver only its `value` to that instance, then pipe it into `sudo nca join`.
For an ingress placement add `--ingress --ingress-ready "$IP:7401"`. Verify all
three votes before routing API traffic. Register only proxy-ready ingress workers
in the designated target groups.
Use private, health-checked routing to the three controllers and the
[controller role permissions](../policies/machines.json) for the AWS handler.
Deploy the bounds and private worker responder before any app.

```python
cluster.deploy(
    MachineScale(min=3, max=limit, zones=zones),
    aws.Machines(instance, subnets=private, security_groups=groups, private=True),
)
```

## Maintenance

`python3 aws-handler/stacks/render.py` bundles the audited Python and shell sources
with the repository's public release verification key. Commit the generated YAML
alongside its inputs. Both templates are self-contained. No artifact bucket,
CloudFormation macro or third-party build dependency is needed.
