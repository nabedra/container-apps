#!/usr/bin/env python3
"""The diagnosis of the live part's three refused `nca` writes: previews until the review token of one begins with
'-', then commits it as `--review-token TOKEN` and as `--review-token=TOKEN`. Run on the check's cluster; prints no
token."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

document = json.dumps({"resources": [{"kind": "app", "spec": {
    "id": "tokenprobe", "image": f"{R.REGISTRY}/live/busybox:stable", "scale": 0, "port": None}}]}).encode()


def nca(*args):
    rc, out, err = R.mx("m1", "nca", "--json", "deploy", "-f", "-", *args, input=document)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


for n in range(1, 1001):
    rc, out, err = nca("--dry-run")
    assert rc == 0, err
    token = json.loads(out)["review_token"]
    if token.startswith("-"):
        break
else:
    sys.exit("no token began with '-' in 1000 previews")
print(f"preview {n}: the review token begins with '-' ({len(token)} characters)")
for label, args in (("--review-token TOKEN", ["--review-token", token]), ("--review-token=TOKEN", [f"--review-token={token}"])):
    rc, out, err = nca(*args)
    first = (err.strip() or out.strip()).replace(token, "TOKEN").splitlines()[0]
    print(f"{label}: exit {rc}: {first[:160]}")
rc, out, err = R.mx("m1", "nca", "app", "remove", "tokenprobe")
print("removed tokenprobe: exit", rc)
