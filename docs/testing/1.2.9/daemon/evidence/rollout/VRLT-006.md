# VRLT-006 — Installer owns local NAT gateways and cleans up

**PASS.** The three-zone launch, local egress and complete deletion passed in round 2. The owner authorized one additional run of just the missing control. AWS denied GatewayB creation after reserving all three addresses. Rollback released them all.

## Tagged denial control (2026-12-26)

Candidate `bb93d6b3a435c1e03de40a8b235937773ac70205`, WSL Ubuntu, Python 3.14.4 and botocore 1.45.8. No machines or daemon binaries were needed for this control. The verified local IAM user and the test stack shared an account in `us-east-1` with four existing VPCs and no allocated addresses. The ordinary NAT dry run returned `DryRunOperation` and its tagged counterpart returned `UnauthorizedOperation`. The runner booked $1.90 against $76.74 already reserved under the $100 monthly limit. The stack retained its automatic rollback timer and 75-minute lifetime limit.

The runner submitted the same installer network at 19:38:50 UTC with only GatewayB carrying `nca-vrlt006-deny=true`. All three reserved addresses reached `CREATE_COMPLETE`. At 19:40:00.533 UTC CloudFormation reported an explicit denial of `ec2:CreateNatGateway` on GatewayB and cancelled gateway creation in A and C. All three address deletions completed by 19:42:34.068 UTC.

At `ROLLBACK_COMPLETE`, before stack deletion, the inventory found zero remaining NAT gateways, addresses, disks, VPCs, interfaces and instances. It checked the stack's physical resource IDs and ownership tags, including gateway and address IDs recovered from events. The same six counts were zero after `DELETE_COMPLETE`. The runner confirmed cleanup at 19:43:14 UTC and exited 0. No IAM changes were made by the runner.

[Screened events, dry runs and both inventories](assets/VRLT-006/live-tagged-denial.json)

To reproduce only this control with authorization, verify the local caller, region and account, ensure the owner has restricted NAT creation for the control tag, and use the exact clean checkout with a fresh output directory.

```sh
scripts/aws/check run VRLT-006 --ref bb93d6b3a435c1e03de40a8b235937773ac70205 --network bb93d6b3a435c1e03de40a8b235937773ac70205 --denial-only --out /tmp/vrlt006-denial-bb93d6b3
```

## Second live attempt (round 2, 2026-12-26)

Candidate `1e7bc48d3cdf960c4497010a07d25c47a00b3b02`, daemon binary SHA-256 `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`. Four real `m7i.xlarge` EC2 machines, each with 4 CPUs and 15 GB reported by the runner. The local caller was verified against the test-account stack in `us-east-1`; the account had four VPCs and no allocated EIPs. The runner reserved $2.3868 for the positive phase and $1.9000 for the negative phase against a monthly limit of $100, with $72.07 already booked. Each machine could live for at most 30 minutes. The unchanged 29 network resources extracted from the Resilient installer were supplemented only by the two security-group fixture resources and two rollback timer resources.

| Frozen pass criterion | Live observation |
| --- | --- |
| Three NAT gateways, three reserved public addresses, one gateway in each zone, and private routes to their local gateway | Three available stack-owned NAT gateways and three distinct reserved EIP allocations. Each gateway was in its designated public subnet, each corresponding private subnet was in the same zone, and the private default route pointed to that local gateway. Every association and address matched; none of the private subnets assigned public addresses. |
| Outbound request from one worker per zone observed at its matching reserved address | Four installed daemon binaries matched the candidate hash. NCA reported three distinct active AWS workers with their real instance identities in `us-east-1a`, `us-east-1b`, and `us-east-1c`. Each worker's IMDS public IPv4 check returned 404 and each direct HTTPS request to `https://checkip.amazonaws.com/` returned the matching NAT EIP. All three comparisons passed. |
| Delete the installer stack and verify no owned NAT gateways, addresses or other billable resources remain | All four NCA installations were purged and all four machines ended. The network stack reached `DELETE_COMPLETE`. The local inventory found zero live NATs, EIPs, VPCs, subnets, route tables, interfaces, instances and runner volumes associated with the fixture. The positive cleanup passed. |
| Denied provisioning permission rolls back the stack with no partial billable installer resource or reserved address | Both authorized NAT dry-run requests, with and without the dedicated control tag, returned `DryRunOperation`. The runner submitted the identical network template with `AWS::EC2::NatGateway` omitted from its CreateStack resource-type permission list, preserving rollback. CloudFormation returned `ValidationError` synchronously. The exact negative stack was not found and separate cleanup inventory found zero gateways, addresses, disks, VPCs, interfaces and instances. No resource authorization-denial event or `ROLLBACK_COMPLETE` occurred, so the control is unverified. |

The positive network started at 19:14:36, the four EC2 machines launched at 19:17:58, and the worker check returned its positive result at 19:19:47. The worker check measured 61 seconds. The positive stack finished deletion at 19:22:08. The denial request was made at 19:22:21. The overall command exited 1 after the scoped negative cleanup. No IAM policy or other account privilege changed. This exhausted the authorized attempts for this record; it was not retried. A future authorized check would need an existing restricted installer session or the owner-provided tag-scoped NAT creation deny, confirm it with the matching dry runs, observe an explicit GatewayB provisioning denial and `ROLLBACK_COMPLETE`, and verify cleanup again.

Reproduce the exact bounded runner command after verifying the local AWS caller, region, inventory and budget in the isolated Linux checkout:

