# VRLT-010 full installer preflight

This is a checklist for the outstanding part of the [record](../../rubrics/rollout.csv).
The manual runner cannot launch the complete installers. No installer creation, image creation
or permission changes are authorized by this file.

## Stop conditions before any launch

- Use an approved private, clean `PreparedAmi` for the tested source, or wait for separately approved
  preparation. For revision `e156afaaf9e799a3b1d5d19ad8264f1944bc773a`, the source trees are
  `26f1423e09f2ccb0e3b8764b4752f463cd78f9ca` (daemon) and
  `73a6a6acbe0d4595c3276bd77f0af205e086c51f` (AWS handler). Verify the build manifest, the
  actual installed binary digest and version, and a retrievable matching AWS handler image pinned
  by digest at build time with `NCA_AWS_IMAGE`. The unmodified [installer](../../../../../../aws-handler/stacks/node.py)
  deploys the built-in AWS job. The plain record build alone does not certify that prerequisite.
- The [image prerequisites](../../../../../../aws-handler/stacks/README.md) include a single EBS
  root, cloud-init, a running SSM Agent, Python with boto3, Docker and the NCA host dependencies.
  Require a fresh image without NCA state, setup output, enrollment, credentials, provisioner
  logs, or inherited machine identity. Verify these on an isolated first boot before admitting
  any machine to a cluster. No shared AMI or snapshot may be removed.
- Require a runner extension that first books the worst case against the same monthly ledger,
  including preparation, encrypted volumes, client, provider services, gateways, addresses,
  load balancers, data, snapshots and rollback time. Verify current quotas and sufficient free
  CIDRs. Use one layout at a time, with `WorkerMax=3` on Resilient. The manual fixture's
  reservation covers none of these additional launches.
- Arm and verify an independent AWS-side expiry job before creating any resources. It must
  survive loss of the local runner, bind a unique run tag and exact names to recorded physical
  IDs, and reconcile lost API replies. Use the same teardown sequence on success, failure and
  timeout. A creation timeout alone cannot delete a successful installer. The manual fixture's
  never-signaled wait condition would also prevent observing a successful install and repeat.
- Require a private SDK client for each layout with the stack's `AdminClientGroup` for
  admin access. Onboarding must use an approved injector for just the stack's `AdminSecretArn`.
  Never send runner credentials, expose the secret in shell arguments, or return secret values
  in output. Permit the app path from that client to the selected ingress. The app client
  must have no CloudFormation authority.

## Check access where it is used

The table identifies which permissions to verify and which identity uses them.
The tested local caller could not simulate IAM or list its policies and groups. None of those
diagnostic permissions is needed for NCA to deploy an app.

| Caller | Check before use |
| --- | --- |
| Runner and independent cleanup | Stack creation, inspection, change sets and deletion. For a newly approved temporary image verify scoped EC2 image creation, tagging, inspection, deregistration and snapshot deletion. The expiry job needs its own permissions for every cleanup step. |
| CloudFormation execution identity | Acknowledge `CAPABILITY_IAM`. Check role creation, inspection, tagging, inline policy management, role deletion, instance profile creation, role association and removal, profile deletion and passing the provisioner role to Lambda. Check corresponding creation, read, tagging and deletion of the network, load balancers, target groups, listeners, Lambda function, DynamoDB table and administrator secret. |
| Installer Lambda role | Check its own table reads/writes, self-invocation, EC2 inventory, tagged launch and termination, `iam:PassRole` for stack machine roles to EC2, SSM Run Command and command status. For Resilient include join-secret creation, tagging, inspection and deletion, listener and target health inspection and registration changes confined to the selected groups. |
| Installed hosts | Check SSM channels, controller writes to the stack's administrator and join secrets, and each joining role's access to its own invitation. Verify controller subnet, route, NAT and endpoint inspection against the installed roles. The test runner's role is a different caller. |
| Application client | Require its own EC2 role session and verify denial before and after the SDK operations. The NCA credential must permit both app creation and scale changes. |

For the stack execution identity, verify these IAM actions on the disposable stack resources.
The two templates define the resources. Actual permissions for their lifecycle remain unverified.

- Roles and inline policies use `iam:CreateRole`, `iam:GetRole`, `iam:TagRole`, `iam:UntagRole`,
  `iam:ListRolePolicies`, `iam:GetRolePolicy`, `iam:PutRolePolicy`, `iam:DeleteRolePolicy` and
  `iam:DeleteRole`.
- Profiles use `iam:CreateInstanceProfile`, `iam:GetInstanceProfile`, `iam:AddRoleToInstanceProfile`,
  `iam:RemoveRoleFromInstanceProfile` and `iam:DeleteInstanceProfile`.
- Restrict `iam:PassRole` separately to the provisioner role for Lambda and, inside the provisioner,
  to the machine roles for EC2. A successful stack network check cannot establish either handoff.

The expected roles are in [base](../../../../../../aws-handler/stacks/base.yml.in),
[delegation](../../../../../../aws-handler/stacks/delegate.yml.in),
[hosts](../../../../../../aws-handler/stacks/roles.yml.in) and
[scaling](../../../../../../aws-handler/stacks/scaler.yml.in).

## Observations to collect

1. Deploy the exact Small template, then separately Resilient with a new VPC, then Resilient
   against a dedicated customer VPC with three private subnets, worker security groups and an
   existing HTTPS target group. Record the customer inventory before starting. Check the
   selected resources against actual EC2 placement, listener and target registration.
2. Record endpoint and cluster ID from outputs and compare both to the private SDK session.
   Verify the single combined host for Small. For Resilient match three voters and three
   ingress workers to EC2, one worker per zone. Observe workers=3, joining=0, max=3 and
   the actual zone policy before any app deployment.
3. Repeat each installation with identical stack, template and inputs. Require unchanged
   identity, endpoint, physical inventory and target registrations, including the provider's
   EC2 resources outside the stack resource list. An empty change set alone is insufficient.
4. Use the exact pinned app and verified HTTPS in [the manual check](aws_check.py). Deploy on
   each layout and scale from one to three on the existing customer network. Check pod image,
   app and enrolled host individually. Under Resilient's configured zone policy controllers
   are ineligible for app placement.
5. Terminate the dedicated client and verify its network interfaces detached before deleting
   the stack. Await deletion and verify absence of every owned host, volume, registration,
   interface, load balancer, gateway, address, network, provider, table, secret and IAM object.
   Verify customer resources and original targets remain unchanged before deleting the separate
   test fixture. Stop all image consumers before deregistering any run-owned temporary image
   and deleting its recorded snapshots. Keep the expiry safeguard until independent inventory
   is clear. Stop before the next layout on any unresolved resource.
