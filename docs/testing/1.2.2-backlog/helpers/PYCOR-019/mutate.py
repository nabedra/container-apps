#!/usr/bin/env python3
"""The negative control of PYCOR-019: a copy of the SDK whose log stream drops empty lines.
Usage: python3 mutate.py SDK_SRC COPY_DIR     (COPY_DIR is created with cp -r -L semantics: real files, no symlinks)
Prints the unified diff of the change; the product tree is only read."""
import difflib
import pathlib
import shutil
import sys

src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
shutil.rmtree(dst, ignore_errors=True)
shutil.copytree(src, dst, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
f = dst / "nabedra_container_apps" / "_common.py"
text = f.read_text()
old = """        try:
            return Log._from_wire(value)
        except ContainerAppsError:
            self.close()
            raise
"""
new = """        try:
            log = Log._from_wire(value)
        except ContainerAppsError:
            self.close()
            raise
        if log.message == "":  # MUTANT: a build that drops empty lines
            return self.__next__()
        return log
"""
assert text.count(old) == 1, "the line to mutate was not found exactly once"
f.write_text(text.replace(old, new))
orig = (src / "nabedra_container_apps" / "_common.py").read_text().splitlines(keepends=True)
sys.stdout.writelines(difflib.unified_diff(orig, f.read_text().splitlines(keepends=True),
                                           "a/sdk/python/src/nabedra_container_apps/_common.py",
                                           "b/sdk/python/src/nabedra_container_apps/_common.py"))
