"""SEC-301, the pod side of the three infrastructure jobs (baked into the handler image as /handler.py next to the SDK).

Stdout: one line `SEC301-EVENT <NCA_EVENT as given>` (the NCA_EVENT dump the check scans), one line `SEC301-ENV <names>` (names of the
NCA_ variables, never values) and, for capacity.needed, `SEC301-INVITE id=<token id> uses=<n>` (the id, never the value).

The pod reports to the capture endpoint of the check (plain HTTP inside the cluster's own Docker network, SEC301_CAPTURE):
its own per-run NCA_API_KEY (`/key`), and for capacity.needed the join token its own `machines.invite()` call returned
(`/invite`). If a report fails the pod exits 1: the check must never be left without a value it has to scan for.
"""
import json
import os
import sys
import urllib.request

event_text = os.environ["NCA_EVENT"]
event = json.loads(event_text)
print("SEC301-EVENT " + event_text, flush=True)
print("SEC301-ENV " + " ".join(sorted(n for n in os.environ if n.startswith("NCA_"))), flush=True)

capture = os.environ["SEC301_CAPTURE"].rstrip("/")


def report(path, value, **headers):
    request = urllib.request.Request(capture + path, data=value.encode(), method="POST", headers={"X-Event": str(event.get("id")), "X-Type": str(event.get("type")), **headers})
    with urllib.request.urlopen(request, timeout=10) as answer:
        if answer.status != 200:
            raise RuntimeError(f"capture answered {answer.status}")


try:
    report("/key", os.environ["NCA_API_KEY"], **{"X-Run": os.environ.get("NCA_RUN_ID", "")})
    if event.get("type") == "capacity.needed":
        from nabedra_container_apps import Cluster

        with Cluster.from_env() as cluster:
            token = cluster.machines.invite(role="worker", labels={"sec301": "handler"}, max_uses=1, expires_in="1h")
            print(f"SEC301-INVITE id={token.id} uses={token.uses_left}", flush=True)
            report("/invite", token.value, **{"X-Token-Id": token.id})
except Exception as error:  # noqa: BLE001
    print(f"SEC301-FAILED {type(error).__name__}: {str(error)[:120]}", flush=True)
    sys.exit(1)
