#!/usr/bin/env python3
"""Writes a copy of an nca_v1 key whose metadata carries another cluster_id, re-encoded (compact JSON, base64url
without padding). The CA, the token id, the other fields and the secret part are unchanged.

    python3 forge_key.py SOURCE_FILE DEST_FILE      prints ``real=<uuid> forged=<uuid>``; never a key, never any other field
"""

import base64
import json
import os
import sys
import uuid

src, dst = sys.argv[1:3]
text = open(src, encoding="ascii").read().strip()
prefix, meta_part, secret_part = text.split(".")
meta = json.loads(base64.urlsafe_b64decode(meta_part + "=" * (-len(meta_part) % 4)))
real = meta["cluster_id"]
forged = str(uuid.uuid4())
assert forged != real
meta["cluster_id"] = forged
new_meta = base64.urlsafe_b64encode(json.dumps(meta, separators=(",", ":")).encode()).decode().rstrip("=")
fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as f:
    f.write(f"{prefix}.{new_meta}.{secret_part}\n")
print(f"real={real} forged={forged}")
