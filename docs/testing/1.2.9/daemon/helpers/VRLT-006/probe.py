"""Observe an external HTTPS receiver's source address from each private peer."""

import ipaddress
import json
import os
from pathlib import Path
import subprocess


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
    assert len(expected) == 3 and len({zone["zone"] for zone in expected}) == 3
    assert len({zone["ip"] for zone in expected}) == 3
    rows = [probe(f"m{index}", zone) for index, zone in enumerate(expected, 2)]
    result = {"receiver": "https://checkip.amazonaws.com/", "zones": rows}
    Path(os.environ["RECORD_OUT"], "egress.json").write_text(json.dumps(result, indent=2) + "\n")
    assert all(row.get("worker_zone_matches") and row.get("private_worker") and
               row.get("observed_matching_reserved_address") for row in rows), "One or more egress observations failed"


if __name__ == "__main__":
    main()
