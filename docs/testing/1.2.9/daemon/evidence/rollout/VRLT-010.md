# VRLT-010 · Installer is optional and repeatable

**BLOCKED** · Attempt 1. Product revision `c4f73158385ee12067bfe86e0937749c72eb4a55`.
Offline WSL Ubuntu, Python 3.14 and cfn-lint 1.64.0. No installed daemon binary was exercised.

## Observations

- cfn-lint Small exit 0. Resilient reported W1030 and W1033, warning-only exit 4; they concern the blank defaults for `IngressTargetGroup` and `PrivateSubnets` used in the existing-network branches. The parameter rules exercise below confirmed these branches are unavailable with blank defaults. No lint errors were emitted.
- The generator reproduced the checked-in templates byte for byte: Small 28,445 bytes; Resilient 47,080 bytes. Both export `Endpoint`, `ClusterId` and `Ingress`. Extracted provider and node Python compile; the bundled node matches its source and the preparation shell parses and includes the public verification key.
- Evaluated the actual template assertions for all four Small and all 32 Resilient combinations of supplied and omitted network parameters. Every incomplete selection was rejected, including a selection with the existing VPC and absent required subnet or target group. All-empty selects the new VPC branch; all required inputs present selects the existing-network branch. All VPC, subnet, NAT, EIP, route, routing association and internet gateway resources encountered are guarded by `New`. This is an offline negative control over the actual generated template rules.
- Source inspection found matching setup, join, JSON status and context storage contracts in `daemon/src/cli/{setup.rs,mod.rs}`, `daemon/src/api/admin/{local.rs,info.rs}` and `daemon/src/api/client.rs`. The installer uses a saved context for recovery, requires a matching recorded cluster/machine identity, persists EC2 launch tokens, restricts target deregistration to recorded registrations, and checks for tagged autoscaled instances at teardown. These paths were inspected; their behavior on EC2 and CloudFormation remains unobserved.
- The executable bundled provider preflight fixture failed before invocation because `boto3` was absent from the isolated lint environment. No AWS request was sent. No rerun was performed.

[Raw offline output](assets/VRLT-010/offline.txt)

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