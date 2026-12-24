#!/usr/bin/env python3
"""Negative controls of PYCOR-006: patch a COPY of the SDK (never the product tree).

    python3 mutate.py MODE COPY_DIR/nabedra_container_apps

MODE
  dns         the DNS-label check on the id of an App is removed (the workload base class checks the id of App and Job together).
  set-order   `from_dict` of an App checks the fields one at a time, in the iteration order of a `set` of the given keys, and raises the
              first error it finds: a build that reports the defects in set order (the order depends on PYTHONHASHSEED).
  last-first  `from_dict` of an App checks the fields one at a time from the last in document order to the first: a build that reports
              the last defect first.
The probe of set-order and last-first builds the document `{"id": "a", "image": "busybox:stable"}` plus the one field it checks.
"""
import sys

mode, pkg = sys.argv[1], sys.argv[2]
path = pkg.rstrip("/") + "/specs.py"
text = open(path, encoding="utf-8").read()

if mode == "dns":
    old = '        id = _check_dns_label(_now(id), "id")\n        image = _now(image)\n'
    new = '        id = _now(id)\n        image = _now(image)\n'
else:
    old = ('        fields take their defaults; unknown fields and invalid values raise ``ValidationError``."""\n'
           '        return cls._read(data, "")\n')
    if mode == "set-order":
        pick = "list(set(data))"
    elif mode == "last-first":
        pick = ('[n for n in reversed(("id", "image", "command", "env", "reserved_cpu", "max_cpu", "reserved_memory", "max_memory", '
                '"files", "stop_timeout", "labels", "requires", "connects_to", "port", "health", "metrics_port", "routes", '
                '"volumes", "scale", "max_runtime")) if n in data]')
    else:
        raise SystemExit(f"unknown mode {mode}")
    new = ('        fields take their defaults; unknown fields and invalid values raise ``ValidationError``."""\n'
           '        if isinstance(data, dict) and cls.__name__ == "App":\n'
           f'            for _name in {pick}:\n'
           '                _part = {"id": "a", "image": "busybox:stable"}\n'
           '                _part[_name] = data[_name]\n'
           '                cls._read(_part, "")\n'
           '        return cls._read(data, "")\n')
assert text.count(old) == 1, (mode, text.count(old))
open(path, "w", encoding="utf-8").write(text.replace(old, new))
print(f"patched {path} for {mode}")
