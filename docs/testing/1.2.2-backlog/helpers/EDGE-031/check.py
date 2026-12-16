#!/usr/bin/env python3
"""EDGE-031 on a live fleet (host side). Run after `fleet.sh up` (4 idle machines): check.py OUT_DIR [--skip-recomputed]

Fixture: m1 (nca init), m2 and m3 (nca join, controllers) are the source cluster; m4 is installed and never
enrolled: every case is restored on m4. Backup B and the restore authority A come from the source cluster. The
backup and the authority hold secrets: they live under $LIVE_WORK (mode 0600) and in memory, and are never printed
or copied into OUT_DIR. OUT_DIR gets offsets, lengths, exit codes and refusal messages only.

Everything below was fixed before the first run; nothing is loosened afterwards.

Today's contract (daemon/src/cluster/backup_file.rs and docs/api/v2.md 11.14 at 99c364ed): a backup is the state
database followed by a 64-byte trailer: magic `nca-backup-file\n` (0..15), state format (16..19, big-endian,
`STATE_FORMAT` = 3 in the source), reserved zero (20..23), content length (24..31, big-endian), SHA-256 of the
content followed by trailer bytes 0..31 (32..63). `verify` reads the end of the file, in this order: empty file;
trailer magic (else `no_trailer`); checksum computed; format; reserved; length; checksum; SQLite magic.

Seeds (python random.Random(seed)), L = len(B), C = L - 64 (content length):
  31003  truncation offsets: sample(range(1, C), 20)            (file length = offset)
  31004  changed-byte offsets: sample(range(0, C), 20)          (byte xor 0x01)
  31005  removed-byte offset: randrange(1, C - 1)
  31006  the PNG image (48 x 48, random pixels)
Fixed cases besides the seeded ones: empty file; PNG; cuts at 1, 15, 16, 63, 64, 99, 100 and C-1; cuts inside the
trailer at C+1, C+8, C+15, C+16, C+17, C+32, C+33, C+48, C+63; trailer removed (cut at C); one byte changed at each
of the 64 trailer bytes (xor 0x01); one byte appended (0x41), one prepended (0x41), one removed from the middle;
format field set to 4 without recomputing the checksum, to 4 with it recomputed, and to 2 with it recomputed; and
the marker case: one byte changed inside the app `edge031-a`'s declaration (see below).

Expected reason per class (the full message is `the backup is refused and nothing was restored: <reason> (request
req_...)`; the exit code is 1, stdout is empty, the JSON error code is `invalid`):
  empty                       the file is empty
  PNG                         this file is not an nca backup (it is neither a backup written by `nca cluster backup` nor a database)
  cut at k < 16               the same "not an nca backup" reason (the start is not the SQLite magic)
  cut at 16 <= k < 100        it is damaged: the file does not end with the backup trailer (a cut-short or altered copy); restore from an intact copy
  cut at 100 <= k < C         it is cut short: it holds k of the at least C bytes of its database and no trailer (an interrupted copy or download); restore from a complete copy
  cut at C (trailer removed)  this file is a database without the trailer of an nca 1.2.2 backup: a backup of nca 1.0.0 (state format 1) or a copied state database. nca 1.2.2 restores only backups written by `nca cluster backup` of state format 3 and does not migrate 1.0.0 state: restore it with the nca version that wrote it, or create a new cluster with this version and deploy your apps again
  cut at C+j, j < 16          the "does not end with the backup trailer" reason
  cut at C+j, j >= 16         it is cut short: its trailer is missing its last 64-j bytes (an interrupted copy or download); restore from a complete copy
  changed byte in content     it is damaged: the SHA-256 checksum in its trailer does not match its content (a byte was changed); restore from an intact copy
  changed trailer byte 0..15  the "does not end with the backup trailer" reason
  changed trailer byte 16..19 this backup holds state format F (written by nca 1.1 | a later nca); nca 1.2.2 reads state format 3 only and requires offline conversion: <remedy>. Its checksum does not match its content either, so the file may also be damaged   (F = 3 xor the changed bit)
  changed trailer byte 20..23 its trailer is damaged (a reserved field is not zero); restore from an intact copy
  changed trailer byte 24..31 it is damaged: its trailer records N bytes of content but the file holds C, so D bytes were (added|lost); restore from an intact copy
  changed trailer byte 32..63 the checksum reason (as for the content)
  one byte appended           it is damaged: 1 bytes follow the end of the backup; restore from an intact copy
  one byte prepended          it is damaged: its trailer records C bytes of content but the file holds C+1, so 1 bytes were added; restore from an intact copy
  one byte removed (middle)   it is damaged: its trailer records C bytes of content but the file holds C-1, so 1 bytes were lost; restore from an intact copy
  format 4, checksum stale    this backup holds state format 4 (written by a later nca); ... <remedy>. Its checksum does not match its content either, so the file may also be damaged
  format 4, recomputed        this backup holds state format 4 (written by a later nca); ... <remedy>   (no sentence about the checksum)
  format 2, recomputed        this backup holds state format 2 (written by nca 1.1); ... <remedy>      (no sentence about the checksum)
  <remedy> = restore it with the nca version that wrote it, or create a new cluster with this version and deploy your apps again

For every refused case, before and after: `find /var/lib/nca` (path, type, mode, size) is listed; the path, type and
mode lists are equal to the list of the fresh machine (local.db, local.db-shm, local.db-wal), no `state.db*`, no
`raft.db*`, no `.restore-*` file; the sizes are recorded (the idle daemon's own local.db* may move; not an
assertion). /etc/nca/config.json has the same SHA-256. `nca --json status` says `local.initialised` false. After the
last refusal B itself restores with the same authority and `GET /v3/apps` of the restored cluster lists edge031-a
and edge031-b, and the listing then holds state.db and raft.db (this shows the listing can see them).

Marker case: edge031-a is deployed with the env value `edge031-marker-value-qqqqqqqqqqqq` (not a secret). It is stored
three times in the backup (tables resource.spec, app_decl.declared, revision_v2.spec). The byte changed is the 4th `q`
of the copy in resource.spec (the live declaration), q -> p. SQLite does not notice: no page checksum, `PRAGMA
quick_check` and `integrity_check` of the changed content say `ok`, the value is text inside a cell.

Negative control 1 (mutant, patch skip-checksum.patch: `verify` and `copy_content` no longer compare the SHA-256):
this same check is run against it and must fail. Predicted, before any run: the marker case is accepted (exit 0) and
the restored cluster's edge031-a has the value with `p`; the 32 cases that change one of the checksum bytes 32..63 of
the trailer are accepted (SQLite never sees them); the cases that change the magic, the format, the reserved field or
the length are still refused (other checks); the empty file, PNG, cuts, appended, prepended and removed cases are
still refused. The seeded changed-byte offsets are each accepted or refused by another check (SQLite, the state
format mark); not predicted one by one. The reason text of a stale-checksum format 4 differs (no "also damaged"):
`intact` is always true in the mutant.

Negative control 2 (product, section `recomputed`): the 20 seeded changed-byte files and the marker file with the
trailer recomputed by this script (same format, length, new SHA-256). Predicted: the marker file is accepted (exit 0,
edge031-a listed, env value with `p`); every other of the 21 is either accepted or refused by a check that is not
the checksum message (never the CHECKSUM reason). Machine m4 is reset (`nca uninstall --purge`, `nca install`)
after every accepted case; the reset is verified (listing and status equal to the fresh machine).

No key, token or secret value is printed or written to OUT_DIR.
"""
import gzip
import hashlib
import json
import os
import random
import re
import sqlite3
import struct
import sys
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
SKIP_RECOMPUTED = "--skip-recomputed" in sys.argv
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RESULTS = []
ROWS = []          # one row per case
LISTINGS = []      # before/after listing of each case
FRESH = "m4"
MARK = "edge031-marker-value-qqqqqqqqqqqq"
MARK_FLIPPED = "edge031-marker-value-qqqpqqqqqqqq"
PFX = "the backup is refused and nothing was restored: "
REMEDY = "restore it with the nca version that wrote it, or create a new cluster with this version and deploy your apps again"
SQLITE_MAGIC = b"SQLite format 3\x00"
TRAILER_MAGIC = b"nca-backup-file\n"
VERSION = "1.2.2"


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail != "" else ""))
    return ok


