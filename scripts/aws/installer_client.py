"""A disposable, CloudFormation-denied EC2 SDK client for VRLT-010.

Called only by the budgeted full installer runner, after it verifies the
installer outputs against the physical resources and arms independent expiry.
"""
import hashlib
import io
import json
from pathlib import Path
import re
import time
import uuid
import zipfile

from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "docs/testing/1.2.9/daemon/helpers/VRLT-010/client/check.py"


def require(condition, message):
    if not condition:
        raise RuntimeError("VRLT-010 client: " + message)


def package():
    source = ROOT / "sdk/python/src"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(CHECK, "__main__.py")
        for path in sorted((source / "nabedra_container_apps").rglob("*.py")):
            archive.write(path, path.relative_to(source))
    return buf.getvalue()


def template(config, bundle, digest, subnet, group, ami, root_device, tags):
    # No keys, presigned links or runner environment on the host. Bootstrap
    # can wait for instance profile propagation, but invokes the check once.
    bootstrap = f"""#!/bin/bash
set -eu
umask 077
ulimit -c 0
shutdown -h +13
exec >/dev/null 2>&1
python3 - <<'PY'
import boto3, hashlib, pathlib, time
for attempt in range(20):
    try:
        s3 = boto3.Session(region_name='us-east-1').client('s3')
        data = s3.get_object(Bucket={config['bucket']!r}, Key={bundle!r})['Body'].read()
        break
    except Exception:
        if attempt == 19:
            raise
        time.sleep(3)
if hashlib.sha256(data).hexdigest() != {digest!r}:
    raise SystemExit(1)
pathlib.Path('/run/installer-client.zip').write_bytes(data)
PY
python3 /run/installer-client.zip <<'INPUT'
{json.dumps(config)}
INPUT
"""
    s3 = "arn:aws:s3:::" + config["bucket"] + "/"
    permissions = [
        dict(Effect="Allow", Action="secretsmanager:GetSecretValue", Resource=config["secret"]),
        dict(Effect="Allow", Action="s3:GetObject", Resource=s3 + bundle),
        dict(Effect="Allow", Action="s3:PutObject", Resource=s3 + config["report"]),
        dict(Effect="Deny", Action="cloudformation:*", Resource="*"),
    ]
    role = dict(AssumeRolePolicyDocument=dict(Version="2012-10-17", Statement=[
        dict(Effect="Allow", Principal=dict(Service="ec2.amazonaws.com"), Action="sts:AssumeRole")]),
        Policies=[dict(PolicyName="OneInstallation",
                       PolicyDocument=dict(Version="2012-10-17", Statement=permissions))])
    host = dict(ImageId=ami, InstanceType="t3.small", IamInstanceProfile={"Ref": "Profile"},
                InstanceInitiatedShutdownBehavior="terminate", UserData={"Fn::Base64": bootstrap},
                MetadataOptions=dict(HttpTokens="required", HttpPutResponseHopLimit=1),
                Tags=tags, PropagateTagsToVolumeOnCreation=True,
                NetworkInterfaces=[dict(DeviceIndex="0", SubnetId=subnet, GroupSet=[group],
                                        AssociatePublicIpAddress=config["layout"] == "small",
                                        DeleteOnTermination=True)],
                BlockDeviceMappings=[dict(DeviceName=root_device, Ebs=dict(
                    VolumeType="gp3", VolumeSize=20, DeleteOnTermination=True, Encrypted=True))])
    # Never signal this wait. A lost runner still leaves a bounded stack.
    return json.dumps({"Resources": {
        "Role": dict(Type="AWS::IAM::Role", Properties=role),
        "Profile": dict(Type="AWS::IAM::InstanceProfile", Properties=dict(Roles=[{"Ref": "Role"}])),
        "Client": dict(Type="AWS::EC2::Instance", Properties=host),
        "Handle": dict(Type="AWS::CloudFormation::WaitConditionHandle"),
        "Expiry": dict(Type="AWS::CloudFormation::WaitCondition",
                       Properties=dict(Handle={"Ref": "Handle"}, Timeout="870")),
    }})


def inventory(cf, stack):
    resources = cf.describe_stack_resources(StackName=stack)["StackResources"]
    return {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources
            if r.get("PhysicalResourceId") and r["LogicalResourceId"] in ("Client", "Role", "Profile")}


