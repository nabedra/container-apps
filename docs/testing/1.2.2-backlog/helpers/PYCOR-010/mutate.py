#!/usr/bin/env python3
"""Negative control for PYCOR-010: patch a COPY of the package (never the clone) so that ``cluster.deploy`` reads
the cluster revision before the write and returns that value as the deployment's revision.

    python3 mutate.py <copy of nabedra_container_apps>
"""
import sys

path = sys.argv[1].rstrip("/") + "/cluster.py"
text = open(path, encoding="utf-8").read()
old = '''        data = self._transport.request("POST", "/v3/deploy", body, write="repeatable", redact=redact)
        if dry_run:
            return Preview._from_wire(data, body)
        return Deployment._from_wire(data, self._transport)
'''
new = '''        before = self.status().revision  # mutant: the revision is read before the write
        data = self._transport.request("POST", "/v3/deploy", body, write="repeatable", redact=redact)
        if dry_run:
            return Preview._from_wire(data, body)
        return __import__("dataclasses").replace(Deployment._from_wire(data, self._transport), revision=before)
'''
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