def up():
    return f"load {R.load()}"


# ---- expected messages ---------------------------------------------------------------------------------------------

def m_empty():
    return "the file is empty"


def m_not_backup():
    return "this file is not an nca backup (it is neither a backup written by `nca cluster backup` nor a database)"


def m_no_trailer():
    return "it is damaged: the file does not end with the backup trailer (a cut-short or altered copy); restore from an intact copy"


def m_cut_db(k, c):
    return (f"it is cut short: it holds {k} of the at least {c} bytes of its database and no trailer "
            "(an interrupted copy or download); restore from a complete copy")


def m_cut_trailer(n):
    return f"it is cut short: its trailer is missing its last {n} bytes (an interrupted copy or download); restore from a complete copy"


def m_trailer_removed():
    return ("this file is a database without the trailer of an nca 1.2.2 backup: a backup of nca 1.0.0 (state format 1) or a copied "
            "state database. nca 1.2.2 restores only backups written by `nca cluster backup` of state format 3 and does not migrate "
            f"1.0.0 state: {REMEDY}")


def m_checksum():
    return ("it is damaged: the SHA-256 checksum in its trailer does not match its content (a byte was changed); "
            "restore from an intact copy")


def m_reserved():
    return "its trailer is damaged (a reserved field is not zero); restore from an intact copy"