```sh
scripts/aws/check run VRLT-006 --ref 1e7bc48d3cdf960c4497010a07d25c47a00b3b02 --network 1e7bc48d3cdf960c4497010a07d25c47a00b3b02 --out /tmp/vrlt006-final-result
```

[Screened live topology, worker egress, positive cleanup and negative response](assets/VRLT-006/live-round2-attempt2.json).

## First live attempt (round 2)

Test and runner commit `f2c02a68ad2e0c70cc47e7cf6ff112f3e1de13f3`. The runner extracted the identical 29 network resources from the checked-in resilient installer, plus two fixture security resources and a bounded two-resource rollback timer. It would have started four EC2 machines, with one private worker in each of three zones. No machine launch was reached, so there is no daemon binary observation. Python 3.11.18 with boto3 and botocore 1.44.15 and PyYAML 6.0.4 was used in a separate WSL Linux checkout. Read-only preflight verified the intended IAM user and test account in `us-east-1`, and AWS accepted the 33-resource template through `ValidateTemplate`.

On 2026-12-26 the runner started the bounded network at 16:36:29 UTC and began cleanup at 16:36:40. The VPC creation failed with `GeneralServiceException`: the maximum number of VPCs had been reached. The Internet Gateway creation was cancelled. No intentional denial occurred. CloudFormation reached `ROLLBACK_COMPLETE`, and the runner found zero remaining owned NAT gateways, reserved addresses and disks before requesting deletion. At 16:39:09 the runner observed `DELETE_COMPLETE` and the same zero inventory. The command exited 1. No quota or IAM changes were made.

| Criterion | Live attempt observation |
| --- | --- |
| Three local NAT gateways, three reserved addresses and private default routes | Not reached because the VPC quota prevented network creation. |
| Three private worker requests matching their reserved addresses | Not reached; no workers were launched. |
| Successful installer deletion leaves no owned billable resources | Failed-network deletion left zero gateways, addresses and disks. Successful-network deletion was not observed. |
| Provisioning permission denied, rollback and no partial billable resources or reserved addresses | Rollback completed after a quota failure with zero gateways, addresses and disks. A denied required operation was not observed. The authorized readonly federation request for a restricted denial session had been refused by STS. |

The next live check requires capacity for a new VPC and an authorized mechanism for a genuine provisioning-permission denial. The second round-2 attempt remains unused. Reproduce the bounded positive check from the exact clean WSL checkout, with verified local test-account credentials and available runner budget, using:

```sh
scripts/aws/check run VRLT-006 --ref f2c02a68ad2e0c70cc47e7cf6ff112f3e1de13f3 --network f2c02a68ad2e0c70cc47e7cf6ff112f3e1de13f3 --out /tmp/vrlt006-new-result
```

[Screened live output and CloudFormation event summary](assets/VRLT-006/live-round2-attempt1.txt).

## Earlier offline attempt

Product commit `c4f73158385ee12067bfe86e0937749c72eb4a55`. Separate WSL Ubuntu checkout, Python 3 and PyYAML 6.0.3. No daemon binary is used by this check. Both checked-in installer templates were reproduced by the product renderer; the Resilient template SHA-256 is `7b5a34bb6d83a71364d8e0b3293d585b39eda0b985ed6f9cdc10aa869b2d2d0e`.

## Observations

| Frozen pass criterion | Offline observation | Still required on AWS |
| --- | --- | --- |
| Three NAT gateways, three reserved public addresses, one per zone and private default routes to the local gateway | With the new-network condition enabled, the generated CloudFormation resource graph contains exactly three zonal NAT resources and three VPC EIP resources, with distinct public subnet zone selections and corresponding same-zone private subnet, route and allocation links. The output publishes those three addresses. | Actual gateway, EIP, zone and route inventory. |
| One worker per zone records an outbound request from the matching address | The cluster's three selected subnets match the private associations; the cluster resource depends on completion of each route. The template places its gateways on subnets with an internet gateway route. | Three outbound requests and the source address observed by a receiver. |
| Stack deletion removes owned NATs, addresses and other billable resources | Reverse dependency ordering in the modeled network graph covers all 29 network resources, including all six NAT/EIP resources. The cluster resource is deleted before its egress dependencies. No network resources have retention policies. Supplying existing-network inputs instantiates zero installer EC2 network topology resources. | Actual delete completion and inventory of all owned billable resources, including those created by the custom provider. |
| Permission-denial rollback leaves no partial billable installer resource or address | Modeled denial of `CreateNatGateway` at GatewayB after a permissible partial creation of 13 network resources (including three EIPs and GatewayA). Reverse dependency ordering covers those 13 resources. | A real denied provisioning operation, stack rollback completion and inventory confirming zero remaining owned billable resources. |

The fixture availability-zone labels are synthetic. Reverse deletion models dependency order and default CloudFormation removal policies only. The model assumes deletion operations succeed; it does not execute the CloudFormation engine, validate the resource schema against AWS, exercise provider lifecycle calls or verify billing. No AWS calls were made.

## Blocker and next check

The [test runner IAM policy](../../../../../../scripts/aws/setup.yaml) permits `cloudformation:DescribeStacks` for the runner stack and does not grant installer stack creation/deletion or NAT gateway and EIP provisioning. The [AWS runner rules](../../../../../../.agents/skills/testing/aws.md) prohibit starting billable resources by another route. Once a runner is authorized and budgeted for the installer, run the frozen real-AWS scenarios, including source-address observations and denied-permission rollback with cleanup inventory. Keep deletion permissions intact during the negative control.

## Reproduction

Run in the root of a clean Linux checkout with Python 3 and PyYAML installed:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-006/check.py
```

[Raw output](assets/VRLT-006/offline.txt).
