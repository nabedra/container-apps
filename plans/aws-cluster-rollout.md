# Two AWS layouts · approved plan

**1.2.9 working branch.** The original design and acceptance criteria follow. See the [installer commands](../aws-handler/stacks/README.md) and [verification results](../docs/testing/1.2.9/README.md) for what has been built and observed.
See [Small](../docs/designs/visor-app/system/aws-small.svg) and [Resilient](../docs/designs/visor-app/system/aws-resilient.svg).

> I can start small, then deploy the same app to a cluster that keeps serving and accepting changes when a zone fails.

## Deploy an app

```python
# Existing app API. Same pinned image in each environment.
orders = App("orders", image=digest, port=8080)
dev.deploy(orders.replace(scale=1, routes=[dev_domain]))
prod.deploy(orders.replace(scale=3, routes=[prod_domain]))
```

## Set up the environment once

```sh
# Small · on a Linux host with Docker and NCA installed
sudo nca setup
```

```python
# Resilient · after the controllers and baseline workers have joined
prod.deploy(
    MachineScale(min=3, max=limit, zones=zones),
    aws.Machines(instance, subnets=private, security_groups=groups, private=True),
)
```

| Starting point | Who creates the infrastructure? |
| --- | --- |
| Existing infrastructure | Run setup and join yourself or through your tooling. Reuse existing routes and load balancers. |
| New AWS account or network | Optional NCA CloudFormation templates create the network, baseline machines and cluster. |
| Disposable AWS checks | Use the same templates and separately verify a customer-managed installation without CloudFormation. |

Both installations use the same NCA commands and SDK. The first controller must exist
before `prod.deploy` can start workers. Controllers never count toward the worker limit.

## What would change

### A · Start and replace machines

```text
Small            → setup once → 1 controller + ingress + worker on the same host
Resilient        → setup once → join 2 voters → join 1 ingress worker per zone
private deploys  → stable private endpoint → any reachable controller → majority
replace voter    → verify majority → join and catch up → retire old voter
retry setup      → match recorded cluster ID → resume, never form a second cluster
```

```sh
# On separate hosts. The installer supplies the private API name if there is one.
nca setup --name "$CLUSTER" --api-name "$PRIVATE_DNS"
nca join --peer "$PEER" --token-stdin                  # controller invitation
nca join --peer "$PEER" --token-stdin --ingress        # worker invitation
```

```diff
 # Proposed CLI help
- --admin-san NAME_OR_IP
+ --api-name NAME_OR_IP   Include this name or IP on the NCA API certificate.
```

Optional and repeatable. Setup covers every controller. Join adds a name only to that
controller. Keep `--admin-san` as a hidden alias and `admin_sans` on the wire. Verify
both spellings and reject a mismatched name. DNS, listening ports and app domains stay unchanged.

Deliver one-use invitations privately. Never log setup output. The installer or customer
replaces baseline machines. NCA scales extra workers. Reserve Resilient controllers for cluster work.

<details>
<summary>Optional AWS installer commands</summary>

```sh
aws cloudformation deploy --stack-name dev --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/small.yaml

aws cloudformation deploy --stack-name prod --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/resilient.yaml \
  --parameter-overrides WorkerMax=30

# Same installer on an existing network, if the operator chooses it
aws cloudformation deploy --stack-name prod --capabilities CAPABILITY_IAM \
  --template-file aws-handler/stacks/resilient.yaml \
  --parameter-overrides WorkerMax=30 VpcId="$VPC" PrivateSubnets="$SUBNETS" \
    WorkerGroups="$GROUPS_CSV" IngressTargetGroup="$HTTPS_TARGET_GROUP"
```

The installer returns the cluster endpoint and ID. Keep credentials private.
`WorkerMax` is an example. Application deploys never require CloudFormation permissions.

</details>

### B · Private workers and outbound traffic

```python
# Proposed aws-handler/nca_aws/launch.py logic
if settings.private:
    reject_conflicting_template_or_nat_pool()
    validate_subnet_and_routes_read_only()
    primary.update(DeviceIndex=0, AssociatePublicIpAddress=False)
```

```python
# sdk/python/src/nabedra_container_apps/aws.py → nca_aws/settings.py
if private and nat:
    raise invalid("private", "choose existing routes or the EC2 pool")
if private:
    settings["PRIVATE"] = "true"  # NCA_AWS_PRIVATE
# Omitted → same worker settings and fingerprint as 1.2.8
# nat=True → existing aws.Nat pool
```

```yaml
# Optional installer, new network only · repeat in zones B and C
GatewayA:
  Type: AWS::EC2::NatGateway
  Properties: { SubnetId: !Ref PublicA, AllocationId: !GetAtt AddressA.AllocationId }
OutboundA:
  Type: AWS::EC2::Route
  Properties:
    RouteTableId: !Ref PrivateTableA
    DestinationCidrBlock: 0.0.0.0/0
    NatGatewayId: !Ref GatewayA
```

Existing network → verify actual access per zone through approved gateways, firewalls or
private endpoints. Never create, rewrite or remove customer routes.

### C · Spread, scale and recover

```diff
 // daemon/src/contract/wire.rs · MachineScale
  pub min: u64,
  pub max: u64,
+ #[serde(default, skip_serializing_if = "Vec::is_empty")]
+ pub zones: Vec<String>,
```

```diff
 // daemon/src/scheduler/mod.rs · placement ranking after fit and disk constraints
- (here, zone.unwrap_or(0), s.room(&self.largest))
+ if spread_enabled {
+     (zone.unwrap_or(0), here, s.room(&self.largest))
+ } else {
+     (here, zone.unwrap_or(0), s.room(&self.largest))
+ }
```

