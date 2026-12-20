#!/usr/bin/env python3
"""PYSEC-006: the scanner. It looks for secret values the harness generated in memory, in four forms (plain, base64,
URL-encoded, JSON-escaped), in every place the record names. Standard library only.

The values exist only in this process. Nothing here writes, prints or logs one: every report line holds counts and the
place where something was found (a type name, an attribute name, a dictionary key that is not a value, a variable name).
``Guard`` stops a line that would hold a needle before it is written.

Places (a hit carries one of these buckets):
  object        a str, bytes, bytearray or memoryview reachable through ``gc.get_referents`` (with the pruning below)
  sdk-frame     a local variable of a frame of the SDK package that a traceback or a thread keeps alive
  stdlib-frame  the same for a frame of the standard library
  caller-frame  the same for a frame of the harness (the caller of the SDK): reported apart, never counted as the SDK's

Pruning of the walk (so that it stays inside the objects under test and never walks the interpreter): types, modules, code
objects and built-in functions are not entered; a function is entered only through its closure cells and defaults; a
frame is entered only through its local variables (never ``f_back`` or ``f_globals``).
"""

from __future__ import annotations

import base64
import collections
import gc
import io
import json
import logging
import os
import pickle
import re
import secrets
import string
import sys
import threading
import types
import urllib.parse
import warnings
from pathlib import Path

ALPHABET = string.ascii_letters + string.digits + '"\\/+&=% <>#?:;,' + "é€"


