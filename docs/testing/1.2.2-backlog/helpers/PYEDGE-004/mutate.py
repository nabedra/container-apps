#!/usr/bin/env python3
"""PYEDGE-004 negative control: removes the local id checks from a COPY of the SDK package.

    python3 mutate.py <copy of nabedra_container_apps>

Two edits, each asserted to match exactly once:
  specs.py   _check_dns_label  (app, job, secret and webhook ids) returns its argument unchecked
  _common.py check_opaque_id   (machine, pod, run, token, volume ids) returns its argument unchecked
Every other check (integers, durations, labels, enums, image references) stays. The id values then travel to
the endpoint, percent-encoded by the path encoder.
"""
import sys
from pathlib import Path

pkg = Path(sys.argv[1])


def patch(name: str, old: str, new: str) -> None:
    path = pkg / name
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (name, text.count(old))
    path.write_text(text.replace(old, new), encoding="utf-8")


patch("specs.py",
      "    _check_string(value, path)\n    assert isinstance(value, str)\n"
      "    if not 1 <= len(value) <= 63 or _DNS_LABEL.fullmatch(value) is None:\n"
      "        raise invalid(path, \"must be a lowercase DNS label: 1-63 characters of a-z, 0-9 and inner '-'\")\n"
      "    return value\n",
      "    return value  # mutant: no DNS label check\n")
patch("_common.py",
      "    if not isinstance(value, str) or OPAQUE_ID.fullmatch(value) is None:\n"
      "        raise invalid(path, \"must be an ID issued by the cluster (1-255 characters of A-Z, a-z, 0-9, '.', '_', ':' and '-')\")\n"
      "    return value\n",
      "    return value  # mutant: no opaque id check\n")
print("mutated", pkg)
