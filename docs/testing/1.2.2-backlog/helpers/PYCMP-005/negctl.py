#!/usr/bin/env python3
"""PYCMP-005 negative control: a scripted HTTPS endpoint whose certificate has no Authority Key Identifier.

    python3 negctl.py --work DIR --out DIR --probe probe.py --python 3.11=/path/to/venv/python ... [--mutant-from SITE_PKG --mutant-python PATH]

Run with a Python that has the `cryptography` package (it makes the certificates; it is a test tool, never a dependency
of the SDK). One CA, one leaf key pair, one serial, the same names and validity and the same extensions: the two leaf
certificates differ in one thing, the Authority Key Identifier extension. The SDK of each interpreter (the installed
wheel of its venv) calls status() against each of them through probe.py. The key made here carries the throw-away CA, is
kept in a 0600 file in --work and is deleted at the end; nothing secret is printed.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import ipaddress
import json
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "PYSEC-001"))
from tlsscript import TlsServer  # noqa: E402  (the scripted HTTPS endpoint of PYSEC-001)


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_pki(work: Path) -> dict:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca = (x509.CertificateBuilder().subject_name(name("pycmp005 ca")).issuer_name(name("pycmp005 ca"))
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(ca_ski, critical=False).sign(ca_key, hashes.SHA256()))
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    serial = x509.random_serial_number()
    leaf_ski = x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key())

    def leaf(with_aki: bool) -> x509.Certificate:
        builder = (x509.CertificateBuilder().subject_name(name("pycmp005 leaf")).issuer_name(ca.subject)
                   .public_key(leaf_key.public_key()).serial_number(serial)
                   .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), critical=True)
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .add_extension(leaf_ski, critical=False)
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                                                               x509.DNSName("localhost")]), critical=False))
        if with_aki:
            builder = builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
        return builder.sign(ca_key, hashes.SHA256())

    pem = lambda c: c.public_bytes(serialization.Encoding.PEM)  # noqa: E731
    files = {}
    for label, cert in (("with_aki", leaf(True)), ("no_aki", leaf(False))):
        (work / f"{label}.pem").write_bytes(pem(cert))
        files[label] = cert
    (work / "leaf.key").write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                            serialization.NoEncryption()))
    (work / "leaf.key").chmod(0o600)
    (work / "ca.pem").write_bytes(pem(ca))
    meta = {"version": 1, "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10", "token_id": "4b1d0c9e7a21",
            "ca_certificate": pem(ca).decode()}
    key = "nca_v1." + b64url(json.dumps(meta, separators=(",", ":")).encode()) + "." + b64url(os.urandom(32))
    (work / "key.txt").write_text(key)
    (work / "key.txt").chmod(0o600)
    return files


def describe(cert: x509.Certificate) -> dict:
    out = {"serial": f"{cert.serial_number:x}", "subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
           "not_before": cert.not_valid_before_utc.isoformat(), "not_after": cert.not_valid_after_utc.isoformat(),
           "public_key_sha256": hashlib.sha256(cert.public_key().public_bytes(
               serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest(),
           "extensions": {}}
    for ext in cert.extensions:
        out["extensions"][ext.oid._name] = {"critical": ext.critical, "value": ext.value.public_bytes().hex() if hasattr(ext.value, "public_bytes") else repr(ext.value)}
    return out


def run(cmd: list[str]) -> tuple[int, str]:
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return done.returncode, (done.stdout + done.stderr)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--probe", required=True)
    parser.add_argument("--python", action="append", required=True, help="3.13=/path/to/python")
    parser.add_argument("--mutant-python", help="3.13=/path/to/python: the venv whose installed package is copied and mutated")
    args = parser.parse_args()
    work, out = Path(args.work), Path(args.out)
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    results: dict = {"runs": []}
    try:
        certs = make_pki(work)
        a, b = describe(certs["with_aki"]), describe(certs["no_aki"])
        same = {k: a[k] == b[k] for k in ("serial", "subject", "issuer", "not_before", "not_after", "public_key_sha256")}
        ext_a, ext_b = a["extensions"], b["extensions"]
        same_ext = sorted(k for k in ext_a if k in ext_b and ext_a[k] == ext_b[k])
        only_a = sorted(set(ext_a) - set(ext_b))
        only_b = sorted(set(ext_b) - set(ext_a))
        results["certificates"] = {"equal_fields": same, "equal_extensions": same_ext, "only_in_with_aki": only_a, "only_in_no_aki": only_b}
        print(f"certificates: equal fields {same}")
        print(f"certificates: equal extensions {same_ext}; only in the one with an AKI {only_a}; only in the one without {only_b}")
        assert all(same.values()) and only_a == ["authorityKeyIdentifier"] and not only_b, "the two certificates differ in more than the AKI"
        code, text = run(["openssl", "verify", "-x509_strict", "-CAfile", str(work / "ca.pem"), str(work / "with_aki.pem")])
        print(f"openssl verify -x509_strict, with AKI: exit {code}: {text.strip().splitlines()[-1] if text.strip() else ''}")
        results["openssl_with_aki"] = [code, text.strip()[-200:]]
        code, text = run(["openssl", "verify", "-x509_strict", "-CAfile", str(work / "ca.pem"), str(work / "no_aki.pem")])
        print(f"openssl verify -x509_strict, without AKI: exit {code}: {' | '.join(text.strip().splitlines()[-2:])}")
        results["openssl_no_aki"] = [code, text.strip()[-300:]]

        server = TlsServer({"with_aki": (str(work / "with_aki.pem"), str(work / "leaf.key")),
                            "no_aki": (str(work / "no_aki.pem"), str(work / "leaf.key"))})
        endpoint = f"https://127.0.0.1:{server.port}"
        interpreters = [tuple(p.split("=", 1)) for p in args.python]
        runs = [(label, python, [], variant) for label, python in interpreters for variant in ("with_aki", "no_aki")]
        if args.mutant_python:
            label, python = args.mutant_python.split("=", 1)
            site = Path(subprocess.run([python, "-I", "-c", "import nabedra_container_apps,os;print(os.path.dirname(os.path.dirname(nabedra_container_apps.__file__)))"],
                                       capture_output=True, text=True, check=True).stdout.strip())
            mutdir = work / "mutant"
            shutil.rmtree(mutdir, ignore_errors=True)
            mutdir.mkdir()
            shutil.copytree(site / "nabedra_container_apps", mutdir / "nabedra_container_apps", symlinks=False)
            target = mutdir / "nabedra_container_apps" / "_key.py"
            text = target.read_text()
            line = "    if sys.version_info >= (3, 13):\n        ctx.verify_flags |= ssl.VERIFY_X509_STRICT\n"
            assert text.count(line) == 1, "the strict-mode lines were not found exactly once"
            target.write_text(text.replace(line, ""))
            results["mutant"] = {"removed_lines": line.strip().splitlines(), "copy_of": str(site / "nabedra_container_apps"), "copy": str(mutdir)}
            print(f"mutant: copy of the installed package of {label} in a directory of its own, removed: {line.strip().splitlines()}")
            runs += [(f"{label}-mutant", python, ["--pkgdir", str(mutdir)], variant) for variant in ("with_aki", "no_aki")]
        for label, python, extra, variant in runs:
            server.present(variant)
            server.case = f"{label}-{variant}"
            code, stdout = run([python, "-I", "-B", args.probe, "https", endpoint, str(work / "key.txt"), *extra])
            server.settle()
            conns = server.conns_of(server.case)
            try:
                probe = json.loads(stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                probe = {"outcome": "probe failed", "raw": stdout[-300:]}
            row = {"python": label, "certificate": variant, "exit": code, **probe,
                   "server_connections": len(conns), "server_handshakes": sorted({c.handshake for c in conns}),
                   "server_requests": [r for c in conns for r in c.requests]}
            results["runs"].append(row)
            print(f"{label:>14} {variant:>9}: {row.get('outcome')}  strict_flag_set={row.get('strict_flag_set')}  "
                  f"{row.get('error_class', '')} {row.get('error_text', '')[:170]}  | server handshakes {row['server_handshakes']}")
        server.close()
    finally:
        for name_ in ("key.txt", "leaf.key", "ca.pem", "with_aki.pem", "no_aki.pem"):
            (work / name_).unlink(missing_ok=True)
        shutil.rmtree(work / "mutant", ignore_errors=True)
    (out / "negctl.json").write_text(json.dumps(results, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
