#!/usr/bin/env python3
"""SEC-301 scanner: looks for sentinel secrets, their derived strings and the credential prefixes in artifacts.

    from scan import Scanner
    s = Scanner()
    s.add("join:I1", token_value, "join")            # classes: join, key, secret
    hits = s.scan("K1", "events-m1-page1", raw_bytes)  # [(label, count)], never a value
    s.report()                                         # per kind: items, bytes, hits per label

The scanner keeps the values in memory only. Nothing it returns or prints holds a value: hits are named by label
(`join:I1`, `key:admin`, `runkey:3`, `secret:hook`, `prefix:ncaj_`, derived strings by `<label>/<part>`).

Derived strings of a sentinel (see EXPECTATIONS.md): for a join token the strings inside its base64url JSON envelope
(12 characters or more) and the parts of the bearer `nca_tok_<id>_<secret>`; for an `nca_v1.<meta>.<secret>` key the meta and the
secret segment; for a secret value its hex, base64 and base64url forms. Items are scanned as raw bytes and, when they parse as JSON
(whole, or line by line), also as the strings of the parsed document, so an escape cannot hide a value.

`python3 scan.py --selftest` runs the scanner against planted values (no cluster).
"""
import base64
import binascii
import collections
import json
import sys

PREFIXES = ("nca_v1.", "ncaj_", "nca_tok_")


def _b64url_decode(text):
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


class Scanner:
    def __init__(self):
        self.needles = {}  # label -> bytes
        self.stats = collections.OrderedDict()  # kind -> {"items": n, "bytes": n, "hits": Counter, "flagged_items": n}
        self.detail = []  # (kind, item, label, count)

    # ---- sentinels
    def add(self, label, value, cls):
        if not value or len(value) < 8:
            raise ValueError(f"sentinel {label} too short")
        self.needles[label] = value.encode()
        if cls == "join" and value.startswith("ncaj_"):
            try:
                doc = json.loads(_b64url_decode(value[len("ncaj_"):]))
            except (ValueError, binascii.Error):
                doc = None
            # the secret material of the envelope: the bearer and the CA fingerprint (the peer addresses it also holds are not secret)
            if isinstance(doc, dict):
                for field in ("bearer", "ca_fingerprint"):
                    part = doc.get(field)
                    if isinstance(part, str) and len(part) >= 12:
                        self.needles[f"{label}/{field}"] = part.encode()
                        if part.startswith("nca_tok_") and "_" in part[len("nca_tok_"):]:
                            self.needles[f"{label}/{field}-secret"] = part[len("nca_tok_"):].split("_", 1)[1].encode()
        elif cls == "key" and value.startswith("nca_v1."):
            parts = value.split(".")
            for i, s in enumerate(parts[1:]):
                if len(s) >= 16:
                    self.needles[f"{label}/seg{i + 1}"] = s.encode()
        elif cls == "secret":
            raw = value.encode()
            self.needles[f"{label}/hex"] = binascii.hexlify(raw)
            self.needles[f"{label}/b64"] = base64.b64encode(raw).rstrip(b"=")
            self.needles[f"{label}/b64url"] = base64.urlsafe_b64encode(raw).rstrip(b"=")

    def counts(self):
        """Number of sentinels by class, for the report (labels only)."""
        out = collections.Counter(l.split(":")[0] for l in self.needles if "/" not in l)
        return dict(out)

    # ---- scanning
    def _texts(self, data):
        yield data
        try:
            doc = json.loads(data)
        except ValueError:
            doc = None
            docs = []
            for line in data.split(b"\n"):
                line = line.strip()
                if line.startswith((b"{", b"[")):
                    try:
                        docs.append(json.loads(line))
                    except ValueError:
                        pass
            if docs:
                doc = docs
        if doc is not None:
            yield from (s.encode() for s in _strings(doc))

    def find(self, data):
        """Labels of every needle and prefix found in ``data`` (bytes), with counts of occurrences in the raw bytes
        (or, when only the parsed strings hold it, 1)."""
        hits = collections.Counter()
        for label, needle in self.needles.items():
            n = data.count(needle)
            if n:
                hits[label] += n
        for prefix in PREFIXES:
            n = data.count(prefix.encode())
            if n:
                hits[f"prefix:{prefix}"] += n
        if not hits:  # an escape in the raw bytes: look at the parsed strings
            for text in self._texts(data):
                if text is data:
                    continue
                for label, needle in self.needles.items():
                    if needle in text:
                        hits[label] += 1
                for prefix in PREFIXES:
                    if prefix.encode() in text:
                        hits[f"prefix:{prefix}"] += 1
        return hits

    def scan(self, kind, item, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        st = self.stats.setdefault(kind, {"items": 0, "bytes": 0, "hits": collections.Counter(), "flagged_items": 0})
        st["items"] += 1
        st["bytes"] += len(data)
        hits = self.find(data)
        if hits:
            st["flagged_items"] += 1
            for label, n in hits.items():
                st["hits"][label] += n
                if len(self.detail) < 400:
                    self.detail.append((kind, item, label, n))
        return hits

    def report(self):
        return {k: {"items": v["items"], "bytes": v["bytes"], "flagged_items": v["flagged_items"], "hits": dict(v["hits"])}
                for k, v in self.stats.items()}


def selftest():
    import os

    tok = "ncaj_" + base64.urlsafe_b64encode(json.dumps({"bearer": "nca_tok_" + "ab12cd34" + "_" + "S" * 22, "ca_fingerprint": "F" * 30, "peers": ["172.31.241.11:7400"]}).encode()).decode().rstrip("=")
    key = "nca_v1." + base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("=") + "." + base64.urlsafe_b64encode(os.urandom(30)).decode().rstrip("=")
    sec = "SEC302-SELFTEST-" + os.urandom(6).hex()
    s = Scanner()
    s.add("join:t", tok, "join")
    s.add("key:k", key, "key")
    s.add("secret:s", sec, "secret")
    clean = json.dumps({"id": 1, "type": "capacity.needed", "data": {"joining": 2}}).encode()
    assert not s.find(clean), "false positive on clean data"
    for name, planted in (("join", tok), ("key", key), ("secret", sec)):
        assert s.find(clean + b" " + planted.encode()), f"{name} not found raw"
    inner = json.loads(base64.urlsafe_b64decode(tok[5:] + "=" * (-len(tok[5:]) % 4)))["bearer"]
    assert s.find(json.dumps({"x": inner}).encode()), "bearer inside the token not found"
    assert not s.find(b"172.31.241.11:7400"), "a peer address is not a secret"
    escaped = ('{"x":"\\u%04x' % ord(sec[0]) + sec[1:] + '"}').encode()
    assert sec.encode() not in escaped and s.find(escaped), "escaped value not found"
    assert s.find(b"xx ncaj_ yy") and s.find(b"nca_v1.zz") and s.find(b"nca_tok_q"), "prefix not found"
    assert s.find(binascii.hexlify(sec.encode())) and s.find(base64.b64encode(sec.encode())), "encoded secret not found"
    print("scanner selftest: ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
