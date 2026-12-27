# AWS rollout attempts

The [frozen records](README.md) start with two attempts each. Log exceptions here before resuming a check or beginning a fix. Evidence records ordinary first runs. In the first VRLT-005 and VRLT-008 tracebacks, `<checkout>` replaces the local working directory.

| Record | Work already run | Decision before proceeding | Remaining after the planned work |
| --- | --- | --- | --- |
| VRLT-010 | Attempt 1 on `c4f731583`. Template lint ended at Resilient warnings with exit 4 before the Python check started. | Finish only the unstarted offline renderer and input checks in an isolated fixture. Do not repeat lint or contact AWS. | 1 |
| VRLT-004 | Attempt 1 stopped at import before any launch. The harness resolved the virtual environment interpreter to system Python. | One attempt left. Keep the environment interpreter path and run the failed launch fixture once. No product change. | 0 |
| VRLT-008 | Attempt 1 confused a nested Python command during host preparation with the node command. No traffic assertions ran. | One attempt left. Correct the simulator’s command selection and run the failed provider lifecycle scenario once. | 0 |
| VRLT-005 | Attempt 1 observed three simulated launches. Teardown stopped because the simulated workers lacked the handler ownership label. | One attempt left. Reconstruct the disposable fixture, add the missing worker label and finish teardown, snapshots and route refusal. | 0 |
| PYRLT-001 | Run 51954670204 reached the unknown-zone control but the daemon lacked its test metadata endpoint. | One attempt left. Check the serialized fixture configuration, set the fixture explicitly and run only the failed control. Preserve the first packaged comparisons. | 0 |
| VRLT-011 | Run 51955714536 stopped reading Docker registry configuration before NCA setup. | One attempt left. Handle the empty fixture configuration and run the failed scenario once. | 0 |
| VRLT-003 | The original build coordinator stopped before any machine launched. After successful build dispatch the first AWS attempt stopped in a legacy fixture at the removed install command. | One attempt left. Adapt the fixture to setup and join on 1.2.9, then run only this failed scenario once. | 0 |
| VRLT-012 | AWS attempt 1 stopped because the metadata container occupied the cluster fixture’s reserved name prefix. No cluster formed. | One attempt left. Isolate that container and use explicit metadata settings, current setup and join commands. Run the interrupted scenario once. | 0 |

## Second round

The owner authorized two fresh attempts on each of the ten open records. Keep the existing rubric, earlier evidence and all four passes. Only a new observation can change a verdict.

| Record | Left at start | Work authorized before the first attempt |
| --- | --- | --- |
| VRLT-002 | 2 | Spread a bounded runner job over the three existing subnets. Check the real voters, ingress workers, pod placement, replacement and partition control. |
| VRLT-003 | 2 | Repair the unavailable registry manifest in the isolated placement fixture. Run the previously unreached distribution, shortage, safety and rejection checks. |
| VRLT-004 | 2 | Check private EC2 launches once a real private route and safe cleanup are available. |
| VRLT-005 | 2 | Exercise the dedicated customer network and isolated route fault only after verifying ownership and rollback. |
| VRLT-006 | 2 | Exercise gateway creation and rollback when the runner can provision and account for the network. |
| VRLT-007 | 2 | Exercise the live ingress replacement sequence with a real delegated group. |
| VRLT-008 | 2 | Exercise real NLB health and draining on both paths when the test fixtures are available. |
| VRLT-009 | 2 | Run the three isolation drills when the approved runner can restore the isolated zones and track network costs. |
| VRLT-010 | 2 | Complete the previously blocked provider preflight and exercise installation and teardown when authorized infrastructure is available. |
| VRLT-013 | 2 | Verify actual migration when both test clusters, traffic control and single-writer storage are available. |

