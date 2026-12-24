#!/usr/bin/env python3
"""The scanner of SEC-204: sentinels in raw, hex, base64, base64url and URL-encoded form, searched in byte strings.

Standard library only. A sentinel is a ``label -> str`` pair; the value is held in memory only. Every function reports counts
and places by label (``K1``, ``JW1/bearer`` ...), never a value.

Forms of one sentinel (``patterns``):
  raw        the bytes themselves
  hex        lowercase and uppercase hexadecimal
  base64     the padded and the unpadded standard-alphabet text, and the part of the text fixed by the sentinel alone when it
             sits at offset 0, 1 or 2 (mod 3) inside a longer base64 stream
  base64url  the same with the URL-safe alphabet
  url        percent-encoding (``quote`` with no safe character, upper and lower case hex digits, and ``quote_plus``), counted by
             the record as a fourth encoding for webhook URLs; applied here to every unit
  json-bytes the byte values as decimal numbers separated by "," or ", " (how the replicated log writes a byte string; an
             addition, not one of the record's forms)

``selftest()`` plants every form of a few values into synthetic units and checks that exactly those are found.
"""
import base64
import binascii
import json
import re
import time
import urllib.parse

PREFIXES = ("nca_v1.", "ncaj_", "nca_tok_")


def patterns(label, value):
    """List of (label, form, variant, bytes) for one sentinel value (a str of ASCII characters)."""
    raw = value.encode()
    out = [(label, "raw", "raw", raw),
           (label, "hex", "lower", raw.hex().encode()),
           (label, "hex", "upper", raw.hex().upper().encode())]
    out.append((label, "json-bytes", "comma", ",".join(str(b) for b in raw).encode()))
    out.append((label, "json-bytes", "comma-space", ", ".join(str(b) for b in raw).encode()))
    for form, enc in (("base64", base64.b64encode), ("base64url", base64.urlsafe_b64encode)):
        full = enc(raw)
        out.append((label, form, "padded", full))
        out.append((label, form, "unpadded", full.rstrip(b"=")))
        for k in (0, 1, 2):
            text = enc(b"\x00" * k + raw)
            start = -(-8 * k // 6)  # first character whose six bits all lie in the sentinel
            end = (8 * (k + len(raw))) // 6  # characters fully fixed by the sentinel's bytes
            out.append((label, form, f"offset{k}", text[start:end]))
    quoted = urllib.parse.quote(value, safe="")
    plus = urllib.parse.quote_plus(value, safe="")
    variants = {"upper": quoted, "lower": _lower_escapes(quoted), "plus": plus, "plus-lower": _lower_escapes(plus)}
    seen = {value}
    for name, text in variants.items():
        if text not in seen:
            seen.add(text)
            out.append((label, "url", name, text.encode()))
    # the sentinel written as a JSON string with the non-ASCII and control escapes of a JSON writer is the raw form for the
    # alphabet used here (no escaped character); the form list is therefore complete for these values
    return out


def _lower_escapes(text):
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), text)


class Scanner:
    """Holds the sentinels' patterns; ``scan`` counts, per (label, form), the largest number of occurrences over the variants
    of that form (one occurrence of a text matches several variants of its form, so the variants are not added)."""

    def __init__(self):
        self.values = {}   # label -> value
        self.pats = []     # (label, form, variant, bytes)

    def add(self, label, value, derived=()):
        """A sentinel, and strings derived from it (a token's bearer, the secret part of a key) as ``label/part``."""
        self._add(label, value)
        for part, text in derived:
            self._add(f"{label}/{part}", text)

    def _add(self, label, value):
        if not value or len(value) < 8:
            raise ValueError(f"sentinel {label} is too short")
        self.values[label] = value
        have = {p[3] for p in self.pats}
        for p in patterns(label, value):
            if p[3] not in have:
                have.add(p[3])
                self.pats.append(p)

    def labels(self):
        return list(self.values)

    def scan(self, data, exclude=()):
        """{(label, form): count} of the sentinels found in ``data`` (bytes). ``exclude``: labels that are not looked for
        (a one-time issuance response holds its own token); a derived label ``X/part`` is excluded with ``X``."""
        skip = {l for l in self.values if l in exclude or l.split("/")[0] in exclude}
        found = {}
        for label, form, variant, pat in self.pats:
            if label in skip:
                continue
            n = data.count(pat)
            if n:
                key = (label, form)
                found[key] = max(found.get(key, 0), n)
        return found

    def prefixes(self, data):
        """{prefix: count} of the credential prefixes (informational: they are no secret by themselves)."""
        return {p: data.count(p.encode()) for p in PREFIXES if data.count(p.encode())}


