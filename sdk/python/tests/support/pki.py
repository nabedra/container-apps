"""Throwaway certificate authorities and server certificates for the fake cluster.

Everything is generated at the first use in a test run, with the ``openssl`` command line, into a
temporary directory that is removed when the process exits. Nothing generated here is committed
and no key material outlives the run.

The certificates carry what Python 3.13+ strict X.509 verification wants (CA: basic constraints
and subject key identifier; leaf: authority key identifier), except the deliberately broken ones.
"""

from __future__ import annotations

import atexit
import functools
import os
import shutil
import ssl
import subprocess
import tempfile
from dataclasses import dataclass

__all__ = ["Ca", "Leaf", "Pki", "pki"]


@dataclass(frozen=True)
class Ca:
    name: str
    cert_path: str
    key_path: str

    @property
    def pem(self) -> str:
        with open(self.cert_path, encoding="ascii") as handle:
            return handle.read()

    @property
    def der(self) -> bytes:
        return ssl.PEM_cert_to_DER_cert(self.pem)


@dataclass(frozen=True)
class Leaf:
    name: str
    cert_path: str
    key_path: str


def _run(*args: str, cwd: str) -> None:
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {done.stderr.strip()}")


class Pki:
    """Two unrelated CAs and the leaf certificates the transport tests need."""

    def __init__(self) -> None:
        if shutil.which("openssl") is None:
            raise RuntimeError("the openssl command line is needed to generate test certificates")
        self.directory = tempfile.mkdtemp(prefix="nca-test-pki-")
        atexit.register(shutil.rmtree, self.directory, ignore_errors=True)
        self.ca1 = self._ca("ca1")
        self.ca2 = self._ca("ca2")
        san = "IP:127.0.0.1,DNS:localhost"
        self.leaves: dict[str, Leaf] = {
            # What a healthy controller presents.
            "good": self._leaf("good", self.ca1, san),
            # A new leaf under the same CA (certificate rotation).
            "rotated": self._leaf("rotated", self.ca1, san),
            # Signed by a CA that is not the key's CA.
            "other_ca": self._leaf("other_ca", self.ca2, san),
            # Right CA, wrong names.
            "wrong_san": self._leaf("wrong_san", self.ca1, "IP:127.0.0.2,DNS:other.example"),
            # Right CA, expired in 2020.
            "expired": self._leaf(
                "expired", self.ca1, san, window=("20200101000000Z", "20200102000000Z")
            ),
            # Right CA and names, but without an authority key identifier (strict mode refuses it).
            "no_aki": self._leaf("no_aki", self.ca1, san, aki=False),
            # Self-signed, not issued by any CA.
            "self_signed": self._self_signed("self_signed", san),
        }

    # -- generation ----------------------------------------------------------------------------
    def _ca(self, name: str) -> Ca:
        cert, key = f"{name}.pem", f"{name}.key"
        _run(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-days", "30", "-keyout", key, "-out", cert, "-subj", f"/CN=test-{name}",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash",
            cwd=self.directory,
        )
        return Ca(name, os.path.join(self.directory, cert), os.path.join(self.directory, key))

    def _leaf(
        self, name: str, ca: Ca, san: str, *, window: tuple[str, str] | None = None, aki: bool = True
    ) -> Leaf:
        key, csr, ext, cert = f"{name}.key", f"{name}.csr", f"{name}.ext", f"{name}.pem"
        _run(
            "openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
            "-keyout", key, "-out", csr, "-subj", f"/CN={name}",
            cwd=self.directory,
        )
        lines = [
            "basicConstraints=critical,CA:FALSE",
            "keyUsage=critical,digitalSignature",
            "extendedKeyUsage=serverAuth",
            "subjectKeyIdentifier=hash",
            f"subjectAltName={san}",
        ]
        # OpenSSL 3 adds an authority key identifier on its own unless told "none".
        lines.append("authorityKeyIdentifier=keyid,issuer" if aki else "authorityKeyIdentifier=none")
        with open(os.path.join(self.directory, ext), "w", encoding="ascii") as handle:
            handle.write("\n".join(lines) + "\n")
        command = [
            "openssl", "x509", "-req", "-in", csr, "-CA", ca.cert_path, "-CAkey", ca.key_path,
            "-CAcreateserial", "-out", cert, "-extfile", ext,
        ]
        if window is None:
            command += ["-days", "30"]
        else:
            command += ["-not_before", window[0], "-not_after", window[1]]
        _run(*command, cwd=self.directory)
        return Leaf(name, os.path.join(self.directory, cert), os.path.join(self.directory, key))

    def _self_signed(self, name: str, san: str) -> Leaf:
        cert, key = f"{name}.pem", f"{name}.key"
        _run(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-days", "30", "-keyout", key, "-out", cert, "-subj", f"/CN={name}",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", f"subjectAltName={san}",
            cwd=self.directory,
        )
        return Leaf(name, os.path.join(self.directory, cert), os.path.join(self.directory, key))


@functools.lru_cache(maxsize=1)
def pki() -> Pki:
    """The run's one set of throwaway certificates (generated on first use)."""
    return Pki()
