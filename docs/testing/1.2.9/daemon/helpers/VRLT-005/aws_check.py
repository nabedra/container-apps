#!/usr/bin/env python3
"""Exercise egress from each real private member of the customer network."""

import concurrent.futures
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import traceback


OUT = Path(os.environ["RECORD_OUT"])
BINARY = "/usr/local/bin/nca"
PEERS = (2, 3, 4)
MACHINES = (1, *PEERS)
SIGNAL = os.environ["NCA_SIGNAL"].rstrip("/")
IPS = dict(zip(MACHINES, os.environ["NCA_MACHINES"].split(), strict=True))
NETWORK = dict(zip(PEERS, json.loads(os.environ["NCA_NETWORK"]), strict=True))
ENDPOINT = "https://checkip.amazonaws.com/"
PHASE = "initialize"


class CheckFailed(AssertionError):
    pass


def emit(event, **details):
    row = {"event": event, **details}
    line = json.dumps(row, sort_keys=True)
    with (OUT / "customer-egress.jsonl").open("a") as file:
        file.write(line + "\n")
    print(line, flush=True)


def require(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def run(args, data=None, timeout=120, check=True):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}")
    return result


def remote(machine, *args, data=None, timeout=120, check=True):
    command = list(args)
    if machine != 1:
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                   "-o", "LogLevel=ERROR", f"m{machine}", shlex.join(args)]
    return run(command, data, timeout, check)


def cli(machine, *args, data=None, timeout=120):
    answer = remote(machine, "sudo", BINARY, "--context", "local", "--json", *args,
                    data=data, timeout=timeout).stdout
    return json.loads(answer[answer.index("{"):]) if answer else None


def metadata(machine):
    script = r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/$1"; }