| Record | Left before next work | Observation or decision |
| --- | --- | --- |
| VRLT-010 | 1 | The offline provider preflight accepted the selected network and rejected an omitted subnet. Reserve the last attempt for the live test. |
| VRLT-009 | 2 | For the three live zone drills use the new three-subnet runner and isolated host-level network cuts on its own EC2 machines. Use real tagged zonal volumes. No customer network changes. |
| VRLT-013 | 2 | For operator-managed migration use the same three-zone runner, private ingress machines, a shared traffic manager and an independent durable data owner. No change to the live installer or NLB requirements in other records. |
| VRLT-004 | 2 | Verify the actual network reads from the runner’s helper role and check the three delegated subnet routes with the shipping validator. Stop before worker launch if the private path is absent. |
| VRLT-002 | 1 | Eight EC2 identities and three zones were verified. An additional wait for overall coverage timed out before the write checks. Capture actual health, scale and machine details, verify the required placements and run every independent quorum and refusal check. |
| VRLT-009 | 1 | AWS attached the first zonal disk, then the fixture requested initialization with the wrong credential. Use the supported external volume responder contract, verify each new disk before use, and run the unreached isolation drills. |
| VRLT-003 | 1 | Scale, shortage, limits, statuses, invalid zones and drain passed. The signed update retired a covered copy but showed no completed worker in 420 seconds. Investigate update preparation under an active zone policy. Fix only a demonstrated cause and rerun the missing update observation once. |
| VRLT-009 | 1 | Within the same pending second attempt, fix the zonal status report. The live cluster API confirmed three voters while the spread report used a vacant metadata key and returned 0/0. Keep voting, membership writes, worker counting and upgrades untouched. Verify the 3/3 → 2/3 → 3/3 transition in each drill. |
| VRLT-002 | 0 | All required observations passed, including voter replacement, three-zone pod placement and refusal with one vote. The command exited 1 on the separate zone-report inconsistency tracked in VRLT-009. |
| VRLT-004 | 1 | The helper preflight stopped before network reads because the fixture omitted the local SDK import path. Validate all imports in an isolated Linux checkout, then complete the delegated role and route check. |
| VRLT-003 | 0 | PASS. An occupied worker updated after its replacement was ready, retirement and stop. All three zones retained coverage. |
| VRLT-004 | 0 | The EC2 helper could see all three delegated subnets. AWS refused all three required network reads. No worker launch was attempted. |
| VRLT-009 | 0 | Three real voters, 3/3/3 ready replicas and all health checks were observed. The external responder stopped during disk preparation. No isolation ran. The final inventory had no remaining test volumes or machines. |
| VRLT-013 | 2 | The migration criterion calls for a real AWS traffic switch. The operator journey allows “the installer or my own tools.” Exercise the latter using private EC2 ingress workers, a shared operator load balancer and a separate durable writer. This gives no credit toward AWS NAT, NLB lifecycle, worker provisioning or CloudFormation tests. |
| VRLT-013 | 1 | The first runner stopped after package installation. Root could not write the user-owned temporary Docker configuration in /tmp. Correct the file ownership in the runner, preserve host protections and run the unreached cutover once. |
| VRLT-013 | 0 | All three EC2 ingress machines had private addresses only. The first Small app did not reach Ready within 180 seconds. The traffic shift, writer history and rejection control remain unobserved. |

### AWS identity correction

The first local inventory used the `nca-test` stack's Tester identity in us-east-1. It was denied QA stack, load balancer and network reads. The [live helper](daemon/evidence/rollout/VRLT-004.md) separately read all three subnets but was denied the other three network reads.

The owner specified the Nabedra environment credentials. STS confirmed a different IAM user in the same AWS account and region. Under that identity, the runner inventory succeeded. The test VPC contained three public subnets sharing an internet gateway route, no private subnets, gateways for NAT, VPC endpoints, load balancers or target groups. Both installer templates passed AWS validation. EC2 returned `DryRunOperation` for creating a route table, subnet, NAT gateway and address. This demonstrates authorization for those requests only. It does not establish that the resources were created or that a controller has the same access.

| Record | Left | Required before a live run |
| --- | --- | --- |
| VRLT-005 | 2 | An approved three-zone customer egress fixture with route inspection, an isolated fault and restoration. |
| VRLT-006 | 2 | An authorized installer stack with gateway and address inventory, cost accounting and rollback under a denied provisioning operation. |
| VRLT-007 | 2 | A live delegated target group with replacement, health and drain access. |
| VRLT-008 | 2 | Both installer and customer NLB paths, with registration, inspection, connection testing and cleanup. |
| VRLT-010 | 1 | Installer authority, a prepared candidate image, reachable private APIs, customer resources and bounded teardown. |

At the identity change, no live runs had been dispatched for these five records. The offline provider preflight for VRLT-010 counts above. The runner reported zero machines and the account had zero available test-tagged volumes. The runner's December estimate moved from $35.27 to $36.47 of $100.

