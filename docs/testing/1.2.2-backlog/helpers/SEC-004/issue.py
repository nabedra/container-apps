#!/usr/bin/env python3
"""Issue join tokens with the SDK, run in the client container (`live client m1 python3 - ROLE...`).

Writes one JSON list on stdout, one entry per argument, with the token value and its bootstrap script. The caller
sends this stdout to a file of mode 600 and never to a log: the value is a secret.

  worker, controller           machines.invite(role=...)
  create-worker, create-controller
                               tokens.create(scope="join-as-worker" / "join-as-controller"), which the 1.2.2 SDK
                               refuses: the refusal text is returned as `refused`, with no token
  raw-worker, raw-controller   the same body POSTed to /v3/tokens by the SDK's transport, to see whether the
                               endpoint accepts a join scope (only `accepted` and the error text are returned,
                               never a value)
"""
import json
import os
import sys

import nabedra_container_apps as nca

cluster = nca.Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"])
out = []
for role in sys.argv[1:]:
    try:
        if role in ("worker", "controller"):
            t = cluster.machines.invite(role=role)
        elif role.startswith("create-"):
            t = cluster.tokens.create(scope="join-as-" + role.split("-", 1)[1])
        else:
            data = cluster.tokens._transport.request(
                "POST", "/v3/tokens", {"scope": "join-as-" + role.split("-", 1)[1], "expires_in": None}, write="repeatable")
            out.append({"role": role, "accepted": True, "keys": sorted(data) if isinstance(data, dict) else str(type(data))})
            continue
        out.append({"role": role, "id": t.id, "scope": t.scope, "value": t.value, "bootstrap": t.bootstrap,
                    "expires_at": t.expires_at.isoformat() if t.expires_at else None, "uses_left": t.uses_left})
    except Exception as e:  # the refusal text of the SDK, no secret in it
        out.append({"role": role, "refused": f"{type(e).__name__}: {e}"})
print(json.dumps(out))