def m_length(rec, content):
    more, diff = ("added", content - rec) if content > rec else ("lost", rec - content)
    return f"it is damaged: its trailer records {rec} bytes of content but the file holds {content}, so {diff} bytes were {more}; restore from an intact copy"


def m_appended(n):
    return f"it is damaged: {n} bytes follow the end of the backup; restore from an intact copy"


def m_format(f, damaged):
    writer = "nca 1.1" if f == 2 else ("nca 1.0.0" if f < 3 else "a later nca")
    s = f"this backup holds state format {f} (written by {writer}); nca {VERSION} reads state format 3 only and requires offline conversion: {REMEDY}"
    if damaged:
        s += ". Its checksum does not match its content either, so the file may also be damaged"
    return s


def expected_cut(k, c):
    if k == 0:
        return m_empty()
    if k < c:
        if k < 16:
            return m_not_backup()
        if k < 100:
            return m_no_trailer()
        return m_cut_db(k, c)
    if k == c:
        return m_trailer_removed()
    j = k - c
    return m_no_trailer() if j < 16 else m_cut_trailer(64 - j)


def expected_trailer_flip(t, c):
    if t < 16:
        return m_no_trailer()
    if t < 20:
        return m_format(3 ^ (1 << (8 * (19 - t))), True)
    if t < 24:
        return m_reserved()
    if t < 32:
        return m_length(c ^ (1 << (8 * (31 - t))), c)
    return m_checksum()


# ---- file constructions -----------------------------------------------------------------------------------------------

def sha(b):
    return hashlib.sha256(b).digest()


def head(fmt, length):
    return TRAILER_MAGIC + struct.pack(">I", fmt) + b"\x00\x00\x00\x00" + struct.pack(">Q", length)


def seal(content, fmt=3):
    h = head(fmt, len(content))
    return content + h + sha(content + h)


def flip(b, at):
    x = bytearray(b)
    x[at] ^= 0x01
    return bytes(x)


def make_png(seed):
    rng = random.Random(seed)
    w = h = 48
    raw = b"".join(b"\x00" + rng.randbytes(w * 3) for _ in range(h))

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ---- the fresh machine ------------------------------------------------------------------------------------------------

def listing(m=FRESH):
    rc, out, err = R.mx(m, "find", "/var/lib/nca", "-printf", "%P\t%y\t%m\t%s\n")
    rows = sorted(tuple(l.split("\t")) for l in out.decode(errors="replace").splitlines() if l)
    return rc, rows


def shape(rows):
    return [(p, t, mo) for p, t, mo, _ in rows]


def config_sha(m=FRESH):
    rc, out, _ = R.mx(m, "sha256sum", "/etc/nca/config.json")
    return out.decode().split()[0] if rc == 0 else None


def uninitialised(m=FRESH):
    rc, st = R.nca(m, "status")
    ok = (isinstance(st, dict) and st.get("local", {}).get("initialised") is False and st.get("cluster") is None
          and "not initialised" in str(st.get("error", {}).get("message", "")))
    return ok, (st if isinstance(st, dict) else str(st)[:120])


def redact(text):
    return re.sub(r"[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{12,}(\.[A-Za-z0-9_\-]{6,})?", "<redacted>", text)


