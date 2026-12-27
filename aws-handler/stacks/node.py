"""Root-only, sent over SSM. Return only validated identity, health and placement metadata."""

import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


RECORD = Path("/var/lib/nca-installation.json")
UNIT = Path("/etc/systemd/system/nca.service")


def require(condition):
    if not condition:
        raise ValueError()


def nca(*args, stdin="", timeout=120):
    result = subprocess.run(
        ["nca", "--context", "local", "--json", *args],
        input=stdin, text=True, capture_output=True, timeout=timeout,
    )
    result.check_returncode()
    return json.loads(result.stdout)


def secrets(p):
    import boto3
    from botocore.config import Config

    return boto3.client("secretsmanager", region_name=p["region"],
                        config=Config(connect_timeout=4, read_timeout=10, retries={"total_max_attempts": 3}))


def save(record):
    temp = RECORD.with_suffix(".tmp")
    with temp.open("w") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(RECORD)
    directory = os.open(RECORD.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def machine(value):
    require(re.fullmatch("[0-9a-f]{16}", value))
    return value


def status(raw, expected):
    local = raw["local"]
    require(local["initialised"] is True)
    cluster = local["cluster_id"]
    require(str(uuid.UUID(cluster)) == cluster and (not expected or cluster == expected))
    role = local["role"]
    require(role in ("voter", "standby", "member"))
    result = dict(cluster=cluster, machine=machine(local["machine"]), role=role,
                  quorum=False, voters=[], revision=0)
    view = raw["cluster"]
    if view is not None and local["voter"]:
        require(view["id"] == cluster and type(view["revision"]) is int)
        result.update(quorum=view["quorum_available"] is True,
                      voters=[machine(m) for m in view["voter_ids"]], revision=view["revision"])
    return result


def enroll(p, record):
    setup = p["op"] == "setup"
    ingress = not setup and p["ingress"]
    fields = ("name", "api", "admin", "resilient") if setup else ("ingress", "secret", "cluster")
    request = {key: p[key] for key in ("region", "op", "ip", *fields)}
    ip = str(ipaddress.IPv4Address(p["ip"]))
    if record is None:
        # A prepared AMI supplies binaries, never a previously enrolled identity.
        require(not Path("/var/lib/nca/local.db").exists() and not UNIT.exists())
        require(not setup or not p["cluster"])
        record = dict(request=request, context="stack-" + str(uuid.uuid4()))
        save(record)
    previous = record["request"]
    if "role" in previous:  # Existing 1.2.9 enrollment receipt.
        previous["ingress"] = previous.pop("role") == "worker"
    require(previous == request)
    context = record["context"]
    raw = nca("status") if UNIT.exists() else None
    if raw is None or not raw["local"]["initialised"]:
        require("machine" not in record and not (raw and raw["local"].get("left")))
        if setup:
            require(not p["cluster"])
            require(all(c["name"] != context for c in nca("context", "list")["items"]))
            reply = nca("setup", "--name", p["name"], "--advertise", ip + ":7400",
                        "--api-name", p["api"], "--save-context", context)
            record["cluster"] = str(uuid.UUID(reply["cluster_id"]))
        else:
            args = ["join", "--peer", p["peer"], "--advertise", ip + ":7400"]
            if ingress:
                args += ["--ingress", "--ingress-ready", ip + ":7401"]
            token = secrets(p).get_secret_value(SecretId=p["secret"])["SecretString"]
            reply = nca(*args, stdin=token)
            record["cluster"] = p["cluster"]
        record["machine"] = machine(reply["machine"])
        save(record)
    # A new controller can report member until it sees its membership.
    deadline = time.monotonic() + 120
    while True:
        raw = nca("status")
        if raw["local"]["initialised"]:
            result = status(raw, p["cluster"])
            if ingress:
                require(result["role"] == "member" and raw["local"]["voter"] is False)
                break
            if result["role"] in ("voter", "standby") and result["quorum"]:
                break
        require(time.monotonic() < deadline)
        time.sleep(2)
    for key in ("cluster", "machine"):
        require(record.setdefault(key, result[key]) == result[key])
    if setup:
        # The CLI saves the key atomically. Recover it here even if a previous
        # invocation ended after setup but before writing Secrets Manager.
        require(result["machine"] == "0000000000000001" and result["role"] == "voter")
        require(raw["cluster"]["name"] == p["name"])
        require(any(c["name"] == context and c["cluster_id"] == result["cluster"]
                    for c in nca("context", "list")["items"]))
        contexts = json.loads(Path("/root/.config/nca/contexts.json").read_bytes())
        key = contexts["contexts"][context]["api_key"]
        secrets(p).put_secret_value(SecretId=p["admin"], SecretString=key, ClientRequestToken=result["cluster"])
    save(record)
    return result


def ready(ip):
    # A direct connection to the recorded address, without proxies or redirects.
    deadline = time.monotonic() + 180
    while True:
        connection = http.client.HTTPConnection(ip, 7401, timeout=3)
        try:
            connection.request("GET", "/ready")
            if connection.getresponse().status == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        require(time.monotonic() < deadline)
        time.sleep(2)


def plan(p):
    predecessor = p.get("predecessor")
    args = ["machine", "plan", "--layout", p["layout"], "--zones", ",".join(p["zones"]),
            "--budget", str(p["budget"]), "--expires-in", "1h"]
    if predecessor:
        args += ["--predecessor", machine(predecessor)]
    placements = nca(*args)["placements"]
    require(len(placements) == p["budget"])
    for row in placements:
        require(set(row) == {"reservation", "zone", "profile", "predecessor", "expires_at"})
        require(str(uuid.UUID(row["reservation"])) == row["reservation"])
        require(row["zone"] in p["zones"] and row["profile"] in ("controller", "ingress"))
        require(row["predecessor"] == predecessor and type(row["expires_at"]) is int)
    return {"placements": placements}


def scale(p):
    # Same batch as MachineScale and aws.Machines(private=True) in the SDK.
    env = {
        "NCA_AWS_TYPES": p["instance"],
        "NCA_AWS_PRIVATE": "true",
        "NCA_AWS_SUBNETS": ",".join(p["subnets"]),
        "NCA_AWS_SECURITY_GROUPS": ",".join(p["groups"]),
        "NCA_AWS_TAGS": json.dumps({"nca-installation": p["owner"]}, separators=(",", ":")),
    }
    if p["ami"]:
        env["NCA_AWS_AMI"] = p["ami"]
    job = dict(
        id="aws-machines", image=p["image"] or {"builtin": "aws"}, command=["nca-aws", "machines"],
        env=env, reserved_cpu=0.1, max_cpu=1.0, reserved_memory=128 << 20, max_memory=256 << 20,
        files={}, stop_timeout=30000, labels={}, requires={}, connects_to=[], schedule=None,
        on=["capacity.needed", "machine.idle", "machine.lost"], infrastructure=True, aws_role=True,
        timeout=900000,
    )
    resources = [
        {"kind": "machine_scale", "spec": {"min": 3, "max": p["max"], "zones": p["zones"]}},
        {"kind": "job", "spec": job},
    ]
    nca("deploy", "--file", "-", "--wait", "5m", stdin=json.dumps({"resources": resources}), timeout=400)


def dispatch(p):
    op = p["op"]
    if op != "setup" or p["cluster"]:
        require(str(uuid.UUID(p["cluster"])) == p["cluster"])
    record = json.loads(RECORD.read_bytes()) if RECORD.exists() else None
    if op == "recover":
        if record is None or not UNIT.exists() or not nca("status")["local"]["initialised"]:
            return {}
        p["op"] = op = "join"
    if op == "join":
        require(type(p["ingress"]) is bool)
    if op in ("setup", "join"):
        return enroll(p, record)
    view = status(nca("status"), p["cluster"])
    require(record["cluster"] == view["cluster"] and record["machine"] == view["machine"])
    if op == "status":
        return view
    if op == "ready":
        require(record["request"].get("ingress", record["request"].get("role") == "worker")
                and view["role"] == "member")
        require(record["request"]["ip"] == p["ip"])
        ready(p["ip"])
        return {}
    require(view["role"] == "voter" and view["quorum"] and view["machine"] in view["voters"])
    if op == "plan":
        return plan(p)
    if op == "claim":
        invitation = nca("machine", "claim", "--reservation", str(uuid.UUID(p["reservation"])),
                         "--instance-id", p["instance_id"])
        secrets(p).put_secret_value(SecretId=p["secret"], SecretString=invitation["value"],
                                    ClientRequestToken=p["reservation"])
    elif op == "scale":
        scale(p)
    elif op in ("drain", "remove"):
        require(machine(p["machine"]) != view["machine"])
        if op == "drain":
            nca("machine", "drain", p["machine"], "--timeout", "5m", timeout=330)
        else:
            nca("machine", "remove", p["machine"])
    else:
        raise ValueError()
    return {}


if __name__ == "__main__":
    try:
        os.umask(0o077)
        os.environ["XDG_CONFIG_HOME"] = "/root/.config"
        with open("/run/nca-installation.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(json.dumps(dispatch(json.loads(sys.argv[1]))))
    except Exception:
        # Neither CLI output nor exception details are safe to return through SSM.
        sys.exit(1)
