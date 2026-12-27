"""Shared by the local runner and its AWS-side expiration job. No imports from the checkout."""


def cleanup_image(session, run, bucket):
    from botocore.exceptions import ClientError
    try:
        return _reconcile_image(session, run, bucket)
    except ClientError as error:
        if error.response["Error"]["Code"] in {
            "DependencyViolation", "InvalidSnapshot.InUse", "InvalidAMIID.NotFound",
            "InvalidSnapshot.NotFound", "InvalidVolume.NotFound", "IncorrectState",
        }:
            raise RuntimeError("waiting for EC2 cleanup") from None
        raise


def _reconcile_image(session, run, bucket):
    """One reconciliation pass. Retry until all independent inventories are empty."""
    import re

    if not re.fullmatch(r"nca-test-vrlt-010-[0-9a-f]{8}", run):
        raise ValueError("unexpected image run")
    ec2 = session.client("ec2")
    s3 = session.client("s3")
    filters = [{"Name": "tag:" + k, "Values": [v]} for k, v in
               (("nca-fixture", run), ("nca-image", "1"), ("nca-test", "1"), ("run", run))]

    def unique(rows, key, role):
        selected = []
        for row in rows:
            tags = {t["Key"]: t["Value"] for t in row["Tags"]}
            if (tags.get("role") != role or tags.get("Name") != run + "-" + role
                    or tags.get("record") != "VRLT-010"):
                raise RuntimeError("image ownership mismatch")
            selected.append(row[key])
        if len(selected) > 1:
            raise RuntimeError("ambiguous image resource")
        return selected

    def machines(criteria):
        return [i for r in ec2.describe_instances(Filters=criteria)["Reservations"]
                for i in r["Instances"] if i["State"]["Name"] != "terminated"]

    # Tags and a unique EC2 client token survive a lost RunInstances response.
    active = machines(filters)
    for role in ("builder", "probe"):
        own = [i for i in active if i.get("ClientToken") == run + "-" + role]
        ids = unique(own, "InstanceId", role)
        if ids and own[0]["State"]["Name"] != "shutting-down":
            ec2.terminate_instances(InstanceIds=ids)
    if active:
        raise RuntimeError("waiting for image hosts")
    disks = ec2.describe_volumes(Filters=filters)["Volumes"]
    for disk in disks:
        role = next(t["Value"] for t in disk["Tags"] if t["Key"] == "role")
        if role not in ("builder", "probe"):
            raise RuntimeError("unexpected image disk")
        unique([disk], "VolumeId", role)
        if disk["State"] == "available" and not disk["Attachments"]:
            ec2.delete_volume(VolumeId=disk["VolumeId"])
    # Detached DeleteOnTermination disks can remain visible for many minutes.
    # Only overlap that terminal state with AMI, snapshot and bundle removal.
    if (any(d["Attachments"] or d["State"] != "deleting" for d in disks)
            or ec2.describe_network_interfaces(Filters=filters)["NetworkInterfaces"]):
        raise RuntimeError("waiting for image disks and interfaces")
    images = ec2.describe_images(Owners=["self"], Filters=filters)["Images"]
    snapshots = ec2.describe_snapshots(OwnerIds=["self"], Filters=filters)["Snapshots"]
    ids = unique(images, "ImageId", "prepared")
    snaps = unique(snapshots, "SnapshotId", "prepared")
    if snaps:
        if snapshots[0]["Description"] != run + "-prepared" or ec2.describe_snapshot_attribute(
                SnapshotId=snaps[0], Attribute="createVolumePermission")["CreateVolumePermissions"]:
            raise RuntimeError("unexpected or shared image snapshot")
    if ids:
        image = images[0]
        if (image["Name"] != run + "-prepared" or image["Public"]
                or ec2.describe_image_attribute(ImageId=ids[0], Attribute="launchPermission")["LaunchPermissions"]
                or [x["Ebs"]["SnapshotId"] for x in image["BlockDeviceMappings"] if "Ebs" in x] != snaps):
            raise RuntimeError("unexpected or shared prepared image")
        if machines([{"Name": "image-id", "Values": ids}]):
            raise RuntimeError("waiting for all consumers of prepared image")
        ec2.deregister_image(ImageId=ids[0])
        raise RuntimeError("waiting for image deregistration")
    if snaps:
        ec2.delete_snapshot(SnapshotId=snaps[0])
        raise RuntimeError("waiting for image snapshot deletion")
    prefix = f"runs/{run}/image/"
    objects = s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
    for obj in objects:
        if obj["Key"] != prefix + "bundle.tgz":
            raise RuntimeError("unexpected object in prepared image prefix")
        s3.delete_object(Bucket=bucket, Key=obj["Key"])
    if objects:
        raise RuntimeError("waiting for image bundle removal")
    if disks:
        raise RuntimeError("waiting for image disk deletion")
    return True
