#!/usr/bin/env python3
"""Build the PYV-002 certificate set with the openssl CLI: one key CA, its leaves and the foreign ones.

    python3 PYV-002-certs.py OUTDIR

Writes PEM files and `identities.json` (subject, issuer, serial, validity, SANs, SHA-256) into OUTDIR.
Leaves, all with an IP SAN of 127.0.0.1 unless noted:

  good        signed by the key CA (`ca.pem`), valid
  rotated     a second leaf under the same key CA with another key and serial
  other_ca    signed by `other-ca.pem`, a CA that is not the key's
  self_signed a self-signed leaf
  expired     signed by the key CA, validity ended in 2020
  wrong_san   signed by the key CA, SAN is 127.0.0.2 and wrong.invalid only
  system_ca   signed by `system-ca.pem`, a CA that only the process defaults are made to trust
"""

import hashlib
import json
from pathlib import Path
import re
import ssl
import subprocess
import sys

EXT = ("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
       "extendedKeyUsage=serverAuth\nsubjectAltName={san}\nsubjectKeyIdentifier=hash\n"
       "authorityKeyIdentifier=keyid,issuer\n")


def openssl(*args, capture=False):
    result = subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True, text=True)
    return result.stdout if capture else None


def make_ca(work, name, subject):
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 3, "-subj", f"/CN={subject}",
            "-keyout", work / f"{name}.key", "-out", work / f"{name}.pem",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash")


def make_leaf(work, name, subject, *, ca=None, san="IP:127.0.0.1,DNS:localhost", dates=None, serial=None):
    key, request, ext, pem = work / f"{name}.key", work / f"{name}.csr", work / f"{name}.cnf", work / f"{name}.pem"
    ext.write_text(EXT.format(san=san), encoding="ascii")
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={subject}", "-keyout", key, "-out", request)
    serial_args = ["-set_serial", serial] if serial else []
    window = ["-not_before", dates[0], "-not_after", dates[1]] if dates else ["-days", 2]
    if ca is None:
        openssl("x509", "-req", "-in", request, "-signkey", key, "-extfile", ext, *window, *serial_args, "-out", pem)
    else:
        openssl("x509", "-req", "-in", request, "-CA", work / f"{ca}.pem", "-CAkey", work / f"{ca}.key",
                "-extfile", ext, *window, *serial_args, "-out", pem)


def identity(path):
    text = openssl("x509", "-in", path, "-noout", "-subject", "-issuer", "-serial", "-dates", "-ext",
                   "subjectAltName", capture=True)
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    san = re.search(r"X509v3 Subject Alternative Name:[^\n]*\n\s*([^\n]+)", text)
    return {
        "subject": fields["subject"].strip(), "issuer": fields["issuer"].strip(), "serial": fields["serial"],
        "not_before": fields["notBefore"], "not_after": fields["notAfter"],
        "san": san.group(1).strip() if san else None,
        "sha256": hashlib.sha256(ssl.PEM_cert_to_DER_cert(path.read_text())).hexdigest(),
    }


def build(work):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    make_ca(work, "ca", "PYV-002 Key CA")
    make_ca(work, "other-ca", "PYV-002 Other CA")
    make_ca(work, "system-ca", "PYV-002 Process-Default CA")
    make_leaf(work, "good", "PYV-002 Leaf", ca="ca", serial=1001)
    make_leaf(work, "rotated", "PYV-002 Rotated Leaf", ca="ca", serial=1002)
    make_leaf(work, "other_ca", "PYV-002 Foreign Leaf", ca="other-ca", serial=2001)
    make_leaf(work, "self_signed", "PYV-002 Self Signed", serial=3001)
    make_leaf(work, "expired", "PYV-002 Expired Leaf", ca="ca", serial=4001,
              dates=("20200101000000Z", "20200102000000Z"))
    make_leaf(work, "wrong_san", "PYV-002 Wrong Name", ca="ca", serial=5001, san="IP:127.0.0.2,DNS:wrong.invalid")
    make_leaf(work, "system_ca", "PYV-002 Default-Trust Leaf", ca="system-ca", serial=6001)
    # SSL_CERT_FILE and SSL_CERT_DIR material: every certificate the key CA must not be widened by.
    foreign = ("other-ca", "system-ca", "self_signed", "other_ca", "system_ca", "wrong_san", "expired")
    (work / "injected-bundle.pem").write_text("".join((work / f"{n}.pem").read_text() for n in foreign))
    directory = work / "injected-dir"
    directory.mkdir(exist_ok=True)
    for name in foreign:
        digest = openssl("x509", "-in", work / f"{name}.pem", "-noout", "-hash", capture=True).strip()
        link = directory / f"{digest}.0"
        index = 0
        while link.exists():
            index += 1
            link = directory / f"{digest}.{index}"
        link.write_bytes((work / f"{name}.pem").read_bytes())
    names = ("ca", "other-ca", "system-ca", "good", "rotated", "other_ca", "self_signed", "expired",
             "wrong_san", "system_ca")
    identities = {name: identity(work / f"{name}.pem") for name in names}
    (work / "identities.json").write_text(json.dumps(identities, indent=1, sort_keys=True))
    return identities


if __name__ == "__main__":
    print(json.dumps(build(sys.argv[1]), indent=1, sort_keys=True))
