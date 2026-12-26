"""VRLT-010 manual installer scenario on seven real EC2 fixture hosts."""
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import traceback

from nabedra_container_apps import App, Cluster, MachineScale, Route, Updates


OUT = Path(os.environ["RECORD_OUT"])
NETWORK = json.loads(os.environ["NCA_MANUAL_NETWORK"])
SIGNAL = os.environ["NCA_MANUAL_SIGNAL"]
IPS = dict(zip(range(1, 8), os.environ["NCA_MACHINES"].split(), strict=True))
VOTERS, WORKERS = (2, 3, 4), (5, 6, 7)
HOSTS = VOTERS + WORKERS
IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
DOMAIN = "vrlt010.test"
APP = "web"
ROWS = []
PHASE = "inventory"


class CheckFailure(Exception):
    pass


def note(label, observed, condition=True, *, defer=False):
    ROWS.append({"check": label, "observed": observed, "pass": bool(condition)})
    (OUT / "manual.json").write_text(json.dumps(ROWS, indent=2) + "\n")
    print("PASS" if condition else "FAIL", label, json.dumps(observed), flush=True)
    if not condition and not defer:
        raise CheckFailure(label)


def run(*args, data=None, timeout=60, check=True):
    result = subprocess.run([str(x) for x in args], input=data, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise CheckFailure(f"{Path(str(args[0])).name} exited {result.returncode}")
    return result


def remote(n, *args, data=None, timeout=60, check=True):
    return run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"m{n}",
               shlex.join(str(a) for a in args), data=data, timeout=timeout, check=check)


def cli(n, *args, data=None, timeout=180):
    result = remote(n, "sudo", "nca", "--context", "local", "--json", *args, data=data, timeout=timeout)
    return json.loads(result.stdout[result.stdout.index("{"):])


def wait_for(label, predicate, seconds=180):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if answer := predicate():
                return answer
        except (OSError, CheckFailure, http.client.HTTPException):
            pass
        time.sleep(2)
    raise CheckFailure(label + " timed out")


def metadata(n):
    source = r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/dynamic/instance-identity/document"
