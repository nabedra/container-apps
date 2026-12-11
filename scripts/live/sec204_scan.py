"""sec204_scan.py DIR CANARY...: look for each canary in every file of DIR (not issuance.out, which holds the issuance
responses where token values are allowed) in plaintext, hex (both cases), base64 at the three byte alignments and
base64url at the three byte alignments. Prints one line per hit (file, form, canary index; never the value) and a
summary line; exit status 1 when there is a hit. `--selftest` plants a canary in all four forms in a temporary file
and exits 0 only if every form is found (the control for the scan itself)."""
import base64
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


def main() -> int:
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