| Record | Left at start | Work authorized with the corrected local caller |
| --- | --- | --- |
| VRLT-005 | 2 | Test scoped customer routes in an isolated network with a bounded lifetime. Snapshot before and after, interrupt only an owned route and restore it. |
| VRLT-006 | 2 | Use the installer network resources with the runner's time and cost limits. Verify local gateway addresses and cleanup. Attempt the denial control only with a safely restricted test session. |
| VRLT-007 | 2 | Use a delegated target group scoped to a disposable runner job. Require certificate renewal and live replacement evidence. |
| VRLT-008 | 2 | Verify existing and installer NLB paths only with real load balancing, health checks and cleanup. |
| VRLT-005 | 1 | PASS. All three workers used the expected local gateway. Removing the B route affected B alone. Snapshots matched after restoration and deletion left zero billable resources. |
| VRLT-006 | 1 | AWS refused a new VPC at the regional quota. Rollback and deletion left zero billable resources. This was not an IAM denial. Reserve the last attempt for genuine free capacity and a controlled permission denial. |
| VRLT-007 | 1 | The live target group rejected the implicit timeout. Explicitly set a timeout below the interval, ensure scoped resource tags, and use real zonal placement with ordinary scale bounds. Run the unreached replacement sequence once. |
| VRLT-008 | 2 | First live attempt includes the corrected installer and test target group timeout, both load balancer paths and drain controls. |
| VRLT-010 | 1 | Correct the same health check timeout in the installer source and generated template. Verify regeneration and the changed groups. Full installation requires new VPC capacity and an approved prepared AMI or signed release. |
| VRLT-010 | 0 | Both templates regenerated identically and AWS accepted the new target group settings in ValidateTemplate. No full installation was attempted without the required VPC capacity and installation image. |
| VRLT-007 | 0 | PASS. All three live replacements preserved HTTPS through a controller restart and certificate renewal. No failures in 15,198 GETs. The unready replacement never displaced a healthy target. All hosts and the NLB stack were deleted. |
| VRLT-008 | 1 | PASS. Both live NLB paths sustained the held connection, waited for drain and preserved customer settings and unrelated targets. Nine admin probes timed out. The runner verified deletion of every fixture resource. |

After the live checks on 2026-12-26, the NCA test runner reported zero machines and a December estimate of $55.18 against its $100 limit. Network jobs reserve their maximum up front. The final inventory showed zero test NAT gateways, reserved addresses, volumes, load balancers, target groups or active rollout stacks. Five VPCs remained in the region, unchanged from the quota failure.

## Additional private launch attempt

| Record | Attempts left | Authorization and result |
| --- | --- | --- |
| VRLT-004 | 1 | The owner approved one additional attempt with the verified Nabedra environment credentials. Use the actual AWS handler on the local runner, private subnets in three zones and the approved cost and cleanup limits. Inspect joins, pod execution, absence of public IPv4 and NAT pool instances, both refusals and legacy compatibility. Keep all earlier evidence and frozen criteria. No additional attempts for other records. |
| VRLT-004 | 0 | PASS. Three private EC2 workers joined and ran their own pinned pods. All four legacy comparison launches matched by mode. Both refusals preceded any worker launch. The stack and all eight machines were removed. |

The final independent inventory showed no test machines, NAT gateways, reserved addresses, volumes, network interfaces, launch templates or active rollout stacks. The December runner estimate was $58.06 of $100, including the network reservation.

## Remaining rollout checks

| Record | Left at start | Scope before any fix or live attempt |
| --- | --- | --- |
| VRLT-006 | 1 | Verify capacity for one new network, then exercise the installer with three zonal gateways, three matching source addresses, full deletion and a genuine provisioning denial. Keep the existing budget, rollback timer and cleanup controls. A quota error does not count as a denial. |
| VRLT-009 | 2 | The owner authorized two fresh attempts. Preserve disk identity and blank-device safeguards, diagnose preparation, and run all three real outages with the unchanged capacity, timing, recovery and writer checks. |
| VRLT-010 | 2 | The owner authorized two fresh attempts. Establish a matching installer image and bounded runner, then check both layouts, repeat installation, both customer workflows, input refusal and cleanup. |
| VRLT-013 | 2 | The owner authorized two fresh attempts. Diagnose Small readiness, then check the live switch, concurrent requests and deploys, original writer and deliberate rejection before cutover. |

Keep all prior evidence and the frozen criteria. The monthly runner limit remains $100. Use the verified local caller. Serialize the timed drills and reuse the free VPC slot for one stack at a time.

| Record | Left at start | Decision before proceeding |
| --- | --- | --- |
| VRLT-009 | 1 | At `043f41711` the real disk passed the AWS identity, attachment, size, serial, mount, partition and signature checks. The full-device zero check stopped preparation before formatting or any outage. For the last attempt distinguish an unreadable or short device from nonzero contents. Retain the full byte check and all identity checks before any format. |

The first new recovery attempt ended with no remaining test instances or tagged volumes. The runner reported seven billed minutes and $0.33. The December estimate reached $58.39 of $100.