"""
    command = run if n == 1 else lambda *args, **kw: remote(n, *args, **kw)
    return json.loads(command("bash", "-s", data=source, timeout=30).stdout)


def inventory():
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        docs = dict(zip(range(1, 8), pool.map(metadata, range(1, 8)), strict=True))
    ids = {n: row["instanceId"] for n, row in docs.items()}
    response = run("aws", "ec2", "describe-instances", "--region", "us-east-1",
                   "--instance-ids", *ids.values(), "--output", "json")
    actual = {x["InstanceId"]: x for r in json.loads(response.stdout)["Reservations"] for x in r["Instances"]}
    records = []
    valid = len(actual) == len(set(ids.values())) == 7
    for n, identity in ids.items():
        row = actual[identity]
        expected_zone = NETWORK["zones"][(n - 2) % 3 if n > 1 else 0]
        expected_subnet = NETWORK["private"][(n - 2) % 3] if n > 1 else NETWORK["public"]
        tags = {t["Key"]: t["Value"] for t in row["Tags"]}
        public = bool(row.get("PublicIpAddress") or any(eni.get("Association", {}).get("PublicIp") for eni in row["NetworkInterfaces"]))
        same = (row["VpcId"] == NETWORK["vpc"] and row["SubnetId"] == expected_subnet
                and row["PrivateIpAddress"] == docs[n]["privateIp"] == IPS[n]
                and row["Placement"]["AvailabilityZone"] == docs[n]["availabilityZone"] == expected_zone
                and docs[n]["region"] == "us-east-1"
                and {g["GroupId"] for g in row["SecurityGroups"]} == {NETWORK["group"]}
                and row["State"]["Name"] == "running"
                and all(tags.get(k) == v for k, v in {"nca-test": "1", "run": NETWORK["run"], "record": "VRLT-010"}.items())
                and public == (n == 1))
        valid = valid and same
        records.append({"host": n, "zone": expected_zone, "instance_type": row["InstanceType"],
                        "public_ipv4": public, "selected_subnet_and_group": same})
    note("customer-owned network selected on all real hosts", records, valid)
    return docs


def deny_cloudformation(deployer_instance):
    # The runner has no configured AWS user. The signed request must come from
    # the EC2 role session of the machine that is about to run the SDK.
    identity = json.loads(run("aws", "sts", "get-caller-identity", "--region", "us-east-1",
                              "--output", "json").stdout)
    arn = identity["Arn"]
    assumed = ":assumed-role/" in arn and arn.rsplit("/", 1)[-1] == deployer_instance
    denied = run("aws", "cloudformation", "describe-stacks", "--stack-name", "nca-test",
                 "--region", "us-east-1", "--output", "json", check=False)
    permission = denied.returncode != 0 and "AccessDenied" in denied.stderr and "cloudformation:DescribeStacks" in denied.stderr
    note("SDK host role is genuinely denied CloudFormation", {"ec2_role_session_matches": assumed,
            "describe_stacks_access_denied": permission}, assumed and permission)


def install(n):
    if remote(n, "sudo", "nft", "--version", check=False).returncode:
        remote(n, "sudo", "apt-get", "install", "-y", "-qq", "nftables", timeout=180)
    run("scp", "-q", "-o", "BatchMode=yes", os.environ["NCA_BIN"], f"m{n}:/tmp/vrlt010-nca", timeout=180)
    remote(n, "sudo", "install", "-m", "0755", "/tmp/vrlt010-nca", "/usr/local/bin/nca")
    remote(n, "sudo", "docker", "pull", IMAGE, timeout=180)
    image = json.loads(remote(n, "sudo", "docker", "image", "inspect", IMAGE).stdout)[0]
    return (remote(n, "sha256sum", "/usr/local/bin/nca").stdout.split()[0],
            any(pin.endswith("@" + IMAGE.split("@")[1]) for pin in image["RepoDigests"]))


def join(n, role):
    invitation = cli(2, "machine", "invite", "--role", role, "--max-uses", "1", "--expires-in", "5m")["value"]
    ingress = ["--ingress", "--ingress-ready", f"{IPS[n]}:7401"] if role == "worker" else []
    cli(n, "join", "--peer", f"{IPS[2]}:7400", "--advertise", f"{IPS[n]}:7400",
        "--token-stdin", *ingress, data=invitation + "\n", timeout=240)
    machine = cli(n, "status")["local"]["machine"]
    wait_for("joined host active", lambda: cli(2, "machine", "get", machine)["state"] == "active")
    return machine


def private_ready(n):
    connection = http.client.HTTPConnection(IPS[n], 7401, timeout=3)
    try:
        connection.request("GET", "/ready")
        answer = connection.getresponse()
        return answer.status == 200 and answer.read() == b""
    finally:
        connection.close()


def certificates(work, cluster):
    ca, ca_key, leaf, key, csr, ext = (work / name for name in ("ca.pem", "ca.key", "leaf.pem", "leaf.key", "leaf.csr", "leaf.ext"))
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=VRLT010 test CA", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign", "-out", ca, "-keyout", ca_key)
    ext.write_text(f"basicConstraints=CA:FALSE\nsubjectAltName=DNS:{DOMAIN}\nextendedKeyUsage=serverAuth\n")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={DOMAIN}", "-keyout", key, "-out", csr)
    run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-set_serial", "1",
        "-days", "2", "-extfile", ext, "-out", leaf)
    cluster.certificates.add(leaf, key, ca)
    return ssl.create_default_context(cafile=str(ca))


def routed_application(context):
    with socket.create_connection((NETWORK["app"], 443), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=DOMAIN) as tls:
            protocol = tls.version()
            tls.settimeout(8)
            tls.sendall(f"GET / HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n".encode())
            result = http.client.HTTPResponse(tls)
            result.begin()
            return {"tls": protocol, "status": result.status, "body_matches": result.read().strip() == b"vrlt010"}


def https_probe(context, count):
    # Connect to the actual selected load balancer. Send the app name as SNI
    # and Host, verifying it with only this installation's disposable CA.
    end = time.monotonic() + 120
    attempts = 0
    while True:
        attempts += 1
        try:
            observation = routed_application(context)
            ok = observation["status"] == 200 and observation["body_matches"]
        except (OSError, http.client.HTTPException) as error:
            observation = {"error": type(error).__name__}
            ok = False
        if ok or time.monotonic() >= end:
            note("customer NLB served trusted HTTPS", {"replicas": count, "requests": attempts, **observation},
                 ok, defer=True)
            return
        time.sleep(2)


def declaration(admin, count):
    declared = admin.apps.get(APP)
    note("stored SDK declaration", {
        "requested": count, "scale": declared.scale, "pinned_image": declared.image == IMAGE,
        "port": declared.port, "https_route": [r.to_dict() for r in declared.routes],
    }, declared.id == APP and declared.scale == count and declared.image == IMAGE and declared.port == 8080
       and [r.to_dict() for r in declared.routes] == [Route(DOMAIN, https=True).to_dict()], defer=True)


def readback(admin, machines, count):
    # Status and pod listings are separate live reads. Allow them to converge.
    end = time.monotonic() + 45
    while True:
        view = admin.apps.status(APP)
        pods = admin.apps.pods(APP)
        ready = [pod for pod in pods if pod.ready]
        settled = view.desired_pods == view.ready_pods == view.running_pods == count and view.state == "ready"
        if (settled and len(ready) == count) or time.monotonic() >= end:
            break
        time.sleep(2)
    note("SDK app status", {"requested": count, "state": view.state, "generation": view.generation,
         "desired": view.desired_pods, "ready": view.ready_pods, "running": view.running_pods,
         "pending": view.pending_pods}, settled, defer=True)

    # This manual cluster declares only min/max bounds. Without a zone
    # policy a controller is an eligible pod host too (state/zones.rs).
    hosts = {machine: n for n, machine in machines.items()}
    rows = []
    for pod in pods:
        host = hosts.get(pod.machine_id)
        role = "controller" if host in VOTERS else "worker" if host in WORKERS else "unknown"
        digest = pod.image.rpartition("@")[2]
        rows.append({"slot": pod.slot, "generation": pod.generation, "state": pod.state,
                     "ready": pod.ready, "host": host, "role": role, "app_matches": pod.app_id == APP,
                     "digest": digest if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) else None,
                     "image_matches": pod.image.endswith("@" + IMAGE.split("@")[1])})
    note("SDK ready pod count", {"requested": count, "ready": len(ready), "pods": rows},
         len(ready) == count and len({pod.id for pod in ready}) == count, defer=True)
    note("ready pods belong to app on enrolled machines", {"requested": count,
         "controllers": sum(r["ready"] and r["role"] == "controller" for r in rows),
         "workers": sum(r["ready"] and r["role"] == "worker" for r in rows)},
         bool(ready) and all(pod.app_id == APP and pod.machine_id in hosts for pod in ready), defer=True)
    matches = sum(r["ready"] and r["image_matches"] for r in rows)
    note("ready pod image digests", {"requested": count, "matching": matches},
         bool(ready) and matches == len(ready), defer=True)


def main():
    global PHASE
    docs = inventory()
    deny_cloudformation(docs[1]["instanceId"])
    PHASE = "installation"
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        installed = list(pool.map(install, HOSTS))
    expected = (OUT / "binary.aws.sha256").read_text().strip()
    note("matching candidate binary and pinned workload on real cluster hosts",
         {"hosts": len(installed), "binary_sha256": expected, "image_digest": IMAGE.split("@")[1]},
         all(h == expected and pin for h, pin in installed))

    setup = cli(2, "setup", "--name", "vrlt010-manual", "--advertise", f"{IPS[2]}:7400",
                "--api-name", NETWORK["api"])
    identity = setup["cluster_id"]
    key = setup["api_key"]
    machines = {2: cli(2, "status")["local"]["machine"]}
    with Cluster(f"https://{IPS[2]}:7400", api_key=key, timeout=15) as initial:
        initial.deploy(Updates(automatic=False))
        for n in VOTERS[1:]:
            machines[n] = join(n, "controller")
        def quorum():
            rows = [cli(n, "status")["cluster"] for n in VOTERS]
            return all(r["id"] == identity and r["quorum_available"] and set(r["voter_ids"]) == {
                machines[n] for n in VOTERS} for r in rows)
        wait_for("all controllers agreed on quorum", quorum)
        for n in WORKERS:
            machines[n] = join(n, "worker")
        initial.deploy(MachineScale(min=3, max=3))
        scale = initial.machine_scale.get()
        note("manual bounds without a zone policy", {"min": scale.min, "max": scale.max,
             "policy_zones": list(scale.zones)}, scale.min == scale.max == 3 and not scale.zones)
        inventory_rows = {n: cli(2, "machine", "get", machines[n]) for n in HOSTS}
        roles = all(row["role"] == ("controller" if n in VOTERS else "worker") and row["cloud"] == "aws"
                    and row["zone"] == docs[n]["availabilityZone"] and row["instance_id"] == docs[n]["instanceId"]
                    and (n in VOTERS or row["ingress"]) for n, row in inventory_rows.items())
        note("manual three-controller and three-ingress-worker topology",
             {"controller_count": len(VOTERS), "worker_count": scale.workers, "worker_max": scale.max,
              "actual_zone_count": len({inventory_rows[n]["zone"] for n in WORKERS})},
             roles and scale.workers == 3 and scale.max == 3 and len({inventory_rows[n]["zone"] for n in WORKERS}) == 3)

        with tempfile.TemporaryDirectory() as work:
            context = certificates(Path(work), initial)
        for n in WORKERS:
            wait_for("private ingress readiness", lambda: private_ready(n))
        note("all three ingress proxies ready before registration", {"private_ready_hosts": 3})
        run("aws", "s3", "cp", "--quiet", "-", SIGNAL + "/register", data="ready")
        wait_for("customer target registration", lambda: run("aws", "s3", "cp", "--quiet", SIGNAL + "/ready",
                 "-", check=False, timeout=15).returncode == 0, seconds=240)

    PHASE = "sdk deployment"
    endpoint = "https://" + NETWORK["api"] + ":7400"
    with Cluster(endpoint, api_key=key, timeout=15) as admin:
        status = admin.status()
        note("SDK connected through customer private controller endpoint and read same cluster ID",
             {"cluster_id_sha256": hashlib.sha256(identity.encode()).hexdigest(), "endpoint_matches": admin.endpoint == endpoint,
              "voters": len(status.voter_ids), "machines": status.machine_count},
             status.id == identity and admin.endpoint == endpoint and status.machine_count == 6 and
             set(status.voter_ids) == {machines[n] for n in VOTERS})
        app = App(APP, image=IMAGE, port=8080, health="/", scale=1, routes=[Route(DOMAIN, https=True)],
                  command=["sh", "-c", "echo vrlt010 >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
                  reserved_cpu=.1, reserved_memory="32Mi", stop_timeout="1s")
        for spec, count in ((app, 1), (app.replace(scale=3), 3)):
            PHASE = f"SDK deployment scale {count}"
            deployed = admin.deploy(spec).wait_ready(timeout="180s")
            note("SDK deployment reached ready", {"scale": count, "deployment": deployed.state},
                 deployed.state.lower() == "ready", defer=True)
            # Independent reads must not suppress the HTTPS or scaling checks.
            PHASE = f"readback scale {count}"
            try:
                declaration(admin, count)
            except Exception as error:
                note("SDK declaration error", {"requested": count, "error": type(error).__name__}, False, defer=True)
            try:
                readback(admin, machines, count)
            except Exception as error:
                note("SDK readback error", {"requested": count, "error": type(error).__name__}, False, defer=True)
            PHASE = f"application HTTPS scale {count}"
            https_probe(context, count)
        same = admin.status().id == identity
        note("scaled app stayed in original cluster", {"same_cluster": same}, same, defer=True)
    deny_cloudformation(docs[1]["instanceId"])
    if any(not row["pass"] for row in ROWS):
        raise CheckFailure("manual scenario has failed observations")
    print("MANUAL_SCENARIO_COMPLETE", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # CLI, setup and SDK output may contain one-time keys. Keep only the
        # fixture's own fixed labels and failure type/line.
        frames = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == "aws_check.py"]
        code = getattr(error, "code", "")
        code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]+", code) else ""
        field = getattr(error, "path", "")
        field = field if field in ("scope", "scale", "image", "workloads", "workloads[0]", "endpoint") else ""
        print("STOPPED", PHASE, type(error).__name__, frames[-1].lineno if frames else None, code, field,
              str(error) if isinstance(error, CheckFailure) else "", flush=True)
        sys.exit(1)
