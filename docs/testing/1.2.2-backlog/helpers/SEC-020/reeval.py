#!/usr/bin/env python3
"""SEC-020: compare the saved snapshots of a run again, offline, with the definitions of fwsnap.py as they are now.

Usage: reeval.py snapshots.tar.gz [WG BR]

Reads `snap/<phase>/<machine>/...` (live run) or `snap/<phase>/...` (runner), takes `S0-baseline` as the baseline and
prints, for each phase and machine, the same booleans `run.py` and `smoke.py` print, and the first lines of any
difference. Its output is not a second run: it reads what the run saved.
"""
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fwsnap  # noqa: E402

FILES = {"operfw": "operfw.nft", "ipt_legacy": "iptables-legacy-save.txt", "ipt_nft": "iptables-nft-save.txt",
         "ruleset": "ruleset.nft", "tables": "tables.txt", "nca": "nca.nft", "nca_boot": "nca_boot.nft",
         "nca_overlay_auth": "nca_overlay_auth.nft", "listener": "listener.txt"}


def main() -> int:
    path = sys.argv[1]
    wg, br = (sys.argv[2], sys.argv[3]) if len(sys.argv) == 4 else ("nca-wg", "nca0")
    store = {}
    with tarfile.open(path) as t:
        for m in t.getmembers():
            if m.isfile() and m.name.startswith("snap/") and "/updates/" not in m.name:
                store[tuple(m.name.split("/")[1:])] = t.extractfile(m).read().decode()
    keys = sorted({k[:-1] for k in store})
    base_keys = {k[1:] if len(k) > 1 else (): k for k in keys if k[0] == "S0-baseline"}
    bad = 0
    for k in keys:
        phase, rest = k[0], k[1:]
        if (rest) not in base_keys:
            continue
        def sec(key):
            return {n: (store.get(key + (fn,), ""), 0 if store.get(key + (fn,), "") else 1) for n, fn in FILES.items()}
        r = fwsnap.compare(sec(base_keys[rest]), sec(k), wg, br)
        diff = [n for n, v in r.items() if n not in ("all", "info") and not v]
        bad += bool(diff)
        i = r["info"]
        print(f"{phase:28s} {'/'.join(rest) or '-':4s} same: {'all' if not diff else 'NOT ' + ','.join(diff)}; "
              f"nca tables {i['nca_tables']}, nca iptables lines {len(i['nca_iptables_lines'])}, docker churn lines {i['docker_added_churn']}, "
              f"unexplained {len(i['docker_added_unexplained'])}, baseline lines gone {len(i['docker_removed'])}")
    print(f"{len(keys)} snapshots read, {bad} differ from the baseline")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
