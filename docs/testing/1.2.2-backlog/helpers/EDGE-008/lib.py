"""EDGE-008: a raw HTTPS client for the admin API (standard library only), shared by fill.py and check.py.

The API key is read in memory. It is never printed, logged or put in a row. The cluster CA that the client trusts (and nothing else)
is the one carried in the key's metadata, as for every client of the cluster.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import ssl
import time
from urllib.parse import quote

ID_KEYS = ("id", "name", "revision", "version", "event_id", "run_id")


def ca_of(key: str) -> str:
    meta = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    return "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"


def ident(item: dict) -> str:
    for k in ID_KEYS:
        if k in item:
            return f"{k}={item[k]}"
    return "sha=" + hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()[:12]


def mask(target: str) -> str:
    """A request target for the log: a page token is replaced by its length and a short hash."""
    out = []
    for part in target.split("&"):
        if "page_token=" in part:
            head, _, value = part.partition("page_token=")
            out.append(f"{head}page_token=<len {len(value)} sha {hashlib.sha256(value.encode()).hexdigest()[:8]}>")
        else:
            out.append(part)
    return "&".join(out)


class Api:
    """One keep-alive connection to one controller. ``get`` returns a dict and never raises for an answer or a broken connection."""

    def __init__(self, host: str, key: str, name: str, port: int = 7400, timeout: float = 120.0) -> None:
        self.host, self.port, self.name, self.timeout = host, port, name, timeout
        self._key = key
        self._ctx = ssl.create_default_context(cadata=ca_of(key))
        self._conn: http.client.HTTPSConnection | None = None
        self.count = 0

    def _connect(self) -> http.client.HTTPSConnection:
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(self.host, self.port, context=self._ctx, timeout=self.timeout)
        return self._conn

    def get(self, target: str) -> dict:
        self.count += 1
        started = time.time()
        t0 = time.monotonic()
        out = {"ctrl": self.name, "target": mask(target), "t": round(started, 3), "status": None, "code": None, "n": None,
               "next": None, "ms": None, "err": None, "body": None}
        try:
            conn = self._connect()
            conn.request("GET", target, headers={"Authorization": "Bearer " + self._key, "Accept": "application/json"})
            response = conn.getresponse()
            data = response.read()
            out["status"] = response.status
            try:
                body = json.loads(data) if data else None
            except ValueError:
                body = None
                out["err"] = "answer is not JSON"
            out["body"] = body
            if isinstance(body, dict):
                if isinstance(body.get("error"), dict):
                    out["code"] = body["error"].get("code")
                if isinstance(body.get("items"), list):
                    out["n"] = len(body["items"])
                    out["next"] = body.get("next_page_token")
            if response.getheader("connection", "").lower() == "close":
                self.close()
        except Exception as exc:  # a broken connection is a result, not an exception of the harness
            out["err"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            self.close()
        out["ms"] = round((time.monotonic() - t0) * 1000, 1)
        return out

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None


def q(**pairs: str) -> str:
    return "&".join(f"{k}={quote(v, safe='')}" for k, v in pairs.items())


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")
