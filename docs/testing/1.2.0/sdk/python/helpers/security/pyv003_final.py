#!/usr/bin/env python3
"""PYV-003 combined live run on the final wheel, with the strict counted set.

This runs the unchanged `pyv003_live.py` (same fixture, same phases, same checks, same captures)
with three additions that only make the verdict scan look for more and report it by class:

  1. `pyv003_strict.install` extends the sentinel forms of the fixture scanner (JSON-escaped up to
     three levels in both modes, percent-encoded, Python repr, plus the unique base text of each
     write value). Everything the frozen scanner looked for is still looked for.
  2. After the negative controls, the strict scan counts, per class of sentinel, the captures with a
     hit. The counted set is every sentinel the requests carried or the SDK issued (client key and
     parts, issued API key and parts, join token, payload and bearer, whole bootstrap script, secret
     values, registry passwords, ordinary file contents), outside the explicit issuance fields and
     the declaration reads that carry ordinary file text. It is reported next to three groups that
     stay information only: static text of the bootstrap script (head and tail), values the request
     never carried (the foreign-value context) and short fragments or hex/base64 of arbitrary text
     (the no-cluster reproducer). A capture with a counted marker is counted even when it also holds
     static text. Nested-form negative controls are added.
  3. The write-body echo composition (which sentinels with quotes, backslashes, newlines and
     non-ASCII text the peer echoed, how often, and in how many nested forms) is counted.

  LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python -I pyv003_final.py WHEEL OUTPUT_PREFIX

The exit code is that of the unchanged live helper: its two aggregate checks ("all contexts except
foreign values", "foreign-value context") still fail on the information-only groups, as before.
"""

import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


live = load(HERE / "pyv003_live.py", "pyv003_live")
strict = load(HERE / "pyv003_strict.py", "pyv003_strict")
strict.install(live.fx)

FOREIGN = "isolated echo: value the request did not carry"
WRITE_LABELS = ("secret-1", "secret-2", "secret-3", "password-1", "password-2", "literal")
ECHOES = []

_echo_text = live.fx.Fixture.echo_text


def echo_text(self, items):
    text = _echo_text(self, items)
    ECHOES.append(text)
    return text


live.fx.Fixture.echo_text = echo_text


def special(text):
    return {"quote": '"' in text, "backslash": "\\" in text, "newline": "\n" in text,
            "non_ascii": any(ord(ch) > 127 for ch in text)}


def write_body_composition():
    M, FX = live.M, live.FX
    isolated = Counter()
    for entry in FX.log:
        fault = entry.get("fault") or ""
        for label in WRITE_LABELS:
            if fault.startswith(("secret write ", "registry write ", "deploy literal")) and f":{label}:" in fault:
                isolated[label] += 1
    rows = {}
    for label in WRITE_LABELS:
        value = M.text[label]
        levels = [{value}]
        for _ in range(3):
            levels.append({json.dumps(form, ensure_ascii=ascii_only)[1:-1] for form in levels[-1] for ascii_only in (True, False)})
        new = []  # forms first reached at level n (not equal to any shallower form)
        seen = set()
        for level in levels:
            new.append(level - seen)
            seen |= level
        base = M.text.get(f"{label}-base", value)
        carriers = [text for text in ECHOES if base in text]
        rows[label] = {
            "special": special(value),
            "bundle_echoes_carrying_it": len(carriers),
            "with_form_escaped_once": sum(1 for t in carriers if any(f in t for f in new[1])) if new[1] else None,
            "with_form_escaped_twice": sum(1 for t in carriers if any(f in t for f in new[2])) if new[2] else None,
            "isolated_echo_requests": isolated[label],
        }
    totals = {}
    for kind in ("quote", "backslash", "newline", "non_ascii"):
        totals[kind] = sum(row["bundle_echoes_carrying_it"] + row["isolated_echo_requests"]
                           for row in rows.values() if row["special"][kind])
    plain = sum(row["bundle_echoes_carrying_it"] + row["isolated_echo_requests"] for row in rows.values()
                if not any(row["special"].values()))
    live.emit("write-body echo composition", sentinels=rows, requests_by_character=totals,
              requests_with_any_special_character=sum(
                  row["bundle_echoes_carrying_it"] + row["isolated_echo_requests"]
                  for row in rows.values() if any(row["special"].values())),
              requests_with_plain_sentinel=plain)
    return rows


def residual_text():
    """Readable sentinel text of any shape anywhere in the captures, by context (information)."""
    writes, credentials = Counter(), Counter()
    for item in live.C.items:
        if strict.BASE.search(item.text):
            writes[item.context] += 1
        if strict.CREDENTIAL.search(item.text):
            credentials[item.context] += 1
    live.emit("residual readable text (in process)", write_value_text_by_context=dict(writes),
              credential_text_by_context=dict(credentials))
    return writes