Derive at least three verified zones from subnets, including empty ones. For replicated
stateless apps, consider the healthy zones holding the fewest copies first. If none has
room, request a worker there. Example `capacity.needed` fields for an empty zone B follow.

```json
{"required_zone":"B","preferred_zone":"B","reason":"pending","pending_pods":1}
```

```text
At max        → report the limit, preserve healthy copies, never exceed max
Drain/update  → ready replacement first → recheck coverage → retire old copy
Zone loss     → exclude impaired zone → replace on survivors → report degraded
Zone return   → verify ingress and egress → restore spread → drain excess
```

```text
Example status             A   B   C    votes    spread
Healthy                    1   1   1     3/3     covered
B lost, after replacement  2   0   1     2/3     degraded
B recovered                1   1   1     3/3     covered
```

Report unverified capacity separately. Never move a zonal disk outside its zone
or start a second writer. Singletons and sleeping apps have no continuous service guarantee.

### D · One shared application Network Load Balancer (NLB)

```yaml
# Optional installer · existing target groups keep their settings
Type: AWS::ElasticLoadBalancingV2::TargetGroup
Properties:
  VpcId: !Ref Network
  TargetType: instance
  Protocol: TCP
  Port: 443
  HealthCheckProtocol: HTTP
  HealthCheckPort: !Ref PrivateHealthPort
  HealthCheckPath: /ready
```

```python
# Proposed replacement sequence when the customer delegates registration
verify_group_and_ownership(group, new, old)
verify_proxy_ready(new)
elb.register_targets(TargetGroupArn=group, Targets=[{"Id": new}])
wait_for_healthy_target(group, new)
require_surviving_coverage()
elb.deregister_targets(TargetGroupArn=group, Targets=[{"Id": old}])
wait_for_drain(group, old)  # only then stop the old worker
```

Use durable, repeatable steps. Keep readiness private and independent of any one app.
Only NCA ingress receives public traffic. Never expose the administration port.

### E · Automatic upgrades

```text
1.2.8 → mixed versions → new version        existing apps and deploys continue
zones omitted on an old cluster             preserve behavior and wire format
old client updates existing bounds          retain any active zone policy
enable new policy                           only after all participants support it
switch architecture                         build alongside → verify → shift → drain
failed cutover                              keep old path and data owner
```

## What earns green

Each row needs PASS on every linked record, including the negative control.
Recheck existing behavior alongside the new guarantees.

| Capability | Required observation | Negative control |
| --- | --- | --- |
| Single machine | One host serves HTTPS and accepts a repeat deploy | Stop the host and observe lost service |
| Controllers and voting | Three voters in three zones. Two accept a write after losing the leader | One voter cannot commit |
| Multiple zones | Scale 3 → 6 → 3 with distributions 1/1/1 → 2/2/2 → 1/1/1 | Duplicate or unknown zones cannot qualify |
| Private workers | Launch in every zone with no public IPv4 and no EC2 NAT pool | Conflicting template launches zero workers |
| Existing NAT gateways | Match the expected outbound address per zone. Routes and gateway IDs unchanged after teardown | Broken route reports the zone without changing routes |
| Automatic NAT gateways | Three local gateways, three reserved addresses. Verify observed source addresses and cleanup | Missing permissions leave no partial billable stack after rollback |
| Ingress machines | Replace one per zone while serving HTTPS and renewing a certificate | An unready replacement cannot displace the healthy target |
| AWS load balancer | New and existing NLB paths pass HTTPS, health and a 30-second connection drain | Foreign targets survive detach. Admin access stays closed |
| Zone recovery | Run the drill below for A, B and C, restoring between losses | A disk in the lost zone waits without a second writer |
| Cluster provisioning | Create, repeat, deploy and delete both layouts with the installer. Deploy and scale on customer infrastructure with CloudFormation access denied | Incomplete customer inputs create no substitute network |

```text
Proposed drill · isolate one zone of a disposable AWS stack under load
Warm capacity       9 replicas, 3 per zone. Verify 6 can serve the test load
During isolation    10 HTTPS GETs/s × 300 s, ≥ 2,997 of 3,000 succeed within 5 s
                    Allow one retry within that deadline. Record first failures separately
                    Deploy within 120 s, verify outbound calls from both survivors
After restoration   Restore spread automatically within 10 min
Upgrade separately  Keep serving and deploying, no failed requests or deploys
```

## After approval

```text
Lead       → map existing records, freeze missing criteria, sequence A–E and decide fixes
6.3 Astra  → implementation and bug fixes, fresh agent per package
6.2 Sol    → checks and evidence, fresh agent per record in a separate clone
Effort     → lead chooses per task, from routine CLI changes to complex recovery work
Order      → compatibility first → private launches and placement → stacks and NLB → drills
Evidence   → independent records in parallel, timed work and merges one at a time
Stop       → track remaining attempts before each fix, at most two per record
Land       → one PR per package, update evidence and product marks together
```

Use the [repository checks](../.agents/skills/testing/SKILL.md) and [AWS runner](../.agents/skills/testing/aws.md).
Verify permissions, budget and cleanup for disposable networks first. Missing live AWS
evidence stays open. No release, tag or publication is part of this approval.

The [architecture notes](aws-deployment-architectures.md) cover costs and tradeoffs.
Hosted deployment, Application Load Balancer support and a multi-zone EC2 router pool
are separate follow-ups.
