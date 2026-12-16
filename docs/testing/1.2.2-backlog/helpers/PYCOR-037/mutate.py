#!/usr/bin/env python3
"""Negative control for PYCOR-037: patch a COPY of the SDK source so that a committed `cluster.deploy` also removes every app it
does not name. The SDK has no prune flag; this stands for "a build whose deploy of a subset sends a prune flag".

    python3 mutate.py COPY_SRC ORIGINAL_SRC     prints the unified diff of the one edit

`cluster.py`, `Cluster.deploy`: after the daemon answered a deploy that is not a preview, list `apps.list()` and call
`apps.remove(id, disconnect=True)` for each app whose id is not among the `app` resources of the request. The text to replace must
occur exactly once. The original source is only read, to print the diff.
"""
import difflib
import os
import sys

copy, original = sys.argv[1], sys.argv[2]
REL = "nabedra_container_apps/cluster.py"
OLD = """        if dry_run:
            return Preview._from_wire(data, body)
        return Deployment._from_wire(data, self._transport)
"""
NEW = """        if dry_run:
            return Preview._from_wire(data, body)
        named = {entry["spec"]["id"] for entry in body["resources"] if entry["kind"] == "app"}
        for stored in self.apps.list():
            if stored.id not in named:
                self.apps.remove(stored.id, disconnect=True)
        return Deployment._from_wire(data, self._transport)
"""
path = os.path.join(copy, REL)
text = open(path).read()
if text.count(OLD) != 1:
    sys.exit(f"{REL}: the text to replace occurs {text.count(OLD)} times")
open(path, "w").write(text.replace(OLD, NEW))
before = open(os.path.join(original, REL)).read().splitlines(keepends=True)
after = open(path).read().splitlines(keepends=True)
sys.stdout.writelines(difflib.unified_diff(before, after, f"a/{REL}", f"b/{REL}", n=2))
