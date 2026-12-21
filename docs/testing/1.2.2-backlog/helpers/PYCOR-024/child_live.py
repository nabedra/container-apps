#!/usr/bin/env python3
"""PYCOR-024, live part, in a child process started with `env -i`: nothing but the endpoint and the key.

argv[1] is the SDK source directory. Standard input is one JSON document: url, key, and flags (check_default_ctx,
alter, api_key_none). Standard output is one JSON document with class names, counts, booleans, event names and
addresses; no key, secret part, metadata or message of an exception is printed.
"""
import hook  # first: installs the audit hook before anything of the SDK is imported

import json
import os
import socket
import ssl
import sys
import traceback

DOC = json.loads(sys.stdin.read())
SDK = os.path.realpath(sys.argv[1])
sys.path.insert(0, SDK)
KEY = DOC["key"]
URL = DOC["url"]
# What the process was started with is the environment block the kernel gave it. The interpreter itself adds LC_CTYPE to
# os.environ at start (PEP 538, C locale coercion) when the block is empty: that name is recorded, then removed before
# the SDK is imported, so that the SDK runs with exactly the block it was given.
with open("/proc/self/environ", "rb") as _handle:
    _initial = _handle.read()
INITIAL_ENVIRON_BYTES = len(_initial)
ADDED_BY_INTERPRETER = [n for n in ("LC_CTYPE",) if n in os.environ and (n.encode() + b"=") not in _initial]
for _name in ADDED_BY_INTERPRETER:
    os.environ.pop(_name, None)
OUT = {
    "python": sys.version.split()[0],
    "initial_environ_bytes": INITIAL_ENVIRON_BYTES,
    "added_by_interpreter": ADDED_BY_INTERPRETER,
    "env_len": len(os.environ),
    "env_names": sorted(os.environ),
}

with hook.Window() as w_import:
    import nabedra_container_apps as nca
OUT["import"] = w_import.summary()
OUT["sdk_dir"] = "sdk" if os.path.realpath(os.path.dirname(nca.__file__)).startswith(SDK) else "OTHER"

parts = KEY.split(".")
MARKERS = [KEY, parts[2], parts[1]]


def clean(exc, markers):
    """True when none of the markers is in the text, repr or traceback of the exception (and its chain)."""
    text = "".join(traceback.format_exception(exc)) + repr(exc) + str(exc) + repr(exc.args)
    return all(m not in text for m in markers)


def is_module_file(path):
    return isinstance(path, str) and path.endswith((".py", ".pyc", ".so", ".pyd"))


# The two judged steps: build, then the first call.
with hook.Window() as w_build:
    try:
        cluster = nca.Cluster(URL, api_key=KEY)
        build_error = None
    except BaseException as exc:
        cluster = None
        build_error = exc
OUT["build"] = {"ok": cluster is not None, "raised": None if build_error is None else type(build_error).__name__, "window": w_build.summary(), "events": [list(e) for e in w_build.judged]}

status = None
call_error = None
with hook.Window() as w_call:
    if cluster is not None:
        try:
            status = cluster.status()
        except BaseException as exc:
            call_error = exc
OUT["call"] = {
    "ok": status is not None,
    "raised": None if call_error is None else type(call_error).__name__,
    "id": None if status is None else status.id,
    "window": w_call.summary(),
    "events": [list(e) for e in w_call.judged],
}
files = []
for window in (w_build, w_call):
    for name, text in window.judged:
        if name == "open":
            files.append(text)
OUT["opened"] = files
OUT["non_module_opens"] = [f for f in files if not is_module_file(f.split(" mode=")[0])]
OUT["connects"] = sorted({text for window in (w_build, w_call) for name, text in window.judged if name == "socket.connect"})

if DOC.get("check_default_ctx"):
    # The cluster CA is in no system store: a default context cannot verify the controller.
    host, port = DOC["host"], DOC["port"]
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=10) as raw:
            with ctx.wrap_socket(raw, server_hostname=host):
                OUT["default_ctx"] = "handshake succeeded"
    except ssl.SSLCertVerificationError as exc:
        OUT["default_ctx"] = "SSLCertVerificationError"
        OUT["default_ctx_code"] = getattr(exc, "verify_code", None)
    except BaseException as exc:
        OUT["default_ctx"] = type(exc).__name__

if DOC.get("alter"):
    # The key with the last character of its secret changed, in memory only.
    last = KEY[-1]
    other = "A" if last != "A" else "B"
    altered = KEY[:-1] + other
    with hook.Window() as w_alt_build:
        alt = nca.Cluster(URL, api_key=altered) if cluster is not None else None
    alt_raised = None
    alt_clean = None
    if alt is not None:
        try:
            alt.status()
        except BaseException as exc:
            alt_raised = type(exc).__name__
            alt_clean = clean(exc, [altered, KEY, parts[2], altered.split(".")[2], parts[1]])
    OUT["altered"] = {"build_events": w_alt_build.summary()["judged"], "call_raised": alt_raised, "error_text_clean": alt_clean}

if DOC.get("api_key_none"):
    with hook.Window() as w_none:
        try:
            nca.Cluster(URL, api_key=None)
            raised = None
        except BaseException as exc:
            raised = type(exc).__name__
    OUT["none"] = {"raised": raised, "events": w_none.summary()["judged"]}

print(json.dumps(OUT))
