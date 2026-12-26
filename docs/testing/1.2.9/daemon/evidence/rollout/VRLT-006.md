# VRLT-006 — Installer owns local NAT gateways and cleans up

**BLOCKED.** The offline part passed on the first run. The first live attempt reached AWS CloudFormation but the account's VPC quota prevented network creation. CloudFormation rolled back, and the runner verified zero residual gateways, reserved addresses and disks. The live network and permission-denial control remain unverified.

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
