"""Audit one fresh installed-SDK import process without retaining file contents."""

import atexit
from collections import Counter
import importlib
import json
import logging
import os
from pathlib import Path
import pkgutil
import signal
import ssl
import sys
import sysconfig
import threading
import time
import warnings


def global_state():
    return {
        "thread_count": threading.active_count(),
        "atexit_callbacks": atexit._ncallbacks(),
        "logging_handlers": tuple(logging.root.handlers),
        "sigint": signal.getsignal(signal.SIGINT),
        "sigterm": signal.getsignal(signal.SIGTERM),
        "warnings_filters": tuple(warnings.filters),
        "default_tls_context": ssl._create_default_https_context,
    }


def main():
    package = importlib.util.find_spec("nabedra_container_apps")
    package_path = Path(package.origin).parent
    stdlib = Path(sysconfig.get_path("stdlib"))
    native_modules = Path(sys.base_prefix) / "DLLs"
    configs = Path(os.environ["XDG_CONFIG_HOME"])
    module_names = [m.name for m in pkgutil.iter_modules(package.submodule_search_locations,
                                                       prefix="nabedra_container_apps.")]
    events = []
    active = True

    def audit(event, args):
        if active and (event == "open" or event.startswith("socket.") or event in
                       {"os.listdir", "subprocess.Popen", "os.system", "os.exec",
                        "_thread.start_new_thread", "sys.setprofile"}):
            events.append((event, args[0] if args else None))

    baseline = global_state()
    sys.addaudithook(audit)
    started = time.monotonic()
    if "--without-sdk-import" not in sys.argv:
        importlib.import_module("nabedra_container_apps")
        for module in module_names:
            importlib.import_module(module)
    active = False
    final = global_state()
    classified = Counter()
    examples = set()
    for event, target in events:
        if event != "open":
            classified[event] += 1
            continue
        if not isinstance(target, (str, bytes)):
            classified["fd_open"] += 1
            continue
        path = Path(os.fsdecode(target))
        if path.is_relative_to(package_path):
            classified["package_module_file"] += 1
        elif path.is_relative_to(stdlib) or path.is_relative_to(native_modules):
            classified["stdlib_loader_file"] += 1
            if len(examples) < 8:
                examples.add(path.name)
        elif path.is_relative_to(configs):
            classified["fixture_profile_open"] += 1
        else:
            classified["other_file"] += 1
    print(json.dumps({"submodules": len(module_names), "audited_events": classified,
                      "stdlib_loader_examples": sorted(examples),
                      "global_state_fields_unchanged": [field for field in baseline if baseline[field] == final[field]],
                      "global_hooks_unchanged": baseline == final,
                      "elapsed_s": time.monotonic()-started,
                      "platform": sys.platform, "interpreter": sys.version.split()[0]}))


if __name__ == "__main__":
    main()
