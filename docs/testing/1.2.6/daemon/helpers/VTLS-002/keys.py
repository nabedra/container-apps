#!/usr/bin/env python3
"""Private keys in texts, for sentence (6) of VTLS-002.

  keys.py LOGS [KEYS]     what was collected and what was found, never a key
"""
import base64, binascii, gzip, os, re, sys

DER = [re.compile(x, re.S) for x in (
    rb"\x02\x01\x00\x30.\x06\x07\x2a\x86\x48\xce\x3d\x02\x01",   # PKCS#8, an EC key
    rb"\x02\x01\x00\x30\x0d\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x01\x01\x05\x00\x04",  # PKCS#8, RSA
    rb"^\x30.{1,2}\x02\x01\x01\x04[\x20\x30]",                   # SEC1
    rb"\x02\x01\x00\x30\x05\x06\x03\x2b\x65\x70",                 # PKCS#8, Ed25519
)]


def keys_in(data):
    found = []
    for m in re.finditer(rb"BEGIN [A-Z ]*PRIVATE KEY", data):
        found.append("a PEM key")
    for m in re.finditer(rb'"d"\s*:\s*"[A-Za-z0-9_-]{40,}"', data):
        found.append("a JWK private part")
    for m in re.finditer(rb"48, (?:\d+, ){1,3}2, 1, 0, 48, \d+, 6, 7, 42, 134, 72", data):
        found.append("a key printed as a byte list")
    text = data.replace(b"\\n", b"").replace(b"\\/", b"/")
    for m in re.finditer(rb"[A-Za-z0-9+/_-]{60,}={0,2}", text):
        word = m.group().rstrip(b"=").replace(b"-", b"+").replace(b"_", b"/")
        try:
            raw = base64.b64decode(word + b"=" * (-len(word) % 4))
        except (binascii.Error, ValueError):
            continue
        if any(x.search(raw[:40]) for x in DER):
            found.append("a DER key in base64")
    for m in re.finditer(rb"(?:[0-9a-fA-F]{2}){60,}", data):
        raw = bytes.fromhex(m.group().decode())
        if any(x.search(raw[:40]) for x in DER):
            found.append("a DER key in hex")
    return found


def shapes_of_the_real_keys(folder):
    """Every way the secret of a stored key would read in a text: raw, hex, base64 of either kind."""
    shapes = {}
    for root, _, names in os.walk(folder or os.devnull):
        for n in names:
            with open(os.path.join(root, n), "rb") as f:
                data = f.read().replace(b"\\n", b"\n")
            ders = [data]
            for m in re.finditer(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----(.*?)-----END", data, re.S):
                try:
                    ders.append(base64.b64decode(b"".join(m.group(1).split())))
                except (binascii.Error, ValueError):
                    pass
            for der in ders:
                # An EC private key is `INTEGER 1, OCTET STRING of 32 bytes`: those 32 bytes are the secret.
                for k in re.finditer(rb"\x02\x01\x01\x04\x20(.{32})", der, re.S):
                    secret = k.group(1)
                    for shape in [secret, secret.hex().encode(), secret.hex().upper().encode(),
                                  base64.urlsafe_b64encode(secret).rstrip(b"="), ", ".join(map(str, secret)).encode()]:
                        shapes[shape] = secret
                    for skip in range(3):  # inside a longer base64 text the bytes sit at one of three offsets
                        part = secret[skip:skip + 30]
                        shapes[base64.b64encode(part)] = secret
                        shapes[base64.urlsafe_b64encode(part)] = secret
    return shapes


def scan(logs, folder):
    """(files with their sizes, finds as `file: kind`, how many stored keys were looked for by value)."""
    real = shapes_of_the_real_keys(folder)
    files, leaks = [], []
    for root, _, names in os.walk(logs):
        for n in names:
            path = os.path.join(root, n)
            with open(path, "rb") as f:
                data = f.read()
            if n.endswith(".gz"):
                data = gzip.decompress(data)
            files.append((path, len(data)))
            joined = data.replace(b"\\n", b"").replace(b"\n", b"")
            by_value = ["a stored key, by its bytes"] if any(x in data or x in joined for x in real) else []
            for kind in keys_in(data) + by_value:
                leaks.append(f"{os.path.relpath(path, logs)}: {kind}")
    return files, leaks, len(set(real.values()))


if __name__ == "__main__":
    files, leaks, stored = scan(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    for path, size in sorted(files):
        print(f"collected {os.path.basename(path)}: {size} bytes")
    print(f"stored keys found to look for by value: {stored}")
    print(f"key finds: {len(leaks)}" + "".join(f"\n  {x}" for x in sorted(set(leaks))[:10]))
