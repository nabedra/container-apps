"""`cluster.updates.start()` once, timed inside the client's container: one JSON line."""

import dataclasses
import datetime
import json
import sys
import time

from nabedra_container_apps import Cluster


def jsonable(value):
    if isinstance(value, datetime.datetime):
        return round(value.timestamp(), 3)
    return str(value)


with open("/key") as file:
    key = file.read().strip()
with Cluster(sys.argv[1], api_key=key, timeout="60s") as cluster:
    wall, begin = time.time(), time.monotonic()
    try:
        value = cluster.updates.start()
        out = {"ok": True, "update": dataclasses.asdict(value)}
    except Exception as failure:  # the failure is the result of the call
        out = {"ok": False, "error": f"{type(failure).__name__}: {failure}"}
    out.update(wall=round(wall, 3), seconds=round(time.monotonic() - begin, 3))
print(json.dumps(out, default=jsonable))