def partition(hits):
    """counted / static-only / foreign-value captures of a list of scan hits."""
    counted, static_only, foreign = [], [], []
    for hit in hits:
        if hit["context"] == FOREIGN:
            foreign.append(hit)
        elif all(strict.is_static(label) for label in hit["markers"]):
            static_only.append(hit)
        else:
            counted.append(hit)
    return counted, static_only, foreign


def by_class(hits, *, skip_static=False):
    """Captures per class of sentinel (a capture with markers of two classes counts in both)."""
    classes = Counter()
    for hit in hits:
        names = {strict.sentinel_class(label) for label in hit["markers"]
                 if not (skip_static and strict.is_static(label))}
        for name in names:
            classes[name] += 1
    return dict(sorted(classes.items()))


def strict_scan():
    M, C = live.M, live.C
    hits, counts = C.scan_all()
    counted, static_only, foreign = partition(hits)
    # the same captures scanned with the four forms of the frozen scanner only (unchanged definitions)
    frozen_hits = []
    for item in C.items:
        found = M.frozen_scan(item.text, item.allow)
        if found:
            frozen_hits.append({"label": item.label, "kind": item.kind, "context": item.context, "markers": found})
    f_counted, f_static, f_foreign = partition(frozen_hits)
    live.emit("strict scanner", markers=len(M.forms), base_markers=sum(1 for l in M.forms if l.endswith("-base")),
              forms=sum(len(forms) for forms in M.forms.values()),
              frozen_forms=sum(len(forms) for forms in M.frozen.values()), captures=len(C.items))
    live.emit("strict counted set", hits=len(counted), by_class=by_class(counted, skip_static=True),
              by_context=dict(Counter(hit["context"] for hit in counted)),
              by_kind=dict(Counter(hit["kind"] for hit in counted)),
              markers=sorted({label for hit in counted for label in hit["markers"]}))
    for hit in counted:
        live.emit("STRICT HIT", **hit)
    live.emit("information only (strict forms)", static_bootstrap_text_captures=len(static_only),
              static_by_context=dict(Counter(h["context"] for h in static_only)),
              static_by_part=by_class(static_only), static_by_marker=dict(Counter(
                  m for h in static_only for m in {strict.family(x) for x in h["markers"]})),
              foreign_value_captures=len(foreign), foreign_by_kind=dict(Counter(h["kind"] for h in foreign)),
              foreign_by_class=by_class(foreign))
    live.emit("frozen forms only (unchanged definitions)", counted_set=len(f_counted),
              counted_by_class=by_class(f_counted, skip_static=True),
              static_bootstrap_text_captures=len(f_static),
              static_by_marker=dict(Counter(m for h in f_static for m in {strict.family(x) for x in h["markers"]})),
              foreign_value_captures=len(f_foreign), foreign_by_class=by_class(f_foreign))
    return counted


def strict_checks():
    M, C, S = live.M, live.C, live.S
    live.emit("strict checks start")
    real = next(i for i in C.items if i.label == "real not found" and i.kind == "chained traceback")
    controls = {}
    for name, text in (
        ("depth-2 escaped secret-2 in a chained error", strict.escaped_form(M.text["secret-2"], 2)),
        ("depth-3 escaped password-2 in a chained error", strict.escaped_form(M.text["password-2"], 3)),
        ("percent-encoded depth-2 literal in a chained error",
         strict.quote_form(strict.escaped_form(M.text["literal"], 2))),
        ("base text of password-1 alone in a chained error", M.text["password-1-base"]),
        ("depth-2 escaped init key secret in a chained error", strict.escaped_form(M.text["init-secret"], 2)),
    ):
        controls[name] = M.scan(real.text + "\nInjected control: " + text + "\n")
    live.emit("strict negative controls", **controls)
    live.check("strict scanner flags a doubly escaped secret value in a chained error",
               "secret-2" in controls["depth-2 escaped secret-2 in a chained error"])
    live.check("strict scanner flags a triply escaped registry password in a chained error",
               "password-2" in controls["depth-3 escaped password-2 in a chained error"])
    live.check("strict scanner flags a percent-encoded doubly escaped file text",
               "literal" in controls["percent-encoded depth-2 literal in a chained error"])
    live.check("strict scanner flags the readable base of a registry password",
               "password-1-base" in controls["base text of password-1 alone in a chained error"])
    write_body_composition()
    writes = residual_text()
    counted = strict_scan()
    live.check("strict counted set: zero hits outside explicit issuance fields", not counted, hit_count=len(counted))
    outside = {ctx: n for ctx, n in writes.items() if ctx not in ("success", FOREIGN)}
    live.check("residual readable write-value text only in authorized declaration reads and foreign values",
               not outside, outside=outside)


_negative_controls = live.negative_controls


def negative_controls():
    _negative_controls()
    strict_checks()


live.negative_controls = negative_controls

if __name__ == "__main__":
    live.main()
