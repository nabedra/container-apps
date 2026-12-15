#!/usr/bin/env python3
"""PYSEC-011: webhook.verify rejects forged, altered and stale deliveries (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record, not from the SDK source. Deliveries are signed here, with
hmac/hashlib, by the scheme of docs/api/v2.md section 14 (v1 = hex(HMAC-SHA256(secret,
ASCII(t) + "." + body)), header ``X-NCA-Signature: t=<unix ms>,v1=<hex>``); the SDK's code is not
used to sign.
  M  the matrix: 1 genuine delivery (control, accepted: returns an Event) and 23 non-genuine
     variants, each of which must raise AuthenticationError of exactly that class and return nothing.
  B  boundary: for the default max_skew (5m) and the custom values 30s and 1h, a timestamp at
     max_skew minus 1 s is accepted and at max_skew plus 1 s is rejected, older and newer.
  X  extras named in the SPEC: a signed body that is not an Event raises ValidationError (so the
     signature is checked first); an empty secret raises ValidationError; two v1 entries are accepted
     when one matches; the header name is matched case-insensitively.
  L  leak scan over every exception raised above: the secret and the expected signature (of the
     verifier's secret, for the header's t and the body as sent) appear in 0 messages (str, repr,
     attributes) and 0 formatted tracebacks (with the chain).
Exit 0 when all hold.
"""

import argparse
import hashlib
import hmac
import json
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
E = nca.errors
verify = nca.webhook.verify

SECRET = "whsec-Zq7!pL4xV9kT2mNbR8"
OTHER_SECRET = "whsec-other-Hd3#sW6yC1fJ0aQe"
HEADER = "X-NCA-Signature"
failures: list[str] = []
rows: list[dict] = []
caught: list[tuple[str, BaseException, str, str, str]] = []  # case, exception, secret, expected sig, genuine sig


def fail(label, text):
    failures.append(f"{label}: {text}")
    print(f"FAIL {label}: {text}")


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- the signer: written from the documented scheme, not from the SDK ---------------------------------
def sign(secret: str, t: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), t.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def event_body(event_id: int) -> bytes:
    return json.dumps({"id": event_id, "cursor": event_id, "type": "app.ready", "timestamp": now_ms(),
                       "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10", "app_id": "web", "machine_id": None,
                       "data": {"app_id": "web", "generation": 3, "ready_pods": 2}}, separators=(",", ":")).encode()


def delivery(secret=SECRET, t_ms=None, body=None):
    """(body, headers, t) of a genuine delivery: the only header is X-NCA-Signature: t=<ms>,v1=<hex>."""
    body = event_body(1042) if body is None else body
    t = str(now_ms() if t_ms is None else t_ms)
    return body, {HEADER: f"t={t},v1={sign(secret, t, body)}"}, t


def flip(data: bytes) -> bytes:
    """The body with 1 byte changed (the last digit of ``"generation":3``)."""
    out = bytearray(data)
    i = data.index(b'"generation":3') + len(b'"generation":3') - 1
    out[i] = ord("4")
    assert len(out) == len(data) and sum(a != b for a, b in zip(out, data)) == 1
    return bytes(out)


def expected_signature(body: bytes, headers: dict) -> str:
    """What the verifier holding SECRET would compute for this body and this header's t (the thing that
    must not leak); with no numeric t in the header, the value for t=0."""
    for value in headers.values():
        for part in value.split(","):
            if part.startswith("t=") and part[2:].isdigit():
                return sign(SECRET, part[2:], body)
    return sign(SECRET, "0", body)


GENUINE_SIG: list[str] = []


def attempt(case, body, headers, *, secret=SECRET, **kw):
    """Call verify; returns (exception or None, result or None)."""
    try:
        result = verify(body, headers, secret=secret, **kw)
    except BaseException as exc:  # noqa: BLE001
        caught.append((case, exc, secret, expected_signature(body, headers), GENUINE_SIG[0]))
        return exc, None
    return None, result


