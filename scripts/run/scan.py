#!/usr/bin/env python3
"""Refuse an upload that holds a key: exit 1 and print the names of the files (never their content)
in which an NCA API key, a join token or a PEM private key appears. Gzip files are read decompressed;
other compressed formats cannot be read and are refused too.

Usage: scan.py DIRECTORY
"""
import gzip
import os
import re
import sys

PATTERN = re.compile(
    rb"nca_v1\.[A-Za-z0-9_-]{16}|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
UNREADABLE = (".zip", ".xz", ".zst", ".bz2", ".7z", ".lz4")


def main():
    root = sys.argv[1]
    hits, count = [], 0
    for base, _, files in os.walk(root):
        for name in sorted(files):
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            count += 1
            if name.endswith(UNREADABLE):
                hits.append(f"{rel} (compressed, cannot be scanned)")
                continue
            with open(path, "rb") as f:
                data = f.read()
            if name.endswith((".gz", ".tgz")):
                try:
                    data = gzip.decompress(data)
                except OSError:
                    hits.append(f"{rel} (not readable as gzip)")
                    continue
            if PATTERN.search(data):
                hits.append(rel)
    if hits:
        print(f"::error::{len(hits)} of {count} files hold a key or cannot be scanned; nothing is uploaded")
        for rel in hits:
            print(rel)
        return 1
    print(f"{count} files scanned, no key found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
