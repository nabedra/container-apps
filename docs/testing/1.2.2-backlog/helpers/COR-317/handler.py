"""COR-317, the pod side. Baked into the handler image as /handler.py, next to the SDK of the clone.

Environment: C317_ROLE (the label of the job: a, vol, cap, second).

It writes to its log, one line each (the key is never printed, only whether the variable is set):
  C317-ROLE <role>
  C317-ENV <the sorted names of the NCA_* variables>
  C317-EVENT <NCA_EVENT exactly as received>
  C317-SDKEVENT <Event.from_env() as JSON>
  C317-MACHINES <n> <ids>           only when NCA_ENDPOINT and NCA_API_KEY are both set: Cluster.from_env().machines.list()
                                    (or C317-MACHINES-REFUSED <error> <status> when the run's key is not allowed that call)
  C317-VOLUMES <n>                  a volume.* run with both set: Cluster.from_env().volumes.list()
  C317-LISTEN <ports>               the TCP ports this pod listens on (read from /proc/net/tcp*, state LISTEN)
and exits 0.
"""
import dataclasses
import json
import os
import sys

print("C317-ROLE " + os.environ.get("C317_ROLE", "?"), flush=True)
print("C317-ENV " + " ".join(sorted(n for n in os.environ if n.startswith("NCA_"))), flush=True)
raw = os.environ.get("NCA_EVENT")
print("C317-EVENT " + ("<unset>" if raw is None else raw), flush=True)


def jsonable(value):
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


try:
    from nabedra_container_apps import Cluster, Event

    event = Event.from_env()
    print("C317-SDKEVENT " + json.dumps(jsonable(dataclasses.asdict(event)), sort_keys=True), flush=True)
    if os.environ.get("NCA_ENDPOINT") and os.environ.get("NCA_API_KEY"):
        cluster = Cluster.from_env()
        try:
            machines = cluster.machines.list()
            print(f"C317-MACHINES {len(machines)} " + ",".join(sorted(m.id for m in machines)), flush=True)
        except Exception as error:  # a volume run's key is limited to its own action: this is an answer, not a fault of the harness
            print(f"C317-MACHINES-REFUSED {type(error).__name__} {getattr(error, 'status', None)}", flush=True)
        if event.type.startswith("volume."):
            volumes = cluster.volumes.list()
            print(f"C317-VOLUMES {len(volumes)}", flush=True)
except Exception as error:  # reported, not hidden: the check reads this line
    print(f"C317-ERROR {type(error).__name__}: {error}", flush=True)
    sys.exit(0)

import socket

listeners = []
for name in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        with open(name, encoding="ascii") as handle:
            next(handle)
            for line in handle:
                fields = line.split()
                if fields[3] == "0A":
                    address, port = fields[1].rsplit(":", 1)
                    if len(address) == 8:
                        address = socket.inet_ntoa(bytes.fromhex(address)[::-1])
                    listeners.append(f"{address}:{int(port, 16)}")
    except OSError:
        pass
print("C317-LISTEN " + ",".join(sorted(set(listeners))), flush=True)
