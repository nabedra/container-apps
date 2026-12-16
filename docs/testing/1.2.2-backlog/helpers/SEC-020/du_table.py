#!/usr/bin/env python3
"""SEC-020: print the lines of the DOCKER-USER chain of every saved snapshot, in order, with the position of nca's line.

Usage: du_table.py snapshots.tar.gz        (reads `snap/<phase>/<machine>/iptables-nft-save.txt`, or `snap/<phase>/...`)
Only reads what a run saved; the lines are those of `iptables-nft-save` after the normalisation of fwsnap.py.
"""
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fwsnap  # noqa: E402


def main() -> int:
    wg, br = "nca-wg", "nca0"
    mine = fwsnap.nca_line(wg, br)
    store = {}
    with tarfile.open(sys.argv[1]) as t:
        for m in t.getmembers():
            if m.isfile() and m.name.endswith("iptables-nft-save.txt"):
                store[tuple(m.name.split("/")[1:-1])] = t.extractfile(m).read().decode()
    for key in sorted(store):
        lines = fwsnap.docker_user_lines(fwsnap.ipt_norm(store[key]))
        print(f"== {'/'.join(key)}")
        for i, l in enumerate(lines):
            print(f"  {i + 1}. {l}" + ("    <- nca" if l == mine else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
