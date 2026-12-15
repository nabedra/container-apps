#!/usr/bin/env python3
"""PYEDGE-010: patch a COPY of the package (never the product tree) for a negative control.

    python3 make_control.py {strict|states|coerce|keyerror|lenient} COPY_OF_nabedra_container_apps_DIR

  strict    parses the status objects strictly: after each class of status.py read an object, any key of the answer that
            the class did not read raises the malformed-answer error (the "build that parses status objects strictly").
  states    maps a state string the SDK does not list to "unknown" (the three Literals of status.py).
  coerce    accepts a numeric string where an integer is expected (a revision given as a string reads as a number).
  keyerror  a missing required field raises KeyError instead of TransportError.
  lenient   (specs.py) from_dict and resources_from_dict ignore unknown fields: what a user writes is no longer strict.

The target must be a copy made with ``cp -rL``; the script refuses a path that is a symlink or lies under sdk/python/src.
"""

import re
import sys
from pathlib import Path

mode, target = sys.argv[1], Path(sys.argv[2]).resolve()
if Path(sys.argv[2]).is_symlink() or "sdk/python/src" in target.as_posix():
    raise SystemExit("refusing: give a copy made with cp -rL, outside sdk/python/src")
path = target / "status.py"
text = path.read_text(encoding="utf-8")

if mode == "strict":
    text += '''

# -- control: strict parsing of status objects ----------------------------------------------------------
_LIVE_WIRES: list = []
_ORIGINAL_INIT = _Wire.__init__


class _Tracked(dict):
    def __init__(self, data, touched):
        super().__init__(data)
        self._touched = touched

    def __getitem__(self, key):
        self._touched.add(key)
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        self._touched.add(key)
        return dict.get(self, key, default)

    def __contains__(self, key):
        self._touched.add(key)
        return dict.__contains__(self, key)


def _tracking_init(self, data, path, what):
    _ORIGINAL_INIT(self, data, path, what)
    self._touched = set()
    self._data = _Tracked(self._data, self._touched)
    _LIVE_WIRES.append(self)


_Wire.__init__ = _tracking_init


def _strictly(cls):
    original = cls.__dict__["_from_wire"].__func__

    def strict(klass, data, *, path=""):
        mark = len(_LIVE_WIRES)
        result = original(klass, data, path=path)
        mine = _LIVE_WIRES[mark:]
        del _LIVE_WIRES[mark:]
        for wire in mine:
            unknown = sorted(set(dict.keys(wire._data)) - wire._touched)
            if unknown:
                raise _malformed(wire.what, wire.at(unknown[0]), "unknown field")
        return result

    cls._from_wire = classmethod(strict)


for _name in __all__:
    _cls = globals().get(_name)
    if isinstance(_cls, type) and "_from_wire" in _cls.__dict__:
        _strictly(_cls)
'''
elif mode == "states":
    text, n = re.subn(r'cast\((.+?), wire\.text\("state"\)\)', r'_known(wire.text("state"), \1)', text)
    assert n >= 6, n
    helper = '''

def _known(value, literal):
    """Control: a state string that the Literal does not list reads as "unknown"."""
    from typing import get_args
    return value if value in get_args(literal) else "unknown"

'''
    text = text.replace("\n\ndef _malformed(", helper + "\ndef _malformed(", 1)
elif mode == "coerce":
    old = '''        value = self._need(name)
        if not isinstance(value, int) or isinstance(value, bool):
            raise self._bad(name, "must be an integer")
        return value'''
    new = '''        value = self._need(name)
        if isinstance(value, str) and value.lstrip("-").isdigit():
            return int(value)  # control: a numeric string passes for an integer
        if not isinstance(value, int) or isinstance(value, bool):
            raise self._bad(name, "must be an integer")
        return value'''
    assert text.count(old) == 1
    text = text.replace(old, new)
elif mode == "keyerror":
    old = '''            raise self._bad(name, "is missing")'''
    assert text.count(old) == 1
    text = text.replace(old, "            raise KeyError(name)  # control")
elif mode == "lenient":
    path = target / "specs.py"
    text = path.read_text(encoding="utf-8")
    old = "self._unknown = [] if _ANSWER.get() else sorted(str(name) for name in data if name not in names)"
    assert text.count(old) == 1
    text = text.replace(old, "self._unknown = []  # control: unknown fields are ignored everywhere")
else:
    raise SystemExit("unknown mode")
path.write_text(text, encoding="utf-8")
print(f"patched {path} ({mode})")
