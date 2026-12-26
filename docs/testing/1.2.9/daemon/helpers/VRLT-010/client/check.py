"""VRLT-010. Runs only on the disposable SDK host with its own instance profile."""
import hashlib
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import boto3
from botocore.exceptions import ClientError
from nabedra_container_apps import App, Cluster, Route


IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
DOMAIN = "vrlt010.test"
AWS = boto3.Session(region_name="us-east-1")
REPORT = {"checks": [], "passed": False}


def check(label, passed, **observed):
    REPORT["checks"].append(dict(check=label, passed=bool(passed), **observed))
    if not passed:
        raise RuntimeError(label)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def denied(conf, phase):
    # Compare the signed STS session to the actual profile role and EC2
    # instance from CloudFormation on the runner before accepting the report.
    arn = AWS.client("sts").get_caller_identity()["Arn"]
    prefix = "arn:aws:sts::" + conf["secret"].split(":")[4] + ":assumed-role/"
    check(phase + " EC2 session", arn.startswith(prefix) and AWS.get_credentials().method == "iam-role",
          role_session_sha256=digest(arn.removeprefix(prefix)))
    try:
        AWS.client("cloudformation").describe_stacks(StackName=conf["client_stack"])
    except ClientError as error:
        check(phase + " DescribeStacks denied", error.response["Error"]["Code"] in
              ("AccessDenied", "AccessDeniedException"))
    else:
        check(phase + " DescribeStacks denied", False)


def topology(cluster, conf):
    status = cluster.status()
    # The SDK lowercases AWS DNS names. Both full URLs must still have
    # exactly the installer form, without userinfo, path, query or fragment.
    endpoint = re.compile(r"https://([A-Za-z0-9.-]+):7400")
    expected = endpoint.fullmatch(conf["endpoint"])
    actual = endpoint.fullmatch(cluster.endpoint)
    check("SDK endpoint and ID", expected and actual and expected[1].lower() == actual[1].lower()
          and status.id == conf["cluster"],
          cluster_sha256=digest(status.id), endpoint_sha256=digest(cluster.endpoint))
    hosts = conf["hosts"]
    machines = cluster.machines.list()
    small = conf["layout"] == "small"
    voters = {m.id for m in machines if m.role == "controller"}
    workers = [m for m in machines if m.role == "worker"]
    check("voters and machines", status.quorum_available and set(status.voter_ids) == voters
          and len(voters) == (1 if small else 3) and len(workers) == (0 if small else 3)
          and status.machine_count == len(machines) == len(hosts)
          and {m.instance_id for m in machines} == set(hosts),
          voters=len(voters), machines=len(machines), workers=len(workers))
    for machine in machines:
        slot, zone = hosts[machine.instance_id]
        ingress = small or slot.startswith("w")
        check("enrolled EC2 host", machine.cloud == "aws" and machine.zone == zone
              and machine.state == "active" and machine.role == ("worker" if slot.startswith("w") else "controller")
              and (not ingress or machine.ingress), slot=slot, zone=zone, ingress=machine.ingress,
              role=machine.role, active=machine.state == "active")
    if not small:
        scale = cluster.machine_scale.get()
        zones = {m.zone for m in workers}
        check("baseline worker count and zone policy", scale.min == scale.max == scale.workers == 3
              and scale.joining == 0 and len(zones) == 3 and set(scale.zones) == zones,
              workers=scale.workers, joining=scale.joining, minimum=scale.min, maximum=scale.max,
              policy_zones=sorted(scale.zones), ingress_zones=sorted(zones))
    return {m.id: hosts[m.instance_id][0] for m in machines if small or m.role == "worker"}


def certificates(cluster):
    # Same disposable CA and hostname as the customer-managed deployment.
    def openssl(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=20)

    with tempfile.TemporaryDirectory(dir="/run") as tmp:
        ca, ca_key, leaf, key, csr, ext = (Path(tmp) / s for s in ("ca", "ca-key", "leaf", "key", "csr", "ext"))
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-subj", "/CN=VRLT010 test CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign", "-out", ca, "-keyout", ca_key)
        ext.write_text(f"basicConstraints=CA:FALSE\nsubjectAltName=DNS:{DOMAIN}\nextendedKeyUsage=serverAuth\n")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={DOMAIN}", "-keyout", key, "-out", csr)
        openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-set_serial", "1",
                "-days", "2", "-extfile", ext, "-out", leaf)
        cluster.certificates.add(leaf, key, ca)
        return ssl.create_default_context(cafile=str(ca))


