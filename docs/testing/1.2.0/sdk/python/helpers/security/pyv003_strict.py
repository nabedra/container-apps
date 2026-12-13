"""PYV-003 strict form set for the scanner of the combined live run (final wheel).

`pyv003_fixture.Markers` looks for each sentinel in four forms: raw, JSON-escaped (ASCII and
Unicode, one level) and percent-encoded. A peer that quotes the request body as a string inside its
JSON error puts a value there escaped more than once, which those forms do not cover. This module
adds, on top of the unchanged four, for every sentinel (the full value and each component):

  * the value JSON-escaped up to three times, with and without `ensure_ascii` at each level, and the
    percent-encoding of each of these;
  * the Python `repr` text of each of these (the part between the quotes), and its JSON-escape;
  * for write values (`PYV3-<kind>-<32 hex>` plus decoration) the unique base text as a component of
    its own, so that a value whose decoration was re-encoded still counts when its base stays readable.

Nothing is removed from the existing forms; the scan only looks for more. `install()` extends
`Markers.add` of the fixture module in place; it must run before a marker is added.
"""

import json
import re
from urllib.parse import quote

DEPTH = 3
BASE = re.compile(r"PYV3-(?:secret|password|literal)(?:-\d)?-[0-9a-f]{32}")
CREDENTIAL = re.compile(r"nca_v1\.[A-Za-z0-9_-]{20,}|ncaj_[A-Za-z0-9_-]{20,}|nca_tok_[0-9a-f]+_[A-Za-z0-9_-]{20,}")
STATIC_LABELS = ("bootstrap-head", "bootstrap-tail")


def escaped_forms(text):
    """text, JSON-escaped up to DEPTH times (both ensure_ascii modes at each level)."""
    level = {text}
    forms = set(level)
    for _ in range(DEPTH):
        level = {json.dumps(form, ensure_ascii=ascii_only)[1:-1] for form in level for ascii_only in (True, False)}
        forms |= level
    return forms


def escaped_form(text, levels):
    """text JSON-escaped `levels` times with the default (ASCII) escaping, as one nested echo."""
    for _ in range(levels):
        text = json.dumps(text)[1:-1]
    return text


def quote_form(text):
    return quote(text, safe="")


def strict_forms(text):
    forms = escaped_forms(text)
    forms |= {quote(form, safe="") for form in forms}
    forms |= {repr(form)[1:-1] for form in list(forms)}
    forms |= {json.dumps(form)[1:-1] for form in list(forms)}
    return sorted(forms, key=lambda form: (-len(form), form))


def base_of(text):
    found = BASE.match(text)
    return found.group(0) if found and found.group(0) != text else None


def install(fx):
    original = fx.Markers.add

    def add(self, label, text, group, _base=False):
        original(self, label, text, group)
        if not hasattr(self, "frozen"):
            self.frozen = {}
        if not _base:
            self.frozen[label] = self.forms[label]  # the four forms the frozen scanner looks for
        self.forms[label] = tuple(dict.fromkeys((*self.forms[label], *strict_forms(text))))
        base = None if _base else base_of(text)
        if base and len(base) >= 8:
            add(self, f"{label}-base", base, group, _base=True)

    def frozen_scan(self, text, allow=()):
        """The scan exactly as `Markers.scan` of the fixture does it, with the four frozen forms."""
        return sorted(label for label, forms in self.frozen.items()
                      if not self.allowed(label, allow) and any(form in text for form in forms))

    fx.Markers.add = add
    fx.Markers.frozen_scan = frozen_scan


def family(label):
    """Label without the per-issuance tag (`-c12`, `-bundle-api`)."""
    return re.sub(r"-(c\d+|bundle-\w+)", "", label)


def sentinel_class(label):
    label = family(label)
    if label.startswith("bootstrap-head") or label.startswith("bootstrap-tail"):
        return "static bootstrap text"
    if label.startswith("bootstrap-script"):
        return "bootstrap secret (whole script)"
    if label.startswith("join"):
        return "join token, payload, bearer"
    if label.startswith("init"):
        return "client's own key and parts"
    if label.startswith("issued"):
        return "newly issued API key and parts"
    if label.startswith("secret-"):
        return "secret value / secret-file content"
    if label.startswith("password-"):
        return "registry password"
    if label.startswith("literal"):
        return "ordinary file content"
    return "other"


def is_static(label):
    return sentinel_class(label) == "static bootstrap text"
