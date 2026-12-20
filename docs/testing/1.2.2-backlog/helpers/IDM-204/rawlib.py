"""Raw HTTPS calls, state reads and audit reads for the IDM-204 check (standard library plus ``cryptography``).

Nothing here prints or stores a key, a token value or a bootstrap script: callers keep values in memory and log
only short hashes.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

CONTROLLERS = ("m1", "m2", "m4")
AUDIT = re.compile(r'audit action="([^"]*)" subject="([^"]*)" actor="([^"]*)" outcome="([^"]*)"')


def sha(data: bytes | str, n: int = 10) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()[:n]


class Raw:
    """One raw HTTPS client for the cluster API at ``host`` (a controller address), verified against the cluster CA."""

    def __init__(self, host: str, ca_pem: str, timeout: float = 60.0):
        self.host, self.timeout = host, timeout
        self.ctx = ssl.create_default_context(cadata=ca_pem)

    def call(self, method: str, path: str, body=None, bearer: str | None = None, idem: str | None = None,
             headers: dict | None = None, raw_body: bytes | None = None, read: bool = True):
        """-> (status, response headers (lower-cased names), body bytes, t_sent, t_answered). A transport failure gives
        status 0 and the exception text as body."""
        hdr = {"Accept": "application/json", "X-NCA-API-Version": "3"}
        if bearer:
            hdr["Authorization"] = "Bearer " + bearer
        if idem:
            hdr["Idempotency-Key"] = idem
        data = raw_body
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            hdr["Content-Type"] = "application/json; charset=utf-8"
        hdr.update(headers or {})
        conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=self.ctx, timeout=self.timeout)
        t0 = time.time()
        try:
            conn.request(method, path, body=data, headers=hdr)
            resp = conn.getresponse()
            payload = resp.read() if read else b""
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, payload, t0, time.time()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            return 0, {}, f"{type(exc).__name__}: {exc}".encode(), t0, time.time()
        finally:
            conn.close()


def jbody(data: bytes):
    try:
        return json.loads(data)
    except ValueError:
        return None


def admin_key() -> str:
    return live.api_key()


def cluster_id_of(key: str) -> str:
    part = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["cluster_id"]


def join_bearer(value: str) -> str:
    """The bearer a joiner sends on ``POST /v3/join``: inside the join token ``ncaj_<base64url JSON>``."""
    return json.loads(base64.urlsafe_b64decode(value[len("ncaj_"):] + "=" * (-len(value) % 4)))["bearer"]


def join_body(version: str, n: int) -> dict:
    """A made-up machine that enrols with ``POST /v3/join``: fresh P-256 key and CSR, a made-up description."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(key, hashes.SHA256())
    ip = f"{live.SUBNET}.{100 + n % 150}"
    return {"install_id": str(uuid.uuid4()), "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode(),
            "info": {"hostname": f"idm204-id{n}", "addresses": [ip], "advertise": f"{ip}:7400", "architecture": "x86_64",
                     "operating_system": "linux", "daemon_version": version,
                     "capacity": {"cpu_milli": 2000, "memory_bytes": 3 << 30, "disk_bytes": 20 << 30, "gpu": 0},
                     "allocatable": {"cpu_milli": 1900, "memory_bytes": 2 << 30, "disk_bytes": 18 << 30, "gpu": 0},
                     "labels": {}, "cell": None, "ingress": False, "facts": {}, "reserve": {}}}


def join_headers(version: str) -> dict:
    return {"x-nca-daemon-version": version}


def state_rows(machine: str, token_id: str) -> dict:
    """The row of ``token_id`` in the state database of a controller, every column; the two blobs are replaced by their
    sha256 (the secret hash and the sealed answer never leave this function)."""
    sql = ("select id, role, expires_at, uses_left, scope, state, labels, created_by, pending_until, run, "
           "lower(hex(hash)) as h, lower(hex(sealed_response)) as s from token where id = '%s'" % token_id.replace("'", ""))
    out = subprocess.run(["docker", "exec", live.container(machine), "sqlite3", "-readonly", "-json",
                          "/var/lib/nca/state.db", sql], capture_output=True, text=True, timeout=60)
    if out.returncode:
        return {"error": out.stderr.strip()[:200]}
    rows = json.loads(out.stdout or "[]")
    if not rows:
        return {}
    row = rows[0]
    row["hash_sha"] = sha(row.pop("h") or "", 16)
    row["sealed_sha"] = sha(row.pop("s") or "", 16) if row.get("s") is not None else None
    row.pop("s", None)
    return row


def audit_lines(since: float, machines=CONTROLLERS):
    """[(machine, action, subject, actor, outcome)] from the journals of the controllers since ``since`` (epoch s)."""
    out = []
    for m in machines:
        text = live.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", f"@{int(since)}", timeout=300)
        for line in text.splitlines():
            hit = AUDIT.search(line)
            if hit:
                out.append((m, *hit.groups()))
    return out


