#!/usr/bin/env python3
"""What the NCA daemons wrote to their journals since a start time, as message shapes.

Digits and hexadecimal runs are replaced, so the output holds no identifier and no value. It
shows which kinds of lines the exercised operations leave in the journals that the canary scan
reads (usage: journal_kinds.py START_EPOCH_SECONDS PREFIX MACHINE...).
"""

from collections import Counter
import re
import subprocess
import sys


def main(start, prefix, machines):
    for machine in machines:
        out = subprocess.run(
            ["docker", "exec", f"{prefix}-{machine}", "journalctl", "-u", "nca", "--no-pager", "-a", "-o", "cat",
             "--since", f"@{start}"],
            capture_output=True, check=True, timeout=60,
        ).stdout.decode("utf-8", "replace")
        lines = out.splitlines()
        shapes = Counter()
        for line in lines:
            shape = re.sub(r"^\S+Z\s+", "", line)
            shape = re.sub(r"0x[0-9a-f]+|\b[0-9a-f]{8,}\b|\d+", "N", shape)[:100]
            shapes[shape] += 1
        print(f"== {machine}: {len(lines)} lines since the start, {len(shapes)} distinct shapes")
        for shape, count in shapes.most_common():
            print(f"{count:4d} {shape}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
