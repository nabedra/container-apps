#!/usr/bin/env python3
"""Tiny HTTPS client for the live checks: api.py METHOD PATH [JSON_BODY] [--if-match V] [--host IP].

Env: NCA_TOKEN, NCA_CA (path to ca.pem). Prints 'HTTP <code> etag=<etag>' then the body."""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request


def call(method, path, body=None, if_match=None, host="172.31.243.11"):
    ctx = ssl.create_default_context(cafile=os.environ["NCA_CA"])
    ctx.check_hostname = False
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(f"https://{host}:7400{path}", data=data, method=method)
    req.add_header("Authorization", "Bearer " + os.environ["NCA_TOKEN"])
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if if_match is not None:
        req.add_header("If-Match", str(if_match))
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return r.status, r.headers.get("ETag"), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("ETag"), e.read().decode()


if __name__ == "__main__":
    args = sys.argv[1:]
    im = None
    host = "172.31.243.11"
    if "--if-match" in args:
        i = args.index("--if-match")
        im = args[i + 1]
        del args[i:i + 2]
    if "--host" in args:
        i = args.index("--host")
        host = args[i + 1]
        del args[i:i + 2]
    body = args[2] if len(args) > 2 else None
    code, etag, text = call(args[0], args[1], body.encode() if body else None, im, host)
    print(f"HTTP {code} etag={etag}")
    print(text)
