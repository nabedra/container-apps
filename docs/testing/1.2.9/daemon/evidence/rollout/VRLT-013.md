# VRLT-013 — Verified cutover preserves serving and data ownership

**BLOCKED.** The required real-AWS positive cutover and the failed-verification control need a live fixture outside the current runner's provisioned topology and permissions. This is a read-only preflight of the fixture, with no AWS API invocation, installer execution or resource creation. No product attempt was made.

## Observation

- Revision `f42e32d2eb0f698cc565d8fa4340594338da2e27`. Ubuntu 26.04.1 LTS, Python 3.14.4 in a separate Linux checkout. No NCA binary built or executed, so no binary hash, remote machines or live measurements.
- `scripts/aws/setup.yaml` defines three subnets with public IPv4 assignment and a default route to an internet gateway. `scripts/aws/check` assigns machines to those subnets and restricts helper mode to one controller. The `TesterPolicy` allows `cloudformation:DescribeStacks` on the test stack only. None of the four runner roles grant CloudFormation creation, ELB creation or target registration, DNS changes, private subnet or NAT gateway creation.
- In contrast `aws-handler/stacks/small.yaml` defines a single public subnet. `aws-handler/stacks/resilient.yaml` defines three public/private pairs, three zonal NAT gateways, `Front` (public application NLB) and `Api` (internal NLB). Existing-network inputs still require private subnets, the external ingress target group and approved egress. The runner cannot provision those prerequisites for either the installer or an operator-provisioned Resilient cluster.
- [Raw preflight](assets/VRLT-013/preflight.log). Exit 2 signifies the absent live fixture. The preflight resource scanner only recognizes resources with `Type` immediately following their logical name. Consequently the raw output omits `Front`, whose `Condition` precedes `Type`; direct source inspection shows the public NLB at `aws-handler/stacks/resilient.yaml:212–221` and the internal NLB at lines 229–236. The static review does not establish actual account permissions beyond the versioned runner policy.

## Frozen criteria

| Required observation | Evidence |
| --- | --- |
| Small pinned app and persistent owner on real AWS; build Resilient alongside it | Unobserved. No AWS resources provisioned. |
| Verify both paths, shift traffic and drain the old path in order | Unobserved. No shared traffic-manager fixture or private-network path. |
| HTTPS at 10 GET/s during migration; repeat deploys every 5 s; zero request/deploy failures | Unobserved; no requests or deploys issued. |
| Written data remains present; at most one writer | Unobserved; no persistent writer, write history or stored data to inspect. |
| Negative control: fail replacement verification before shifting, original route and data owner remain | Unobserved. No live verification exercised. |

## Repeat and next check

From the record revision, run the preflight on an isolated Linux checkout:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-013/preflight.py .
```

The full check needs an authorized disposable live AWS fixture with the budget and cleanup gates extended to cover both layouts, load balancers, private-zone networking and traffic management, a trusted runner able to reach both admin endpoints, domains/certificates, approved outbound access, pinned application image, and a persistent data store with exclusive write ownership. Use the actual signed release, or matching clean `PreparedAmi` for each installer as documented in [the installers](../../../../../../aws-handler/stacks/README.md).

The owner-facing journey specifies an operator-run switch. Exercise that sequence using the chosen traffic manager and deployment entry points:

1. Start Small with the pinned image and persistent data owner. Save its cluster ID, original owner identity, image digest and initial records. Begin timestamped HTTPS requests to the serving domain at 10 GET/s and repeat deployments every 5 s; keep counters and timestamps throughout the overlap, migration and drain.
2. Build Resilient alongside Small. Verify distinct cluster IDs, one voting controller and one ready ingress worker per zone, approved outbound access and HTTPS under a separate test domain. Deploy the same image digest and verify the capacity and dependency checks while Small continues serving.
3. Run the negative control before switching production traffic. Deliberately break a replacement-path verification condition, record the failed check and verify routing still targets the original path, its request/deploy stream keeps succeeding, and the original data owner continues to be authoritative with the original records intact. Repair the fixture for the successful sequence.
4. Verify the replacement again. Keep one data owner. For a shared database retain a single write authority; for a disk transfer stop writes, fence the former writer, verify restored records and only then authorize the new writer. Save write-authorization events and verify that no intervals overlap and all required records survive.
5. Shift the serving domain gradually to Resilient, check routes and deployments on both paths and let the old connections drain before retiring Small. Continue the streams through the switch and drain, record the traffic-manager chronology, and count every request and deployment outcome. Check zero failures, record count/hash and the data-owner history. Preserve original resources until the rollback window ends and remove only resources owned by the disposable fixture.

These are live observations still required by the frozen criteria, with supporting checks from the [migration journey](../../../../../product/JOURNEYS.md). The preflight records only why the existing runner cannot supply them.

## Authorized additional round, attempt 1 of 2 (2026-12-26)

**BLOCKED.** The live runner accepted the new operator-managed fixture but failed while preparing private peers, before its record command began. No frozen sentence was observed. Both GitHub builds succeeded at revision `e288fe35c`, and the runner reported eight timed `m7i.2xlarge` machines for one minute ($0.08). It exited `machine`, with reason `could not prepare private peers`. The screened [runner results and binary hashes](assets/VRLT-013/round2-attempt1-runner-screened.json) and [machine diagnostics](assets/VRLT-013/round2-attempt1-machine-selected.txt) retain the relevant observations. A read-only post-run check found zero allocated record-tagged machines and zero remaining tagged volumes.

The first private peer received the signed Ubuntu packages, including Docker and jq, from the runner. Its `scripts/run/host.sh` then failed with `PermissionError` while `sudo python3` tried to rewrite an unprivileged user's pre-existing temporary Docker configuration in sticky `/tmp`. The main host logged the same failure. The runner stopped before the migration checker could inventory the fleet, install the pinned app, start Small or issue requests. The underlying bug was in fixture preparation. The next check is the same live operator-managed cutover after the runner's temporary file is opened by its owner.
