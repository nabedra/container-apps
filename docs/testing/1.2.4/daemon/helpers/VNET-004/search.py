#!/usr/bin/env python3
"""Sentence (5): search what a run left for the private keys' own values, and copy it for upload.

It prints labels and counts, never a value.

  search.py PRIVATE_DIR OUT_DIR

PRIVATE_DIR holds
  trace/keys.raw        what bpftrace saw `wg` write and read (keys.bt)
  secrets/mN.overlay    /var/lib/nca/overlay.key of each machine
  secrets/release.pem   the test release key, when the part has one
  corpus/               everything to search: journals, events, outputs, process arguments

Every file of corpus/ goes to OUT_DIR (gzip when large) with keys, NCA tokens and PEM private
keys replaced, after the search.
"""
import base64
import gzip
import json
import os
import re
import subprocess
import sys

VALUE = re.compile(rb"[A-Za-z0-9+/]{43}=")
# NCA's own credentials, replaced before anything is kept (they are not part of the sentence).
TOKENS = [
    (re.compile(rb"nca_v1\.[A-Za-z0-9_.=-]+"), b"<api key>"),
    (re.compile(rb"ncaj_[A-Za-z0-9_.=-]+"), b"<join token>"),
    (re.compile(rb"ncal_[A-Za-z0-9_.=-]+"), b"<link token>"),
    (re.compile(rb"nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9]*"), b"<token>"),
    (re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----(?s:.{0,4000}?)-----END [A-Z ]*PRIVATE KEY-----"), b"<pem>"),
    (re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"), b"<pem>"),
]


def wg_forms(text):
    """The forms of a WireGuard key given as 44 characters of base64."""
    raw = base64.b64decode(text)
    return [text.encode(), text.rstrip("=").encode(), raw.hex().encode(), raw.hex().upper().encode(), raw]


def release_forms(path):
    lines = [l.strip() for l in open(path) if l.strip() and not l.startswith("-----")]
    der = base64.b64decode("".join(lines))
    seed = der[-32:]
    text = base64.b64encode(seed).decode()
    return ["".join(lines).encode()] + wg_forms(text)


def captured(path):
    """(private keys {value: set of sources}, public values, set-on-probe count, probe values)."""
    command, private, public = {}, {}, set()
    probe_runs, probe_values = 0, set()
    for line in open(path, "rb").read().split(b"\n"):
        parts = line.split(b" ")
        if parts[0] == b"E" and len(parts) >= 4:
            command[parts[1]] = (parts[2].decode(), parts[3].decode(errors="replace"))
            if command[parts[1]] == ("set", "nca-wgprobe"):
                probe_runs += 1
        elif parts[0] in (b"W", b"R") and len(parts) >= 3:
            found = VALUE.search(line)
            if not found:
                continue
            value = found.group().decode()
            cmd, dev = command.get(parts[1], ("unknown", "-"))
            written = parts[0] == b"W"
            if written and cmd in ("pubkey", "show"):
                public.add(value)
                continue
            source = cmd if dev == "-" else f"{cmd} {dev}"
            private.setdefault(value, set()).add(source)
            if source == "set nca-wgprobe":
                probe_values.add(value)
    for value in list(private):
        # A value of a `wg` the tracer did not see start is a public key if something computed it as one.
        if private[value] == {"unknown"} and value in public:
            del private[value]
    return private, public, probe_runs, probe_values


def read(path):
    with open(path, "rb") as f:
        data = f.read()
    return gzip.decompress(data) if path.endswith(".gz") else data


def files(root):
    for folder, _, names in os.walk(root):
        for name in sorted(names):
            yield os.path.join(folder, name)


def main():
    priv, out = sys.argv[1], sys.argv[2]
    raw = os.path.join(priv, "trace", "keys.raw")
    private, _, probe_runs, probe_values = captured(raw) if os.path.exists(raw) else ({}, set(), 0, set())

    keys, overlay = {}, {}
    secrets = os.path.join(priv, "secrets")
    for name in sorted(os.listdir(secrets)):
        if name.endswith(".overlay"):
            value = open(os.path.join(secrets, name)).read().strip()
            if value:
                overlay[name[: -len(".overlay")]] = value
                keys[f"overlay key of {name[:-len('.overlay')]}"] = wg_forms(value)
    number = 0
    for value, sources in private.items():
        if value in overlay.values():
            continue
        number += 1
        keys[f"captured key {number} ({', '.join(sorted(sources))})"] = wg_forms(value)
    release = os.path.join(secrets, "release.pem")
    if os.path.exists(release):
        keys["test release key"] = release_forms(release)

    corpus = os.path.join(priv, "corpus")
    hits = {label: {} for label in keys}
    searched = []
    for path in files(corpus):
        data = read(path)
        name = os.path.relpath(path, corpus)
        searched.append((name, len(data)))
        for label, forms in keys.items():
            count = sum(data.count(form) for form in forms)
            if count:
                hits[label][name] = count

    # The search finds what is there: every captured key in the capture, the release key in its file.
    capture = read(raw) if os.path.exists(raw) else b""
    finds = {
        label: sum(capture.count(f) for f in forms) > 0
        for label, forms in keys.items()
        if label != "test release key"
    }
    if os.path.exists(release):
        finds["test release key"] = any(f in read(release) for f in keys["test release key"])

    report = {
        "keys_searched": len(keys),
        "overlay_keys": sorted(overlay),
        "overlay_keys_in_capture": sorted(m for m, v in overlay.items() if v in private),
        "probe_runs_of_wg_set": probe_runs,
        "probe_keys_captured": len(probe_values),
        "captured_private_keys": len(private),
        "search_finds_each_key_where_it_is": all(finds.values()) and bool(finds),
        "files_searched": len(searched),
        "bytes_searched": sum(size for _, size in searched),
        "hits": {label: found for label, found in hits.items() if found},
    }
    print(json.dumps(report, indent=1))

    every = sorted({form for forms in keys.values() for form in forms}, key=len, reverse=True)
    for path in files(corpus):
        data = read(path)
        for form in every:
            data = data.replace(form, b"<PRIVATE KEY REMOVED>")
        for pattern, with_ in TOKENS:
            data = pattern.sub(with_, data)
        name = os.path.relpath(path, corpus)
        if name.endswith(".gz"):
            name = name[:-3]
        target = os.path.join(out, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if len(data) > 100_000:
            with gzip.open(target + ".gz", "wb") as f:
                f.write(data)
        else:
            with open(target, "wb") as f:
                f.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
