"""Loopback EC2/EFS protocol double with durable state and reply-loss injection."""

from __future__ import annotations

import json
import re
import socket
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as XML


ACCESS_KEY = "TESTONLYVVOL004"
SECRET_KEY = "vvol004-local-signing-key-not-an-aws-secret"
REGION = "us-east-1"
ZONE_A, ZONE_B = "us-east-1a", "us-east-1b"
SUBNET_A, SUBNET_B = "subnet-01a", "subnet-01b"
FILE_SYSTEM = "fs-004"
ACCESS_POINTS = "/2015-02-01/access-points"


class ProviderError(Exception):
    pass


def numbered(args, prefix):
    return [value for key, value in args.items() if re.fullmatch(re.escape(prefix) + r"\.\d+", key)]


def tag_map(args):
    return {
        value: args[key.removesuffix(".Key") + ".Value"]
        for key, value in args.items()
        if re.fullmatch(r"TagSpecification\.1\.Tag\.\d+\.Key", key)
    }


def xml_fields(parent, fields):
    for key, value in fields.items():
        child = XML.SubElement(parent, key)
        if isinstance(value, dict):
            xml_fields(child, value)
        elif isinstance(value, list):
            for entry in value:
                item = XML.SubElement(child, "item")
                if isinstance(entry, dict):
                    xml_fields(item, entry)
                else:
                    item.text = str(entry)
        else:
            child.text = str(value)


def ec2_xml(action, fields):
    root = XML.Element(action + "Response", xmlns="http://ec2.amazonaws.com/doc/2016-11-15/")
    xml_fields(root, {"requestId": "vvol004-local", **fields})
    return XML.tostring(root, encoding="utf-8")


