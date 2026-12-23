#!/usr/bin/env python3
"""A review token that begins with '-' is accepted by `nca deploy --review-token TOKEN`: previews until the token of
one begins with '-', commits it with the token as its own argument, and requires exit 0, one committed revision and
the app. Run on the check's cluster; prints no token. Exit 1 when it is not accepted."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

document = json.dumps({"resources": [{"kind": "app", "spec": {
    "id": "tokenprobe", "image": f"{R.REGISTRY}/live/busybox:stable", "scale": 0, "port": None}}]}).encode()


def deploy(*args):
    return R.mx("m1", "nca", "--json", "deploy", "-f", "-", *args, input=document)


def revision():
    rc, body = R.nca("m1", "cluster", "status")
    assert rc == 0, body
    return body["revision"]


for n in range(1, 2001):
    rc, out, err = deploy("--dry-run")
    assert rc == 0, err
    token = json.loads(out)["review_token"]
    if token.startswith("-"):
        break
else:
    sys.exit("no token began with '-' in 2000 previews")
print(f"preview {n}: the review token begins with '-' ({len(token)} characters)", flush=True)
before = revision()
rc, out, err = deploy("--review-token", token)
first = (err.decode(errors="replace").strip() or out.decode(errors="replace").strip()).replace(token, "TOKEN")
after = revision()
rc_get, _ = R.nca("m1", "app", "get", "tokenprobe")
accepted = rc == 0 and after == before + 1 and rc_get == 0
print(f"RESULT --review-token TOKEN: exit {rc}, revision {before} -> {after}, app get exit {rc_get}: "
      f"{'' if accepted else first.splitlines()[0][:200] if first else ''}")
rc_remove = R.mx("m1", "nca", "app", "remove", "tokenprobe")[0]
print("removed tokenprobe: exit", rc_remove)
print("RESULT a token that begins with '-' is accepted" if accepted else "FAIL the token was not accepted")
sys.exit(0 if accepted else 1)
