"""Runs inside a venv (python -I -B probe.py): reports what the installed distribution looks like.

Prints one JSON object on stdout: interpreter, module version, metadata version, where the module was
imported from, whether py.typed is there, and every file of the venv's site-packages with its sha256.
It never reads or prints any environment variable.
"""

import hashlib
import importlib.metadata as md
import importlib.resources
import json
import os
import sys
import sysconfig

import nabedra_container_apps as pkg

site = sysconfig.get_paths()["purelib"]
files = {}
for root, _dirs, names in os.walk(site):
    for name in names:
        path = os.path.join(root, name)
        rel = os.path.relpath(path, site).replace(os.sep, "/")
        with open(path, "rb") as handle:
            files[rel] = hashlib.sha256(handle.read()).hexdigest()

dist = md.distribution("nabedra-container-apps")
record = sorted(str(item).replace(os.sep, "/") for item in (dist.files or []))
print(json.dumps({
    "sys_version": sys.version,
    "version_info": list(sys.version_info[:3]),
    "executable": sys.executable,
    "module_version": pkg.__version__,
    "metadata_version": md.version("nabedra-container-apps"),
    "metadata_name": dist.metadata["Name"],
    "requires_python": dist.metadata["Requires-Python"],
    "module_file": pkg.__file__,
    "site": site,
    "py_typed_file": os.path.isfile(os.path.join(os.path.dirname(pkg.__file__), "py.typed")),
    "py_typed_resource": importlib.resources.files(pkg).joinpath("py.typed").is_file(),
    "import_name_by_top_level": sorted(set((dist.read_text("top_level.txt") or "").split())),
    "record_files": record,
    "files": files,
}))
