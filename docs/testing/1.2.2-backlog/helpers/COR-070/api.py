#!/usr/bin/env python3
"""Direct HTTPS client for the admin API of the live cluster, standard library only.

No SDK: a document is sent exactly as written, so nothing local can refuse or reshape it.
The trust anchor is the CA carried in the API key (``live.ca_pem()``). The key is never printed.
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402

_ctx = None


def _context():
    global _ctx
    if _ctx is None:
        ctx = ssl.create_default_context(cadata=live.ca_pem())
        _ctx = ctx
    return _ctx


def call(machine, method, path, body=None, headers=None, raw=False):
    """(status, parsed JSON or text) of one request to ``https://<machine ip>:7400<path>``."""
    url = f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}{path}"
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    h = {"Authorization": "Bearer " + live.api_key(), "X-NCA-API-Version": "3"}
    if data is not None:
        h["Content-Type"] = "application/json"
    if method in ("POST", "PUT", "DELETE"):
        h["Idempotency-Key"] = str(uuid.uuid4())
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, context=_context(), timeout=60) as r:
            status, text = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode()
    if raw:
        return status, text
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def revision(machine="m2"):
    status, body = call(machine, "GET", "/v3/cluster/status")
    assert status == 200, (status, body)
    return body["revision"]
