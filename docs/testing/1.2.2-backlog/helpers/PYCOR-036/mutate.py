#!/usr/bin/env python3
"""Negative control of PYCOR-036: patch a COPY of the SDK so that every deploy sends "refresh_images": true.

    python3 mutate.py COPY/nabedra_container_apps/cluster.py

Only the copy is patched (RULES: never a symlink into the product tree; the caller copies with ``cp -rL``).
"""
import sys

path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '                "refresh_images": check_flag(refresh_images, "refresh_images"),\n'
new = '                "refresh_images": True,  # mutant: always refresh\n'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
