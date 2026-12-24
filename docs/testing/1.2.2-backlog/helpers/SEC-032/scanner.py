#!/usr/bin/env python3
"""Multi-needle byte scanner for SEC-032 (standard library only).

A credential has a complete value V (text), a secret part and, for a join token, a bearer text. For each of them the scanner searches the
forms listed in expectations.md: raw, hexadecimal (lower and upper case), the decimal list `12,34,...` (what a Vec<u8> is in serde_json),
and standard base64 and base64url, unpadded, at each of the 3 alignments the bytes can have inside a longer text (only the characters that
the bytes alone determine are searched).

Speed: a needle is registered under 8 windows of 12 bytes taken from a region of it that is not shared by the credentials of the same shape
(each window one byte further), and a buffer is read at every 8th position only: wherever the needle sits, one of its 8 windows is at a
position that is a multiple of 8. A candidate is then compared in full. Nothing printed or stored by this module contains a needle.
"""
from __future__ import annotations

import base64
import hashlib
import os
from collections import Counter

W = 12  # window length
STEP = 8  # a buffer is read every STEP bytes; each needle has STEP windows
MIN_NEEDLE = W + STEP - 1


def b64_forms(raw: bytes) -> dict[str, bytes]:
    """base64 and base64url of ``raw`` as it appears inside a longer text at alignment 0, 1 or 2 bytes: unpadded, only the characters
    that ``raw`` alone determines."""
    out: dict[str, bytes] = {}
    for k in range(3):
        data = b"\0" * k + raw
        lo = -(-8 * k // 6)
        hi = (8 * len(data)) // 6
        out[f"b64std@{k}"] = base64.b64encode(data).rstrip(b"=")[lo:hi]
        out[f"b64url@{k}"] = base64.urlsafe_b64encode(data).rstrip(b"=")[lo:hi]
    return out


def forms_of_bytes(raw: bytes) -> dict[str, bytes]:
    f = {"raw": raw, "hex": raw.hex().encode(), "HEX": raw.hex().upper().encode(), "list": ",".join(str(b) for b in raw).encode()}
    f.update(b64_forms(raw))
    return f


def forms_of_text(text: str, with_list: bool = True) -> dict[str, bytes]:
    f = forms_of_bytes(text.encode())
    if not with_list:
        f.pop("list")
    return f


def forms_of_credential(shape: str, value: str, secret_raw: bytes, secret_txt: str, bearer: str | None) -> dict[str, bytes]:
    """All needles of one credential, by name. ``shape`` is 'key' or 'join'."""
    needles: dict[str, bytes] = {}
    for name, n in forms_of_text(value, with_list=False).items():
        if name in ("HEX", "list"):
            continue
        needles[f"V.{name}"] = n
    for name, n in forms_of_bytes(secret_raw).items():
        needles[f"Sraw.{name}"] = n
    for name, n in forms_of_text(secret_txt).items():
        needles[f"Stxt.{name}"] = n
    if bearer is not None:
        for name, n in forms_of_text(bearer).items():
            needles[f"B.{name}"] = n
    return needles


def _lcp(a: bytes, b: bytes) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _lcs(a: bytes, b: bytes) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[-1 - i] == b[-1 - i]:
        i += 1
    return i


class Scanner:
    """Register credentials, then ``scan(buffer)``: Counter {(credential index, needle name): occurrences}."""

    def __init__(self) -> None:
        self.creds: list[dict] = []   # {"shape","needles":{name: bytes}}
        self.built = False
        self.needles: list[tuple[int, str, bytes, int]] = []  # (cred, name, bytes, anchor)
        self.table: dict[bytes, list[tuple[int, int]]] = {}

    def add(self, shape: str, needles: dict[str, bytes]) -> int:
        self.creds.append({"shape": shape, "needles": needles})
        self.built = False
        return len(self.creds) - 1

    def build(self) -> None:
        # the region of each (shape, needle name) that all credentials of the shape share is not used for windows
        groups: dict[tuple[str, str], list[bytes]] = {}
        for c in self.creds:
            for name, n in c["needles"].items():
                groups.setdefault((c["shape"], name), []).append(n)
        shared: dict[tuple[str, str], tuple[int, int]] = {}
        for key, lst in groups.items():
            if len(lst) < 2:
                shared[key] = (0, 0)
                continue
            cp = min(_lcp(lst[0], x) for x in lst[1:])
            cs = min(_lcs(lst[0], x) for x in lst[1:])
            shared[key] = (cp, cs)
        self.needles = []
        self.table = {}
        for ci, c in enumerate(self.creds):
            for name, n in c["needles"].items():
                if len(n) < MIN_NEEDLE:
                    raise ValueError(f"needle {name} of {c['shape']} is shorter than {MIN_NEEDLE} bytes")
                cp, cs = shared[(c["shape"], name)]
                anchor = cp + 2
                if anchor + MIN_NEEDLE > len(n) - cs:
                    anchor = max(0, len(n) - cs - MIN_NEEDLE)
                if anchor + MIN_NEEDLE > len(n):
                    anchor = len(n) - MIN_NEEDLE
                ni = len(self.needles)
                self.needles.append((ci, name, n, anchor))
                for k in range(STEP):
                    self.table.setdefault(n[anchor + k:anchor + k + W], []).append((ni, k))
        self.built = True

    def scan(self, buf: bytes) -> Counter:
        if not self.built:
            self.build()
        hits: Counter = Counter()
        table = self.table
        needles = self.needles
        get = table.get
        for q in range(0, len(buf) - W + 1, STEP):
            cand = get(buf[q:q + W])
            if cand:
                for ni, k in cand:
                    ci, name, n, anchor = needles[ni]
                    start = q - anchor - k
                    if start >= 0 and buf[start:start + len(n)] == n:
                        hits[(ci, name)] += 1
        return hits


def selftest(rng, n_each: int = 5) -> tuple[int, int, list[str]]:
    """Plant every needle of made-up credentials 8 times, once at each offset modulo 8, in random bytes; return (planted needles x 8
    expected, found, names that were not found 8 times). The made-up credentials have the shapes of real ones."""
    import json

    sc = Scanner()
    meta_pad = "-----BEGIN CERTIFICATE-----\n" + "A" * 600 + "\n-----END CERTIFICATE-----\n"
    for _ in range(n_each):
        secret = bytes(rng.randrange(256) for _ in range(32))
        stxt = base64.urlsafe_b64encode(secret).rstrip(b"=").decode()
        tid = bytes(rng.randrange(256) for _ in range(6)).hex()
        meta = json.dumps({"version": 1, "cluster_id": "x", "token_id": tid, "ca_certificate": meta_pad})
        v = f"nca_v1.{base64.urlsafe_b64encode(meta.encode()).rstrip(b'=').decode()}.{stxt}"
        sc.add("key", forms_of_credential("key", v, secret, stxt, None))
    for _ in range(n_each):
        secret = bytes(rng.randrange(256) for _ in range(32))
        stxt = base64.urlsafe_b64encode(secret).rstrip(b"=").decode()
        tid = bytes(rng.randrange(256) for _ in range(6)).hex()
        bearer = f"nca_tok_{tid}_{stxt}"
        js = json.dumps({"bearer": bearer, "ca_fingerprint": "ab" * 32, "peers": ["172.31.0.11:7400"]})
        v = "ncaj_" + base64.urlsafe_b64encode(js.encode()).rstrip(b"=").decode()
        sc.add("join", forms_of_credential("join", v, secret, stxt, bearer))
    sc.build()
    planted: list[tuple[int, str, int]] = []
    chunks: list[bytes] = []
    size = 0
    for ni, (ci, name, n, anchor) in enumerate(sc.needles):
        for off in range(8):
            pad = bytes(rng.randrange(256) for _ in range(rng.randrange(40, 200)))
            # make the position of the needle in the final buffer congruent to `off` modulo 8
            cur = size + len(pad)
            pad += bytes(rng.randrange(256) for _ in range((off - cur) % 8))
            chunks.append(pad)
            chunks.append(n)
            size += len(pad) + len(n)
            planted.append((ci, name, off))
    buf = b"".join(chunks)
    hits = sc.scan(buf)
    missing = []
    found = 0
    expected = Counter()
    for ci, name, off in planted:
        expected[(ci, name)] += 1
    for key, want in expected.items():
        got = hits.get(key, 0)
        found += min(got, want)
        if got < want:
            missing.append(f"{sc.creds[key[0]]['shape']}:{key[1]}")
    return sum(expected.values()), found, sorted(set(missing))


def sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


if __name__ == "__main__":  # python3 scanner.py : self test only
    import random

    exp, got, missing = selftest(random.Random(32))
    print(f"planted {exp}, found {got}, not found {missing}")
