#!/usr/bin/env python3
"""Diagnosis after the run, not an assertion of the record: the live declaration that the API reads is `app_decl.declared`,
not `resource.spec`. The marker case of check.py changed the copy in resource.spec; the restored cluster listed the app with the
original value. This script changes the copy in app_decl.declared (q -> p, 4th q of the marker value) and restores it
  (1) with the checksum-skipping build on m4 (trailer left stale), and
  (2) with the product binary on m4 (trailer recomputed),
then reads edge031-a's env value through the API of the restored cluster. Run after `KEEP=1 run.sh` of the control (fleet up,
backup under $LIVE_WORK). Usage: diag_appdecl.py PRODUCT_BINARY OUT_FILE. Prints no key or secret value."""
import hashlib
import json
import os
import sqlite3
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

PRODUCT, OUT = sys.argv[1], sys.argv[2]
MARK, FLIPPED = "edge031-marker-value-qqqqqqqqqqqq", "edge031-marker-value-qqqpqqqqqqqq"
LOG = open(OUT, "a", buffering=1)
FRESH = "m4"


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def reset(binary=None):
    R.mx(FRESH, "nca", "uninstall", "--purge", timeout=300)
    if binary:
        R.run(["docker", "cp", binary, f"{R.ctr(FRESH)}:/usr/local/bin/nca"])
    R.mx(FRESH, "nca", "install", timeout=300)
    R.wait_until("socket", lambda: R.mx(FRESH, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, 1, say)
    time.sleep(1)


def seal(content, fmt=3):
    h = b"nca-backup-file\n" + struct.pack(">I", fmt) + b"\x00" * 4 + struct.pack(">Q", len(content))
    return content + h + hashlib.sha256(content + h).digest()


def try_restore(label, blob, auth, pin):
    path = os.path.join(R.WORK, "edge031-diag-case")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    R.mx(FRESH, "mkdir", "-p", "/root/edge031")
    R.run(["docker", "cp", path, f"{R.ctr(FRESH)}:/root/edge031/case"])
    R.run(["docker", "cp", auth, f"{R.ctr(FRESH)}:/root/edge031/authority.json"])
    os.remove(path)
    rc, out, err = R.mx(FRESH, "nca", "--json", "init", "--name", "edge031-diag", "--advertise", f"{R.ip(FRESH)}:7400", "--restore", "/root/edge031/case",
                        "--restore-authority", "/root/edge031/authority.json", "--restore-authority-sha256", pin)
    if rc != 0:
        say(f"{label}: refused rc {rc}: {err.decode(errors='replace')[:300]}")
        return
    key = json.loads(out)["api_key"]
    api = R.Api(R.ip(FRESH), key)
    apps = R.wait_until("apps", lambda: {a["id"]: a for a in api.items("/v3/apps")}, 60, 1, say) or {}
    val = apps.get("edge031-a", {}).get("env", {}).get("EDGE031_MARK")
    say(f"{label}: accepted rc 0; apps {sorted(apps)}; edge031-a EDGE031_MARK is the original: {val == MARK}, is the changed one: {val == FLIPPED}")


b = {"db": os.path.join(R.WORK, "edge031-b.db"), "auth": os.path.join(R.WORK, "edge031-b-authority.json")}
data = open(b["db"], "rb").read()
C = len(data) - 64
content = data[:C]
pin = R.sha(open(b["auth"], "rb").read())
at = None
for o in [i for i in range(C) if content.startswith(MARK.encode(), i)]:
    p = o + len("edge031-marker-value-") + 3
    x = bytearray(content)
    x[p] = ord("p")
    tmp = os.path.join(R.WORK, "edge031-probe.db")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(x)
    c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    n = c.execute('select count(*) from app_decl where instr(cast(declared as blob), ?) > 0', (FLIPPED.encode(),)).fetchone()[0]
    c.close()
    os.remove(tmp)
    if n:
        at = p
say(f"the changed byte of the app_decl.declared copy is file offset {at}")
x = bytearray(content)
x[at] = ord("p")
reset()
try_restore("mutant (checksum not verified), trailer stale, app_decl copy changed", bytes(x) + data[C:], b["auth"], pin)
reset(PRODUCT)
rc, out, _ = R.mx(FRESH, "sha256sum", "/usr/local/bin/nca")
say("binary on m4 for the next restore: sha256", out.decode().split()[0][:12])
try_restore("product, trailer recomputed, app_decl copy changed", seal(bytes(x)), b["auth"], pin)
reset(PRODUCT)