The last approved VRLT-009 attempt at `397508297` found nonzero bytes on a new encrypted EBS disk before any write or discard. [AWS documents that an empty EBS disk can read as pseudorandom data](https://docs.aws.amazon.com/ebs/latest/userguide/data-protection.html). The all-zero requirement in the test stopped it before formatting or isolating a zone. Both attempts are spent. The runner removed all seven machines and the disk and reported $0.34.

| Record | Left at start | Decision and result |
| --- | --- | --- |
| VRLT-010 | 1 | At `099dfa456` the test requested an app-specific key before the app existed. The change set preview accepted incomplete inputs. Use the same host denied CloudFormation and authorize the app through NCA. Exercise the exact installer rules with a real stack creation and a harmless resource section. |
| VRLT-010 | 0 | At `15794a801` AWS rejected missing worker groups. The SDK read the cluster ID through the private load balancer and a deployment reached one ready replica. An extra pod assertion stopped the check before scaling. The complete installer remains unverified. Both runs removed all owned resources. |

| Record | Left at start | Decision and result |
| --- | --- | --- |
| VRLT-013 | 1 | At `1eeae227b` Small answered HTTP 200 on the bare path but NCA added query parameters that the fixture did not recognize. Parse the route separately and check both probe URLs. |
| VRLT-013 | 0 | At `f91cb5fd8` both clusters reached Ready. The fixture sampled the replacement before the injected impairment was observable. All 523 HTTPS writes and 11 deploys on Small succeeded. |
| VRLT-013 | 1 | The owner approved one additional attempt. Observe the failed dependency and impaired zone together, confirm no traffic shift and an unchanged data owner, then restore and verify the replacement before cutover. Retain all original traffic and drain criteria. |
| VRLT-013 | 0 | At `65bed52b4` the negative control passed. All 2,736 HTTPS writes and 55 deploys succeeded on Small. The first pair served 100/100, but the second pair excluded the original healthy zone of a replica. The check stopped before shifting traffic. Each run removed its machines and disks. |

| Record | Left at start | Result |
| --- | --- | --- |
| VRLT-006 | 0 | At `1e7bc48d3` the Resilient network and three joined workers passed all positive checks. The user had no AWS console access. Both dry runs allowed the gateway, so the control restricted CloudFormation resource types. AWS returned a validation error before creating a stack. No rollback occurred. |

An empty customer simulation stack was removed to free one VPC slot. The final independent inventory confirmed the four other VPCs were unchanged. No test machines, disks, reserved addresses, NAT gateways, network interfaces, load balancers, target groups or active rollout stacks remained. The December runner estimate was $74.25 of $100, including network reservations.

## Dedicated copies for two-zone checks

The owner authorized one new attempt each for VRLT-009 and VRLT-013. The frozen criteria and earlier evidence remain unchanged. Use separate copies of the pinned app for each pair, verify actual placement and traffic, and leave the primary app ready. Run the two timed drills one at a time under the existing monthly limit.

| Record | Left at start | Authorized scope |
| --- | --- | --- |
| VRLT-009 | 1 | Verify six replicas on each surviving pair under the original load and isolate each zone in turn. Use only a newly created, encrypted, snapshot-free, single-attachment test disk with verified ownership, device identity, no writes or discards and no signatures, mounts, partitions or other claims. Remove the invalid assumption that all unused EBS blocks must read as zeros. |
| VRLT-013 | 1 | Verify all three pairs on separate test routes with the same image and data owner. Retain the real failed-verification control, HTTPS stream, repeated deployments, gradual shift, connection drain and data audit. |

## Targeted gateway rollback

| Record | Left at start | Authorized scope |
| --- | --- | --- |
| VRLT-006 | 1 | The owner attached a denial restricted to the test tag and authorized one additional attempt. Require AWS to allow an ordinary dry run and refuse its tagged equivalent. Run only the unobserved rollback control under the existing budget and lifecycle checks. Preserve the successful three-zone launch and egress evidence. |

## Targeted rollback result

| Record | Left | Observation |
| --- | --- | --- |
| VRLT-006 | 0 | PASS at `bb93d6b3a`. AWS allowed the ordinary dry run and refused the tagged one. The live stack allocated three addresses before AWS denied GatewayB. Rollback and deletion each left zero owned resources. The earlier successful three-zone launch and egress evidence stands. |

## Installer follow-up

| Record | Left at start | Authorized scope |
| --- | --- | --- |
| VRLT-010 | 1 | The owner authorized one new attempt. Check manual HTTPS and scaling from the client denied CloudFormation, and prepare full installer verification. Keep the $100 monthly cap. Installer launches require a matching clean 1.2.9 machine image and automatic cleanup. Identify any missing IAM permissions separately. Preserve prior evidence and the frozen criteria. |

## Migration result

| Record | Left | Observation |
| --- | --- | --- |
| VRLT-013 | 0 | PASS at `e2825e5da`. Each pair served 100 of 100 HTTPS requests with the primary intact. The failed verification preserved Small. All 1,981 writes and 40 deploys succeeded. Three open Small connections drained and the single writer and backup retained 1,991 rows. No machines or disks remained. |

## Manual installation result

| Record | Left | Observation |
| --- | --- | --- |
| VRLT-010 | 0 | PARTIAL_PASS at `e156afaaf`. All 23 manual observations passed, including verified HTTPS before and after scaling from one to three with CloudFormation denied. All hosts and fixture resources were removed. Full installer verification awaits a matching clean image and independent cleanup. No installer stacks or images were created. |

## Zone isolation result

| Record | Left | Observation |
| --- | --- | --- |
| VRLT-009 | 0 | PASS at `31b1e17b7`. All three pairs and all three isolations served 3,000 of 3,000 requests per window without retries. Each deploy took under 12 seconds. Placement returned to 3/3/3 within 42 seconds of healthy paths. No disk changed zone, lost data or gained another writer. |

Independent inventory after the four targeted runs confirmed the same four VPCs, the three baseline interfaces in the test VPC and no active rollout stacks or test machines, volumes, interfaces, NAT gateways, addresses, load balancers or target groups. The December runner estimate was $83.64 of $100, including network reservations.

## Full installer verification

| Record | Left at start | Authorized scope |
| --- | --- | --- |
| VRLT-010 | 2 | The owner authorized fresh attempts. Start with one coordinated round for the clean 1.2.9 image, independent expiry and cleanup, live Small and Resilient installs, identical-input repeats, and the installer on an existing customer network. Retain the successful manual and missing-input evidence. Keep the frozen criteria and $100 monthly runner limit. |

## Full installer permission preflight

| Record | Left at start of next round | Observation and scope |
| --- | --- | --- |
| VRLT-010 | 1 | At `bcf10af00` AWS denied creation of the temporary administrator secret. CloudFormation generated a name beginning with `Admin-` and omitted the stack name. Rollback and deletion left no resources. Only $0.15 was reserved. Bind the SDK client to the exact secret on the verified child stack, retain the tag and identity checks, and run the complete installers once the required grant is in place. |

## First boot and installer follow-up

| Record | Left | Observation and scope |
| --- | --- | --- |
| VRLT-010 | 0 | At `1c164891f` the updated permission check passed. A first boot of the newly prepared private image reached the pinned helper pull and stopped on line 31. The error text was unavailable. No installer ran. |
| VRLT-010 | 2 | The owner authorized two more attempts within $100. Reproduce the failed pull locally in the first round, correct the fixture, and retain the independent expiry, private first boot, exact installer and repeat checks. Verify the preceding cleanup before any new cloud allocation. |

## Deleting the installed cluster

| Record | Left at start | Observation and scope |
| --- | --- | --- |
| VRLT-010 | 1 | At `a5fc167d6` a clean first boot and the pinned pull passed. Small preserved its identity on repeat and passed all 13 SDK checks. The installer returned `terminating baseline machines - KeyError` during deletion. Correct the termination check for the installed machines without changing launch, replacement, routing or target drain. Exercise the corrected Small teardown and both outstanding Resilient installs. Preserve the $100 limit and previous reservations. |

## Resilient installer follow-up

| Record | Left at start | Observation and scope |
| --- | --- | --- |
| VRLT-010 | 0 | At `f281ff32d` Small passed including automatic removal. The new Resilient stack and its unchanged repeat passed. The SDK returned the correct cluster ID and lowercased the load balancer hostname. The check compared literal strings and stopped before deployment. |
| VRLT-010 | 1 | The owner authorized one fresh attempt for the two remaining Resilient installations within $100. Compare DNS hosts case-insensitively and keep all other endpoint and ID checks strict. Preserve the completed Small, manual and negative-control evidence. Verify the cost of the smaller test configuration before starting. Keep every earlier reservation, lifetime and cleanup check. |

## Resilient installer results

| Record | Left | Observation |
| --- | --- | --- |
| VRLT-010 | 0 | PASS at `64dc5400f` with the earlier Small, manual and missing-input evidence. The two Resilient installs passed 19 and 26 SDK checks. Both repeated without a change, served HTTPS and deleted automatically. Customer scaling placed one ready replica per zone and preserved the original network. |

The final inventory found all eight stacks and 141 entries deleted. All 16 instances terminated. Independent checks found no remaining test resources and confirmed the four original VPCs. December reservations reached $99.8046 of $100.