# ---------------------------------------------------------------------------------------------------- the values
class Values:
    """Random 40-character values, kept in memory only. ``label`` names a value in reports (never the value)."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}      # vid -> value
        self.labels: dict[str, str] = {}       # vid -> label

    def make(self, label: str) -> tuple[str, str]:
        """A new unique value; returns (vid, value). It always holds a double quote or a backslash, one of / + & = %, and
        one non-ASCII character, so that the JSON-escaped and URL-encoded forms differ from the plain one."""
        while True:
            value = "".join(secrets.choice(ALPHABET) for _ in range(40))
            if not (set('"\\') & set(value) and set("/+&=%") & set(value) and any(ord(c) > 127 for c in value)):
                continue
            if sum(c.isalnum() for c in value) < 20 or value != value.strip():
                continue
            if any(value in other or other in value for other in self._values.values()):
                continue
            vid = f"V{len(self._values) + 1:02d}"
            self._values[vid] = value
            self.labels[vid] = label
            return vid, value

    def items(self):
        return list(self._values.items())

    def __len__(self) -> int:
        return len(self._values)


def _b64_needles(raw: bytes) -> set[str]:
    """The base64 text of ``raw`` (standard and URL-safe alphabet, no padding) as it can appear inside a longer base64
    text, whatever the offset of ``raw`` in the encoded bytes: the characters that depend on ``raw`` alone, for the three
    alignments."""
    found: set[str] = set()
    for offset in (0, 1, 2):
        data = b"\x00" * offset + raw
        skip = -(-offset * 8 // 6)           # first character whose 6 bits all come from raw
        end = (len(data) * 8) // 6           # characters whose 6 bits all lie inside data
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            text = encode(data).decode("ascii").rstrip("=")
            found.add(text[skip:end])
    return found


def forms_of(value: str) -> dict[str, set[str]]:
    raw = value.encode("utf-8")
    low = lambda text: re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), text)  # noqa: E731
    url = {urllib.parse.quote(value, safe=""), urllib.parse.quote(value), urllib.parse.quote_plus(value)}
    url |= {low(text) for text in url}
    j_ascii = json.dumps(value, ensure_ascii=True)[1:-1]
    j_utf = json.dumps(value, ensure_ascii=False)[1:-1]
    js = {j_ascii, j_utf, j_ascii.replace("/", "\\/"), j_utf.replace("/", "\\/"),
          json.dumps(j_ascii)[1:-1], json.dumps(j_utf)[1:-1]}
    return {"plain": {value}, "json": js - {value}, "url": url - {value}, "base64": _b64_needles(raw)}


class Needles:
    """Every needle of every value, as text and as UTF-8 bytes, behind one regular expression each."""

    def __init__(self, values: Values | None = None) -> None:
        self.text: dict[str, tuple[str, str]] = {}      # needle -> (vid, form)
        self.data: dict[bytes, tuple[str, str]] = {}
        self.vids: list[str] = []
        self._re_text = self._re_data = None
        self.min_len = 10 ** 9
        if values is not None:
            for vid, value in values.items():
                self.add(vid, value)

    def add(self, vid: str, value: str) -> None:
        self.vids.append(vid)
        for form, needles in forms_of(value).items():
            for needle in needles:
                if len(needle) < 20:
                    continue
                self.text.setdefault(needle, (vid, form))
                self.data.setdefault(needle.encode("utf-8"), (vid, form))
                self.min_len = min(self.min_len, len(needle))
        self._re_text = self._re_data = None

    def _compile(self) -> None:
        order = sorted(self.text, key=len, reverse=True)
        self._re_text = re.compile("|".join(re.escape(n) for n in order)) if order else None
        orderb = sorted(self.data, key=len, reverse=True)
        self._re_data = re.compile(b"|".join(re.escape(n) for n in orderb)) if orderb else None

    def find(self, thing) -> list[tuple[str, str, int]]:
        """[(vid, form, occurrences)] for a str, bytes, bytearray or memoryview."""
        if self._re_text is None:
            self._compile()
        if isinstance(thing, str):
            if len(thing) < self.min_len or self._re_text is None:
                return []
            table, rx = self.text, self._re_text
        else:
            if isinstance(thing, memoryview):
                try:
                    thing = thing.tobytes()
                except (ValueError, TypeError):
                    return []
            if len(thing) < self.min_len or self._re_data is None:
                return []
            table, rx = self.data, self._re_data
        counts: collections.Counter = collections.Counter()
        for match in rx.finditer(thing):
            vid, form = table[match.group(0)]
            counts[(vid, form)] += 1
        return [(vid, form, n) for (vid, form), n in sorted(counts.items())]


class Guard:
    """A report line passes through ``clean``: a line that holds a needle is replaced and counted (it must stay 0)."""

    def __init__(self, needles: Needles) -> None:
        self.needles = needles
        self.blocked = 0

    def clean(self, line: str) -> str:
        if self.needles.find(line):
            self.blocked += 1
            return "<line withheld: it held a value>"
        return line


# ---------------------------------------------------------------------------------------------------- the walk
class Hit:
    __slots__ = ("vid", "form", "bucket", "place", "count", "kind", "root")

    def __init__(self, vid, form, bucket, place, count, kind, root=None):
        self.vid, self.form, self.bucket, self.place, self.count, self.kind, self.root = vid, form, bucket, place, count, kind, root

    def __repr__(self) -> str:
        return f"Hit({self.vid},{self.form},{self.bucket},{self.place},{self.count})"


class Classifier:
    """Which code a frame belongs to: the SDK package, the harness (its own files), or the standard library."""

    def __init__(self, sdk_dir: str, harness_dirs: list[str]) -> None:
        self.sdk = os.path.normcase(os.path.realpath(sdk_dir))
        self.harness = [os.path.normcase(os.path.realpath(d)) for d in harness_dirs]

    def of(self, filename: str) -> str:
        path = os.path.normcase(os.path.realpath(filename)) if filename and not filename.startswith("<") else filename
        if path.startswith(self.sdk):
            return "sdk-frame"
        if any(path.startswith(d) for d in self.harness) or path.startswith("<"):
            return "caller-frame"
        return "stdlib-frame"


_PRUNED = (type, types.ModuleType, types.CodeType, types.BuiltinFunctionType, types.BuiltinMethodType)
_ATOMS = (int, float, bool, complex, type(None), type(Ellipsis), range, slice)


def _label(parent, child) -> str:
    """The name of the edge from ``parent`` to ``child``, computed only for a hit and never a value."""
    try:
        if isinstance(parent, dict):
            for key, val in list(parent.items()):
                if val is child:
                    return f"[{_short(key)}]"
                if key is child:
                    return "[<key>]"
        elif isinstance(parent, (list, tuple, collections.deque)):
            for i, val in enumerate(list(parent)):
                if val is child:
                    return f"[{i}]"
        elif isinstance(parent, (set, frozenset)):
            return "{item}"
        elif isinstance(parent, types.CellType):
            return "<cell>"
        elif isinstance(parent, types.MethodType):
            return "__self__" if parent.__self__ is child else "__func__"
        elif isinstance(parent, types.TracebackType):
            return "tb_frame" if parent.tb_frame is child else "tb_next"
        elif isinstance(parent, BaseException):
            for name in ("__cause__", "__context__", "__traceback__"):
                if getattr(parent, name, None) is child:
                    return name
            if any(a is child for a in parent.args):
                return "args"
        d = getattr(parent, "__dict__", None)
        if isinstance(d, dict):
            if d is child:
                return "__dict__"
            for key, val in d.items():
                if val is child:
                    return f".{key}"
        for cls in type(parent).__mro__:
            for slot in getattr(cls, "__slots__", ()) or ():
                if isinstance(slot, str) and getattr(parent, slot, None) is child:
                    return f".{slot}"
    except Exception:  # noqa: BLE001 - a label is a convenience
        pass
    return ".?"


def _short(key) -> str:
    text = key if isinstance(key, str) else type(key).__name__
    return text if len(text) <= 24 else text[:21] + "..."


class Walk:
    """One walk over the objects reachable from ``roots`` ([(name, object)]). ``hits`` lists what was found. An object is
    visited once per bucket: the same string reached through an exception's attribute (bucket ``object``) and through a
    frame of its traceback (bucket ``sdk-frame``) is reported in both."""

    def __init__(self, needles: Needles, classifier: Classifier, *, limit: int = 3_000_000, prune_modules: tuple = ()) -> None:
        self.needles, self.cls, self.limit = needles, classifier, limit
        self.prune_modules = frozenset(prune_modules)       # objects of these modules (the harness's own types) are not entered
        self.hits: list[Hit] = []
        self.visited = 0
        self.frames = collections.Counter()
        self.truncated = False
        self.ids: set[int] = set()

    def run(self, roots) -> "Walk":
        objs: dict[int, object] = {}
        seen: set[tuple[int, str]] = set()
        parent: dict[tuple[int, str], tuple[tuple[int, str] | None, str | None]] = {}
        rootid: dict[tuple[int, str], int] = {}
        stack: list[tuple[object, tuple[int, str] | None, str, str | None]] = []
        for name, obj in roots:
            stack.append((obj, None, "object", name))
        while stack:
            obj, pkey, bucket, edge = stack.pop()
            if isinstance(obj, _ATOMS) or isinstance(obj, _PRUNED):
                continue
            if self.prune_modules and getattr(type(obj), "__module__", None) in self.prune_modules:
                continue
            oid = id(obj)
            key = (oid, bucket)
            if key in seen:
                continue
            seen.add(key)
            objs[oid] = obj
            parent[key] = (pkey, edge)
            rootid[key] = oid if pkey is None else rootid[pkey]
            self.ids.add(oid)
            self.visited += 1
            if self.visited > self.limit:
                self.truncated = True
                break
            if isinstance(obj, (str, bytes, bytearray, memoryview)):
                for vid, form, n in self.needles.find(obj):
                    self.hits.append(Hit(vid, form, bucket, self._path(key, objs, parent), n, type(obj).__name__, rootid[key]))
                continue
            if isinstance(obj, types.FrameType):
                kind = self.cls.of(obj.f_code.co_filename)
                self.frames[kind] += 1
                try:
                    local_items = list(obj.f_locals.items())
                except Exception:  # noqa: BLE001
                    local_items = []
                for name, val in local_items:
                    if kind == "caller-frame":
                        self._shallow(val, kind, f"{obj.f_code.co_name}/{name}", rootid[key])
                    else:
                        stack.append((val, key, kind, f"<{obj.f_code.co_name}>/{name}"))
                continue
            for child in self._referents(obj):
                stack.append((child, key, bucket, None))
        return self

    @staticmethod
    def _referents(obj) -> list:
        if isinstance(obj, types.FunctionType):
            out: list = list(obj.__closure__ or ())
            out += list(obj.__defaults__ or ())
            out += list((obj.__kwdefaults__ or {}).values())
            return out
        if isinstance(obj, types.MethodType):
            return [obj.__self__, obj.__func__]
        return gc.get_referents(obj)

    def _shallow(self, val, kind: str, where: str, root: int) -> None:
        """A local variable of a harness frame: the value itself or the items of a plain container, one level."""
        todo = [val]
        if isinstance(val, dict):
            todo = list(val.values()) + list(val.keys())
        elif isinstance(val, (list, tuple, set, frozenset)):
            todo = list(val)
        for item in todo:
            if isinstance(item, (str, bytes, bytearray, memoryview)):
                for vid, form, n in self.needles.find(item):
                    self.hits.append(Hit(vid, form, kind, where, n, type(item).__name__, root))

    def _path(self, key, objs, parent) -> str:
        hops: list[str] = []
        cur = key
        for _ in range(14):
            pkey, edge = parent[cur]
            if pkey is None:
                hops.append(edge or "root")
                break
            if edge is None:
                edge = _label(objs[pkey[0]], objs[cur[0]])
            hops.append(f"{type(objs[pkey[0]]).__name__}{edge}")
            cur = pkey
        return " > ".join(reversed(hops))

    def summary(self) -> dict:
        by = collections.Counter()
        for h in self.hits:
            by[h.bucket] += h.count
        return {"visited": self.visited, "hits": sum(h.count for h in self.hits), "by_bucket": dict(by),
                "frames": dict(self.frames), "truncated": self.truncated}


# ---------------------------------------------------------------------------------------------------- other places
class Capture:
    """logging records, warnings, uncaught thread errors and what is written to stdout/stderr, all kept for the scan."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []
        self.warnings: list[object] = []
        self.thread_errors: list[object] = []
        self.out = io.StringIO()
        self.err = io.StringIO()
        self._real_out, self._real_err = sys.stdout, sys.stderr
        outer = self

        class _Handler(logging.Handler):
            def emit(self, record):  # noqa: D401
                outer.records.append(record)

        self._handler = _Handler(level=0)
        self._warn_ctx = warnings.catch_warnings(record=True)
        self._old_hook = threading.excepthook
        self._old_disable = logging.root.manager.disable
        self._old_level = logging.root.level

    def start(self) -> "Capture":
        logging.disable(logging.NOTSET)
        logging.root.setLevel(0)
        logging.root.addHandler(self._handler)
        self.warnings = self._warn_ctx.__enter__()
        warnings.simplefilter("always")
        threading.excepthook = lambda args: self.thread_errors.append(args)
        sys.stdout, sys.stderr = self.out, self.err
        return self

    def stop(self) -> None:
        sys.stdout, sys.stderr = self._real_out, self._real_err
        threading.excepthook = self._old_hook
        self._warn_ctx.__exit__(None, None, None)
        logging.root.removeHandler(self._handler)
        logging.root.setLevel(self._old_level)
        logging.disable(self._old_disable)

    def loggers(self) -> collections.Counter:
        return collections.Counter(r.name for r in self.records)

    def texts(self):
        """Everything captured, as (place, object-or-text) to scan: records (all attributes, the formatted message, the
        exception info), warnings, thread errors, the two streams."""
        for i, r in enumerate(self.records):
            yield f"logging.record[{i}]/{r.name}", r.__dict__
            try:
                yield f"logging.record[{i}]/{r.name}.getMessage", r.getMessage()
            except Exception:  # noqa: BLE001
                pass
        for i, w in enumerate(self.warnings):
            yield f"warnings[{i}]", (str(w.message), repr(w.message), str(w.category), w.filename)
        for i, a in enumerate(self.thread_errors):
            yield f"threading.excepthook[{i}]", (a.exc_type, a.exc_value, a.exc_traceback, a.thread)
        yield "sys.stdout", self.out.getvalue()
        yield "sys.stderr", self.err.getvalue()


