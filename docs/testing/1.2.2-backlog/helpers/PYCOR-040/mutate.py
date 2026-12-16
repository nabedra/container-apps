#!/usr/bin/env python3
"""Negative control for PYCOR-040: patch a COPY of the package (never the clone) so that ``UsageRow`` parses every
counter through ``float``: ``int(float(<the integer of the answer>))``, which loses every digit above 2**53.

    python3 mutate.py <copy of nabedra_container_apps>
"""
import sys

path = sys.argv[1].rstrip("/") + "/status.py"
text = open(path, encoding="utf-8").read()
names = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
         "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
for name in names:
    old = f'{name}=wire.integer("{name}"),'
    new = f'{name}=int(float(wire.integer("{name}"))),  # mutant: through float'
    assert text.count(old) == 1, (name, text.count(old))
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
