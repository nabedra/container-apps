#!/usr/bin/env python3
"""The scanner of SEC-026: sentinels in raw, hex, base64 and base64url form, searched in files, tar streams and byte strings.

Standard library only. A sentinel is a ``(label, value)`` pair; the value is held in memory only. Every function reports
counts and places by label (``S1``, ``S2`` ...), never a value.

Forms of one sentinel (``patterns``):
  raw        the 32 bytes themselves
  hex        lowercase and uppercase hexadecimal of the 32 bytes
  base64     the padded and the unpadded standard-alphabet text, and the part of the text that is fixed by the 32 bytes alone
             when they sit at offset 0, 1 or 2 (mod 3) inside a longer base64 stream
  base64url  the same with the URL-safe alphabet
  json-bytes the 32 byte values as decimal numbers separated by "," or ", " (how the replicated log writes a byte string; not one of the
             record's four forms)
The first four names are the record's; the variants are the pattern names.
"""
import base64
import hashlib
import tarfile

CHUNK = 16 << 20


def patterns(label, value):
    """List of (label, form, variant, bytes) for one sentinel value (a str of ASCII characters)."""
    raw = value.encode()
    out = [(label, "raw", "raw", raw),
           (label, "hex", "lower", raw.hex().encode()),
           (label, "hex", "upper", raw.hex().upper().encode())]
    # The replicated log stores a byte string as a JSON array of decimal numbers; a plaintext value would sit there in this form.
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
    return out


def all_patterns(sentinels):
    """sentinels: dict label -> value. Returns the list of patterns of all of them."""
    out = []
    for label, value in sentinels.items():
        out += patterns(label, value)
    return out


def _find_all(buf, pat, base, found):
    pos = buf.find(pat)
    while pos >= 0:
        found.add(base + pos)
        pos = buf.find(pat, pos + 1)


class FileScan:
    """Feeds one file in chunks and counts the offsets at which each pattern occurs."""

    def __init__(self, pats):
        self.pats = pats
        self.keep = max(len(p[3]) for p in pats) - 1
        self.found = {i: set() for i in range(len(pats))}
        self.carry = b""
        self.base = 0  # absolute offset of carry[0]
        self.size = 0
        self.sha = hashlib.sha256()

    def feed(self, data):
        self.sha.update(data)
        self.size += len(data)
        buf = self.carry + data
        for i, (_, _, _, pat) in enumerate(self.pats):
            _find_all(buf, pat, self.base, self.found[i])
        cut = max(0, len(buf) - self.keep)
        self.carry = buf[cut:]
        self.base += cut

    def hits(self):
        return {(self.pats[i][0], self.pats[i][1], self.pats[i][2]): len(v) for i, v in self.found.items() if v}


def scan_bytes(pats, data):
    fs = FileScan(pats)
    for i in range(0, len(data), CHUNK):
        fs.feed(data[i:i + CHUNK])
    if not data:
        fs.feed(b"")
    return fs


def scan_tar(pats, fileobj):
    """Scan a tar stream (``tar -cf -``). Returns (files, others): files is a list of dicts
    {path, size, sha256, hits: {(label, form, variant): count}}; others lists the non-regular members."""
    files, others = [], []
    with tarfile.open(fileobj=fileobj, mode="r|") as tf:
        for member in tf:
            if not member.isreg():
                if not member.isdir():
                    kind = "symlink" if member.issym() else "hardlink" if member.islnk() else "other"
                    others.append({"path": member.name, "type": kind})
                continue
            fs = FileScan(pats)
            src = tf.extractfile(member)
            while True:
                data = src.read(CHUNK)
                if not data:
                    break
                fs.feed(data)
            files.append({"path": member.name, "size": fs.size, "sha256": fs.sha.hexdigest(), "hits": fs.hits()})
    return files, others


def by_form(hits):
    """{(label, form): largest count over the variants of that form} from a hits dict keyed by (label, form, variant).
    One occurrence of a text matches several variants of its form (padded, unpadded, offset), so the variants are not added."""
    out = {}
    for (label, form, _), n in hits.items():
        out[(label, form)] = max(out.get((label, form), 0), n)
    return out
