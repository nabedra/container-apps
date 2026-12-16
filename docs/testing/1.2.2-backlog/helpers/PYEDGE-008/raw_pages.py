#!/usr/bin/env python3
"""An independent reader of a list endpoint: the standard library only, no SDK, its own TLS, its own process.

    python3 -I raw_pages.py --host H [--port 7400] --path /v3/secrets [--query limit=1000] [--fields name,version]  < key-file-on-stdin

The API key is read from stdin (never printed, never put in an argument). The CA that signs the daemon's certificate is the one
in the key's metadata (the second dot-separated part, base64url JSON, ``ca_certificate`` as PEM or base64 DER). Pages are
followed by ``next_page_token`` until it is null (at most --max-pages). Output: one JSON document with, for each page, the HTTP
status, the number of items, whether a token came with it, and the requested fields of every item. A token is never output.
"""

import argparse
import base64
import http.client
import json
import ssl
import sys
from urllib.parse import quote

parser = argparse.ArgumentParser()
parser.add_argument("--host", required=True)
parser.add_argument("--port", type=int, default=7400)
parser.add_argument("--path", required=True)
parser.add_argument("--query", default="")
parser.add_argument("--fields", default="")
parser.add_argument("--max-pages", type=int, default=100)
args = parser.parse_args()

key = sys.stdin.read().strip()
meta = key.split(".")[1]
meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
ca = meta["ca_certificate"].strip()
if not ca.startswith("-----BEGIN"):
    der = base64.b64decode(ca)
    ca = "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(der).decode() + "-----END CERTIFICATE-----\n"
ctx = ssl.create_default_context(cadata=ca)
fields = [f for f in args.fields.split(",") if f]

pages, token, status = [], None, None
conn = http.client.HTTPSConnection(args.host, args.port, context=ctx, timeout=60)
for _ in range(args.max_pages):
    target = args.path + "?" + "&".join(x for x in (args.query, f"page_token={quote(token)}" if token else "") if x)
    conn.request("GET", target.rstrip("?"), headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    response = conn.getresponse()
    status = response.status
    body = json.loads(response.read())
    if status != 200:
        pages.append({"status": status, "error_code": (body.get("error") or {}).get("code")})
        break
    items = body["items"]
    token = body.get("next_page_token")
    pages.append({"status": status, "n": len(items), "has_token": token is not None,
                  "items": [[item.get(f) for f in fields] for item in items] if fields else None})
    if token is None:
        break
else:
    pages.append({"status": "gave up", "max_pages": args.max_pages})
print(json.dumps({"path": args.path, "query": args.query, "pages": pages}))