def wait_for_report(cf, ec2, s3, stack, config, subnet, group, deadline, ids):
    while time.monotonic() < deadline:
        status = cf.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        if status != "CREATE_IN_PROGRESS":
            failures = []
            for event in cf.describe_stack_events(StackName=stack)["StackEvents"]:
                if event["ResourceStatus"] == "CREATE_FAILED":
                    # Raw reasons can reveal account IDs or encoded messages.
                    action = re.search(r"\b(iam|ec2|s3):[A-Za-z]+\b", event.get("ResourceStatusReason", ""))
                    failures.append(event["LogicalResourceId"] + (" " + action[0] if action else ""))
            raise RuntimeError("VRLT-010 client stack execution " + status + " " + ",".join(failures))
        ids.update(inventory(cf, stack))
        if "Client" in ids and "interface" not in ids:
            rows = ec2.describe_instances(Filters=[dict(Name="instance-id", Values=[ids["Client"]])])
            for reservation in rows["Reservations"]:
                for host in reservation["Instances"]:
                    if host["State"]["Name"] != "running":
                        continue
                    ids["interface"] = host["NetworkInterfaces"][0]["NetworkInterfaceId"]
                    ids["disk"] = host["BlockDeviceMappings"][0]["Ebs"]["VolumeId"]
                    require(host["SubnetId"] == subnet and [g["GroupId"] for g in host["SecurityGroups"]] == [group]
                            and bool(host.get("PublicIpAddress")) == (config["layout"] == "small")
                            and host["IamInstanceProfile"]["Arn"].split("/")[-1] == ids["Profile"]
                            and host["MetadataOptions"]["HttpTokens"] == "required", "unexpected EC2 placement")
        if "interface" in ids:
            try:
                result = s3.get_object(Bucket=config["bucket"], Key=config["report"])
            except s3.exceptions.NoSuchKey:
                pass
            else:
                report = json.loads(result["Body"].read(65536))
                expected = hashlib.sha256(f"{ids['Role']}/{ids['Client']}".encode()).hexdigest()
                sessions = [r["role_session_sha256"] for r in report["checks"] if "role_session_sha256" in r]
                report["verified_ec2_sessions"] = sessions == [expected, expected]
                report["placement_verified"] = True
                return report
        time.sleep(5)
    raise TimeoutError("VRLT-010 client report deadline")


def cleanup(session, cf, ec2, stack, name, tags, ids, deleting):
    # Recover a lost create response only by exact name AND ownership tags.
    if not stack:
        try:
            row = cf.describe_stacks(StackName=name)["Stacks"][0]
        except ClientError as error:
            if error.response["Error"]["Code"] == "ValidationError" and "does not exist" in str(error):
                return {"stack": "not created"}
            raise
        require(all(tag in row["Tags"] for tag in tags), "unrelated client stack")
        stack = row["StackId"]
    ids.update(inventory(cf, stack))
    iam = session.client("iam")
    end = time.monotonic() + 300
    requested = False
    while time.monotonic() < end:
        state = cf.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        require(state != "DELETE_FAILED", "stack deletion failed")
        if state == "DELETE_COMPLETE":
            managed = {"AWS::IAM::Role", "AWS::IAM::InstanceProfile", "AWS::EC2::Instance"}
            rows = cf.list_stack_resources(StackName=stack)["StackResourceSummaries"]
            removed = {}
            for row in rows:
                if row["ResourceType"] in managed and row.get("PhysicalResourceId"):
                    require(row["ResourceStatus"] == "DELETE_COMPLETE", "client resource retained")
                    removed[row["LogicalResourceId"]] = row["PhysicalResourceId"]
            require(all(removed.get(k) == ids[k] for k in ("Role", "Profile", "Client") if k in ids),
                    "resource deletion not confirmed")
            ids.update(removed)
            owned = [dict(Name="tag:nca-sdk-client", Values=[name])]
            hosts = ec2.describe_instances(Filters=owned)["Reservations"]
            if "Client" in ids:
                hosts += ec2.describe_instances(Filters=[dict(Name="instance-id", Values=[ids["Client"]])])["Reservations"]
            active = [h for r in hosts for h in r["Instances"] if h["State"]["Name"] != "terminated"]
            disks = ec2.describe_volumes(Filters=owned)["Volumes"]
            if "disk" in ids:
                disks += ec2.describe_volumes(Filters=[dict(Name="volume-id", Values=[ids["disk"]])])["Volumes"]
            enis = ec2.describe_network_interfaces(Filters=[
                dict(Name="group-id", Values=[ids["group"]])])["NetworkInterfaces"]
            if "interface" in ids:
                enis += ec2.describe_network_interfaces(Filters=[
                    dict(Name="network-interface-id", Values=[ids["interface"]])])["NetworkInterfaces"]
            objects = 0
            denied = []
            for key, call, field in (("Role", iam.get_role, "RoleName"),
                                     ("Profile", iam.get_instance_profile, "InstanceProfileName")):
                if key in ids:
                    try:
                        call(**{field: ids[key]})
                        objects += 1
                    except ClientError as error:
                        code = error.response["Error"]["Code"]
                        if code in ("AccessDenied", "AccessDeniedException"):
                            denied.append(call.__name__)
                        elif code != "NoSuchEntity":
                            raise
            # A detached disk already deleting need not keep the installer
            # running. Its exact ID must disappear before the next layout.
            if not (active or enis or objects) and all(
                    d["State"] == "deleting" and not d["Attachments"] for d in disks):
                deleting.update(d["VolumeId"] for d in disks)
                return dict(stack=state, active=0, volumes=len(deleting), interfaces=0,
                            deleted_physical_ids_matched=sorted(removed),
                            iam_inventory="ListStackResources and runner IAM reads where authorized",
                            runner_iam_reads_denied=denied)
        elif state not in ("DELETE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS") and not requested:
            cf.delete_stack(StackName=stack)
            requested = True
        time.sleep(5)
    raise TimeoutError("VRLT-010 client cleanup incomplete")


