"""PYCOR-017: compares a result object with the wire object it was built from, attribute by attribute, by the rules of
table.py. Shared by the scripted part and the live part. Standard library only."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import table as T


def short(value, limit=90) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def compare(cls: str, obj, wire, path: str, rows: list, extra: list | None = None) -> int:
    """Compares every attribute of the class in the table with ``wire``. Appends one row per attribute to ``rows``:
    (path, attribute, wire field, wire value, expected, actual, ok). Returns the number of mismatches. A wire field that
    no row names is appended to ``extra`` as (path, field)."""
    bad = 0
    if not isinstance(wire, dict):
        rows.append((path, "<object>", "", short(wire), "a JSON object", short(obj), False))
        return 1
    known = {name for _a, name, _k, _g, _s in T.CLASSES[cls]}
    if extra is not None:
        for field in wire:
            if field not in known:
                extra.append((path, field))
    for attr, name, kind, arg, _src in T.CLASSES[cls]:
        present = name in wire
        value = wire.get(name)
        exp = T.expected(kind, arg, present, value)
        where = f"{path}.{attr}"
        if not hasattr(obj, attr):
            rows.append((where, attr, name, short(value), short(exp), "<no such attribute>", False))
            bad += 1
            continue
        actual = getattr(obj, attr)
        ok, shown = judge(exp, actual, where, rows, extra)
        if exp[0] in ("obj", "objs"):
            bad += shown  # nested mismatches were counted below
            continue
        rows.append((where, attr, name, short(value) if present else "<absent>", short(exp[1] if len(exp) > 1 else None), short(actual), ok))
        bad += 0 if ok else 1
    return bad


def judge(exp, actual, where, rows, extra):
    tag = exp[0]
    if tag == "none":
        return actual is None, 0
    if tag == "str":
        return type(actual) is str and actual == exp[1], 0
    if tag == "int":
        return type(actual) is int and actual == exp[1], 0
    if tag == "float":
        return type(actual) is float and actual == exp[1], 0
    if tag == "bool":
        return type(actual) is bool and actual is exp[1], 0
    if tag == "time":
        good = (isinstance(actual, dt.datetime) and actual.tzinfo is not None and actual.utcoffset() == dt.timedelta(0)
                and actual - T.EPOCH == exp[1] - T.EPOCH)
        return good, 0
    if tag == "day":
        return type(actual) is dt.date and actual == exp[1], 0
    if tag == "money":
        return type(actual) is Decimal and actual.as_tuple() == exp[1].as_tuple(), 0
    if tag == "json":
        try:
            return T.canon(actual) == T.canon(exp[1]), 0
        except (TypeError, ValueError):
            return False, 0
    if tag == "list":
        try:
            return isinstance(actual, (list, tuple)) and T.canon(list(actual)) == T.canon(exp[1]), 0
        except (TypeError, ValueError):
            return False, 0
    if tag == "obj":
        cls, wire = exp[1], exp[2]
        if type(actual).__name__ != cls:
            rows.append((where, "<type>", "", "", cls, type(actual).__name__, False))
            return False, 1
        return True, compare(cls, actual, wire, where, rows, extra)
    if tag == "objs":
        cls, wires = exp[1], exp[2]
        if not isinstance(actual, (list, tuple)) or len(actual) != len(wires):
            rows.append((where, "<length>", "", str(len(wires)), "a list of that length", short(actual), False))
            return False, 1
        bad = 0
        for index, (item, wire) in enumerate(zip(actual, wires)):
            if type(item).__name__ != cls:
                rows.append((f"{where}[{index}]", "<type>", "", "", cls, type(item).__name__, False))
                bad += 1
                continue
            bad += compare(cls, item, wire, f"{where}[{index}]", rows, extra)
        return bad == 0, bad
    raise AssertionError(tag)
