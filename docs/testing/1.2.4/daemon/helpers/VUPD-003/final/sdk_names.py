"""Every public name of the SDK with its parameters: modules not starting with `_`, the names of the
package's `__all__`, and every public method and field of each public class."""

import dataclasses
import importlib
import inspect
import pkgutil

import nabedra_container_apps as sdk


def params(thing):
    try:
        return str(inspect.signature(thing))
    except (TypeError, ValueError):
        return ""


modules = [sdk]
for info in pkgutil.iter_modules(sdk.__path__):
    if not info.name.startswith("_"):
        try:
            modules.append(importlib.import_module(f"{sdk.__name__}.{info.name}"))
        except ImportError as failure:
            print(f"not imported: {info.name}: {failure}")

seen, lines = set(), []
todo = [(f"{m.__name__}.{n}", getattr(m, n)) for m in modules
        for n in getattr(m, "__all__", [x for x in vars(m) if not x.startswith("_")])]
# The collections behind `cluster.<name>` are classes of private modules.
for info in pkgutil.iter_modules(sdk.__path__):
    if info.name.startswith("_") and not info.name.startswith("__"):
        module = importlib.import_module(f"{sdk.__name__}.{info.name}")
        todo += [(f"{module.__name__}.{n}", getattr(module, n)) for n in getattr(module, "__all__", [])]
for name, thing in todo:
    if inspect.ismodule(thing) or (not inspect.isclass(thing) and not callable(thing)):
        lines.append(name)
        continue
    if not str(getattr(thing, "__module__", "")).startswith(sdk.__name__) or thing in seen:
        continue
    seen.add(thing)
    lines.append(f"{name}{params(thing)}")
    if inspect.isclass(thing):
        fields = [f.name for f in dataclasses.fields(thing)] if dataclasses.is_dataclass(thing) else []
        for member in sorted(set(dir(thing)) | set(fields)):
            if not member.startswith("_"):
                value = getattr(thing, member, None)
                lines.append(f"{name}.{member}{params(value) if callable(value) else ''}")
print("\n".join(sorted(set(lines))))
