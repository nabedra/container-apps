#!/usr/bin/env python3
"""PYEDGE-011, scripted part: the client side, one scenario in one process (so that its tracemalloc does not count the server).

    NCA_URL=... NCA_KEY=... [NCA_SDK_SRC=dir] python3 client.py SCENARIO CALL [ARG ...]

CALL is app_follow (apps.logs(follow=True)), app (apps.logs) or run (jobs.runs.logs). Prints one line ``RESULT {json}``. The key is the test
key of the scripted endpoint (a throwaway CA); it is read from the environment and never printed.
Scenarios: gate FLAGFILE | bounded N STORE | whole 16k|1m|16m | noline
"""
import json
import os
import sys
import threading
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or str(HERE.parents[4] / "sdk" / "python" / "src"))
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import _transport as T  # noqa: E402

import wire  # noqa: E402

CONNS = []
_init = T._Conn.__init__


def _init_logged(self, *a, **k):
    _init(self, *a, **k)
    CONNS.append(self)


T._Conn.__init__ = _init_logged

STREAM = None
MiB = wire.MiB


def open_stream(cl, call):
    global STREAM
    if call == "app_follow":
        STREAM = cl.apps.logs("a", follow=True)
    elif call == "app":
        STREAM = cl.apps.logs("a")
    else:
        STREAM = cl.jobs.runs.logs("r1")
    return STREAM


def watchdog(seconds):
    def run():
        time.sleep(seconds)
        if STREAM is not None:
            STREAM.close()
    threading.Thread(target=run, daemon=True).start()


def peak():
    return tracemalloc.get_traced_memory()[1]


def main():
    scenario, call, args = sys.argv[1], sys.argv[2], sys.argv[3:]
    tracemalloc.start()
    cl = nca.Cluster(os.environ["NCA_URL"], api_key=os.environ["NCA_KEY"])
    watchdog(150)
    out = {"scenario": scenario, "call": call, "sdk": str(Path(nca.__file__).parent)}
    tracemalloc.reset_peak()
    out["traced_before"] = tracemalloc.get_traced_memory()[0]
    t0 = time.monotonic()
    exc = None
    n = 0
    try:
        if scenario == "gate":
            flag = args[0]
            s = open_stream(cl, call)
            out["t_call_returned"] = time.monotonic() - t0
            ok = True
            for r in s:
                n += 1
                if n == 1:
                    out["t_first"] = time.monotonic() - t0
                    open(flag, "w").close()
                ok = ok and r.message == wire.text(n)
            out["in_order"] = ok
            out["ended"] = True
        elif scenario == "bounded":
            count, store = int(args[0]), bool(int(args[1]))
            keep = []
            s = open_stream(cl, call)
            ok = True
            for r in s:
                n += 1
                if n == 1:
                    out["t_first"] = time.monotonic() - t0
                if r.message != wire.text(n):
                    ok = False
                if store:
                    keep.append(r)
            out["in_order"] = ok and n == count
            out["kept"] = len(keep)
        elif scenario == "whole":
            which = args[0]
            want = wire.message_for(which, call)
            s = open_stream(cl, call)
            got = [r.message for r in s]
            n = len(got)
            out["lengths"] = [len(m) for m in got]
            out["equal"] = got == [wire.text(1), want, wire.text(3)]
            out["middle_equal"] = len(got) == 3 and got[1] == want
            out["wire_line_bytes"] = len(wire.line(call, 2, want)) - 1
        elif scenario == "noline":
            s = open_stream(cl, call)
            out["records_in_order"] = True
            for r in s:
                n += 1
                out["records_in_order"] = out["records_in_order"] and r.message == wire.text(n)
        else:
            raise SystemExit(f"unknown scenario {scenario}")
    except BaseException as error:  # noqa: BLE001
        exc = error
    out["elapsed"] = time.monotonic() - t0
    out["n"] = n
    out["peak"] = peak()
    out["exc_type"] = type(exc).__name__ if exc is not None else None
    out["exc_exactly_TransportError"] = type(exc) is nca.errors.TransportError if exc is not None else False
    out["exc_message"] = str(exc)[:200] if exc is not None else None
    out["socket_bytes_read"] = max((c.received for c in CONNS), default=0)
    print("RESULT " + json.dumps(out), flush=True)


main()
