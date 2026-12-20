#!/usr/bin/env python3
"""PYCOR-024, scripted part, in a child process: the audit hook is installed before the SDK is imported.

Reads one JSON document from standard input (made by check.py: the made-up keys and the endpoints of the
scripted servers), prints one JSON document to standard output (counts, class names and yes/no only; the made-up
keys are not printed). argv[1] is the SDK source directory.
"""
import hook  # first: installs the audit hook before anything of the SDK is imported

import json
import os
import sys
import traceback

DOC = json.loads(sys.stdin.read())
SDK = os.path.realpath(sys.argv[1])
sys.path.insert(0, SDK)

OUT = {"python": sys.version.split()[0]}

with hook.Window() as w_import:
    import nabedra_container_apps as nca
OUT["import"] = w_import.summary()
OUT["sdk_file_dir"] = "sdk" if os.path.realpath(os.path.dirname(nca.__file__)).startswith(SDK) else "OTHER"


def leaks(surfaces, forbidden):
    """For every surface (name -> text) the number of forbidden strings found in it."""
    return {name: sum(1 for f in forbidden if f and f in text) for name, text in surfaces.items()}


def sdk_locals_text(error):
    parts = []
    tb = error.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if os.path.realpath(frame.f_code.co_filename).startswith(SDK):
            parts.append(repr(frame.f_locals))
        tb = tb.tb_next
    return "\n".join(parts)


def judge_refusal(case):
    value = case["value"]
    if case["kind"] == "none":
        value = None
    elif case["kind"] == "int":
        value = int(case["value"])
    elif case["kind"] == "bytes":
        value = case["value"].encode("utf-8")
    with hook.Window() as w:
        try:
            nca.Cluster(DOC["url"], api_key=value)
            error = None
        except BaseException as exc:  # the class is judged below
            error = exc
    row = {"id": case["id"], "window": w.summary(), "judged_events": [list(e) for e in w.judged]}
    if error is None:
        row.update({"raised": None, "exact_class": False})
        return row
    cause = error.__cause__
    context = error.__context__
    row["raised"] = type(error).__name__
    row["exact_class"] = type(error) is nca.ValidationError
    row["path"] = getattr(error, "path", None)
    row["message"] = str(error)  # the SDK's own text; made-up key only
    row["cause_is_none"] = cause is None
    row["context_is_none"] = context is None
    forbidden = case["forbidden"]
    surfaces = {
        "str": str(error),
        "repr": repr(error),
        "args": repr(error.args),
        "dict": repr(getattr(error, "__dict__", {})),
        "traceback": "".join(traceback.format_exception(error)),
        "sdk_frame_locals": sdk_locals_text(error),
    }
    if context is not None:
        surfaces["context"] = "".join(traceback.format_exception(context)) + repr(context)
    row["leaks"] = leaks(surfaces, forbidden)
    row["leak_total"] = sum(row["leaks"].values())
    row["forbidden_count"] = len([f for f in forbidden if f])
    return row


def judge_valid(case):
    with hook.Window() as w:
        try:
            cluster = nca.Cluster(DOC["url"], api_key=case["value"])
            error = None
        except BaseException as exc:
            cluster = None
            error = exc
    return {
        "id": case["id"],
        "accepted": cluster is not None,
        "raised": None if error is None else type(error).__name__,
        "window": w.summary(),
        "judged_events": [list(e) for e in w.judged],
    }


OUT["refusals"] = [judge_refusal(c) for c in DOC["cases"]]
OUT["valid"] = [judge_valid(c) for c in DOC["valid"]]

# S4/S5: a good key. Construction (0 events expected), then the first call (events expected), against the scripted
# endpoint that answers 401 to every status request.
good = DOC["good"]
with hook.Window() as w_build:
    cluster = nca.Cluster(good["url"], api_key=good["key"])
with hook.Window() as w_call:
    try:
        cluster.status()
        raised = None
    except BaseException as exc:
        raised = type(exc).__name__
OUT["good"] = {
    "construct": w_build.summary(),
    "call": w_call.summary(),
    "call_judged_events": [list(e) for e in w_call.judged],
    "call_raised": raised,
}

# The canary: the hook counts an open() inside a window.
with hook.Window() as w_canary:
    with open(os.devnull, "rb"):
        pass
OUT["canary"] = {"open_events": sum(1 for n, _ in w_canary.judged if n == "open")}

# S7: the key of endpoint 1 against endpoint 2 (another CA) and back.
cross = []
for pair in DOC["cross"]:
    cl = nca.Cluster(pair["url"], api_key=pair["key"])
    with hook.Window() as w:
        try:
            cl.status()
            raised = None
        except BaseException as exc:
            raised = type(exc).__name__
    cross.append({"id": pair["id"], "raised": raised, "exact_transport": raised == "TransportError", "window": w.summary()})
OUT["cross"] = cross

print(json.dumps(OUT))
