#!/usr/bin/env python3
"""Negative control for PYCOR-014: make ``Pod`` re-fetch its values on every attribute access.

    mutate_pod.py DIR      DIR is a ``cp -rL`` copy of the package directory ``nabedra_container_apps``

The copy is patched, never the product tree. A read of any public field of a ``Pod`` opens a new client
from the environment (``NCA_ENDPOINT``, ``NCA_API_KEY``), lists the pods of the app and returns the value of
the same pod, so every read makes a new connection.
"""
import os
import sys

path = os.path.join(sys.argv[1], "status.py")
if os.path.islink(sys.argv[1]) or os.path.islink(path):
    sys.exit("refusing to patch a symlink")
text = open(path).read()
start = text.index("class Pod:")
at = text.index("    @classmethod", start)
method = '''    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if name.startswith("_") or name not in type(self).__dataclass_fields__:
            return value
        from .cluster import Cluster  # a re-fetching Pod: one new client, one new connection, per read

        pod_id, app_id = object.__getattribute__(self, "id"), object.__getattribute__(self, "app_id")
        try:
            with Cluster.from_env() as client:
                for fresh in client.apps.pods(app_id):
                    if object.__getattribute__(fresh, "id") == pod_id:
                        return object.__getattribute__(fresh, name)
        except Exception:  # noqa: BLE001
            pass
        return value

'''
if "__getattribute__" in text[start:at]:
    sys.exit("already patched")
open(path, "w").write(text[:at] + method + text[at:])
print("patched Pod.__getattribute__ in", path)