def record(case, text, expected, observed, ok):
    rows.append({"case": case, "variant": text, "expected": expected, "observed": observed, "ok": ok})
    print(f"{'ok  ' if ok else 'FAIL'} {case:<22} {text:<66} -> {observed}")
    if not ok:
        fail(case, f"{text}: expected {expected}, got {observed}")


def expect_reject(case, text, body, headers, **kw):
    exc, result = attempt(case, body, headers, **kw)
    observed = type(exc).__name__ if exc is not None else f"returned {type(result).__name__}"
    record(case, text, "AuthenticationError", observed, type(exc) is E.AuthenticationError and result is None)


def expect_accept(case, text, body, headers, **kw):
    exc, result = attempt(case, body, headers, **kw)
    ok = exc is None and type(result).__name__ == "Event" and result.id == json.loads(body)["id"]
    observed = f"accepted Event id={result.id} type={result.type}" if exc is None else f"{type(exc).__name__}: {exc}"
    record(case, text, "accepted", observed, ok)


def expect_validation(case, text, body, headers, **kw):
    exc, result = attempt(case, body, headers, **kw)
    observed = type(exc).__name__ if exc is not None else f"returned {type(result).__name__}"
    record(case, text, "ValidationError", observed, type(exc) is E.ValidationError and result is None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYSEC-011"))
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).resolve().parent
    print(f"SDK under test: {src}  package tree sha256 {tree_hash(src)}")
    print(f"python {sys.version.split()[0]}")

    # ---- M: the matrix -----------------------------------------------------------------------------
    body, good, t = delivery()
    sig = good[HEADER].split("v1=")[1]
    GENUINE_SIG.append(sig)
    expect_accept("M00", "genuine delivery (control)", body, good)

    expect_reject("M01", "wrong secret", *delivery(secret=OTHER_SECRET)[:2])
    expect_reject("M02", "body changed by 1 byte", flip(body), good)
    expect_reject("M03", "body with a trailing newline", body + b"\n", good)
    expect_reject("M04", "timestamp changed by +1000 ms (v1 kept, inside max_skew)",
                  body, {HEADER: f"t={int(t) + 1000},v1={sig}"})
    expect_reject("M05", "no X-NCA-Signature header", body, {"Content-Type": "application/json"})
    expect_reject("M06", "header form: bare hex value", body, {HEADER: sig})
    expect_reject("M07", "header form: sha256=<hex>", body, {HEADER: f"sha256={sig}"})
    expect_reject("M08", "header form: signature and timestamp in two headers", body,
                  {HEADER: f"v1={sig}", "X-NCA-Timestamp": t})
    expect_reject("M09", "header form: t missing", body, {HEADER: f"v1={sig}"})
    expect_reject("M10", "header form: v1 missing", body, {HEADER: f"t={t}"})
    expect_reject("M11", "header form: t repeated (both numeric and fresh)", body,
                  {HEADER: f"t={t},t={t},v1={sig}"})
    expect_reject("M12", "malformed signature: 64 characters, not hex", body, {HEADER: f"t={t},v1={'z' * 64}"})
    expect_reject("M13", "wrong-length signature: 63 hex digits", body, {HEADER: f"t={t},v1={sig[:-1]}"})
    expect_reject("M14", "wrong-length signature: 65 hex digits", body, {HEADER: f"t={t},v1={sig + '0'}"})
    expect_reject("M15", "wrong-length signature: 32 hex digits (half)", body, {HEADER: f"t={t},v1={sig[:32]}"})
    _, other_headers, _ = delivery(body=event_body(1043))
    expect_reject("M16", "signature of another delivery replayed with this body", body, other_headers)
    expect_reject("M17", "non-numeric timestamp t=abc, signed over 'abc.<body>'", body,
                  {HEADER: f"t=abc,v1={sign(SECRET, 'abc', body)}"})
    t_old = str(now_ms() - 3600_000)
    expect_reject("M18", "timestamp 1 hour old (signed), default max_skew", body,
                  {HEADER: f"t={t_old},v1={sign(SECRET, t_old, body)}"})
    t_new = str(now_ms() + 3600_000)
    expect_reject("M19", "timestamp 1 hour ahead (signed), default max_skew", body,
                  {HEADER: f"t={t_new},v1={sign(SECRET, t_new, body)}"})
    expect_reject("M20", "unparsable body with a wrong signature (not ValidationError)", b"{not json", good)
    expect_reject("M21", "empty timestamp t=, signed over '.<body>'", body, {HEADER: f"t=,v1={sign(SECRET, '', body)}"})
    expect_reject("M22", "empty signature v1=", body, {HEADER: f"t={t},v1="})
    expect_reject("M23", "two v1 entries, neither matching", body,
                  {HEADER: f"t={t},v1={sign(OTHER_SECRET, t, body)},v1={sign(SECRET, t, body[:-1])}"})
    non_genuine = sum(1 for r in rows if r["expected"] == "AuthenticationError")
    print(f"matrix: {len(rows)} cases = 1 genuine + {non_genuine} non-genuine variants")
    if non_genuine != 23 or len(rows) != 24:
        fail("M", f"{len(rows)} cases, {non_genuine} non-genuine; the record asks for 24 and 23")

    # ---- B: boundary -------------------------------------------------------------------------------
    for label, kw, seconds in (("5m-default", {}, 300), ("30s", {"max_skew": "30s"}, 30), ("1h", {"max_skew": "1h"}, 3600)):
        for direction, way in (("older", -1), ("newer", +1)):
            for delta, accept in ((-1, True), (+1, False)):
                case = f"B-{label}-{direction}-{'in' if accept else 'out'}"
                b, h, _ = delivery(t_ms=now_ms() + way * (seconds + delta) * 1000)
                text = f"max_skew {label}: timestamp {seconds + delta} s {direction} than the clock"
                (expect_accept if accept else expect_reject)(case, text, b, h, **kw)

    # ---- X: extras ---------------------------------------------------------------------------------
    g_body, g_headers, _ = delivery(body=b"{not json")
    expect_validation("X01", "signed body that is not JSON (parsed only after the signature)", g_body, g_headers)
    exc, result = attempt("X02", body, good, secret="")
    record("X02", "empty secret", "ValidationError", type(exc).__name__ if exc else "accepted",
           type(exc) is E.ValidationError and result is None)
    expect_accept("X03", "two v1 entries, the second one genuine", body,
                  {HEADER: f"t={t},v1={sign(OTHER_SECRET, t, body)},v1={sig}"})
    expect_accept("X04", "header name in lower case", body, {HEADER.lower(): good[HEADER]})

    # ---- L: leak scan ------------------------------------------------------------------------------
    leaks = 0
    for case, exc, secret, expected, genuine in caught:
        texts = [str(exc), repr(exc), repr(exc.args), repr(vars(exc)),
                 "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))]
        for needle, name in ((secret, "secret"), (expected, "expected signature"), (genuine, "genuine signature")):
            if not needle:
                continue
            for text in texts:
                if needle in text:
                    leaks += 1
                    fail(f"L {case}", f"{name} appears in {text[:100]!r}")
    print(f"L: {len(caught)} exceptions scanned (str, repr, args, attributes, formatted traceback with chain); "
          f"the secret, the expected signature and the genuine signature were found {leaks} times")
    raising = sum(1 for r in rows if r["expected"] in ("AuthenticationError", "ValidationError"))
    if len(caught) != raising:
        fail("L", f"{len(caught)} exceptions were scanned, {raising} rows expected one")

    with (out / "cases.tsv").open("w", encoding="utf-8") as f:
        f.write("case\tvariant\texpected\tobserved\tok\n")
        for r in rows:
            f.write(f"{r['case']}\t{r['variant']}\t{r['expected']}\t{r['observed']}\t{'yes' if r['ok'] else 'NO'}\n")
    print(f"{'PASS' if not failures else 'FAIL'}: {len(rows)} rows, {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