def thread_frames(needles: Needles, classifier: Classifier, skip_ident: int) -> list[dict]:
    """The frames of every other thread (the whole stack of each), their locals scanned: one row per thread."""
    names = {t.ident: t.name for t in threading.enumerate()}
    rows = []
    for ident, frame in sys._current_frames().items():
        if ident == skip_ident:
            continue
        roots = []
        classes = collections.Counter()
        depth = 0
        f = frame
        while f is not None:
            roots.append((f"thread/{depth}", f))
            classes[classifier.of(f.f_code.co_filename)] += 1
            f, depth = f.f_back, depth + 1
        walk = Walk(needles, classifier, prune_modules=("endpoint", "scan", "check", "__main__", "live"))
        # a frame's f_back is not followed by the walk, so every frame of the stack is a root of its own
        walk.run(roots)
        rows.append({"thread": names.get(ident, "?"), "frames": dict(classes), "hits": walk.hits, "visited": walk.visited})
    return rows


def sdk_state(classifier: Classifier, sdk_prefix: str = "nabedra_container_apps"):
    """Roots for 'every cache the SDK could hold': module globals and class attributes of the SDK package (not its
    functions and classes), and every live instance of an SDK class, reachable from the Cluster or not."""
    roots = []
    for name, module in list(sys.modules.items()):
        if module is None or not (name == sdk_prefix or name.startswith(sdk_prefix + ".")):
            continue
        for key, val in list(vars(module).items()):
            if isinstance(val, (types.FunctionType, types.ModuleType, type)) or key.startswith("__"):
                continue
            roots.append((f"module {name}.{key}", val))
        for key, val in list(vars(module).items()):
            if isinstance(val, type) and getattr(val, "__module__", "") == name:
                for attr, member in list(vars(val).items()):
                    if isinstance(member, (types.FunctionType, staticmethod, classmethod, property, type)) or attr.startswith("__"):
                        continue
                    roots.append((f"class {val.__name__}.{attr}", member))
    count = 0
    for obj in gc.get_objects():
        if isinstance(obj, (type, types.ModuleType, types.FunctionType, types.FrameType)):
            continue
        module = getattr(type(obj), "__module__", "") or ""
        if module == sdk_prefix or module.startswith(sdk_prefix + "."):
            roots.append((f"live {type(obj).__name__}", obj))
            count += 1
    return roots, count


def exception_texts(exc: BaseException) -> list[tuple[str, object]]:
    """str, repr, args, attributes and the pickle of an exception and of its whole chain (``__cause__``, ``__context__``)."""
    out: list[tuple[str, object]] = []
    seen: set[int] = set()
    todo = [("exc", exc)]
    while todo:
        name, e = todo.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        out.append((f"{name}/str", str(e)))
        out.append((f"{name}/repr", repr(e)))
        out.append((f"{name}/args", e.args))
        out.append((f"{name}/attrs", dict(vars(e))))
        try:
            out.append((f"{name}/pickle", pickle.dumps(e)))
        except Exception:  # noqa: BLE001
            pass
        todo.append((f"{name}.__cause__", e.__cause__))
        todo.append((f"{name}.__context__", e.__context__))
    return out


def scan_files(needles: Needles, paths) -> tuple[int, int, list[str]]:
    """(files, bytes, [names of files that hold a value]) - names only."""
    files = size = 0
    bad: list[str] = []
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError:
            continue
        files += 1
        size += len(data)
        if needles.find(data):
            bad.append(str(path))
    return files, size, bad
