# VRLT-010 · Installer is optional and repeatable

**BLOCKED** · Second round, attempt 1 of 2. Product revision `88a989cb414c17cfd44fa2851b3df089a38d59dc`.
The installer source and templates are unchanged from the first-round product revision `c4f73158385ee12067bfe86e0937749c72eb4a55`.
Offline WSL Ubuntu, Python 3.14 and cfn-lint 1.64.0. No installed daemon binary was exercised.

## Observations

- cfn-lint Small exit 0. Resilient reported W1030 and W1033, warning-only exit 4; they concern the blank defaults for `IngressTargetGroup` and `PrivateSubnets` used in the existing-network branches. The parameter rules exercise below confirmed these branches are unavailable with blank defaults. No lint errors were emitted.
- The generator reproduced the checked-in templates byte for byte: Small 28,445 bytes; Resilient 47,080 bytes. Both export `Endpoint`, `ClusterId` and `Ingress`. Extracted provider and node Python compile; the bundled node matches its source and the preparation shell parses and includes the public verification key.
- Evaluated the actual template assertions for all four Small and all 32 Resilient combinations of supplied and omitted network parameters. Every incomplete selection was rejected, including a selection with the existing VPC and absent required subnet or target group. All-empty selects the new VPC branch; all required inputs present selects the existing-network branch. All VPC, subnet, NAT, EIP, route, routing association and internet gateway resources encountered are guarded by `New`. This is an offline negative control over the actual generated template rules.
- Source inspection found matching setup, join, JSON status and context storage contracts in `daemon/src/cli/{setup.rs,mod.rs}`, `daemon/src/api/admin/{local.rs,info.rs}` and `daemon/src/api/client.rs`. The installer uses a saved context for recovery, requires a matching recorded cluster/machine identity, persists EC2 launch tokens, restricts target deregistration to recorded registrations, and checks for tagged autoscaled instances at teardown. These paths were inspected; their behavior on EC2 and CloudFormation remains unobserved.
- The executable bundled provider preflight fixture failed before invocation because `boto3` was absent from the isolated lint environment. No AWS request was sent. No rerun was performed.

[Raw offline output](assets/VRLT-010/offline.txt)

## Second round, attempt 1

The previously blocked bundled-provider preflight ran once and exited 0 in a separate Linux-filesystem clone of `88a989cb4`, with Python 3.14.4, boto3 1.45.8 and PyYAML 6.0.5. The extracted provider SHA-256 was `62e982123dbe1275c21459137600616128cb723e397523537b59508bbc61816b`. Earlier lint, rendering and parameter checks were not repeated. The fixture's client factory was corrected to accept the provider's `config` keyword, as in the VRLT-008 simulator.

- The bundled Resilient provider accepted exactly the three selected private subnets in three distinct availability zones, the selected cluster and worker security groups, and the existing HTTPS target group on port 443. The mock AWS read calls were verified against those specific selections, including the target group's attributes, NLB and listener.
- Removing one subnet caused the provider to refuse the network with `expected one subnet per distinct zone`. All six mocked client call histories were unchanged from before the refusal, establishing that the negative control made no additional network or other service queries. No write APIs were exposed by the fixture.
- The check used an empty process environment except for the explicit credential-file and metadata disabling settings, and denied socket network operations through a Python audit hook. No AWS request, stack operation, daemon or app deployment was exercised.

[Raw provider preflight output](assets/VRLT-010/round2-provider.txt)

## What remains

The frozen record requires real AWS creation of both layouts, repeat installation with identical identity and resources, SDK app deployment and identity readback, machine topology/counts, teardown, both customer installation variants, app deployment and scaling with CloudFormation denied, and a live negative control proving no substitute network. The runner policy in `scripts/aws/setup.yaml` grants `cloudformation:DescribeStacks` but has no CloudFormation create/delete, IAM provisioning, NAT gateway or NLB management permissions, and cannot create the private network topology. The runner instructions in `.agents/skills/testing/aws.md` prohibit bypassing these permissions and budget controls. No stack creation or deployment was attempted. Provisioning and cleanup require an authorized disposable test account or a runner with the required permission and budget gates.

## Reproduction

Use a separate Linux-filesystem clone of the revision, and copy the check script into its documented location. Create an isolated virtual environment with `cfn-lint==1.64.0` and `boto3` installed. Run each lint command once, accepting warning-only exit 4 for inspection and preserving its output, and execute the Python portion once with AWS configuration and credentials disabled. The Python process prohibits network connections and exposes only mocked AWS read APIs to the bundled provider.

```sh
cfn-lint aws-handler/stacks/small.yaml
cfn-lint aws-handler/stacks/resilient.yaml
# Inspect warning-only exit 4; errors must be recorded.
env -i PATH=/usr/bin:/bin HOME="$PWD" AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true \
    /path/to/venv/bin/python docs/testing/1.2.9/daemon/helpers/VRLT-010/check.py
```

A live run remains required after the permissions are available. One attempt remains.

To reproduce only the completed second-round preflight, use a separate Linux clone at `88a989cb4` and Python with boto3 and PyYAML installed. Copy the updated record check into the clone and run:

```sh
env -i PATH=/usr/bin:/bin HOME="$PWD" AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true \
    /path/to/venv/bin/python docs/testing/1.2.9/daemon/helpers/VRLT-010/check.py --provider-only
```
