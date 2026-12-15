#!/usr/bin/env python3
"""PYCOR-023: facts about the installed package, read in a fresh interpreter (run it as `python -I probe.py ...`).

  probe.py import NAME [ROOT]    try `from nabedra_container_apps import NAME`; print one JSON object
  probe.py inventory [ROOT]      print `__all__`, `dir()` of the root and of every module, identity and return-type facts

ROOT, when given, is a directory put first on sys.path (the patched copy of the installed package, for the control).
The script asserts that the package was imported from the directory it was told to use, never from a source tree.
"""
from __future__ import annotations

import importlib
import json
import os
import pkgutil
import sys
import types
import typing

PACKAGE = "nabedra_container_apps"


def load(root: str | None):
    if root:
        sys.path.insert(0, root)
    module = importlib.import_module(PACKAGE)
    where = os.path.dirname(os.path.realpath(module.__file__))
    if root and not where.startswith(os.path.realpath(root)):
        raise SystemExit(f"imported from {where}, not from {root}")
    if "/sdk/" in where or where.endswith("sdk/python/src/" + PACKAGE):
        raise SystemExit(f"imported from the source tree: {where}")
    return module, where


def classes_in(hint: object, found: set[type]) -> None:
    if isinstance(hint, type):
        found.add(hint)
    for arg in typing.get_args(hint):
        classes_in(arg, found)


def main() -> int:
    mode = sys.argv[1]
    if mode == "import":
        name = sys.argv[2]
        root = sys.argv[3] if len(sys.argv) > 3 else None
        if root:
            sys.path.insert(0, root)
        result: dict[str, object] = {"name": name}
        try:
            namespace: dict[str, object] = {}
            exec(f"from {PACKAGE} import {name}", namespace)
            obj = namespace[name]
            result.update(ok=True, kind=type(obj).__name__, module=getattr(obj, "__module__", None))
        except Exception as exc:  # noqa: BLE001 - the error text is the evidence
            result.update(ok=False, error=f"{type(exc).__name__}: {exc}")
        print(json.dumps(result))
        return 0

    root = sys.argv[2] if len(sys.argv) > 2 else None
    module, where = load(root)
    all_names = list(module.__all__)
    inventory: dict[str, object] = {
        "package_dir": where,
        "python": sys.version.split()[0],
        "all": all_names,
        "version": getattr(module, "__version__", None),
        "root_dir": sorted(dir(module)),
    }
    modules: dict[str, list[str]] = {PACKAGE: sorted(dir(module))}
    failed: dict[str, str] = {}
    for info in pkgutil.walk_packages(module.__path__, prefix=PACKAGE + "."):
        try:
            sub = importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001
            failed[info.name] = f"{type(exc).__name__}: {exc}"
            continue
        modules[info.name] = sorted(dir(sub))
    inventory["modules"] = modules
    inventory["module_import_failures"] = failed

    # Identity: each exported class is the object its home module holds under its own name.
    identity: dict[str, dict[str, object]] = {}
    for name in all_names:
        obj = getattr(module, name, None)
        entry: dict[str, object] = {"present": obj is not None or name in dir(module)}
        if isinstance(obj, types.ModuleType):
            entry.update(kind="module", home=obj.__name__)
        elif isinstance(obj, type):
            home = sys.modules.get(obj.__module__)
            entry.update(kind="class", home=obj.__module__, same_object=getattr(home, obj.__qualname__, None) is obj,
                         bases=[b.__name__ for b in obj.__bases__])
        else:
            entry.update(kind=type(obj).__name__, home=getattr(obj, "__module__", None), text=repr(obj)[:80])
        identity[name] = entry
    inventory["identity"] = identity

    # Return types: every class in the return annotation of every public method of the client and of each
    # collection reachable from it, with the root name (if any) that is that same object.
    root_objects = {id(getattr(module, n)): n for n in all_names if isinstance(getattr(module, n, None), type)}
    owners = {n: getattr(module, n) for n in all_names
              if isinstance(getattr(module, n, None), type) and n[:1].isupper()
              and getattr(module, n).__module__.startswith(PACKAGE)}
    returns: list[dict[str, object]] = []
    for owner_name, owner in sorted(owners.items()):
        for attr in sorted(vars(owner)):
            if attr.startswith("_") and attr != "__next__":
                continue
            member = vars(owner)[attr]
            func = member.fget if isinstance(member, property) else getattr(member, "__func__", member)
            if not callable(func):
                continue
            found: set[type] = set()
            for variant in [func, *typing.get_overloads(func)]:
                try:
                    hints = typing.get_type_hints(variant, globalns=vars(importlib.import_module(func.__module__)))
                except Exception as exc:  # noqa: BLE001
                    returns.append({"where": f"{owner_name}.{attr}", "error": f"{type(exc).__name__}: {exc}"})
                    continue
                if "return" in hints:
                    classes_in(hints["return"], found)
            for cls in sorted(found, key=lambda c: c.__qualname__):
                if cls.__module__.startswith(PACKAGE):
                    returns.append({"where": f"{owner_name}.{attr}", "class": f"{cls.__module__}.{cls.__qualname__}",
                                    "root_name": root_objects.get(id(cls))})
    inventory["returns"] = returns

    # Reach: start from Cluster and every exported *Collection class; for each public method and property take the
    # classes of its return type (elements of list, tuple, dict, union and iterator arguments included, and the
    # element types an iterator class declares through its bases); follow every package class found the same way.
    queue = [owners[n] for n in sorted(owners) if n == "Cluster" or n.endswith("Collection")]
    seen: dict[str, type] = {}
    methods = 0
    reach_errors: list[str] = []
    while queue:
        owner = queue.pop()
        key = f"{owner.__module__}.{owner.__qualname__}"
        if key in seen:
            continue
        seen[key] = owner
        found_here: set[type] = set()
        for base in getattr(owner, "__orig_bases__", ()):
            classes_in(base, found_here)
        for attr in sorted(vars(owner)):
            if attr.startswith("_"):
                continue
            member = vars(owner)[attr]
            func = member.fget if isinstance(member, property) else getattr(member, "__func__", member)
            if not callable(func):
                continue
            methods += 1
            for variant in [func, *typing.get_overloads(func)]:
                try:
                    hints = typing.get_type_hints(variant, globalns=vars(importlib.import_module(func.__module__)))
                except Exception as exc:  # noqa: BLE001
                    reach_errors.append(f"{owner.__qualname__}.{attr}: {type(exc).__name__}: {exc}")
                    continue
                if "return" in hints:
                    classes_in(hints["return"], found_here)
        queue.extend(c for c in found_here if c.__module__.startswith(PACKAGE) and f"{c.__module__}.{c.__qualname__}" not in seen)
    inventory["reach"] = {
        "methods": methods, "errors": reach_errors,
        "classes": [{"class": k, "root_name": root_objects.get(id(c)),
                     "same_at_root": getattr(module, c.__name__, None) is c} for k, c in sorted(seen.items())],
    }
    print(json.dumps(inventory))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
