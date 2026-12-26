# AWS deployments from one machine to three zones

Proposal based on [NCA 1.2.8](https://github.com/nabedra/container-apps/pull/879). No release assigned.

```sh
nca --context dev  deploy -f orders.dev.json  --dry-run
nca --context prod deploy -f orders.prod.json --dry-run
```

These are existing preview commands with example files. Each environment uses the
same image and its own resources. Only the operator chooses how the cluster is built.

**Support two architectures.** Choose **Small** when a host outage can interrupt the app.
Choose **Resilient** when users must keep getting responses and the team must still be able
to deploy after losing a zone. Both use the same app deployment workflow.

| What the operator chooses | Small | Resilient |
| --- | --- | --- |
| Where to run | One zone, starting with one machine | Three zones in a region, starting with six machines |
| Incoming requests | Direct to NCA ingress | One Network Load Balancer (NLB) shared across the cluster |
| Calls to the internet | Machine's public address | Private workers use one AWS NAT gateway per zone or existing approved routes |
| What a failure costs | Losing the host takes the app offline | Goal of surviving one zone loss for replicated apps with spare capacity and resilient dependencies |
| Status | Single-host baseline available in 1.2.8 | Proposed. End-to-end failover is unverified |

An environment selects a cluster, credentials and app settings. Keep that mapping in the
deployment tool or hosting service. NCA already has a cluster and an app. Neither needs
a new environment object. Bring your own cloud (BYOC) means the customer runs the cluster
in their account. They can choose either architecture. Reusing an existing network and
deploying through a hosted endpoint are independent choices.

**Read the arrows separately.** Teal shows the visitor's request and the reply, both
through ingress. Gold shows a separate connection the app starts, called egress.
For example, loading a page and returning HTML follows the teal path. If the app calls
a payment provider while building that page, only the payment call and its reply use
the gold path. [Network address translation (NAT)](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-nat-gateway.html)
lets private workers share a public address for such calls.

## 1. Small · One zone

![One host runs the controller, ingress and app. The app uses the host address for outbound calls.](../docs/designs/visor-app/system/aws-small.svg)

Start with one Linux machine as controller, ingress and worker. Expose only application
ports 80 and 443 to visitors. Restrict management and machine traffic to trusted paths.
Use one modest app copy and let eligible web apps sleep at zero. The machine still costs
money while apps sleep. Back up the cluster and application data separately.

This fits previews, development and a service whose owner accepts downtime during host
recovery. [Two live applications on one server](https://www.coryzue.com/writing/kamal-django/)
illustrate that trade. A team needing private workers can use pre-routed subnets or opt
into the current EC2 NAT pool. Neither step alone provides protection from a zone outage.
For untrusted customers, use separate isolation boundaries. A shared administrator,
app host and public entry point on one machine suits a single trusted team.

## 2. Resilient · Three zones

![A shared load balancer serves three zones. Each has a controller, private ingress worker, app copy and outbound gateway.](../docs/designs/visor-app/system/aws-resilient.svg)

The diagram shows the proposed default on a new network. The three controllers vote
together. Any two can accept a deployment. Each row shows one example request path.
Ingress can reach ready replicas across zones. The diagram omits management connections
and data stores. The NLB spans the zones and serves multiple domains for the cluster.

Use one region and three Availability Zones (AZs), isolated locations within the region.
Supply a new AWS CloudFormation template, a file operators use to create a set of AWS
resources called a stack. Keep the [single-zone template](../aws-handler/nat-network.yaml)
unchanged. The stack creates the network before the first controller boots. Keep AWS
network creation and deletion permissions out of the daemon for this setup.

| Resource | Starting layout | How it grows |
| --- | --- | --- |
| Virtual private cloud (VPC) | One public and one private subnet in each AZ | Leave address space for peak load, replacements and rolling updates |
| Controllers | Three private voting controllers, one per AZ, with capacity reserved for cluster work | Change one voter at a time. Let a replacement catch up before retiring its predecessor |
| Ingress | One private ingress worker per AZ behind one NLB shared by the cluster's domains | Add ingress targets per AZ for connections, bandwidth and latency |
| App capacity | Those three workers can also serve apps. Reserve ingress capacity and keep ordinary apps off controllers | Add ordinary private workers for pending apps. Scale replicas separately |
| Internet access | One public AWS NAT Gateway per AZ. Route each private subnet through its local gateway | Keep the reserved addresses for partner allowlists. Monitor limits and approved address changes |

Start with six machines if roles can share safely. A team needing isolation can dedicate
ingress machines and provide separate app workers. Keep the three baseline ingress workers
under the stack's control. Count them in NCA's existing worker limits. Only NCA manages
the additional app workers. A single global minimum of three cannot enforce that layout.
Do not let two systems replace the same worker. Enroll each machine with a short-lived
invitation and use a separate, restricted role for each function.

Use [AWS's production VPC pattern](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-example-private-subnets-nat.html)
with NCA handling HTTP routing. [Managed OpenShift on AWS](https://aws.amazon.com/blogs/containers/red-hat-openshift-service-on-aws-architecture-and-networking/)
also spreads three controllers across three zones. [CommBank's trading platform](https://aws.amazon.com/blogs/architecture/how-commbank-made-their-commsec-trading-platform-highly-available-and-operationally-resilient/)
illustrates why spare capacity and rehearsing a zone evacuation matter. These are precedents
for the design. NCA still has to demonstrate its own behavior.

### Using an existing network

In the diagram, replace the shared NLB with the company's compatible public or internal
load balancer. Replace the three gold gateways with the routes the company already
operates. A private application that can reach every dependency privately needs no
internet NAT gateway. Show any shared dependency that could take down all three zones.

The network team supplies private subnet IDs, security groups (traffic rules), approved
machine settings and, if needed, existing load balancer target groups. A target group
lists the machines a load balancer can send traffic to. Start with one VPC in one region
and target registration in the workload account. A central network can route to that
private entry point. Keep cross-account network administration with the customer.

- Use the routes as supplied. A subnet may already reach a NAT gateway, a central firewall
  or a private service directly. A NAT ID alone says nothing about which traffic gets there.
  Leave the routing tables, gateways, reserved addresses and private endpoints untouched.
- The customer keeps the load balancer, listeners, DNS, certificates at their edge and
  firewall policies. They can own registration too. If delegated, allow only registration
  and removal of this cluster's ingress targets in designated groups. Reject ambiguous
  ownership. Detaching a cluster must leave every other target and route intact.
- A private-only installation needs approved paths to the controllers, AWS APIs, DNS,
  registries, packages, signed releases, helper images and the app's dependencies. Use
  prepared machine images and internal mirrors where necessary, including automatic updates.
  Verify access from each zone. Never add an internet route to make setup pass.

[Experian's network](https://aws.amazon.com/blogs/networking-and-content-delivery/experian-centralized-internet-ingress-using-aws-gateway-load-balancer-and-aws-transit-gateway/)
illustrates centralized inspection in front of private applications. AWS documents
[centralized outbound routing](https://aws.amazon.com/blogs/networking-and-content-delivery/using-nat-gateways-with-multiple-amazon-vpcs-at-scale/)
and [attaching to existing target groups](https://aws.amazon.com/blogs/containers/patterns-for-targetgroupbinding-with-aws-load-balancer-controller/).
The customer remains responsible for the resilience of shared dependencies.

## What belongs outside the architecture choice

| Capability | Recommendation |
| --- | --- |
| Existing NCA EC2 NAT pool | Preserve it for private workers where a single-zone outage is acceptable. Keep it opt-in. The pool uses EC2 machines for outbound traffic and its live AWS behavior remains unverified. |
| Hosted deploy endpoint | Offer the same optional deployment service for either layout. Keep the cluster administration interface private. |
| Global content delivery network (CDN) | Let operators put an existing CDN in front of ingress. Defer building a global network, cache or traffic pricing system in NCA. |
| Existing Application Load Balancer | Support it after the TCP path, once the forwarded client identity and HTTPS behavior are verified. |

### What Vercel illustrates

[Vercel routes visitors](https://vercel.com/docs/fundamentals/infrastructure) through
a global load balancer and its CDN. A nearby access point receives the connection.
Cached content can be served without invoking the application. Its
[CDN usage](https://vercel.com/docs/manage-cdn-usage) counts requests and transfer in both
directions. [Pricing](https://vercel.com/docs/pricing) can bundle usage or charge on demand.
The customer's invoice cannot tell us which gateways handled the traffic.

For outbound connections, Vercel explicitly documents managed NAT for
[shared static IPs](https://vercel.com/docs/networking/static-ips) and a NAT gateway for
[dedicated Secure Compute networks](https://vercel.com/docs/networking/secure-compute).
This establishes those specific paths. The default outbound implementation for every
workload is unspecified here. For NCA, share the entry point across applications and
choose outbound connectivity once per environment.

## What 1.2.8 already does

| Question | What the repository supports | Gap to close |
| --- | --- | --- |
| Can I use my VPC and NAT gateways today? | [`aws.Machines("m7i.large", subnets=private, security_groups=groups)`](../sdk/python/src/nabedra_container_apps/aws.py) without `aws.Nat` or `nat=True` launches into the supplied subnets. Workers inherit working routes, including an existing gateway. | The ordinary [launcher](../aws-handler/nca_aws/launch.py) can inherit public IP settings from the subnet or launch template. It does not certify private egress or provision AWS gateways. |
| What does `nat=True` do? | It selects only routes published by the [NCA EC2 pool](../aws-handler/README.md#private-workers) and explicitly disables worker public IPv4. It conflicts with explicit worker subnets. | All routers use one public subnet. A healthy route for an occupied subnet [stays pinned](../aws-handler/nca_aws/nat.py). Extra routers help new placements on spare subnets. They cannot split one busy subnet. Replacement can change the public IP. |
| Do we support multiple zones? | The [scheduler](../daemon/src/scheduler/mod.rs) prefers different machines, then zones. [Capacity requests](../daemon/src/state/shortage.rs) prefer less occupied reported zones and can require a disk's zone. The AWS launcher accepts several subnets. | Preferences can leave a zone empty. A missing zone can disappear from the reported set. A machine without zone metadata counts as its own scheduling domain. None of these prove outage tolerance. |
| Can I use a load balancer? | An operator can put a compatible balancer in front of [NCA ingress](../docs/api/v3.md#the-ingress). NCA selects ready app copies and handles trials and certificates. | The AWS helpers do not create the balancer or manage its targets. Verify client identity, health, certificate renewal and draining through the real path. |
| Can I deploy to a private cluster? | The [leader calls the platform over HTTPS](../docs/api/v3.md#cluster-links). A scoped link can preview and update named existing apps. | A hosted endpoint and first-app provisioning are separate platform work. A deploy link cannot create arbitrary apps, change routes or grant itself permissions. |

Keep the [EC2 pool's refusal to take over existing routes](../aws-handler/nca_aws/nat_network.py).
Using an already routed network should never run that pool's route manager.

[Real AWS worker and disk runs](../docs/testing/1.2.6-aws/daemon/STATUS.md) cover earlier helpers.
The [private launch check](../docs/testing/1.2.8/daemon/evidence/nat/VNAT-001.md) and
[router check](../docs/testing/1.2.8/daemon/evidence/nat/VNAT-002.md) used simulated EC2.
Linux packet forwarding ran for real. Live AWS permissions, router throughput and recovery
times for this feature are still unknown. No production guarantee follows from those checks.

## One deploy workflow

**A developer promotes an image, keeping each environment's settings.** Select the existing
CLI context or supply the [SDK's endpoint and credentials](../sdk/python/README.md#connect-and-deploy)
for the destination. Preview, deploy and wait for readiness. Check the public or private
app URL too, since an app can be ready before its certificate works.

For example, build `orders` once. Deploy its digest, the identifier of that exact image,
to development with one copy and small CPU and memory reservations. After approval,
apply that digest to the production declaration with at least three running copies,
production limits, domain and secret bindings.
Rollback means redeploying the previous approved digest with the destination settings.
Data migrations need their own recovery plan. Do not copy development credentials or disks.

- Use separate clusters when trust, routing or availability must differ. Many previews
  can share a Small cluster with quotas. Within a cluster, change an app's resources,
  replica count and sleep policy. Labels help find apps. They provide no network boundary
  and shrinking one app cannot remove a shared gateway bill.
- For a startup, offer one authenticated HTTPS deploy endpoint on the hosting service.
  Bind the caller to a project, environment and app, as in [Railway's environment tokens](https://docs.railway.com/integrations/api).
  Accept an image reference, resolve it once, return a deployment ID and allow status reads.
  Rate-limit requests, record the caller and result, and deduplicate retries. The cluster
  pulls requests over its outbound link. Keep port 7400 and administrative credentials private.
- A trusted onboarding process creates the app from an approved template, assigns the
  domain, limits and secret bindings, and authorizes a deploy link for that app. For BYOC,
  the customer's own administrator or private pipeline does this. A self-hosted team can
  skip the hosting service entirely. The public endpoint never forwards arbitrary admin calls.
  Revocation stops further changes. Applications keep serving through a platform outage.
- For private deployments use a company runner and a private, health-checked controller
  address reachable across zones. With a new stack, provide an internal TCP load balancer
  for this path only if needed. Include its DNS name in controller certificates. On a
  leader change, retry the same request with the [same idempotency key](../docs/api/v3.md#transport)
  so that it takes effect only once.
  Validate the destination cluster before writing.

## What Resilient must guarantee

**Losing any one zone must leave a voting majority, an application path and enough
capacity to serve the agreed peak.** Report this separately for the cluster and each
app. Show which zone or dependency is missing when protection is degraded.

1. **Keep a majority.** Three voting controllers in three different zones leave two
   votes after any one loss. A two-plus-one layout across two zones loses its majority
   when the larger side fails. Existing two-zone clusters keep working but cannot
   qualify as Resilient. Keep the surviving voters and the deployment path reachable.
2. **Count real capacity.** Discover eligible zones from configured subnets, including
   empty ones. Require verified zone identities. In a healthy three-zone setup place the
   first three copies of a protected stateless service in distinct zones, then balance
   additional copies. Make the worker launcher request missing zones even if another
   zone has room. Respect limits and placement restrictions. Report a shortfall if they
   conflict. Keep singletons, sleeping apps and workloads tied to one zone clearly marked.
3. **Have room before failure.** If the peak requires six identical busy replicas, keep
   three ready per zone. The remaining six can handle the peak immediately. Also budget
   for rollout overlap, ingress, subnet addresses and outbound connections. Check the
   actual surviving capacity for each possible lost zone. Without a measured peak,
   report the observed spread and label capacity as unverified. [Avoid depending on new cloud
   capacity during the outage](https://docs.aws.amazon.com/whitepapers/latest/aws-fault-isolation-boundaries/static-stability.html).
4. **Recover safely.** Stop placing work in an impaired zone. Keep serving in the other
   two, allow replacements there and report degraded coverage. Preserve healthy replicas
   during deploys and upgrades. Block voluntary removals that would break coverage.
   When the zone recovers, verify paths, bring up replacements before draining extras
   and restore the spread gradually. Never count an in-flight launch as a ready replica.
5. **Account for data.** [EBS disks attach only in their zone](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-attaching-volume.html).
   A local or single-zone disk waits for safe recovery. Never promote another writer on
   a guess. Use a multi-zone database for replicated state or regional shared storage
   with [EFS mount targets](https://docs.aws.amazon.com/efs/latest/ug/accessing-fs.html)
   in each zone where its semantics fit. Verify dependency recovery and backups separately.
   A region-wide outage and regulatory compliance are outside this availability claim.

## Network decisions

**Start with TCP passthrough.** Use [NLB TCP listeners](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-listeners.html)
on 443 and, where needed, 80. NCA terminates the encrypted connection and keeps its
domain, certificate, trial and wake behavior. Register ingress machines only, with
client address preservation and a healthy target in each enabled zone. Restrict access
to the load balancer path. An internal service can use a customer certificate and private DNS.

Give ingress a private readiness check independent of any tenant domain or sleeping app.
It must reflect the proxy's ability to serve its routes, including when a controller
is missing. Check a representative application through the real listener separately.
Register and verify new targets before draining old connections. Bound the drain time
and document reconnects. [An NLB can send traffic to unhealthy targets when all fail](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/target-group-health-checks.html).
Keep application access controls in place even during failure.

**Reuse an Application Load Balancer (ALB) in a second step.** This is useful when
the company handles HTTPS certificates, domain rules or a web firewall at its edge.
Have the customer route the relevant hosts to a dedicated target group. Today's
[proxy](../daemon/src/ingress/proxy.rs) overwrites forwarded addresses and protocol.
Before supporting this path, isolate the trusted listener, preserve the original host,
derive the client address from the verified proxy chain, and honor the original protocol
without redirect loops. [ALB can append to a client-supplied header](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/x-forwarded-headers.html).
Reject direct access and forged headers. Specify backend encryption and who renews
each certificate. Keep this work out of the initial TCP integration.

**Keep the egress choice outside the app.** Default the new stack to
[one zonal gateway per zone](https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-basics.html)
for explicit routes and a predictable set of addresses to allowlist. Accept existing
[regional gateways](https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateways-regional.html)
through the same subnet inputs. Automatic expansion can take up to 60 minutes and send
traffic across zones meanwhile. Verify coverage before claiming independence. Where
fixed addresses matter, require the full approved set and recheck after replacement.
Use [S3 gateway endpoints](https://docs.aws.amazon.com/vpc/latest/privatelink/vpc-endpoints-s3.html)
to keep eligible transfers off NAT. Track [port allocation failures and packet drops](https://docs.aws.amazon.com/vpc/latest/userguide/metrics-dimensions-nat-gateway.html).

### Cost example

This illustration uses [AWS's Ohio example rates](https://aws.amazon.com/vpc/pricing/)
for 730 hours, one billable public IPv4 address per gateway and no credits or discounts.

| Monthly networking item | Amount in USD |
| --- | ---: |
| Small, one public address only | 3.65 |
| Three gateways at 0.045 per hour each | 98.55 |
| Three gateway addresses at 0.005 per hour each | 10.95 |
| Processing 1,000 GB through those gateways at 0.045 per GB | 45.00 |
| **Resilient outbound subtotal for this example** | **154.50** |

Regional gateways also bill per active zone. This subtotal excludes servers, disks,
[load balancers](https://aws.amazon.com/elasticloadbalancing/pricing/), their public
addresses, transfer and other services. An existing network may avoid new fixed charges
while still adding processing and transit costs. Price the target region against measured
traffic. For the EC2 pool include disks, addresses, spare capacity and operating time.
Keep pricing outside NCA.

## Delivery order

| Order | Work | Evidence needed before claiming support |
| --- | --- | --- |
| 1 | Document ordinary subnet reuse. Add an explicit private launch option to `aws.Machines`, independent of `nat=True`. Check the VPC, zones, address ranges, template, security groups and dependency paths. | Existing routes, including S3 and inspection routes, survive creation, scaling and removal unchanged. Workers get no public IP. Conflicting templates and unreachable dependencies give actionable errors without public fallback. |
| 2 | Introduce one opt-in zone policy in [machine scale](../docs/api/v3.md#machine-scale), populated by setup from the chosen subnets. Apply it in scheduling, worker launches, drains, upgrades and status. Keep AWS identifiers in the helper and ordinary zone identities in the core. | Start from empty subnets, grow and shrink, lose each zone in turn, including the leader's, then restore it. Observe votes, placement, successful deploys, surviving load and the reported limits for single-zone storage. |
| 3 | Connect existing NLB target groups and ship the new-network stack using the same private worker and target paths. Automate initial enrollment, controller replacement and ingress draining. | Through live AWS, verify role restrictions, real traffic, certificate issuance and renewal, failed targets, long connections, outbound addresses and safe stack removal. Repeat a zone loss under peak traffic and during a rollout. |
| 4 | Offer the optional hosted endpoint using existing links. This can proceed independently of the AWS work. | First app, update, rollback, revoked access, duplicate requests, platform outage and a denied attempt to deploy across environments. |
| 5 | Add existing ALB integration for customer-managed HTTPS. | Verify real private and public routes, trusted headers, certificate rotation and isolation from other listener rules. |

Before implementation, agree on the peak traffic mix, acceptable failed requests,
latency and recovery time for serving and deploying. Record them separately. Include
permission denials, quota exhaustion and a network path that fails while machines
still appear healthy. Keep live AWS validation distinct from local simulations.

### Upgrade and exit

Existing clusters keep their topology, SDK defaults and `aws.Nat` behavior through
automatic upgrades. New policy takes effect only on explicit selection after all
participants understand it. Keep mixed-version reads and writes working. Never create
billable gateways, rewrite a route or enroll a hosted service as a side effect of updating.

For a topology change, build the new path alongside the old one. Verify the destination
with a test hostname, approve all outbound addresses and move stateless traffic gradually.
Keep the old path available for rollback until connections drain. Transfer state through
an application-specific replication or restore plan with one authorized writer. Only
then [explicitly retire the old pool](../aws-handler/README.md#retire-the-pool) and remove
resources the old deployment owns. If verification fails, keep the old path serving.

Defer multi-zone EC2 router fleets, automatic route swaps, custom DNS failover and
per-app gateway controls. Revisit the router fleet only if real AWS measurements show
a material cost advantage at the required throughput and recovery time.