def token_parts(value):
    """Derived strings of a credential: for ``ncaj_<base64url JSON>`` the bearer and its secret part; for
    ``nca_v1.<meta>.<secret>`` the last segment (the meta part holds the cluster's public certificate and addresses)."""
    parts = []
    if value.startswith("ncaj_"):
        try:
            text = value[5:]
            doc = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        except (ValueError, binascii.Error):
            doc = None
        if isinstance(doc, dict):
            bearer = doc.get("bearer")
            if isinstance(bearer, str) and len(bearer) >= 12:
                parts.append(("bearer", bearer))
                if bearer.startswith("nca_tok_") and "_" in bearer[len("nca_tok_"):]:
                    secret = bearer[len("nca_tok_"):].split("_", 1)[1]
                    if len(secret) >= 12:
                        parts.append(("bearer-secret", secret))
    elif value.startswith("nca_v1."):
        segs = value.split(".")
        if len(segs) >= 3 and len(segs[-1]) >= 16:
            parts.append(("secret-segment", segs[-1]))
    return parts


def selftest():
    import os
    import secrets

    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#%*+,-.=?@^_~[]{}()"
    vals = {f"T{i}": "".join(secrets.choice(alphabet) for _ in range(32)) for i in range(4)}
    s = Scanner()
    for k, v in vals.items():
        s.add(k, v)
    clean = os.urandom(5000)
    assert not s.scan(clean), "false positive on random bytes"
    found_forms = {}
    for label, value in vals.items():
        for form, variant, pat in [(p[1], p[2], p[3]) for p in patterns(label, value)]:
            hit = s.scan(b"xx " + pat + b" yy")
            assert hit, f"{label} {form}/{variant} not found"
            assert all(k[0] == label for k in hit), f"{label} {form}/{variant}: other sentinel reported"
            found_forms.setdefault(label, set()).add(form)
    assert all({"raw", "hex", "base64", "base64url", "json-bytes"} <= f for f in found_forms.values())
    assert any("url" in f for f in found_forms.values()), "no sentinel has a URL form that differs from its raw form"
    # an excluded label is not looked for
    assert not s.scan(vals["T0"].encode(), exclude={"T0"})
    # a derived part of a token is found
    tok = "ncaj_" + base64.urlsafe_b64encode(json.dumps({"bearer": "nca_tok_abcdef12_" + "Q" * 24, "peers": ["10.0.0.1:7400"]}).encode()).decode().rstrip("=")
    s2 = Scanner()
    s2.add("JW", tok, token_parts(tok))
    assert s2.scan(b"..nca_tok_abcdef12_" + b"Q" * 24 + b"..").get(("JW/bearer", "raw")), "bearer not found"
    assert not s2.scan(b"10.0.0.1:7400"), "a peer address is no secret"
    assert not s2.scan(b"..nca_tok_abcdef12_" + b"Q" * 24 + b"..", exclude={"JW"}), "derived parts follow their parent's exclusion"
    t0 = time.time()
    s.scan(os.urandom(20_000_000))
    return {"patterns_per_sentinel": len(patterns("x", vals["T0"])), "bytes_per_second": int(20_000_000 / max(time.time() - t0, 1e-6))}


if __name__ == "__main__":
    print(json.dumps(selftest()))
