#!/usr/bin/env python3
"""PYCOR-029 diagnostic, run once after the scripted check reported a leak in case 7 (invalid JSON in NCA_EVENT).

Says where a marker placed in an input value is reachable from the ValidationError that the call raises: in str(), repr(), args,
vars() of the error itself, in the formatted traceback (which honours `from None`), or only in an object of the exception chain
(__context__ / __cause__). Prints labels and type names only, never a value.   python3 probe_chain.py
"""
import base64
import json
import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import endpoint as epmod  # noqa: E402

nca = epmod.use_sdk()
from nabedra_container_apps import Cluster, Event  # noqa: E402

tag = "PROBEMARK-" + os.urandom(5).hex()
b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")


def where(call, marker):
    try:
        call()
    except Exception as exc:  # noqa: BLE001
        found, chain, e, seen = [], [], exc, set()
        while e is not None and id(e) not in seen:
            seen.add(id(e))
            chain.append(e)
            e = e.__cause__ or e.__context__
        top = chain[0]
        for label, text in (("str(error)", str(top)), ("repr(error)", repr(top)), ("repr(error.args)", repr(top.args)), ("repr(vars(error))", repr(vars(top))),
                            ("formatted traceback", "".join(traceback.format_exception(top)))):
            if marker in text:
                found.append(label)
        for depth, e in enumerate(chain[1:], 1):
            for label, text in (("str", str(e)), ("repr", repr(e)), ("vars", repr(vars(e)))):
                if marker in text:
                    found.append(f"chain[{depth}] {type(e).__name__} {label}")
        return {"raised": type(top).__name__, "suppress_context": top.__suppress_context__, "chain": [type(e).__name__ for e in chain], "marker_found_in": found}
    return {"raised": None}


rows = {}
os.environ["NCA_EVENT"] = '{"id": 1, "type": "' + tag + '"'
rows["NCA_EVENT invalid JSON (case 7)"] = where(Event.from_env, tag)
os.environ["NCA_EVENT"] = json.dumps([tag, 1])
rows["NCA_EVENT JSON array (case 6)"] = where(Event.from_env, tag)
with epmod.Endpoint() as ep:
    os.environ["NCA_ENDPOINT"] = ep.url
    secret = b64(os.urandom(24))
    # a key whose metadata is not JSON (the metadata text carries the marker), whose metadata is not base64url, and a bad secret part
    meta_bad_json = b64(('{"version": 1, "cluster_id": "' + tag).encode())
    for label, key, mk in (("NCA_API_KEY metadata is not JSON", f"nca_v1.{meta_bad_json}.{secret}", tag),
                           ("NCA_API_KEY wrong prefix", f"{tag}.{meta_bad_json}.{secret}", tag)):
        os.environ["NCA_API_KEY"] = key
        rows[label] = where(Cluster.from_env, mk)
for name, row in rows.items():
    print(name, json.dumps(row))