def run_client(session, layout, run, ami, bucket, prefix, subnet, outputs, hosts, deadline, say, *,
               account_id, admin_id, deleting):
    require(session.region_name == "us-east-1" and layout in ("small", "resilient", "customer")
            and re.fullmatch(r"nca-test-vrlt-010-[0-9a-f]{8}-" + layout[0], run)
            and prefix == "runs/" + run, "wrong region or unbound run")
    name = run + "-client"
    # The generated name carries no stack prefix. Only the verified child's
    # physical Admin ID may enter the single-resource client role and bootstrap.
    secret = admin_id
    require(re.fullmatch(r"[0-9]{12}", account_id)
            and re.fullmatch(f"arn:aws:secretsmanager:us-east-1:{account_id}:secret:"
                             r"Admin-[A-Za-z0-9]{12}-[A-Za-z0-9]{6}", secret)
            and secret == outputs["AdminSecretArn"]
            and str(uuid.UUID(outputs["ClusterId"])) == outputs["ClusterId"]
            and outputs["Ingress"] == outputs["AppDns"], "unverified installer output")
    expected = {}
    for host in hosts:
        slot = {t["Key"]: t["Value"] for t in host["Tags"]}["nca-slot"]
        expected[host["InstanceId"]] = (slot, host["Placement"]["AvailabilityZone"])
    slots = ["cA"] if layout == "small" else ["cA", "cB", "cC", "wA", "wB", "wC"]
    require(sorted(s for s, _ in expected.values()) == slots, "incomplete installer fleet")
    cf, ec2, s3 = (session.client(service) for service in ("cloudformation", "ec2", "s3"))
    folder = prefix + "/client/"
    bundle, report_key = folder + "sdk.zip", folder + "report.json"
    config = dict(layout=layout, client_stack=name, cluster=outputs["ClusterId"], endpoint=outputs["Endpoint"],
                  ingress=outputs["Ingress"], secret=secret, hosts=expected, bucket=bucket, report=report_key)
    tags = [{"Key": k, "Value": v} for k, v in {"nca-test": "1", "record": "VRLT-010", "run": run,
            "nca-fixture": run.rsplit("-", 1)[0], "nca-sdk-client": name}.items()]
    data = package()
    group = outputs["AdminClientGroup"]
    root = ec2.describe_images(ImageIds=[ami], Owners=["self"])["Images"][0]["RootDeviceName"]
    body = template(config, bundle, hashlib.sha256(data).hexdigest(), subnet, group, ami, root, tags)
    require(not s3.list_objects_v2(Bucket=bucket, Prefix=folder)["KeyCount"], "client prefix already used")
    stop = min(deadline, time.monotonic() + 840)
    require(stop > time.monotonic() + 60, "insufficient remaining lifetime")
    ids = dict(group=group)
    stack = None
    try:
        s3.put_object(Bucket=bucket, Key=bundle, Body=data)
        try:
            stack = cf.create_stack(StackName=name, TemplateBody=body, Tags=tags, ClientRequestToken=name,
                                    TimeoutInMinutes=15, OnFailure="ROLLBACK", Capabilities=["CAPABILITY_IAM"])["StackId"]
            result = wait_for_report(cf, ec2, s3, stack, config, subnet, group, stop, ids)
            if not result["passed"] or not result["verified_ec2_sessions"]:
                say("SDK client observations " + json.dumps(result))
                raise RuntimeError("VRLT-010 SDK client checks failed")
        finally:
            removed = cleanup(session, cf, ec2, stack, name, tags, ids, deleting)
            say("SDK client cleanup " + json.dumps(removed))
    finally:
        try:
            s3.delete_object(Bucket=bucket, Key=bundle)
        finally:
            s3.delete_object(Bucket=bucket, Key=report_key)
        require(not s3.list_objects_v2(Bucket=bucket, Prefix=folder)["KeyCount"], "client objects remain")
    return dict(result, cleanup=dict(removed, client_objects=0))
