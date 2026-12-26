"""The two bounded AWS stack operations in VRLT-006."""

import json
import re
import time

from botocore.exceptions import ClientError

from network import CREATE_MINUTES, Network, RESERVE


NAT_TYPE = "AWS::EC2::NatGateway"
GATEWAYS = {f"Gateway{letter}" for letter in "ABC"}
DENIAL_TAG = "nca-vrlt006-deny"
DENIAL = re.compile(r"Access\s*Denied|Unauthorized(?:Operation)?|not authorized|permission\s+denied|"
                    r"not permitted to create", re.IGNORECASE)


class InstallerFixture(Network):
    layouts = {"VRLT-006": ("installer", 4, 3, 30, False)}

    def leftovers(self):
        count = super().leftovers()
        tagged = [{"Name": "tag:nca-fixture", "Values": [self.run]}]
        # A failed stack might not have a VPC physical ID. Search the exact tag
        # as well as any known owned VPC, including its automatically created ENIs.
        vpcs = self.ec2.describe_vpcs(Filters=tagged)["Vpcs"]
        vpc_ids = {row["VpcId"] for row in vpcs}
        if self.ids.get("Network"):
            vpc = self.ids["Network"]
            if self.ec2.describe_vpcs(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Vpcs"]:
                vpc_ids.add(vpc)
        interfaces = self.ec2.describe_network_interfaces(Filters=tagged)["NetworkInterfaces"]
        interface_ids = {row["NetworkInterfaceId"] for row in interfaces}
        instances = set()
        if vpc_ids:
            filter_vpc = [{"Name": "vpc-id", "Values": sorted(vpc_ids)}]
            interface_ids.update(row["NetworkInterfaceId"] for row in
                self.ec2.describe_network_interfaces(Filters=filter_vpc)["NetworkInterfaces"])
            instances.update(row["InstanceId"] for reservation in
                self.ec2.describe_instances(Filters=filter_vpc)["Reservations"] for row in reservation["Instances"]
                if row["State"]["Name"] != "terminated")
        self.report["remaining"].update(vpcs=len(vpc_ids), interfaces=len(interface_ids), instances=len(instances))
        return count + len(vpc_ids) + len(interface_ids) + len(instances)


class InstallerNetwork(InstallerFixture):
    reserve = 2 * RESERVE

    def verify_account(self, account):
        super().verify_account(account)

        def dry_run(deny_tag):
            tags = [{"Key": "nca-fixture", "Value": "vrlt006-dry-run"}]
            if deny_tag:
                tags.append({"Key": DENIAL_TAG, "Value": "true"})
            try:
                # Private mode permits the authorization-only request without reserving an EIP.
                self.ec2.create_nat_gateway(SubnetId=account.subnets[0], ConnectivityType="private",
                    DryRun=True, TagSpecifications=[{"ResourceType": "natgateway", "Tags": tags}])
            except ClientError as error:
                return error.response["Error"]["Code"]
            raise self.stop("CreateNatGateway returned success for a DryRun request")

        untagged, tagged = dry_run(False), dry_run(True)
        if untagged != "DryRunOperation" or tagged not in ("DryRunOperation", "UnauthorizedOperation"):
            raise self.stop(f"unexpected NAT authorization preflight: {untagged}, {tagged}")
        self.denial_mode = "tagged" if tagged == "UnauthorizedOperation" else "resource-types"
        self.report["control_preflight"] = dict(without_control_tag=untagged, with_control_tag=tagged,
                                               mode=self.denial_mode)
        self.say(f"{self.job.record}: denial mode {self.denial_mode}; NAT dry-run {untagged}, {tagged}")

    def reservations(self, worst):
        # Both worst-case stack lifetimes are charged before either can start.
        # Only the positive stack starts the four machines.
        return [(self.name, worst - RESERVE), (self.name + "-denied", RESERVE)]

    def configure(self):
        super().configure()
        observed = json.loads((self.out / "local" / "ready.json").read_text())
        if not observed["all_conditions_met"]:
            raise self.stop("installer network inventory did not match all three zones")

    def after_delete(self):
        super().after_delete()
        observed = json.loads((self.out / "local" / "deleted.json").read_text())
        if not observed["all_conditions_met"]:
            raise self.stop("positive installer network has residual resources")
        self.run_denial()

    def run_denial(self):
        self.report["negative_control"] = "local/negative.json"
        control = InstallerDenial(self.job, self.root, self.client_config.region_name, self.stop, self.say)
        control.verify_account(self.account)
        control.run_control(self)


class InstallerControlOnly(InstallerNetwork):
    reserve = RESERVE

    def verify_account(self, account):
        super().verify_account(account)
        if self.denial_mode != "tagged":
            raise self.stop("the tagged NAT dry run must return UnauthorizedOperation")

    def reservations(self, worst):
        return [(self.name + "-denied", worst)]

    def run_only(self, account, run, out, worst):
        with self.reserved(account, run, out, worst):
            self.run_denial()


class InstallerDenial(InstallerFixture):
    def capture_events(self):
        created = {}
        denied = []
        failures = []
        for page in self.cf.get_paginator("describe_stack_events").paginate(StackName=self.stack):
            for event in page["StackEvents"]:
                logical, kind = event["LogicalResourceId"], event["ResourceType"]
                state, physical = event["ResourceStatus"], event.get("PhysicalResourceId")
                if physical and kind in self.resource_types:
                    self.ids[logical] = physical
                if state == "CREATE_COMPLETE" and kind in self.resource_types:
                    created[logical] = kind
                if state != "CREATE_FAILED" or kind not in self.resource_types:
                    continue
                reason = event.get("ResourceStatusReason", "")
                failure = {"logical_resource": logical, "resource_type": kind}
                if match := DENIAL.search(reason):
                    # Preserve the authorization evidence without logging the AWS principal,
                    # resource IDs, request IDs, or encoded authorization messages.
                    failure["authorization_error"] = match[0].lower()
                    if action := re.search(r"\b(?:ec2|cloudformation):[A-Za-z]+\b", reason, re.I):
                        failure["action"] = action[0]
                    # Some providers report only HandlerErrorCode: AccessDenied.
                    # Require the tagged NAT's own creation event, and reject
                    # explicit denials of other operations such as CreateTags.
                    if kind == NAT_TYPE and logical in GATEWAYS and (self.mode == "resource-types" or
                            logical == "GatewayB" and (not action or action[0].lower() == "ec2:createnatgateway")):
                        denied.append(failure)
                elif "cancelled" in reason.lower():
                    failure["error"] = "creation cancelled"
                else:
                    failure["error"] = "other creation failure"
                failures.append(failure)
        self.report["completed_resources"] = created
        self.report["failed_resources_events"] = failures
        self.report["gateway_authorization_denials"] = denied

    def await_rollback(self):
        deadline = time.monotonic() + 60 * CREATE_MINUTES
        while time.monotonic() < deadline:
            state = self.status()
            waiting = self.resources()
            self.capture_events()
            if state == "ROLLBACK_COMPLETE":
                self.report["rollback_observed"] = state
                # Events and EC2 inventory can lag the terminal stack status.
                if self.report["gateway_authorization_denials"] and not self.leftovers():
                    self.report["after_rollback"] = dict(self.report["remaining"])
                    return
            elif state not in ("CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS") or waiting:
                raise self.stop("control did not roll back from a denied gateway operation")
            time.sleep(10)
        if self.report.get("rollback_observed") and not self.report["gateway_authorization_denials"]:
            raise self.stop("control rolled back without a gateway authorization-denial event")
        raise self.stop("control rollback or billable-resource cleanup exceeded its deadline")

    def run_control(self, positive):
        self.name = positive.name + "-denied"
        self.run = positive.run + "-denied"
        self.filters = [{"Name": "tag:" + k, "Values": [v]} for k, v in
                        {"nca-test": "1", "run": self.run, "record": self.job.record}.items()]
        self.mode = positive.denial_mode
        self.report.update(denial_mode=self.mode, all_conditions_met=False)
        body = positive.template()
        permitted = Network.resource_types.copy()
        if self.mode == "tagged":
            self.report["tagged_gateway"] = "GatewayB"
            before, marker, remainder = body.partition("  GatewayB:\n")
            gateway, end, after = remainder.partition("  PrivateB:\n")
            properties = "Properties: {AvailabilityMode: zonal, SubnetId: !Ref PublicB, AllocationId: !GetAtt AddressB.AllocationId}"
            if not marker or not end or gateway.count(properties) != 1:
                raise self.stop("cannot identify the exact installer GatewayB properties")
            tagged = properties[:-1] + f", Tags: [{{Key: {DENIAL_TAG}, Value: 'true'}}]}}"
            body = before + marker + gateway.replace(properties, tagged) + end + after
        else:
            permitted.remove(NAT_TYPE)
            self.report["excluded_resource_type"] = NAT_TYPE
        self.say(f"{self.job.record}: creating the installer denial control ({self.mode})")
        try:
            try:
                # The topology is the installer's unmodified network. Only the chosen
                # permission control differs: GatewayB's tag or the resource type list.
                self.stack = self.create(body, permitted)
                self.await_rollback()
            finally:
                # Also recover a lost CreateStack reply, using only our exact name and tag.
                # A synchronous denial/validation error leaves no stack to roll back.
                self.finish()
                inventory = "after_delete" if self.report.get("stack") == "DELETE_COMPLETE" else "after_cleanup"
                self.report[inventory] = dict(self.report["remaining"])
            if self.report.get("rollback_observed") != "ROLLBACK_COMPLETE" or self.report.get("stack") != "DELETE_COMPLETE":
                raise self.stop("control did not reach both rollback and deletion completion")
            if any(self.report["after_rollback"].values()) or any(self.report["after_delete"].values()):
                raise self.stop("control left an installer resource")
            self.report["all_conditions_met"] = True
        except ClientError as error:
            code = error.response["Error"]["Code"]
            self.report["error"] = dict(operation=error.operation_name, code=code)
            raise self.stop(f"control AWS operation: {error.operation_name} {code}") from None
        finally:
            (positive.out / "local" / "negative.json").write_text(json.dumps(self.report, indent=2) + "\n")