class Provider:
    def __init__(self, record, cluster_id):
        self.record = record
        self.cluster_id = cluster_id
        self.instances = {}
        self.volumes = {}
        self.access_points = {}
        self.tokens = {}
        self.mutations = []
        self.subnet_zones = {SUBNET_A: ZONE_A, SUBNET_B: ZONE_B}
        self.hide_access_points = 0
        self.hide_volumes = 0
        self.drop_after = None
        self.errors = []
        self.calls = []
        self.lock = threading.Lock()
        provider = self

        class Route(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def serve(self):
                length = int(self.headers.get("Content-Length", 0))
                try:
                    status, headers, payload = provider.dispatch(
                        self.command, self.path, self.rfile.read(length),
                        self.headers.get("Authorization", ""),
                    )
                except Exception as error:
                    provider.errors.append(f"{type(error).__name__}: {error}")
                    status, headers, payload = 500, {}, b"invalid fixture request"
                if status is None:
                    # State mutation already happened. No response bytes reached the responder.
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_DELETE = serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Route)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def dispatch(self, method, target, body, auth):
        assert f"Credential={ACCESS_KEY}/" in auth, "provider request was not signed by the fixture key"
        url = urlsplit(target)
        efs = url.path.startswith(ACCESS_POINTS)
        if method == "POST" and url.path == ACCESS_POINTS:
            action, args = "CreateAccessPoint", json.loads(body)
        elif method == "GET" and url.path == ACCESS_POINTS:
            action = "DescribeAccessPoints"
            args = {key: values[0] for key, values in parse_qs(url.query).items()}
        elif method == "DELETE" and url.path.startswith(ACCESS_POINTS + "/"):
            action, args = "DeleteAccessPoint", {"AccessPointId": url.path.rsplit("/", 1)[-1]}
        else:
            assert method == "POST" and url.path == "/", "unknown provider route"
            args = {key: values[0] for key, values in parse_qs(body.decode()).items()}
            assert args.pop("Version") == "2016-11-15"
            action = args.pop("Action")
        # Exclude bootstrap content and all request headers from records.
        safe_args = {key: value for key, value in args.items() if key != "UserData"}
        if "UserData" in args:
            safe_args["UserDataPresent"] = bool(args["UserData"])

        with self.lock:
            self.calls.append((action, safe_args))
            try:
                result, ids = getattr(self, action)(args)
            except ProviderError as error:
                code = str(error)
                self.record("provider", action, args=safe_args, error=code)
                if efs:
                    return 404, {"Content-Type": "application/json", "x-amzn-ErrorType": code}, (
                        json.dumps({"ErrorCode": code, "Message": "fixture refusal"}).encode()
                    )
                error = {"Errors": {"Error": {"Code": code, "Message": "fixture refusal"}}}
                root = XML.Element("Response")
                xml_fields(root, error)
                return 400, {"Content-Type": "text/xml"}, XML.tostring(root)
            lost = self.drop_after == action
            self.record("provider", action, args=safe_args, resource_ids=ids, reply="lost" if lost else "delivered")
            if lost:
                self.drop_after = None
                return None, {}, b""
            if efs:
                status = 204 if action == "DeleteAccessPoint" else 200
                return status, {"Content-Type": "application/json"}, b"" if status == 204 else json.dumps(result).encode()
            return 200, {"Content-Type": "text/xml"}, ec2_xml(action, result)

    def by_token(self, operation, args, create):
        token = args["ClientToken"]
        assert re.fullmatch(r"[a-f0-9]{64}", token)
        key = (operation, token)
        if key in self.tokens:
            previous, result = self.tokens[key]
            if previous != args:
                raise ProviderError("IdempotentParameterMismatch")
            return deepcopy(result)
        result = create()
        self.tokens[key] = (deepcopy(args), deepcopy(result))
        return result

    def seed_instance(self, *, event=90, shortage="sh-existing", cluster=None):
        instance = f"i-{len(self.instances) + 1:017x}"
        labels = {"nca-cluster": cluster or self.cluster_id, "nca-event": str(event), "nca-shortage": shortage}
        self.instances[instance] = {
            "instanceId": instance, "instanceState": {"code": 16, "name": "running"},
            "tagSet": [{"key": key, "value": val} for key, val in labels.items()],
        }
        return instance

    def DescribeInstances(self, args):
        assert set(args) in (
            {"InstanceId.1"},
            {"Filter.1.Name", "Filter.1.Value.1", "Filter.2.Name", "Filter.2.Value.1",
             "Filter.3.Name", "Filter.3.Value.1", "Filter.3.Value.2", "Filter.3.Value.3", "Filter.3.Value.4"},
        )
        if "InstanceId.1" in args:
            instance = self.instances.get(args["InstanceId.1"])
            if instance is None:
                raise ProviderError("InvalidInstanceID.NotFound")
            found = [instance]
        else:
            assert args["Filter.1.Name"] == "tag:nca-cluster"
            assert args["Filter.1.Value.1"] == self.cluster_id
            assert args["Filter.2.Name"] == "tag-key" and args["Filter.2.Value.1"] == "nca-shortage"
            assert args["Filter.3.Name"] == "instance-state-name"
            states = numbered(args, "Filter.3.Value")
            assert set(states) == {"pending", "running", "stopping", "stopped"}
            found = [
                i for i in self.instances.values()
                if i["instanceState"]["name"] in states
                and {"key": "nca-cluster", "value": self.cluster_id} in i["tagSet"]
                and any(t["key"] == "nca-shortage" for t in i["tagSet"])
            ]
        return {"reservationSet": [{"instancesSet": found}] if found else []}, [i["instanceId"] for i in found]

    def DescribeInstanceTypes(self, args):
        types = {
            "t3.large": (2, 8192, "x86_64"),
            "m6i.xlarge": (4, 16384, "x86_64"),
            "m7g.xlarge": (4, 16384, "arm64"),
        }
        result = []
        for name in numbered(args, "InstanceType"):
            vcpus, mib, architecture = types[name]
            result.append({
                "instanceType": name, "vCpuInfo": {"defaultVCpus": vcpus},
                "memoryInfo": {"sizeInMiB": mib},
                "processorInfo": {"supportedArchitectures": [architecture]},
            })
        return {"instanceTypeSet": result}, []

    def DescribeSubnets(self, args):
        subnets = numbered(args, "SubnetId")
        return {"subnetSet": [
            {"subnetId": subnet, "availabilityZone": self.subnet_zones[subnet]} for subnet in subnets
        ]}, subnets

    def RunInstances(self, args):
        count = int(args["MaxCount"])
        assert int(args["MinCount"]) == count > 0
        assert args["TagSpecification.1.ResourceType"] == "instance"
        labels = tag_map(args)
        assert labels["nca-cluster"] == self.cluster_id
        assert args.get("UserData"), "launch lacked an invite bootstrap"

        def create():
            ids = [self.seed_instance(event=labels["nca-event"], shortage=labels["nca-shortage"]) for _ in range(count)]
            self.mutations.append(("RunInstances", ids))
            return {"instancesSet": [self.instances[i] for i in ids]}, ids

        return self.by_token("RunInstances", args, create)

    def TerminateInstances(self, args):
        ids = numbered(args, "InstanceId")
        for instance in ids:
            self.instances[instance]["instanceState"] = {"code": 48, "name": "terminated"}
        self.mutations.append(("TerminateInstances", ids))
        return {"instancesSet": [{"instanceId": i} for i in ids]}, ids

    def seed_volume(self, *, size=2, attached=None, logical="vol-logical"):
        volume = f"vol-{len(self.volumes) + 1:017x}"
        assert volume not in self.volumes
        self.volumes[volume] = {
            "volumeId": volume, "size": size, "availabilityZone": ZONE_A,
            "status": "in-use" if attached else "available",
            "attachmentSet": [] if not attached else [
                {"instanceId": attached, "volumeId": volume, "status": "attached", "device": "/dev/sdf"}
            ],
            "tagSet": [{"key": "nca-cluster", "value": self.cluster_id}, {"key": "nca-volume", "value": logical}],
        }
        return volume

    def DescribeVolumes(self, args):
        if "VolumeId.1" in args:
            volume = self.volumes.get(args["VolumeId.1"])
            if volume is None:
                raise ProviderError("InvalidVolume.NotFound")
            found = [volume]
        else:
            assert args["Filter.1.Name"] == "tag:nca-cluster"
            assert args["Filter.1.Value.1"] == self.cluster_id
            assert args["Filter.2.Name"] == "tag:nca-volume"
            if self.hide_volumes:
                self.hide_volumes -= 1
                return {"volumeSet": []}, []
            tag = {"key": "nca-volume", "value": args["Filter.2.Value.1"]}
            found = [v for v in self.volumes.values() if tag in v["tagSet"]]
        return {"volumeSet": found}, [v["volumeId"] for v in found]

    def CreateVolume(self, args):
        assert args["VolumeType"] == "gp3" and args["AvailabilityZone"] == ZONE_A
        assert args["TagSpecification.1.ResourceType"] == "volume"
        labels = tag_map(args)
        assert labels["nca-cluster"] == self.cluster_id

        def create():
            volume = self.seed_volume(size=int(args["Size"]), logical=labels["nca-volume"])
            self.mutations.append(("CreateVolume", [volume]))
            return self.volumes[volume], [volume]

        return self.by_token("CreateVolume", args, create)

    def AttachVolume(self, args):
        volume, instance = args["VolumeId"], args["InstanceId"]
        assert args["Device"] == "/dev/sdf"
        state = self.volumes[volume]
        assert state["status"] == "available", "duplicate or premature attach"
        attachment = {"instanceId": instance, "volumeId": volume, "status": "attached", "device": args["Device"]}
        state.update(status="in-use", attachmentSet=[attachment])
        self.mutations.append(("AttachVolume", [volume, instance]))
        return attachment, [volume, instance]

    def DetachVolume(self, args):
        volume, instance = args["VolumeId"], args["InstanceId"]
        state = self.volumes[volume]
        assert state["status"] == "in-use", "duplicate detach"
        assert [a["instanceId"] for a in state["attachmentSet"]] == [instance]
        state.update(status="available", attachmentSet=[])
        self.mutations.append(("DetachVolume", [volume, instance]))
        return {"instanceId": instance, "volumeId": volume, "status": "detached"}, [volume, instance]

    def ModifyVolume(self, args):
        volume = args["VolumeId"]
        new_size = int(args["Size"])
        assert new_size > self.volumes[volume]["size"], "duplicate or shrinking resize"
        self.volumes[volume]["size"] = new_size
        self.mutations.append(("ModifyVolume", [volume]))
        info, _ = self.DescribeVolumesModifications({"VolumeId.1": volume})
        return {"volumeModification": info["volumeModificationSet"][0]}, [volume]

    def DescribeVolumesModifications(self, args):
        volume = args["VolumeId.1"]
        return {"volumeModificationSet": [{
            "volumeId": volume, "modificationState": "optimizing", "targetSize": self.volumes[volume]["size"],
        }]}, [volume]

    def DeleteVolume(self, args):
        volume = args["VolumeId"]
        if volume not in self.volumes:
            raise ProviderError("InvalidVolume.NotFound")
        assert self.volumes[volume]["status"] == "available", "attempted to delete an attached volume"
        del self.volumes[volume]
        self.mutations.append(("DeleteVolume", [volume]))
        return {"return": "true"}, [volume]

    def DescribeAccessPoints(self, args):
        assert args == {"FileSystemId": FILE_SYSTEM}
        if self.hide_access_points:
            self.hide_access_points -= 1
            return {"AccessPoints": []}, []
        return {"AccessPoints": list(self.access_points.values())}, list(self.access_points)

    def CreateAccessPoint(self, args):
        assert args["FileSystemId"] == FILE_SYSTEM

        def create():
            point = f"fsap-{len(self.access_points) + 1:017x}"
            self.access_points[point] = {"AccessPointId": point, "LifeCycleState": "available", **args}
            self.mutations.append(("CreateAccessPoint", [point]))
            return deepcopy(self.access_points[point]), [point]

        return self.by_token("CreateAccessPoint", args, create)

    def DeleteAccessPoint(self, args):
        point = args["AccessPointId"]
        if point not in self.access_points:
            raise ProviderError("AccessPointNotFound")
        del self.access_points[point]
        self.mutations.append(("DeleteAccessPoint", [point]))
        return {}, [point]
