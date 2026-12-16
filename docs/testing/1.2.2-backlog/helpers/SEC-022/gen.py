#!/usr/bin/env python3
"""Writes the random test values of SEC-022: ``gen.py WORKDIR``. Each is 32 random bytes in hex.

WORKDIR/needles holds "label value" lines (mode 600, outside the repository); WORKDIR/hashes.txt holds
"label sha256(value)", which is all that may be committed.

Labels:  LS1..3 LR1..3  local socket: set, rotation     RS1..3 RR1..3  remote context: set, rotation
         DS1..3 DR1..3  SDK: set, rotation              MS1..3 MR1..3  SDK mutant (secret in the query)
         C1 C2 C3       controls: host /bin/echo, /bin/echo in machine m1, environment variable
         CJ CD          controls: a journal line, an inner container's log
         X1..X10        a value given as an argument on purpose, to see how the CLI refuses it
         HL1..4 HR1..5  shell history: local (m1 socket) and remote context, one label per way
"""
import hashlib
import os
import secrets
import sys

LABELS = (
    [f"{p}{i}" for p in ("LS", "LR", "RS", "RR", "DS", "DR", "MS", "MR") for i in (1, 2, 3)]
    + ["C1", "C2", "C3", "CJ", "CD"]
    + [f"X{i}" for i in range(1, 11)]
    + [f"HL{i}" for i in range(1, 5)]
    + [f"HR{i}" for i in range(1, 6)]
)


def main(work):
    os.makedirs(work, mode=0o700, exist_ok=True)
    values = {label: secrets.token_hex(32) for label in LABELS}
    old = os.umask(0o077)
    with open(os.path.join(work, "needles"), "w") as f:
        for label, value in values.items():
            f.write(f"{label} {value}\n")
    with open(os.path.join(work, "hashes.txt"), "w") as f:
        for label, value in values.items():
            f.write(f"{label} {hashlib.sha256(value.encode()).hexdigest()}\n")
    os.umask(old)
    print(f"{len(values)} values written to {work}/needles (hashes in hashes.txt)")


def values_line(work, kind):
    """``VALUES = {...}`` for sdk_client.py (written to a pipe by run.sh, never to a file)."""
    import json
    values = {}
    for line in open(os.path.join(work, "needles")):
        label, _, value = line.rstrip("\n").partition(" ")
        if label:
            values[label] = value
    values["_kind"] = kind
    print("VALUES = " + json.dumps(values))


if __name__ == "__main__":
    if sys.argv[1] == "values":
        values_line(sys.argv[2], sys.argv[3])
    else:
        main(sys.argv[1])
