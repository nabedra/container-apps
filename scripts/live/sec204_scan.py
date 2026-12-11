"""sec204_scan.py DIR CANARY...: look for each canary in every file of DIR (not issuance.out, which holds the issuance
responses where token values are allowed) in plaintext, hex (both cases), base64 at the three byte alignments and
base64url at the three byte alignments. Prints one line per hit (file, form, canary index; never the value) and a
summary line; exit status 1 when there is a hit. `--selftest` plants a canary in all four forms in a temporary file
and exits 0 only if every form is found (the control for the scan itself).

`--signed FILE SECRET` reads the webhook receiver log of blockers3.sh (per request one JSON line with path, headers
and body length, then the raw body and a newline), prints how many requests it holds and how many carry an
X-NCA-Signature v1 equal to HMAC-SHA256(SECRET, t + "." + body) (never a value), and exits 0 only if there is at least
one request and every request matches."""
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile


def forms(value: str) -> dict[str, list[bytes]]:
    raw = value.encode()
    out: dict[str, list[bytes]] = {"plain": [raw], "hex": [raw.hex().encode(), raw.hex().upper().encode()], "base64": [], "base64url": []}
    for pad, start in ((0, 0), (1, 2), (2, 3)):
        std = base64.b64encode(b"\0" * pad + raw)
        url = base64.urlsafe_b64encode(b"\0" * pad + raw)
        # drop the characters that mix with the padding bytes in front and the partial group at the end
        end = len(std) - 3 if len(raw) % 3 or pad else len(std)
        out["base64"].append(std[start:end].rstrip(b"="))
        out["base64url"].append(url[start:end].rstrip(b"="))
    return out


def scan(directory: str, canaries: list[str]) -> list[tuple[str, str, int]]:
    hits = []
    patterns = [(i, form, pats) for i, c in enumerate(canaries) if len(c) >= 8 for form, pats in forms(c).items()]
    for name in sorted(os.listdir(directory)):
        if name in ("issuance.out", "scan.out", "selftest.out"):
            continue
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        data = open(path, "rb").read()
        for i, form, pats in patterns:
            if any(p and p in data for p in pats):
                hits.append((name, form, i))
    return hits


def signed(path: str, secret: str) -> int:
    try:
        data = open(path, "rb").read()
        n = good = pos = 0
        paths = set()
        while pos < len(data):
            nl = data.index(b"\n", pos)
            head = json.loads(data[pos:nl])
            body = data[nl + 1 : nl + 1 + head["length"]]
            pos = nl + 1 + head["length"] + 1
            n += 1
            paths.add(head["path"])
            sig = {k.lower(): v for k, v in head["headers"].items()}.get("x-nca-signature", "")
            parts = [p.strip().split("=", 1) for p in sig.split(",") if "=" in p]
            t = next((v for k, v in parts if k == "t"), None)
            want = t and hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
            if want and any(hmac.compare_digest(want, v) for k, v in parts if k == "v1"):
                good += 1
    except Exception as error:  # noqa: BLE001
        print("the receiver log could not be read (%s)" % type(error).__name__)
        return 1
    print("%d requests captured (paths %s), %d with an X-NCA-Signature v1 that is the HMAC-SHA256 of the signing secret" % (n, ",".join(sorted(paths)) or "none", good))
    return 0 if n and good == n else 1


def main() -> int:
    if sys.argv[1] == "--signed":
        return signed(sys.argv[2], sys.argv[3])
    if sys.argv[1] == "--selftest":
        value = "selftest-canary-0123456789abcdef"
        with tempfile.TemporaryDirectory() as d:
            found = set()
            for form, pats in forms(value).items():
                path = os.path.join(d, form + ".out")
                with open(path, "wb") as f:
                    f.write(b"prefix x " + pats[0] + b" suffix\n")
            for _name, form, _i in scan(d, [value]):
                found.add(form)
            for form in ("plain", "hex", "base64", "base64url"):
                if form not in found:
                    print("selftest: %s NOT found" % form)
                    return 1
            print("(plain, hex, base64 and base64url all found)")
            return 0
    directory, canaries = sys.argv[1], sys.argv[2:]
    files = [n for n in os.listdir(directory) if n.endswith(".out") and n not in ("issuance.out", "scan.out", "selftest.out")]
    hits = scan(directory, canaries)
    for name, form, i in hits:
        print("HIT file=%s form=%s canary#%d" % (name, form, i))
    total = sum(os.path.getsize(os.path.join(directory, n)) for n in files)
    print("%d canaries x 4 forms searched in %d files (%d bytes): %d occurrences" % (len([c for c in canaries if len(c) >= 8]), len(files), total, len(hits)))
    return 1 if hits else 0


sys.exit(main())
