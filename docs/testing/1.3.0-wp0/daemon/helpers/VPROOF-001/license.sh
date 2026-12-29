#!/bin/bash
set -euo pipefail
# Summarize the upstream Rust source headers, excluding third-party dependencies.
curl -fsSL 'https://codeload.github.com/cloud-hypervisor/cloud-hypervisor/tar.gz/refs/tags/v55.0' | python3 -c '
import collections, sys, tarfile, re
counts=collections.Counter()
with tarfile.open(fileobj=sys.stdin.buffer,mode="r|gz") as t:
    for f in t:
        if f.name.endswith(".rs"):
            data=t.extractfile(f).read(2000)
            ids=re.findall(rb"SPDX-License-Identifier: *([^\n]+)", data)
            counts.update(set(ids) or [b"unknown"])
            if f.name.endswith("/cloud-hypervisor/src/main.rs"):
                print(f.name, ids)
print(counts)
assert counts and not counts[b"unknown"]'
