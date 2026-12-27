"""Observe source addresses from three joined private NCA workers."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shlex
import subprocess
import time


BINARY = "/usr/local/bin/nca"
PEERS = (2, 3, 4)
MACHINES = (1, *PEERS)


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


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


def metadata(machine, private_ip):
    script = r"""set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/$1"; }
get dynamic/instance-identity/document
printf '\n'
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/meta-data/public-ipv4"
"""
    answer = remote(machine, "bash", "-s", data=script).stdout
    document, offset = json.JSONDecoder().raw_decode(answer)
    require(document["privateIp"] == private_ip, "machine private address differs from runner")
    require(document["region"] == "us-east-1", "unexpected AWS region")
    return document, int(answer[offset:].strip())


def install(machine):
    source = os.environ["NCA_BIN"]
    if machine != 1:
        run(["scp", "-q", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", source,
             f"m{machine}:/tmp/vrlt006-nca"], timeout=180)
        source = "/tmp/vrlt006-nca"
    remote(machine, "sudo", "install", "-m", "0755", source, BINARY)
    return remote(machine, "sha256sum", BINARY).stdout.split()[0]


def wait_for_workers(ids):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            rows = {machine: cli(1, "machine", "get", ids[machine], timeout=15) for machine in PEERS}
            if all(row["state"] == "active" for row in rows.values()):
                return rows
        except (ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise TimeoutError("private workers did not become active")


def join_workers(expected):
    # Use the same setup, invite, join and identity checks exercised by VRLT-005.
    ips = dict(zip(MACHINES, os.environ["NCA_MACHINES"].split(), strict=True))
    network = dict(zip(PEERS, expected, strict=True))
    instances = {}
    for machine in MACHINES:
        document, public_code = metadata(machine, ips[machine])
        instances[machine] = document["instanceId"]
        if machine == 1:
            require(public_code == 200, "controller did not have a public address")
        else:
            require(document["availabilityZone"] == network[machine]["zone"] and public_code == 404,
                    "private worker zone or address differed from the installer network")

    with open(os.environ["NCA_BIN"], "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    with ThreadPoolExecutor(max_workers=4) as pool:
        hashes = list(pool.map(install, MACHINES))
    require(hashes == [digest] * 4, "installed binary did not match runner binary")

    cli(1, "setup", "--name", "vrlt006", "--advertise", f"{ips[1]}:7400")
    ids = {}
    for machine in PEERS:
        token = cli(1, "machine", "invite", "--role", "worker", "--max-uses", "1",
                    "--expires-in", "5m")["value"]
        cli(machine, "join", "--peer", f"{ips[1]}:7400", "--advertise", f"{ips[machine]}:7400",
            "--token-stdin", data=token + "\n", timeout=180)
        ids[machine] = cli(machine, "status")["local"]["machine"]
    require(len(set(ids.values())) == 3, "joined machine IDs were not distinct")
    workers = []
    for machine, row in wait_for_workers(ids).items():
        require(row["zone"] == network[machine]["zone"] and row["role"] == "worker" and
                row["cloud"] == "aws" and row["instance_id"] == instances[machine],
                "NCA worker role, instance identity, cloud or zone mismatch")
        workers.append({"worker": f"m{machine}", "zone": row["zone"], "state": row["state"],
                        "role": row["role"], "instance_identity_matches": True})
    return {"sha256": digest, "installed_binaries_match": len(hashes), "active_workers": workers}


def teardown():
    def purge(machine):
        remote(machine, "sudo", BINARY, "uninstall", "--purge", timeout=100)
        result = remote(machine, "sudo", "test", "!", "-e", "/etc/nca", check=False)
        require(result.returncode == 0, "NCA purge left configuration or SSH failed")
        result = remote(machine, "sudo", "systemctl", "is-active", "nca.service", check=False)
        require(result.returncode in (3, 4), "NCA unit still active or SSH failed")
        return f"m{machine}"

    with ThreadPoolExecutor(max_workers=3) as pool:
        purged = list(pool.map(purge, PEERS))
    purged.append(purge(1))
    return purged


REMOTE = r'''set -eu
export NO_PROXY='*' no_proxy='*'
token=$(curl --fail --silent --show-error --noproxy '*' --max-time 10 -X PUT \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' http://169.254.169.254/latest/api/token)
meta() { curl --fail --silent --show-error --noproxy '*' --max-time 10 \
    -H "X-aws-ec2-metadata-token: $token" "http://169.254.169.254/latest/meta-data/$1"; }
meta placement/availability-zone
printf '\n'
public_status=$(curl --silent --show-error --noproxy '*' --max-time 10 -o /dev/null -w '%{http_code}' \
    -H "X-aws-ec2-metadata-token: $token" http://169.254.169.254/latest/meta-data/public-ipv4)
printf '%s\n' "$public_status"
curl --fail --silent --show-error --max-time 20 --noproxy '*' --ipv4 https://checkip.amazonaws.com/
'''


def probe(host, expected):
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash -s"],
                            input=REMOTE, capture_output=True, text=True, timeout=60)
    if result.returncode:
        return {"worker": host, "request_completed": False, "exit_code": result.returncode}
    zone, public_status, address = result.stdout.strip().splitlines()
    observed = ipaddress.IPv4Address(address.strip())
    return {"worker": host, "request_completed": True,
            "private_worker": public_status == "404", "worker_zone_matches": zone == expected["zone"],
            "observed_matching_reserved_address": observed == ipaddress.IPv4Address(expected["ip"])}


def main():
    expected = json.loads(os.environ["NCA_NETWORK"])
    require(len(expected) == 3 and len({zone["zone"] for zone in expected}) == 3,
            "expected three distinct installer zones")
    require(len({ipaddress.IPv4Address(zone["ip"]) for zone in expected}) == 3,
            "expected three distinct reserved IPv4 addresses")
    result = {"receiver": "https://checkip.amazonaws.com/"}
    out = Path(os.environ["RECORD_OUT"], "egress.json")
    result["nca"] = join_workers(expected)
    try:
        rows = [probe(f"m{index}", zone) for index, zone in enumerate(expected, 2)]
        result["zones"] = rows
        require(all(row.get("worker_zone_matches") and row.get("private_worker") and
                    row.get("observed_matching_reserved_address") for row in rows),
                "one or more egress observations failed")
    finally:
        try:
            result["nca_purged"] = teardown()
        finally:
            out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