get dynamic/instance-identity/document
printf '\n'
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/meta-data/public-ipv4"
"""
    answer = remote(machine, "bash", "-s", data=script).stdout
    document, offset = json.JSONDecoder().raw_decode(answer)
    require(document["privateIp"] == IPS[machine], "machine private address differs from runner")
    require(document["region"] == "us-east-1", "unexpected AWS region")
    return document, int(answer[offset:].strip())


def install(machine):
    source = os.environ["NCA_BIN"]
    if machine != 1:
        run(["scp", "-q", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", source,
             f"m{machine}:/tmp/vrlt005-nca"], timeout=180)
        source = "/tmp/vrlt005-nca"
    remote(machine, "sudo", "install", "-m", "0755", source, BINARY)
    return remote(machine, "sha256sum", BINARY).stdout.split()[0]


def wait_for_workers(ids):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            rows = {m: cli(1, "machine", "get", ids[m], timeout=15) for m in PEERS}
            if all(row["state"] == "active" for row in rows.values()):
                return rows
        except (ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise TimeoutError("private workers did not become active")


def setup():
    regions = []
    instances = {}
    for machine in MACHINES:
        document, public_code = metadata(machine)
        instances[machine] = document["instanceId"]
        if machine == 1:
            require(public_code == 200, "controller did not have a public address")
        else:
            want = NETWORK[machine]["zone"]
            require(document["availabilityZone"] == want, "worker was in wrong availability zone")
            require(public_code == 404, "private worker had an external address")
            regions.append(want)
            emit("private-worker-inventory", machine=f"m{machine}", zone=want,
                 type=document["instanceType"], public_ipv4_present=False)
    require(len(set(regions)) == 3, "worker zones were not distinct")
    require(len({ipaddress.IPv4Address(z["ip"]) for z in NETWORK.values()}) == 3,
            "expected EIPs were not distinct IPv4 addresses")

    with open(os.environ["NCA_BIN"], "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        hashes = list(pool.map(install, MACHINES))
    require(hashes == [digest] * 4, "installed binary did not match runner binary")
    emit("installation", machine_count=4, binary_sha256=digest, hashes_match=True)

    cli(1, "setup", "--name", "vrlt005", "--advertise", f"{IPS[1]}:7400")
    ids = {}
    for machine in PEERS:
        token = cli(1, "machine", "invite", "--role", "worker", "--max-uses", "1",
                    "--expires-in", "5m")["value"]
        cli(machine, "join", "--peer", f"{IPS[1]}:7400", "--advertise", f"{IPS[machine]}:7400",
            "--token-stdin", data=token + "\n", timeout=180)
        ids[machine] = cli(machine, "status")["local"]["machine"]
    require(len(set(ids.values())) == 3, "joined machine IDs were not distinct")
    rows = wait_for_workers(ids)
    for machine, row in rows.items():
        require(row["zone"] == NETWORK[machine]["zone"] and row["role"] == "worker" and
                row["cloud"] == "aws" and row["instance_id"] == instances[machine],
                "NCA worker role, instance identity, cloud or zone mismatch")
        emit("active-worker", machine=f"m{machine}", zone=row["zone"], role=row["role"], state=row["state"],
             instance_identity_matches=True)


def probes(phase, broken=None):
    def request(machine):
        # The exit code from curl itself is preserved separately from SSH.
        result = remote(machine, "sh", "-c",
                        f"curl --noproxy '*' -4 --silent --show-error --fail --connect-timeout 5 --max-time 12 {ENDPOINT}; "
                        "printf '\\nCURL_EXIT=%s\\n' \"$?\"", timeout=25)
        body, status = result.stdout.rsplit("\nCURL_EXIT=", 1)
        code = int(status.strip())
        expected = ipaddress.IPv4Address(NETWORK[machine]["ip"])
        observed = None
        if code == 0:
            try:
                observed = ipaddress.IPv4Address(body.strip())
            except ipaddress.AddressValueError:
                pass
        match = code == 0 and expected == observed
        passed = code in (7, 28) if machine == broken else match
        alias = f"EIP-{chr(65 + machine - 2)}"
        return {"machine": f"m{machine}", "zone": NETWORK[machine]["zone"],
                "endpoint": ENDPOINT, "expected_address": alias, "curl_exit": code,
                "observed_address": alias if match else None,
                "source_match": match, "passed": passed}

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(request, PEERS))
    for row in rows:
        emit("egress", phase=phase, **row)
    require(all(row["passed"] for row in rows), "outbound worker egress did not match expectation")


def break_route():
    run(["aws", "s3", "cp", "--quiet", "-", SIGNAL + "/break"], data="break\n", timeout=30)
    emit("fixture-break-requested", machine="m3", zone=NETWORK[3]["zone"])
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        answer = run(["aws", "s3", "cp", "--quiet", SIGNAL + "/broken", "-"], timeout=25, check=False)
        if answer.returncode == 0:
            emit("fixture-break-acknowledged", machine="m3", zone=NETWORK[3]["zone"])
            return
        time.sleep(4)
    raise TimeoutError("runner did not acknowledge fixture route break")


def teardown():
    def purge(machine):
        remote(machine, "sudo", BINARY, "uninstall", "--purge", timeout=100)
        result = remote(machine, "sudo", "test", "!", "-e", "/etc/nca", check=False)
        require(result.returncode == 0, "NCA purge left configuration or SSH failed")
        result = remote(machine, "sudo", "systemctl", "is-active", "nca.service", check=False)
        require(result.returncode in (3, 4), "NCA unit still active or SSH failed")
        return machine

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for machine in pool.map(purge, PEERS):
            emit("nca-teardown", machine=f"m{machine}", purged=True)
    purge(1)
    emit("nca-teardown", machine="m1", purged=True)


def main():
    global PHASE
    OUT.mkdir(parents=True, exist_ok=True)
    PHASE = "setup"
    setup()
    try:
        PHASE = "before-break"
        probes("before-break")
        PHASE = "request-break"
        break_route()
        PHASE = "after-break"
        probes("after-break", broken=3)
    finally:
        previous = PHASE
        PHASE = "teardown"
        teardown()
        PHASE = previous
    emit("remote-summary", installed_workers=3, normal_egress=3, healthy_after_break=2,
         broken_zone=NETWORK[3]["zone"], nca_teardown_complete=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        own_frames = [frame for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).name == "aws_check.py"]
        emit("stopped", phase=PHASE, error=type(error).__name__, line=own_frames[-1].lineno if own_frames else None,
             detail=str(error) if isinstance(error, CheckFailed) else None)
        sys.exit(1)
