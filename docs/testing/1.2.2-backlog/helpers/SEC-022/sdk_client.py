"""SEC-022, the SDK part. Runs in the client container: ``live client m2 python3 -`` with a first line
``VALUES = {...}`` written by run.sh (label -> value, for the labels it names) and this file after it.
Standard input is the program, so no value is ever an argument. The environment gives NCA_ENDPOINT and
NCA_API_KEY as for every live check.

It wraps ``_Conn.send_all`` of the SDK's transport, the one place where the request line, the headers
and the body leave the library for the TLS socket, and keeps what was sent as bytes. Then it sets three
secrets and rotates each once (a second ``secrets.set`` with a new value: 1.2 has no rotate call) and
prints a JSON report of counts, never a value: for every request the method and target, the header
names, the sizes, and how many times each value occurs in the request line, in the headers and in the body.
"""
import json
import os
import sys

NAMES = {"D": ["sec022-d1", "sec022-d2", "sec022-d3"], "M": ["sec022-m1", "sec022-m2", "sec022-m3"]}
KIND = VALUES.pop("_kind")          # noqa: F821  "D" (the product) or "M" (a mutated copy of the SDK)
SET = [VALUES[f"{KIND}S{i}"] for i in (1, 2, 3)]      # noqa: F821
ROT = [VALUES[f"{KIND}R{i}"] for i in (1, 2, 3)]      # noqa: F821

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import _transport  # noqa: E402

SENT = []
_orig = _transport._Conn.send_all


def _recording(self, head, body, deadline):
    SENT.append((bytes(head), bytes(body) if body else b""))
    return _orig(self, head, body, deadline)


_transport._Conn.send_all = _recording

cluster = nca.Cluster.from_env()
results = []
for i in range(3):
    for step, vals in (("set", SET), ("rotate", ROT)):
        try:
            info = cluster.secrets.set(NAMES[KIND][i], vals[i])
            results.append({"name": NAMES[KIND][i], "step": step, "version": info.version, "error": None})
        except Exception as error:  # the mutant may be refused by the daemon: the request was still sent
            results.append({"name": NAMES[KIND][i], "step": step, "version": None, "error": type(error).__name__})
final = {}
for name in NAMES[KIND]:
    try:
        final[name] = cluster.secrets.get(name).version
    except Exception as error:
        final[name] = type(error).__name__

needles = {label: value.encode() for label, value in VALUES.items()}   # noqa: F821
requests = []
for head, body in SENT:
    line, _, rest = head.partition(b"\r\n")
    header_block = rest
    names = [h.split(b":", 1)[0].decode() for h in header_block.split(b"\r\n") if b":" in h]
    method, target, version = line.decode().split(" ", 2)
    hits = {"line": {}, "headers": {}, "body": {}}
    for label, value in needles.items():
        for where, blob in (("line", line), ("headers", header_block), ("body", body)):
            n = blob.count(value)
            if n:
                hits[where][label] = n
    requests.append({
        "method": method, "target": target, "version": version, "header_names": names,
        "head_bytes": len(head), "body_bytes": len(body), "hits": hits,
    })
report = {
    "sdk_path": os.path.dirname(nca.__file__), "python": sys.version.split()[0],
    "results": results, "final_versions": final, "requests": requests,
    "requests_sent": len(SENT),
}
json.dump(report, sys.stdout, indent=1)
print()
cluster.close() if hasattr(cluster, "close") else None
