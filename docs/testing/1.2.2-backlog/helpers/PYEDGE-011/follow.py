#!/usr/bin/env python3
"""PYEDGE-011, live part: one reader of the log of the numbered-line writer, in its own process, with tracemalloc on.

    python3 follow.py URL APP MODE TOTAL OUT LABEL [--abort-peak BYTES] [--deadline SECONDS] [--stop-file PATH]

MODE ``follow``: ``apps.logs(APP, follow=True)`` until the number TOTAL has been read (or the deadline, the stop file, an error, the abort);
``read``: ``apps.logs(APP)`` to its end; ``store``: the same as ``read`` but the iteration keeps every record (a deliberate allocation, to
show that the measurement sees it). The API key is read from the file named by $NCA_KEY_FILE into memory and is never printed.
$NCA_SDK_SRC selects the SDK (default: sdk/python/src of this clone).

The iteration keeps nothing but counters. Every message must be exactly ``<12 digits> <86 x>``; the numbers must be consecutive
(``follow``: from 1; ``read``: from the first number it gets). Gaps, repeats, swaps and unequal messages are counted, and the first 20 of each
kind are listed. Output: ``OUT/follow-LABEL.json`` (also printed as ``RESULT ...``) and ``OUT/progress-LABEL.tsv`` (once a second:
seconds since the call, records, last number, traced bytes now, traced peak). The line ``OPENED`` goes to stdout when ``logs()`` has returned.
"""
import argparse
import json
import os
import sys
import threading
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or str(HERE.parents[4] / "sdk" / "python" / "src"))
import nabedra_container_apps as nca  # noqa: E402

PAD = "x" * 86
MiB = 1 << 20


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("app")
    ap.add_argument("mode", choices=["follow", "read", "store"])
    ap.add_argument("total", type=int)
    ap.add_argument("out")
    ap.add_argument("label")
    ap.add_argument("--abort-peak", type=int, default=0)
    ap.add_argument("--deadline", type=float, default=900.0)
    ap.add_argument("--stop-file", default=None)
    a = ap.parse_args()
    key = open(os.environ["NCA_KEY_FILE"]).read().strip()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    tracemalloc.start()
    cl = nca.Cluster(a.url, api_key=key)
    del key
    state = {"n": 0, "last": 0, "stream": None, "aborted": None, "t0": None}
    progress = open(out / f"progress-{a.label}.tsv", "w")
    progress.write("t_s\trecords\tlast_number\ttraced_now\ttraced_peak\n")

    def monitor():
        while True:
            time.sleep(1.0)
            t0 = state["t0"]
            if t0 is None:
                continue
            now, pk = tracemalloc.get_traced_memory()
            t = time.monotonic() - t0
            progress.write(f"{t:.1f}\t{state['n']}\t{state['last']}\t{now}\t{pk}\n")
            progress.flush()
            why = None
            if a.abort_peak and pk > a.abort_peak:
                why = f"traced peak {pk} over {a.abort_peak}"
            elif t > a.deadline:
                why = f"deadline {a.deadline:g} s"
            elif a.stop_file and os.path.exists(a.stop_file):
                why = "stop file"
            if why and state["aborted"] is None:
                state["aborted"] = why
                s = state["stream"]
                if s is not None:
                    s.close()

    threading.Thread(target=monitor, daemon=True).start()
    res = {"label": a.label, "mode": a.mode, "app": a.app, "total": a.total, "sdk": str(Path(nca.__file__).parent)}
    kinds = {k: [] for k in ("gap", "repeat", "swap", "unequal")}
    counts = {k: 0 for k in kinds}
    missing = 0
    n = 0
    first_number = None
    nxt = None  # the number expected next
    keep = []
    store = a.mode == "store"
    exc = None
    tracemalloc.reset_peak()
    res["traced_before_call"] = tracemalloc.get_traced_memory()[0]
    t_call = time.monotonic()
    state["t0"] = t_call
    try:
        s = cl.apps.logs(a.app, follow=a.mode == "follow")
        state["stream"] = s
        res["t_call_returned_s"] = time.monotonic() - t_call
        print("OPENED", flush=True)
        for r in s:
            m = r.message
            if n == 0:
                res["t_first_s"] = time.monotonic() - t_call
            n += 1
            if store:
                keep.append(r)
            if nxt is not None and m == f"{nxt:012d} {PAD}":
                state["last"] = nxt
                nxt += 1
            else:
                ok = len(m) == 99 and m[12] == " " and m[13:] == PAD and m[:12].isdigit()
                if not ok:
                    counts["unequal"] += 1
                    if len(kinds["unequal"]) < 20:
                        kinds["unequal"].append({"index": n, "message": m[:60], "length": len(m)})
                else:
                    k = int(m[:12])
                    if nxt is None:
                        first_number = k
                        if a.mode == "follow" and k != 1:
                            counts["gap"] += 1
                            missing += k - 1
                            kinds["gap"].append({"index": n, "expected": 1, "got": k})
                        nxt = k + 1
                    elif k > nxt:
                        counts["gap"] += 1
                        missing += k - nxt
                        if len(kinds["gap"]) < 20:
                            kinds["gap"].append({"index": n, "expected": nxt, "got": k, "missing": k - nxt})
                        nxt = k + 1
                    elif k == nxt - 1:
                        counts["repeat"] += 1
                        if len(kinds["repeat"]) < 20:
                            kinds["repeat"].append({"index": n, "number": k})
                    else:
                        counts["swap"] += 1  # an older number than the one before it
                        if len(kinds["swap"]) < 20:
                            kinds["swap"].append({"index": n, "expected": nxt, "got": k})
                    state["last"] = max(state["last"], k)
                    if k >= nxt:
                        nxt = k + 1
            state["n"] = n
            if a.mode == "follow" and state["last"] >= a.total:
                break
    except BaseException as error:  # noqa: BLE001
        exc = error
    state["n"] = n
    res["elapsed_s"] = time.monotonic() - t_call
    res["peak_traced_bytes"] = tracemalloc.get_traced_memory()[1]
    res["records"] = n
    res["first_number"] = first_number
    res["last_number"] = state["last"]
    res["missing_numbers"] = missing
    res["counts"] = counts
    res["examples"] = {k: v for k, v in kinds.items() if v}
    res["kept"] = len(keep)
    res["aborted"] = state["aborted"]
    res["exc_type"] = type(exc).__name__ if exc is not None else None
    res["exc_message"] = str(exc)[:300] if exc is not None else None
    s = state["stream"]
    if s is not None:
        s.close()
    (out / f"follow-{a.label}.json").write_text(json.dumps(res, indent=1))
    print("RESULT " + json.dumps(res), flush=True)


main()
