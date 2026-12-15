#!/usr/bin/env python3
"""COR-024: compare two answers of the same request, one per transport.

The fields left out of the comparison are in ``volatile.json``, fixed before the run (see the evidence note for why each
one is there). Everything else that differs is reported. ``compare(a, b, route)`` returns a dict:

    status_equal, header_diffs, body_diffs (list of {path, sock, tls}), excluded_seen, kind

``kind`` is ``json``, ``ndjson`` (every line one JSON value), ``bytes`` (anything else: compared by SHA-256) or ``empty``.
"""

import hashlib
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOLATILE = json.loads((HERE / "volatile.json").read_text())
REQ_ID = re.compile(r"^req_[0-9a-f]{32}$")


def body_kind(answer):
    ctype = (answer.header("content-type") or [""])[0]
    if not answer.body:
        return "empty"
    if ctype.startswith("application/json"):
        return "json"
    if ctype.startswith("application/x-ndjson"):
        return "ndjson"
    return "bytes"


def _walk(a, b, path, out, skip, seen):
    """Differences between two JSON values; keys named in ``skip`` are only checked for presence and type."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            p = f"{path}.{key}" if path else key
            if key not in a or key not in b:
                out.append({"path": p, "sock": a.get(key, "<absent>"), "tls": b.get(key, "<absent>")})
                continue
            if key in skip or p in skip:
                seen.add(p)
                if type(a[key]) is not type(b[key]) and not (isinstance(a[key], (int, float)) and isinstance(b[key], (int, float))):
                    out.append({"path": p, "sock": f"<type {type(a[key]).__name__}>", "tls": f"<type {type(b[key]).__name__}>"})
                continue
            _walk(a[key], b[key], p, out, skip, seen)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append({"path": path + ".length", "sock": len(a), "tls": len(b)})
        for i, (x, y) in enumerate(zip(a, b)):
            _walk(x, y, f"{path}[{i}]", out, skip, seen)
    elif a != b or type(a) is not type(b):
        out.append({"path": path, "sock": a, "tls": b})


def skip_keys(route):
    return set(VOLATILE["body_paths"]) | set(VOLATILE["by_route"].get(route, []))


def compare(sock, tls, route):
    res = {"status": [sock.status, tls.status], "status_equal": sock.status == tls.status}
    # headers: same names and same values, except the values of the names in volatile.json
    hs, ht = {}, {}
    for k, v in sock.headers:
        hs.setdefault(k, []).append(v)
    for k, v in tls.headers:
        ht.setdefault(k, []).append(v)
    hdiff = []
    for k in sorted(set(hs) | set(ht)):
        if k not in hs or k not in ht:
            hdiff.append({"header": k, "sock": hs.get(k), "tls": ht.get(k)})
        elif k in VOLATILE["header_values"]:
            if k == "x-request-id" and not all(REQ_ID.match(v) for v in hs[k] + ht[k]):
                hdiff.append({"header": k, "sock": hs[k], "tls": ht[k], "note": "not req_<32 hex>"})
        elif k == "content-length":
            continue                       # judged after the body, below
        elif hs[k] != ht[k]:
            hdiff.append({"header": k, "sock": hs[k], "tls": ht[k]})
    res["header_diffs"] = hdiff
    kind = body_kind(sock)
    res["kind"] = kind
    bdiff, seen = [], set()
    skip = skip_keys(route)
    if body_kind(tls) != kind:
        bdiff.append({"path": "<content-type>", "sock": kind, "tls": body_kind(tls)})
    elif kind == "json":
        try:
            _walk(sock.json(), tls.json(), "", bdiff, skip, seen)
        except ValueError as e:
            bdiff.append({"path": "<parse>", "sock": str(e), "tls": str(e)})
    elif kind == "ndjson":
        ls, lt = sock.lines(), tls.lines()
        if len(ls) != len(lt):
            bdiff.append({"path": "<lines>", "sock": len(ls), "tls": len(lt)})
        for i, (x, y) in enumerate(zip(ls, lt)):
            try:
                before = len(bdiff)
                _walk(json.loads(x), json.loads(y), "", bdiff, skip, seen)
                for d in bdiff[before:]:
                    d["line"] = i
            except ValueError:
                if x != y:
                    bdiff.append({"path": f"line{i}", "sock": x[:80], "tls": y[:80]})
    elif kind == "bytes":
        hs_, ht_ = hashlib.sha256(sock.body).hexdigest(), hashlib.sha256(tls.body).hexdigest()
        if hs_ != ht_:
            bdiff.append({"path": "<sha256>", "sock": hs_, "tls": ht_, "sizes": [len(sock.body), len(tls.body)]})
    if "content-length" in hs or "content-length" in ht:
        cs, ct = hs.get("content-length"), ht.get("content-length")
        # a different length is only explained by an excluded field of a different width; otherwise it is a difference
        if cs != ct and not seen:
            hdiff.append({"header": "content-length", "sock": cs, "tls": ct})
        for answer, value in ((sock, cs), (tls, ct)):
            if answer.method == "HEAD":
                continue
            if value is not None and value != [str(len(answer.body))]:
                hdiff.append({"header": "content-length", "note": f"{answer.transport}: header {value} but body {len(answer.body)} bytes"})
    res["body_diffs"] = bdiff
    res["excluded_seen"] = sorted(seen)
    res["equal"] = res["status_equal"] and not hdiff and not bdiff
    res["lengths"] = [len(sock.body), len(tls.body)]
    return res