def reset_fresh(why):
    """After an accepted restore: wipe m4 the documented way and install it again; verified."""
    t = time.time()
    rc1, o1, e1 = R.mx(FRESH, "nca", "uninstall", "--purge", timeout=300)
    rc2, o2, e2 = R.mx(FRESH, "nca", "install", timeout=300)
    sock = R.wait_until("socket of the fresh machine", lambda: R.mx(FRESH, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, 1, say)
    time.sleep(1)
    rc3, rows = listing()
    un, st = uninitialised()
    ok = rc1 == 0 and rc2 == 0 and bool(sock) and shape(rows) == INITIAL_SHAPE and un
    say(f"RESET after {why}: purge rc {rc1}, install rc {rc2}, listing ok {shape(rows) == INITIAL_SHAPE}, uninitialised {un}, {time.time() - t:.1f} s, {up()}")
    return ok


# ---- one restore attempt ---------------------------------------------------------------------------------------------

INITIAL_SHAPE = []
CONFIG_SHA = None
AUTH_ARGS = []


def put(cid, data):
    path = os.path.join(R.WORK, f"edge031-case-{cid}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    R.run(["docker", "cp", path, f"{R.ctr(FRESH)}:/root/edge031/case"])
    os.remove(path)


def attempt(cid, cls, what, data, expect, offset=None, accept_ok=False, want_key=False):
    """Restore `data` on the fresh machine. A refusal must match `expect` (full message). Returns (row, key or None)."""
    rc_l0, before = listing()
    cfg0 = config_sha()
    put(cid, data)
    base = ["nca", "init", "--name", "edge031-restored", "--advertise", f"{R.ip(FRESH)}:7400", "--restore", "/root/edge031/case", *AUTH_ARGS]
    t0 = time.time()
    rc, out, err = R.mx(FRESH, base[0], "--json", *base[1:])
    took = time.time() - t0
    row = {"id": cid, "class": cls, "what": what, "offset": offset, "bytes": len(data), "rc": rc, "seconds": round(took, 2)}
    key = None
    if rc == 0:
        try:
            body = json.loads(out)
            key = body.pop("api_key", None)
            row["accepted_keys"] = sorted(body.keys())
        except ValueError:
            row["accepted_keys"] = ["(not json)"]
        row["message"] = ""
        row["stdout_empty"] = False
    else:
        row["stdout_empty"] = not out.strip()
        try:
            e = json.loads(err)["error"]
            row["code"], msg = e.get("code"), e.get("message", "")
        except (ValueError, KeyError, TypeError):
            row["code"], msg = None, redact(err.decode(errors="replace")).strip()
        row["message"] = re.sub(r" \(request req_[0-9a-f]+\)$", "", msg)
        row["message_ok"] = bool(re.fullmatch(re.escape(PFX + expect) + r" \(request req_[0-9a-f]+\)", msg)) if expect is not None else None
        # the same refusal in the words a person sees at the terminal (no --json)
        rc_p, out_p, err_p = R.mx(FRESH, *base)
        plain = err_p.decode(errors="replace").strip()
        row["plain_rc"] = rc_p
        row["plain_ok"] = rc_p == 1 and plain.startswith("error: invalid: " + PFX) and not out_p.strip()
        if rc_p == 0:   # the second call accepted: this is a harness event, the key is dropped
            row["plain_accepted"] = True
    rc_l1, after = listing()
    row["listing_before"], row["listing_after"] = before, after
    row["listing_same_shape"] = shape(before) == shape(after) == INITIAL_SHAPE
    row["sizes_same"] = before == after
    row["config_same"] = config_sha() == cfg0 == CONFIG_SHA
    un, st = uninitialised()
    row["uninitialised"] = un
    row["state_files"] = [p for p, *_ in after if re.search(r"(^|/)(state\.db|raft\.db|\.restore-)", p)]
    LISTINGS.append({"id": cid, "before": before, "after": after})
    R.mx(FRESH, "rm", "-f", "/root/edge031/case")
    return row, key


def judge_refusal(row):
    ok = (row["rc"] == 1 and row.get("stdout_empty") and row.get("code") == "invalid" and row.get("message_ok")
          and row.get("plain_ok") and row["listing_same_shape"] and not row["state_files"] and row["config_same"] and row["uninitialised"])
    row["pass"] = bool(ok)
    ROWS.append(row)
    flags = []
    for k in ("message_ok", "plain_ok", "listing_same_shape", "config_same", "uninitialised"):
        if not row.get(k):
            flags.append(k)
    check(f"{row['id']} [{row['class']}] {row['what']}: exit 1, reason named, nothing left, uninitialised", ok,
          f"rc {row['rc']}; " + (f"failed: {flags}; " if flags else "") + (f"state files {row['state_files']}; " if row["state_files"] else "")
          + (f"message: {row['message'][:260]}" if (not ok or True) else ""))
    if row["rc"] == 0 or row.get("plain_accepted"):
        reset_fresh(row["id"])
    return ok


# ---- the check ---------------------------------------------------------------------------------------------------------

def setup():
    say(f"== setup (3 machines + 1 fresh) {up()}")
    key = R.init_cluster("m1", "edge031-src")
    for m in ("m2", "m3"):
        rc, body, took = R.join(m, "m1", "controller")
        check(f"{m} joined the source cluster as a controller", rc == 0, f"{took:.1f} s")
    api = R.Api(R.ip("m1"), key)
    check("the source cluster has 3 active machines", R.wait_until("3 active", lambda: R.machines_active(api, 3), 180, 2, say))
    img = f"{R.REGISTRY}/live/busybox:stable"
    serve = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
    for name, extra in (("edge031-a", f'env={{"EDGE031_MARK": {MARK!r}}}, '), ("edge031-b", "")):
        app = (f'App({name!r}, image={img!r}, port=8080, health="/", scale=1, reserved_cpu=0.05, reserved_memory="32Mi", '
               f'stop_timeout="1s", {extra}command=["sh", "-c", {serve!r}])')
        rc, out, err = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({app})\nd.wait_ready(timeout='180s')\nprint('ready', d.id)", img)
        check(f"{name} deployed and ready on the source cluster", rc == 0 and "ready" in out, (out + err).strip()[-150:])
    return key, api


def layout(b):
    L = len(b)
    C = L - 64
    t = b[C:]
    fmt = struct.unpack(">I", t[16:20])[0]
    res = t[20:24]
    ln = struct.unpack(">Q", t[24:32])[0]
    ok_sum = sha(b[:C] + t[:32]) == t[32:]
    info = {"file_bytes": L, "content_bytes": C, "trailer_offset": C, "magic_ok": t[:16] == TRAILER_MAGIC, "format": fmt,
            "reserved_zero": res == b"\x00" * 4, "recorded_length": ln, "length_matches": ln == C, "checksum_matches": ok_sum,
            "sqlite_page_size": struct.unpack(">H", b[16:18])[0], "sqlite_pages": struct.unpack(">I", b[28:32])[0],
            "starts_with_sqlite_magic": b[:16] == SQLITE_MAGIC}
    return info


def marker_offset(content):
    """The offset of the changed byte: the 4th q of the copy of the marker in resource.spec; SQLite's view of the flipped file."""
    offs = [i for i in range(len(content)) if content.startswith(MARK.encode(), i)]
    tmp = os.path.join(R.WORK, "edge031-probe.db")
    found = None
    notes = {}
    for o in offs:
        at = o + len("edge031-marker-value-") + 3
        assert content[at:at + 1] == b"q"
        x = bytearray(content)
        x[at] = ord("p")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(x)
        c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        tables = {}
        for t, col in (("resource", "spec"), ("app_decl", "declared"), ("revision_v2", "spec")):
            tables[t] = c.execute(f'select count(*) from "{t}" where instr(cast("{col}" as blob), ?) > 0', (MARK_FLIPPED.encode(),)).fetchone()[0]
        qc = c.execute("pragma quick_check").fetchall()
        ic = c.execute("pragma integrity_check").fetchall()
        c.close()
        notes[o] = {"flipped_byte_offset": at, "flipped_copy_in": [t for t, n in tables.items() if n], "quick_check": qc, "integrity_check": ic}
        if tables["resource"]:
            found = at
    os.remove(tmp)
    return found, notes


def final_restore(b, name):
    """B itself with the authority, on the fresh machine; the restored cluster lists the apps."""
    t0 = time.time()
    r = R.restore(FRESH, b, "edge031-restored", "restored")
    say(f"B restore on {FRESH}: rc {r['rc']}, {time.time() - t0:.1f} s, {up()}; stderr {redact(r['stderr'])[:160]}")
    check("B itself restores on the same fresh machine (exit 0)", r["rc"] == 0 and bool(r["key"]), "")
    if not r["key"]:
        return None
    api = R.Api(R.ip(FRESH), r["key"])
    apps = R.wait_until("apps listed", lambda: sorted(a["id"] for a in api.items("/v3/apps")), 90, 1, say)
    check("the restored cluster lists the apps edge031-a and edge031-b", apps == ["edge031-a", "edge031-b"], apps)
    a = {x["id"]: x for x in api.items("/v3/apps")}
    check("the restored edge031-a has the original env value", a.get("edge031-a", {}).get("env", {}).get("EDGE031_MARK") == MARK)
    rc, rows = listing()
    names = [p for p, *_ in rows]
    check("after the good restore the listing shows state.db and raft.db", "state.db" in names and "raft.db" in names, [n for n in names if n.endswith(".db")])
    un, st = R.nca(FRESH, "status")
    check("`nca status` on the restored machine says initialised", isinstance(st, dict) and st.get("local", {}).get("initialised") is True)
    return r["key"]


def main():
    global INITIAL_SHAPE, CONFIG_SHA, AUTH_ARGS
    t_start = time.time()
    say(f"EDGE-031 check, start {time.strftime('%Y-%m-%d %H:%M:%S')} {up()}")
    say("expectations and seeds: see the docstring of check.py (committed before the run)")
    key, api = setup()
    b = R.backup("m1", "edge031")
    check("backup B and the restore authority were written", b["rc_backup"] == 0 and b["rc_authority"] == 0 and b["authority_printed_ok"],
          f"took {b['took']:.1f} s, B {b['db']['bytes']} bytes, authority {b['authority']['bytes']} bytes")
    data = open(b["db"]["path"], "rb").read()
    L = len(data)
    C = L - 64
    info = layout(data)
    say("LAYOUT of B (no secret values):", json.dumps(info))
    check("B ends with the 64-byte trailer of the documented layout: magic, format 3, reserved zero, length = L-64, SHA-256 of content + trailer[0:32]",
          info["magic_ok"] and info["format"] == 3 and info["reserved_zero"] and info["length_matches"] and info["checksum_matches"] and info["starts_with_sqlite_magic"], json.dumps(info))
    content = data[:C]
    mk, mk_notes = marker_offset(content)
    say("MARKER copies (offsets of the byte that would change in each copy, and what SQLite says of the flipped file):", json.dumps(mk_notes))
    check("the marker byte lies in resource.spec and SQLite (quick_check, integrity_check) says ok on the changed file",
          mk is not None and all(n["quick_check"] == [("ok",)] and n["integrity_check"] == [("ok",)] for n in mk_notes.values()), f"changed byte offset {mk}")

    # the fresh machine, before anything
    rcl, rows0 = listing()
    INITIAL_SHAPE = shape(rows0)
    CONFIG_SHA = config_sha()
    un, st = uninitialised()
    say("FRESH MACHINE m4: listing", json.dumps(rows0), "config sha256", CONFIG_SHA, "uninitialised", un)
    check("the fresh machine holds only local.db, local.db-shm, local.db-wal under /var/lib/nca and is uninitialised",
          [p for p, *_ in rows0] == ["", "local.db", "local.db-shm", "local.db-wal"] and un, json.dumps(rows0))
    R.mx(FRESH, "mkdir", "-p", "/root/edge031")
    R.run(["docker", "cp", b["authority"]["path"], f"{R.ctr(FRESH)}:/root/edge031/authority.json"])
    AUTH_ARGS = ["--restore-authority", "/root/edge031/authority.json", "--restore-authority-sha256", b["authority"]["sha256"]]

    cut_seed = sorted(random.Random(31003).sample(range(1, C), 20))
    chg_seed = sorted(random.Random(31004).sample(range(0, C), 20))
    rem_at = random.Random(31005).randrange(1, C - 1)
    say("SEEDS: truncation 31003 ->", cut_seed, "; changed byte 31004 ->", chg_seed, "; removed byte 31005 ->", rem_at, "; PNG 31006; L =", L, "C =", C)
    json.dump({"L": L, "C": C, "truncation_seed": 31003, "truncation_offsets": cut_seed, "changed_seed": 31004, "changed_offsets": chg_seed,
               "removed_seed": 31005, "removed_offset": rem_at, "png_seed": 31006, "marker_changed_offset": mk, "layout": info},
              open(os.path.join(OUT, "numbers.json"), "w"), indent=1)

    cases = []
    cases.append(("empty", "empty", "an empty file", b"", m_empty(), None))
    png = make_png(31006)
    cases.append(("png", "other-type", f"a PNG image of {len(png)} bytes", png, m_not_backup(), None))
    for k in cut_seed:
        cases.append((f"cut-{k}", "cut-seeded", f"B cut to {k} bytes", data[:k], expected_cut(k, C), k))
    for k in (1, 15, 16, 63, 64, 99, 100, C - 1):
        cases.append((f"cut-b{k}", "cut-boundary", f"B cut to {k} bytes", data[:k], expected_cut(k, C), k))
    for j in (1, 8, 15, 16, 17, 32, 33, 48, 63):
        cases.append((f"cut-trailer-{j}", "cut-in-trailer", f"B cut to C+{j} = {C + j} bytes (trailer cut after {j} bytes)", data[:C + j], expected_cut(C + j, C), C + j))
    cases.append(("trailer-removed", "trailer-removed", f"B cut to C = {C} bytes (the trailer removed: a 1.0.0 backup)", data[:C], m_trailer_removed(), C))
    for o in chg_seed:
        cases.append((f"chg-{o}", "changed-content", f"byte {o} of the content changed (xor 0x01)", flip(data, o), m_checksum(), o))
    cases.append(("chg-marker", "changed-marker", f"byte {mk} (inside the declaration of edge031-a) changed q to p", data[:mk] + b"p" + data[mk + 1:], m_checksum(), mk))
    for t in range(64):
        cases.append((f"chg-trailer-{t}", "changed-trailer", f"trailer byte {t} (file offset {C + t}) changed (xor 0x01)", flip(data, C + t), expected_trailer_flip(t, C), C + t))
    cases.append(("appended", "appended", "one byte (0x41) appended", data + b"A", m_appended(1), L))
    cases.append(("prepended", "prepended", "one byte (0x41) prepended", b"A" + data, m_length(C, C + 1), 0))
    cases.append(("removed-middle", "removed", f"byte {rem_at} removed", data[:rem_at] + data[rem_at + 1:], m_length(C, C - 1), rem_at))
    stale = data[:C + 19] + b"\x04" + data[C + 20:]
    cases.append(("format-4-stale", "format-later", "format field set to 4, checksum not recomputed", stale, m_format(4, True), C + 19))
    cases.append(("format-4-recomputed", "format-later", "format field set to 4, checksum recomputed", seal(content, 4), m_format(4, False), C + 19))
    cases.append(("format-2-recomputed", "format-earlier", "format field set to 2, checksum recomputed", seal(content, 2), m_format(2, False), C + 19))

    say(f"== {len(cases)} refusal cases on {FRESH} {up()}")
    for cid, cls, what, blob, expect, off in cases:
        row, _ = attempt(cid, cls, what, blob, expect, off)
        judge_refusal(row)

    # B itself
    say(f"== B itself on the same fresh machine {up()}")
    rk = final_restore(b, "restored")

    # negative control 2: the same changed bytes with a recomputed trailer, on the product
    recomputed = []
    if not SKIP_RECOMPUTED and rk is not None:
        say(f"== recomputed trailers (negative control 2) {up()}")
        ok_reset = reset_fresh("the good restore")
        check("the fresh machine is reset after the good restore", ok_reset)
        for o in chg_seed + [mk]:
            x = bytearray(content)
            x[o] = (ord("p") if o == mk else x[o] ^ 0x01)
            cid = "recomputed-marker" if o == mk else f"recomputed-{o}"
            row, key2 = attempt(cid, "recomputed-trailer", f"content byte {o} changed, trailer recomputed (format 3, length {C})", seal(bytes(x), 3), None, o, want_key=True)
            row["accepted"] = row["rc"] == 0
            if row["rc"] == 0 and key2:
                api2 = R.Api(R.ip(FRESH), key2)
                apps = R.wait_until("apps listed", lambda: sorted(a["id"] for a in api2.items("/v3/apps")), 60, 1, say)
                a = {x2["id"]: x2 for x2 in api2.items("/v3/apps")} if apps else {}
                row["apps"] = apps
                row["env_value_changed"] = a.get("edge031-a", {}).get("env", {}).get("EDGE031_MARK") not in (None, MARK)
                row["env_value_is_flipped"] = a.get("edge031-a", {}).get("env", {}).get("EDGE031_MARK") == MARK_FLIPPED
            row["checksum_reason"] = row["rc"] != 0 and row["message"].endswith(m_checksum())
            recomputed.append(row)
            ROWS.append(row)
            say(f"RECOMPUTED {cid}: rc {row['rc']} accepted {row['rc'] == 0}; apps {row.get('apps')}; env flipped {row.get('env_value_is_flipped')}; message {row['message'][:200]}")
            check(f"{cid}: not refused by the checksum", not row["checksum_reason"], row["message"][:200])
            if row["rc"] == 0:
                reset_fresh(cid)
        mrow = next(r for r in recomputed if r["id"] == "recomputed-marker")
        check("the marker file with a recomputed trailer is accepted, edge031-a and edge031-b are listed, and edge031-a has the changed value",
              mrow["rc"] == 0 and mrow.get("apps") == ["edge031-a", "edge031-b"] and mrow.get("env_value_is_flipped"), f"rc {mrow['rc']}")
        say(f"recomputed: {sum(1 for r in recomputed if r['rc'] == 0)} of {len(recomputed)} accepted; refused by another check: "
            f"{[(r['id'], r['message'][:100]) for r in recomputed if r['rc'] != 0]}")

    # tables and files
    with open(os.path.join(OUT, "cases.tsv"), "w") as f:
        f.write("id\tclass\twhat\tbytes\trc\tseconds\tpass\tlisting_same_shape\tsizes_same\tconfig_same\tuninitialised\tplain_ok\tmessage\n")
        for r in ROWS:
            f.write("\t".join(str(x) for x in (r["id"], r["class"], r["what"], r["bytes"], r["rc"], r["seconds"], r.get("pass", ""), r["listing_same_shape"], r["sizes_same"],
                                               r["config_same"], r["uninitialised"], r.get("plain_ok", ""), r["message"] or f"ACCEPTED {r.get('accepted_keys', '')}")) + "\n")
    with gzip.open(os.path.join(OUT, "listings.jsonl.gz"), "wt") as f:
        for l in LISTINGS:
            f.write(json.dumps(l) + "\n")
    json.dump([{k: v for k, v in r.items() if k not in ("listing_before", "listing_after")} for r in ROWS], open(os.path.join(OUT, "rows.json"), "w"), indent=1)
    by = {}
    for r in ROWS:
        if r["class"] == "recomputed-trailer":
            continue
        d = by.setdefault(r["class"], [0, 0])
        d[0] += 1
        d[1] += 1 if r.get("pass") else 0
    say("CLASSES (cases, passing):", json.dumps(by))
    msgs = {}
    for r in ROWS:
        if r["class"] != "recomputed-trailer" and r["rc"] != 0:
            msgs[re.sub(r"\d+", "N", r["message"])] = msgs.get(re.sub(r"\d+", "N", r["message"]), 0) + 1
    say("DISTINCT MESSAGES (numbers as N):")
    for m, n in sorted(msgs.items(), key=lambda kv: -kv[1]):
        say(f"  {n:3d} x {m}")
    sizes_moved = [r["id"] for r in ROWS if r["class"] != "recomputed-trailer" and not r["sizes_same"]]
    say(f"listing sizes differ between before and after in {len(sizes_moved)} cases: {sizes_moved[:10]}")
    bad = [n for n, ok, _ in RESULTS if not ok]
    json.dump([{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS], open(os.path.join(OUT, "results.json"), "w"), indent=1)
    say(f"{len(RESULTS) - len(bad)} of {len(RESULTS)} assertions hold; {len(bad)} fail; {time.time() - t_start:.0f} s; {up()}")
    for n in bad:
        say("  FAIL " + n[:200])
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        import traceback
        say("EXCEPTION " + redact(traceback.format_exc()))
        sys.exit(3)
