"""COO-006 helpers: raw HTTPS calls to one machine of the live cluster, with timing. Standard library only.

The API key is read from the cluster's work folder (``live.api_key()``) and is never printed or stored. A
controller's certificate is verified against the cluster CA that the key carries; a worker's listener has a certificate
of the worker CA (SEC-037), so it is called without verification, as in COR-125.
"""

import http.client
import json
import os
import ssl
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

_CTX = {}
_LOCAL = threading.local()


def _ctx(verify):
    if verify:
        if "v" not in _CTX:
            _CTX["v"] = ssl.create_default_context(cadata=live.ca_pem())
        return _CTX["v"]
    if "n" not in _CTX:
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        _CTX["n"] = c
    return _CTX["n"]


_KEY = []


def key():
    if not _KEY:
        _KEY.append(live.api_key())
    return _KEY[0]


def call(machine, method, path, body=None, auth=True, verify=True, timeout=60, headers=None, raw_body=None):
    """One request. Returns a dict: status, body (parsed JSON, or text), request_id (from the error body or the
    ``X-Request-Id`` header), t0 and t1 (``time.time()`` seconds before sending and after the full answer). A new
    connection per request, so a request never reuses a connection that the daemon closed."""
    h = {"X-NCA-API-Version": "3", "Accept": "application/json"}
    if auth:
        h["Authorization"] = "Bearer " + key()
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if raw_body is not None:
        data = raw_body
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=_ctx(verify), timeout=timeout)
    t0 = time.time()
    try:
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        text = r.read()
        t1 = time.time()
        rid = r.getheader("X-Request-Id") or r.getheader("x-request-id")
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text.decode("utf-8", "replace")[:300]
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) and not rid:
            rid = parsed["error"].get("request_id")
        return {"status": r.status, "body": parsed, "request_id": rid, "t0": t0, "t1": t1,
                "headers": {k.lower(): v for k, v in r.getheaders()}}
    finally:
        conn.close()


def code_of(r):
    """The error code of an answer, or None for a success."""
    b = r["body"]
    if isinstance(b, dict) and isinstance(b.get("error"), dict):
        return b["error"].get("code")
    return None
