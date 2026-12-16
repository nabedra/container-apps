#!/usr/bin/env python3
"""PYFT-007: which public calls of the SDK take a ``timeout`` (or wait, deadline, poll...) argument, and which call ``wait_until``.

    python3 signatures.py > signatures.txt

Walks every public class and function that ``nabedra_container_apps`` exports, and the collections reachable from ``Cluster`` (``apps``,
``jobs``, ``jobs.runs``, ``machines``, ...), prints the signature of every public method that has a parameter whose name contains
``timeout``, ``wait``, ``deadline``, ``poll`` or ``until``, and the methods whose name starts with ``wait``. Then greps the source for the
callers of ``wait_until`` (the loop of every wait). ``NCA_SDK_SRC`` names the tree (default: this clone's).
"""
import inspect
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
WORDS = ("timeout", "wait", "deadline", "poll", "until")
seen = set()
hits = []


def scan(obj, path, depth=0):
    if id(obj) in seen or depth > 4:
        return
    seen.add(id(obj))
    for name in sorted(dir(obj)):
        if name.startswith("_"):
            continue
        try:
            value = getattr(obj, name)
        except Exception:  # noqa: BLE001 - a property that needs an instance
            continue
        here = f"{path}.{name}"
        if inspect.isfunction(value) or inspect.ismethod(value):
            try:
                signature = inspect.signature(value)
            except (TypeError, ValueError):
                continue
            if name.startswith("wait") or any(w in p.lower() for p in signature.parameters for w in WORDS):
                hits.append((here, str(signature)))
        elif inspect.isclass(value) and value.__module__.startswith("nabedra_container_apps"):
            scan(value, here, depth + 1)


for export in sorted(nca.__all__):
    scan(getattr(nca, export), export)
# the collections of a Cluster are attributes of an instance: scan the classes the Cluster builds
import nabedra_container_apps.cluster as cluster_module  # noqa: E402

for cls_name in dir(cluster_module):
    cls = getattr(cluster_module, cls_name)
    if inspect.isclass(cls) and cls.__module__.startswith("nabedra_container_apps"):
        scan(cls, f"cluster.{cls_name}")
for module_name in ("_apps", "_jobs", "_machines", "_volumes", "_secrets", "_tokens", "_webhooks", "_certificates", "_machine_scale",
                    "_prices", "_usage", "_deployment"):
    module = __import__(f"nabedra_container_apps.{module_name}", fromlist=["x"])
    for cls_name in dir(module):
        cls = getattr(module, cls_name)
        if inspect.isclass(cls) and cls.__module__ == module.__name__:
            scan(cls, f"{module_name}.{cls_name}")

print(f"SDK {nca.__file__}")
print("public methods with a parameter named like timeout/wait/deadline/poll/until, or a name starting with wait:")
for path, signature in sorted(set(hits)):
    print(f"  {path}{signature}")
print("callers of wait_until (the loop of every wait):")
src = os.path.dirname(nca.__file__)
for name in sorted(os.listdir(src)):
    if name.endswith(".py"):
        for number, line in enumerate(open(os.path.join(src, name), encoding="utf-8"), 1):
            if re.search(r"\bwait_until\(", line) and not line.lstrip().startswith(("def ", "#", '"""')) and "``" not in line:
                print(f"  {name}:{number}: {line.strip()}")
