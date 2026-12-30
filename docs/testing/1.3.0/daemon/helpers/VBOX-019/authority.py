"""Local ACME directory for one account and two sequential wildcard orders."""
import base64
import datetime as dt
import hashlib
import http.server
import json
from pathlib import Path
import secrets
import ssl
import traceback

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

import zone

BASE = "https://" + zone.PARENT + ":9443"
WILD = "*." + zone.DOMAIN


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def decode(string):
    return base64.urlsafe_b64decode(string + "==")


def digest(data):
    return b64(hashlib.sha256(data).digest())


class Authority(http.server.ThreadingHTTPServer):
    def __init__(self):
        super().__init__((zone.PARENT, 9443), Acme)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        self.socket = ctx.wrap_socket(self.socket, server_side=True)
        self.root = x509.load_pem_x509_certificate(Path("web-root.crt").read_bytes())
        self.signer = serialization.load_pem_private_key(Path("web-root.key").read_bytes(), None)
        self.nonces = set()
        self.certs = []
        self.orders = 0
        self.failed = False
        self.requests = 0
        self.blocked = []

    def sign(self, encoded):
        csr = x509.load_der_x509_csr(decode(encoded))
        san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert csr.is_signature_valid and list(san) == [x509.DNSName(WILD)]
        now = dt.datetime.now(dt.UTC)
        life = 60 if self.orders == 1 else 3600
        aki = x509.AuthorityKeyIdentifier.from_issuer_public_key(self.root.public_key())
        cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(
                x509.NameOID.COMMON_NAME, WILD)])).issuer_name(self.root.subject)
                .public_key(csr.public_key()).serial_number(self.orders)
                .not_valid_before(now).not_valid_after(now + dt.timedelta(seconds=life))
                .add_extension(san, False).add_extension(aki, False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False)
                .sign(self.signer, hashes.SHA256()))
        self.certs.append(cert)
        self.replaces = b64(aki.key_identifier).decode() + "." + b64(bytes([self.orders])).decode()
        print("ACME signed", WILD, "serial", cert.serial_number, "lifetime", life, "seconds")


class Acme(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, code=200, location=None):
        pem = isinstance(body, bytes)
        if not pem:
            body = json.dumps(body).encode()
        nonce = secrets.token_urlsafe(24)
        self.server.nonces.add(nonce)
        self.send_response(code)
        self.send_header("Replay-Nonce", nonce)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/pem-certificate-chain" if pem else "application/json")
        if location:
            self.send_header("Location", BASE + location)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        self.server.requests += 1
        assert self.path == "/directory"
        self.reply(dict(newNonce=BASE + "/nonce", newAccount=BASE + "/register",
                        newOrder=BASE + "/new"))

    def do_HEAD(self):
        assert self.path == "/nonce"
        self.reply(b"", 204)

    def signed(self):
        ca = self.server
        obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        header = json.loads(decode(obj["protected"]))
        assert header["url"] == BASE + self.path and header["alg"] == "ES256"
        ca.nonces.remove(header["nonce"])
        if self.path == "/register":
            jwk = header["jwk"]
            assert jwk["kty"] == "EC" and jwk["crv"] == "P-256"
            pt = b"\x04" + decode(jwk["x"]) + decode(jwk["y"])
            ca.account = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pt)
            ca.fingerprint = digest(json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode())
        else:
            assert header["kid"] == BASE + "/account"
        data = (obj["protected"] + "." + obj["payload"]).encode()
        sig = decode(obj["signature"])
        der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
        ca.account.verify(der, data, ec.ECDSA(hashes.SHA256()))
        return json.loads(decode(obj["payload"])) if obj["payload"] else None

    def do_POST(self):
        self.server.requests += 1
        try:
            self.dispatch(self.signed())
        except Exception as exc:
            self.server.failed = True
            print("ACME failure", type(exc).__name__, [(Path(f.filename).name, f.lineno)
                  for f in traceback.extract_tb(exc.__traceback__)[-5:]])
            self.reply({"type": "urn:ietf:params:acme:error:malformed"}, 400)

    def dispatch(self, body):
        ca = self.server
        if self.path == "/register":
            self.reply({"status": "valid"}, 201, "/account")
            return
        if self.path == "/new":
            ca.orders += 1
            assert ca.orders <= 2 and body["identifiers"] == [{"type": "dns", "value": WILD}]
            assert body.get("replaces") == (None if ca.orders == 1 else ca.replaces)
            print("ACME order", ca.orders, WILD, "replaces previous", "replaces" in body)
            ca.token = secrets.token_urlsafe(32)
            n = str(ca.orders)
            ca.order = dict(status="pending", identifiers=body["identifiers"],
                            authorizations=[BASE + "/auth/" + n], finalize=BASE + "/finalize/" + n)
            ca.challenge = dict(type="dns-01", status="pending", token=ca.token, url=BASE + "/proof/" + n)
            self.reply(ca.order, 201, "/order/" + n)
            return
        _, action, number = self.path.split("/")
        assert number == str(ca.orders)
        if action == "auth":
            self.reply(dict(identifier=dict(type="dns", value=zone.DOMAIN), wildcard=True,
                            status=ca.challenge["status"], challenges=[ca.challenge]))
        elif action == "proof":
            assert body == {} and ca.order["status"] == "pending"
            try:
                zone.validate(digest(ca.token.encode() + b"." + ca.fingerprint))
            except zone.Blocked as exc:
                # As a real authority would: the check, and so the order, is over.
                ca.blocked.append(exc.args[0])
                ca.order["status"] = "invalid"
                ca.challenge.update(status="invalid", error=dict(
                    type="urn:ietf:params:acme:error:dns", detail="no answer from the nameserver"))
            else:
                ca.order["status"] = "ready"
                ca.challenge["status"] = "valid"
            self.reply(ca.challenge)
        elif action == "order":
            self.reply(ca.order)
        elif action == "finalize":
            assert ca.order["status"] == "ready"
            ca.sign(body["csr"])
            ca.order.update(status="valid", certificate=BASE + "/cert/" + number)
            self.reply(ca.order)
        elif action == "cert":
            self.reply(ca.certs[-1].public_bytes(serialization.Encoding.PEM))
        else:
            raise AssertionError()
