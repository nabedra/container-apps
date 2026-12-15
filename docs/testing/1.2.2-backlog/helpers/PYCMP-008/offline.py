"""Runs inside `unshare -rn` (a new user and network namespace with only a loopback interface).

First it shows that the network is gone for real: the only interface is lo, DNS fails, and connections to a
public address and to the live cluster's address fail. Then it builds the sdist into a wheel with pip, with the
build backend already installed in this interpreter's environment and --no-build-isolation. No --no-index is given:
the missing network is the only guard.

Usage (by check.py): unshare -rn <tools-python> offline.py <sdist> <outdir> <cluster-ip>
Prints one JSON object on the last line.
"""

import json
import socket
import subprocess
import sys

sdist, outdir, cluster_ip = sys.argv[1], sys.argv[2], sys.argv[3]

proof = {"interfaces": [name for _index, name in socket.if_nameindex()]}


def attempt(label, fn):
    try:
        fn()
        proof[label] = "reachable"
    except OSError as error:
        proof[label] = f"{type(error).__name__}: {error}"


attempt("dns_pypi_org", lambda: socket.getaddrinfo("pypi.org", 443))
attempt("connect_1.1.1.1:443", lambda: socket.create_connection(("1.1.1.1", 443), timeout=5))
attempt(f"connect_{cluster_ip}:7400", lambda: socket.create_connection((cluster_ip, 7400), timeout=5))

build = subprocess.run(
    [sys.executable, "-m", "pip", "wheel", "--no-build-isolation", "--no-deps", "--no-cache-dir",
     "--disable-pip-version-check", "-w", outdir, sdist],
    capture_output=True, text=True,
)
sys.stdout.write(build.stdout)
sys.stderr.write(build.stderr)
print(json.dumps({"proof": proof, "returncode": build.returncode}))