def https(context, ingress, count):
    end = time.monotonic() + 90
    attempts = 0
    while True:
        attempts += 1
        status, body, protocol = None, False, None
        try:
            with socket.create_connection((ingress, 443), timeout=5) as conn:
                with context.wrap_socket(conn, server_hostname=DOMAIN) as tls:
                    protocol = tls.version()
                    tls.sendall(f"GET / HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n".encode())
                    reply = http.client.HTTPResponse(tls)
                    reply.begin()
                    status = reply.status
                    body = reply.read(64).strip() == b"vrlt010"
        except (OSError, http.client.HTTPException):
            pass
        if status == 200 and body or time.monotonic() >= end:
            check("verified HTTPS via installer ingress", status == 200 and body,
                  replicas=count, attempts=attempts, tls=protocol, status=status, body_matches=body)
            return
        time.sleep(2)


def deploy(cluster, app, count, eligible):
    deployment = cluster.deploy(app).wait_ready(timeout="180s")
    check("deployment ready", deployment.state.lower() == "ready", requested=count)
    stored = cluster.apps.get("web")
    check("stored app", stored.id == "web" and stored.image == IMAGE and stored.scale == count
          and stored.port == 8080 and [r.to_dict() for r in stored.routes] == [Route(DOMAIN, https=True).to_dict()],
          requested=count, scale=stored.scale, image_matches=stored.image == IMAGE, port=stored.port)
    end = time.monotonic() + 45
    while True:
        view = cluster.apps.status("web")
        pods = [p for p in cluster.apps.pods("web") if p.ready]
        ready = (view.desired_pods == view.ready_pods == view.running_pods == count and view.state == "ready"
                 and view.pending_pods == 0 and len(pods) == len({p.id for p in pods}) == count)
        if ready or time.monotonic() >= end:
            break
        time.sleep(2)
    check("live app and ready pods", ready, desired=view.desired_pods, ready=view.ready_pods,
          running=view.running_pods, pending=view.pending_pods, ready_pods=len(pods))
    for pod in pods:
        slot = eligible.get(pod.machine_id)
        image_matches = pod.image.endswith("@" + IMAGE.split("@")[1])
        check("ready pod", slot and image_matches and pod.app_id == "web", host=slot,
              app_matches=pod.app_id == "web", digest_matches=image_matches, requested=count)


def main(conf):
    denied(conf, "before")
    try:
        # The installer uses the cluster UUID as the secret version. Keep its
        # value in memory on this host and pass it directly to the SDK.
        REPORT["stage"] = "onboarding"
        secret = AWS.client("secretsmanager").get_secret_value(
            SecretId=conf["secret"], VersionId=conf["cluster"])["SecretString"]
        with Cluster(conf["endpoint"], api_key=secret, timeout=15) as cluster:
            REPORT["stage"] = "topology"
            eligible = topology(cluster, conf)
            REPORT["stage"] = "certificates"
            context = certificates(cluster)
            app = App("web", image=IMAGE, port=8080, health="/", scale=1, routes=[Route(DOMAIN, https=True)],
                      command=["sh", "-c", "echo vrlt010 >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
                      reserved_cpu=.1, reserved_memory="32Mi", stop_timeout="1s")
            for count in ((1, 3) if conf["layout"] == "customer" else (1,)):
                REPORT["stage"] = f"deploy {count}"
                deploy(cluster, app if count == 1 else app.replace(scale=count), count, eligible)
                REPORT["stage"] = f"HTTPS {count}"
                https(context, conf["ingress"], count)
            check("same cluster after deployments", cluster.status().id == conf["cluster"])
    finally:
        denied(conf, "after")


if __name__ == "__main__":
    config = json.load(sys.stdin)
    REPORT.update(stage="initial authorization", image=IMAGE)
    try:
        main(config)
    except Exception as error:
        # No raw service responses, exceptions, tracebacks, or SDK objects.
        REPORT["failure"] = type(error).__name__
        if isinstance(error, ClientError):
            REPORT["denied"] = error.response["Error"]["Code"] in ("AccessDenied", "AccessDeniedException")
    else:
        REPORT.update(stage="complete", passed=True)
    AWS.client("s3").put_object(Bucket=config["bucket"], Key=config["report"], Body=json.dumps(REPORT).encode())
