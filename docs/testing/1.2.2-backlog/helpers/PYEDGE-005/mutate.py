#!/usr/bin/env python3
"""Negative control for PYEDGE-005: patch a COPY of the SDK source so that a version condition is dropped.

    python3 mutate.py COPY_SRC ORIGINAL_SRC     prints the unified diff of the two edits

1. `_transport.py`, `Transport._head`: the `If-Match` line is no longer written (the SDK drops `if_version` from the request).
2. `_deployment.py`, `Preview._commit`: the review token is no longer put in the body of the commit (the reviewed deploy
   becomes an unreviewed deploy, the SDK's only deploy-time condition).
Both edits must match exactly once. The original source is only read, to print the diff.
"""
import difflib
import os
import sys

copy, original = sys.argv[1], sys.argv[2]
EDITS = [
    ("nabedra_container_apps/_transport.py",
     "        if if_match is not None:\n            lines.append(f\"If-Match: {if_match}\")",
     "        if False and if_match is not None:\n            lines.append(f\"If-Match: {if_match}\")"),
    ("nabedra_container_apps/_deployment.py",
     "        data.update(dry_run=False, review_token=self.review_token)",
     "        data.update(dry_run=False)"),
]
for rel, old, new in EDITS:
    path = os.path.join(copy, rel)
    text = open(path).read()
    if text.count(old) != 1:
        sys.exit(f"{rel}: the text to replace occurs {text.count(old)} times")
    open(path, "w").write(text.replace(old, new))
    before = open(os.path.join(original, rel)).read().splitlines(keepends=True)
    after = open(path).read().splitlines(keepends=True)
    sys.stdout.writelines(difflib.unified_diff(before, after, f"a/{rel}", f"b/{rel}", n=1))
