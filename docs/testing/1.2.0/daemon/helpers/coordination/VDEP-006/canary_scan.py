"""Canary scanner for VDEP-006: seeded credentials, their encodings, per-source counts, controls.

A canary is a value that must not appear in NCA output. The scanner looks for each canary
(and for the secret component of generated credentials) in these encodings of the raw bytes:

- plaintext: UTF-8 bytes;
- json_escaped: JSON with ASCII escapes, JSON with raw UTF-8, JSON with escaped slashes, and the
  escaping of Rust's Debug format (the daemon logs with `tracing`);
- base64: standard and URL-safe base64 at all three byte alignments (a canary inside a longer
  base64 string starts at any of three offsets);
- hex: lower and upper case;
- url: percent-encoding.

Counts are per source and per canary kind and encoding. A match is reported by source, kind,
encoding and the surrounding bytes with every canary match replaced by a placeholder, never as
a value. Nothing here writes a canary to disk except the control fixture, which lives in a
temporary directory that is removed on exit.
"""

import base64
from collections import Counter, defaultdict
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

ENCODINGS = ("plaintext", "json_escaped", "base64", "hex", "url")
REQUIRED_ENCODINGS = ("plaintext", "json_escaped", "base64")
MIN_LENGTH = 16
CONTEXT = 40


