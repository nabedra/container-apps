#!/usr/bin/env python3
"""PYCMP-004: one status() call through the Windows route (python -I -B -X utf8 route.py).

Needs NCA_ENDPOINT, NCA_API_KEY and PYCMP4_REDIRECT ("HOST:PORT=HOST:PORT": the connect of the first address goes to the
second). Prints one line: the answer of status() and how many connects were redirected. The same redirect code as in
insuite.py, and nothing else: the certificate of the controller is verified against the CA of the key and the IP of the
endpoint, as in every call. Never prints the key.
"""

import os
import socket
import sys

import nabedra_container_apps as nca

left, right = os.environ["PYCMP4_REDIRECT"].split("=")
source = (left.rsplit(":", 1)[0], int(left.rsplit(":", 1)[1]))
target = (right.rsplit(":", 1)[0], int(right.rsplit(":", 1)[1]))
count = {"n": 0}
original_ex, original = socket.socket.connect_ex, socket.socket.connect


def route(address):
    if isinstance(address, tuple) and tuple(address[:2]) == source:
        count["n"] += 1
        return target
    return address


socket.socket.connect_ex = lambda self, address: original_ex(self, route(address))
socket.socket.connect = lambda self, address: original(self, route(address))

with nca.Cluster.from_env() as cluster:
    status = cluster.status()
    print(f"python {sys.version.split()[0]} status ok: machines {status.machine_count}, voters {len(status.voter_ids)}, "
          f"quorum {status.quorum_available}, apps {status.app_count}, redirected connects {count['n']}")