# ---------------------------------------------------------------------------------------------------- the admin routes
# Every route of the table in daemon/src/api/v2/mod.rs (commit 2d68f36e) except: /v3/info (not an admin route), /v3/join
# (enrolment, probed on its own), /v3/local/* (the machine's socket only), /v3/usage, /v3/usage:costs and /v3/prices (left out:
# release 1.2.3 replaces usage rows, prices and costs). A write carries a body that the route refuses (or an id that does not
# exist), so that an accepted credential changes nothing.
_N = "x0"          # an id that exists nowhere
PROBES: list[tuple[str, str, object]] = [
    ("GET", "/v3/cluster/status", None), ("GET", "/v3/cluster/resources", None), ("GET", "/v3/cluster/metrics", None),
    ("GET", "/v3/events?limit=1", None), ("GET", "/v3/backup", None), ("GET", "/v3/restore-authority", None),
    ("GET", f"/v3/deployments/{_N}", None), ("GET", "/v3/apps", None), ("GET", f"/v3/apps/{_N}", None),
    ("GET", f"/v3/apps/{_N}/status", None), ("GET", f"/v3/apps/{_N}/metrics", None), ("GET", f"/v3/apps/{_N}/pods", None),
    ("GET", f"/v3/apps/{_N}/logs", None), ("GET", f"/v3/apps/{_N}/history", None), ("GET", f"/v3/apps/{_N}/sources", None),
    ("GET", "/v3/machines", None), ("GET", "/v3/machines/0000000000000099", None),
    ("GET", "/v3/machines/0000000000000099/metrics", None), ("GET", "/v3/machines/0000000000000099/pods", None),
    ("GET", "/v3/machines/0000000000000099/drain", None), ("GET", "/v3/volumes", None), ("GET", f"/v3/volumes/{_N}", None),
    ("GET", "/v3/tokens", None), ("GET", "/v3/secrets", None), ("GET", f"/v3/secrets/{_N}", None),
    ("GET", "/v3/certificates", None), ("GET", f"/v3/certificates/{_N}", None), ("GET", "/v3/jobs", None),
    ("GET", f"/v3/jobs/{_N}", None), ("GET", "/v3/runs", None), ("GET", f"/v3/runs/{_N}", None),
    ("GET", f"/v3/runs/{_N}/logs", None), ("GET", "/v3/webhooks", None), ("GET", f"/v3/webhooks/{_N}", None),
    ("GET", f"/v3/webhooks/{_N}/deliveries", None), ("GET", "/v3/machine-scale", None),
    ("POST", "/v3/deploy", {}), ("DELETE", f"/v3/apps/{_N}", None), ("POST", f"/v3/apps/{_N}:stop", {}),
    ("POST", f"/v3/apps/{_N}/metrics", {}), ("POST", "/v3/machines:invite", {"role": "nobody"}),
    ("DELETE", "/v3/machines/0000000000000099", None), ("POST", "/v3/machines/0000000000000099:drain", {}),
    ("POST", f"/v3/volumes/{_N}:done", {}), ("DELETE", f"/v3/volumes/{_N}", None), ("POST", "/v3/tokens", {}),
    ("POST", f"/v3/tokens/{_N}:confirm", {}), ("DELETE", f"/v3/tokens/{_N}", None), ("PUT", f"/v3/secrets/{_N}", {}),
    ("DELETE", f"/v3/secrets/{_N}", None), ("POST", "/v3/certificates", {}), ("DELETE", f"/v3/certificates/{_N}", None),
    ("DELETE", f"/v3/jobs/{_N}", None), ("POST", f"/v3/jobs/{_N}:pause", {}), ("POST", f"/v3/jobs/{_N}/runs", {}),
    ("POST", f"/v3/runs/{_N}:cancel", {}), ("DELETE", f"/v3/webhooks/{_N}", None), ("POST", f"/v3/webhooks/{_N}:test", {}),
    ("DELETE", "/v3/machine-scale", None),
]


def probe_all(raw: Raw, bearer: str, timeout: float = 15.0) -> list[tuple[str, str, int]]:
    """The status of every probe with ``bearer`` on one controller: [(method, path, status)]. One connection is reused;
    the answer headers are read, and the body only up to the length the answer states."""
    out = []
    conn = None
    for method, path, body in PROBES:
        for attempt in range(2):
            if conn is None:
                conn = http.client.HTTPSConnection(raw.host, live.ADMIN_PORT, context=raw.ctx, timeout=timeout)
            hdr = {"Accept": "application/json", "X-NCA-API-Version": "3", "Authorization": "Bearer " + bearer}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                hdr["Content-Type"] = "application/json; charset=utf-8"
            if method == "DELETE" and path == "/v3/machine-scale":
                hdr["If-Match"] = "1"
            if method in ("POST", "PUT", "DELETE"):
                hdr["Idempotency-Key"] = uuid.uuid4().hex
            try:
                conn.request(method, path, body=data, headers=hdr)
                resp = conn.getresponse()
                resp.read()
                out.append((method, path, resp.status))
                if resp.getheader("connection", "").lower() == "close":
                    conn.close()
                    conn = None
                break
            except (OSError, ssl.SSLError, http.client.HTTPException):
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
                if attempt == 1:
                    out.append((method, path, 0))
    if conn is not None:
        conn.close()
    return out