def _base64_forms(raw):
    """Standard and URL-safe base64 of raw, at the three alignments, without edge characters
    that depend on the bytes next to the canary."""
    forms = []
    for lead in (0, 1, 2):
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            text = encode(b"\0" * lead + raw)
            # Keep only the characters wholly inside the canary: those that start at or after the
            # first byte of the canary and end at or before its last byte (6 bits per character).
            first = -(-8 * lead // 6)
            end = (8 * (lead + len(raw))) // 6
            piece = text[first:end]
            if len(piece) >= 12:
                forms.append(piece)
    return forms


def _rust_debug(text):
    out = []
    for char in text:
        if char == '"':
            out.append('\\"')
        elif char == "\\":
            out.append("\\\\")
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 0x20:
            out.append("\\u{%x}" % ord(char))
        else:
            out.append(char)
    return "".join(out)


def forms_of(text):
    """The encodings of one string, as {encoding: [bytes, ...]} without duplicates across
    encodings (the first encoding that produces a pattern owns it)."""
    raw = text.encode()
    candidates = {
        "plaintext": [raw],
        "json_escaped": [
            json.dumps(text, ensure_ascii=True)[1:-1].encode(),
            json.dumps(text, ensure_ascii=False)[1:-1].encode(),
            json.dumps(text, ensure_ascii=True)[1:-1].replace("/", "\\/").encode(),
            _rust_debug(text).encode(),
        ],
        "base64": _base64_forms(raw),
        "hex": [raw.hex().encode(), raw.hex().upper().encode()],
        "url": [quote(text, safe="").encode()],
    }
    owned = set()
    result = {}
    for encoding in ENCODINGS:
        patterns = []
        for pattern in candidates[encoding]:
            if pattern and pattern not in owned:
                owned.add(pattern)
                patterns.append(pattern)
        result[encoding] = patterns
    return result


class Canary:
    """One seeded credential. `extras` are further strings that identify it (for example the
    secret component of an API key, or the bearer inside a join token)."""

    def __init__(self, kind, name, value, extras=()):
        assert len(value) >= MIN_LENGTH, "a canary must be long enough to be unique"
        self.kind, self.name, self.value = kind, name, value
        self.strings = [value, *[extra for extra in extras if len(extra) >= MIN_LENGTH]]
        merged = {encoding: [] for encoding in ENCODINGS}
        for text in self.strings:
            for encoding, patterns in forms_of(text).items():
                merged[encoding].extend(p for p in patterns if p not in merged[encoding])
        self.regexes = {}
        for encoding, patterns in merged.items():
            if patterns:
                # Longest first: the full credential wins over its own secret component.
                ordered = sorted(patterns, key=len, reverse=True)
                self.regexes[encoding] = re.compile(b"|".join(re.escape(p) for p in ordered))

    def matches(self, payload):
        for encoding, regex in self.regexes.items():
            for found in regex.finditer(payload):
                yield encoding, found.start(), found.end()


class Scan:
    """Observations by source. `source` is a (group, label) pair; `exclusion` names the reason
    a capture is outside the criteria (it is still counted, in a separate table)."""

    def __init__(self, canaries):
        self.canaries = list(canaries)
        self.rows = defaultdict(Counter)      # (group, label) -> counters
        self.excluded = defaultdict(Counter)  # (group, label, reason) -> counters
        self.findings = []                    # redacted detail of every match outside exclusions

    def _redact(self, payload, start, end, label):
        """Context around [start, end) with every canary match replaced by a placeholder."""
        lo, hi = max(0, start - CONTEXT), min(len(payload), end + CONTEXT)
        window = bytearray(payload[lo:hi])
        spans = []
        for canary in self.canaries:
            for encoding, a, b in canary.matches(bytes(window)):
                spans.append((a, b, f"<CANARY {canary.kind}/{canary.name} {encoding}>".encode()))
        out, at = bytearray(), 0
        for a, b, tag in sorted(spans):
            if a < at:
                continue
            out += window[at:a] + tag
            at = b
        out += window[at:]
        return bytes(out).decode("utf-8", "replace")

    def observe(self, group, label, payload, exclusion=None):
        counters = (self.excluded[(group, label, exclusion)] if exclusion else self.rows[(group, label)])
        counters.update(captures=1, bytes=len(payload))
        hits = Counter()
        for canary in self.canaries:
            for encoding, start, end in canary.matches(payload):
                counters[f"{canary.kind}.{encoding}"] += 1
                hits[(canary.kind, canary.name, encoding)] += 1
                if not exclusion and len(self.findings) < 200:
                    self.findings.append({
                        "group": group, "source": label, "kind": canary.kind,
                        "canary": canary.name, "encoding": encoding,
                        "context": self._redact(payload, start, end, label),
                    })
        return hits

    def total(self, *, groups=None):
        return sum(count for (group, _), row in self.rows.items() if groups is None or group in groups
                   for key, count in row.items() if "." in key)

    def table(self):
        """Redacted counts per group: captures, bytes and matches by kind.encoding."""
        groups = defaultdict(Counter)
        for (group, _), row in self.rows.items():
            groups[group].update(row)
        return {group: dict(counter) for group, counter in sorted(groups.items())}

    def sources(self):
        return {f"{group} :: {label}": dict(row) for (group, label), row in sorted(self.rows.items())}

    def exclusions(self):
        return {f"{group} :: {label} :: {reason}": dict(row)
                for (group, label, reason), row in sorted(self.excluded.items())}


# ---------------------------------------------------------------- control fixture ----------------

def _frame(shape, pattern):
    """A capture that looks like a real source, carrying `pattern` (bytes) verbatim."""
    if shape == "api_body":
        return b'{"items":[{"id":"control","note":"' + pattern + b'"}]}'
    if shape == "journal_text":
        return b"Dec 13 10:00:00 m1 nca[1]: INFO control line " + pattern + b" end\n"
    if shape == "cli_stderr":
        return b'{"error":{"code":"control","message":"' + pattern + b'"}}\n'
    if shape == "raw_db":
        return b"SQLite format 3\0" + bytes(range(256)) * 4 + pattern + bytes(64)
    if shape == "receiver":
        return b"POST /control HTTP/1.1\r\nX-Control: " + pattern + b"\r\n\r\n"
    raise ValueError(shape)


SHAPES = ("api_body", "journal_text", "cli_stderr", "raw_db", "receiver")


def _own_pattern(canary, encoding):
    """A pattern of this encoding from the canary's own value, if the encoding has one."""
    own = forms_of(canary.value)[encoding]
    return own[0] if own else None


def control_fixture(canaries):
    """Seed every canary, in every encoding that has its own pattern, into every source shape of
    a temporary fixture directory, then read the files back through a fresh Scan each.

    Returns a list of dicts, one per (canary, encoding): the shapes seeded, the shapes in which
    that canary and encoding was detected, and the shapes in which anything else was detected.
    An encoding without its own pattern (the escaped form of a credential with no JSON-special
    characters equals its plaintext) is reported as `identical`, and the JSON document shape
    covers it through the plaintext pattern.
    """
    report = []
    with tempfile.TemporaryDirectory(prefix="vdep006-control-") as directory:
        root = Path(directory)
        written = []
        for canary in canaries:
            for encoding in ENCODINGS:
                pattern = _own_pattern(canary, encoding)
                if pattern is None:
                    report.append({"kind": canary.kind, "canary": canary.name, "encoding": encoding,
                                   "identical": True})
                    continue
                for shape in SHAPES:
                    path = root / f"{len(written):05d}.{shape}"
                    path.write_bytes(_frame(shape, pattern))
                    written.append((path, canary, encoding, shape))
        by_pair = {}
        for path, canary, encoding, shape in written:
            scan = Scan(canaries)
            hits = scan.observe("control", shape, path.read_bytes())
            wanted = (canary.kind, canary.name, encoding)
            entry = by_pair.setdefault(wanted, {"kind": canary.kind, "canary": canary.name, "encoding": encoding,
                                                "seeded": [], "detected": [], "extra": []})
            entry["seeded"].append(shape)
            if hits.get(wanted, 0) >= 1:
                entry["detected"].append(shape)
            # Another encoding of the same canary is not a confusion (a join token holds its own
            # bearer in base64); a hit of a different canary is.
            if any(key[:2] != wanted[:2] for key in hits):
                entry["extra"].append(shape)
        report.extend(by_pair.values())
    return report



