"""HTTPS fixtures for the public SDK acceptance tests."""

import contextlib
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import threading


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    body: bytes
    headers: dict
    peer_port: int

    def json(self):
        return json.loads(self.body)


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: bytes = b""
    content_length: int | None = None
    close: bool = False
    headers: dict | None = None


def answer(data, status=200):
    return Reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def error(status, code, request_id="fixture-request"):
    return answer({"error": {"code": code, "message": f"scripted {code}", "request_id": request_id}}, status)


def certificates(directory, *, san="IP:127.0.0.1", authority_id=True, issuer=None,
                 self_signed=False, expired=False):
    """Create an independent CA and leaf in the hosted runner's temp directory."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    ca, ca_key = directory / "ca.pem", directory / "ca.key"
    if issuer is not None:
        ca, ca_key = issuer, issuer.with_suffix(".key")
    leaf, leaf_key, csr = directory / "leaf.pem", directory / "leaf.key", directory / "leaf.csr"
    root_config = directory / "root.cnf"
    root_config.write_text(
        "[req]\nprompt=no\ndistinguished_name=root_dn\nx509_extensions=root_extensions\n"
        "[root_dn]\nCN=SDK review CA\n"
        "[root_extensions]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
        encoding="ascii",
    )
    extensions = directory / "extensions.cnf"
    extensions.write_text(
        "[server]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName={san}\n"
        "subjectKeyIdentifier=hash\n"
        f"authorityKeyIdentifier={'keyid,issuer' if authority_id else 'none'}\n",
        encoding="ascii",
    )

    def openssl(*args):
        invocation = subprocess.run(["openssl", *map(str, args)], capture_output=True, text=True, timeout=30)
        if invocation.returncode:
            raise RuntimeError(f"OpenSSL {args[0]} failed: {invocation.stderr.strip()}")

    if issuer is None and not self_signed:
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-config", root_config, "-keyout", ca_key, "-out", ca)
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=SDK review endpoint",
            "-keyout", leaf_key, "-out", csr)
    if self_signed:
        openssl("x509", "-req", "-in", csr, "-signkey", leaf_key, "-set_serial", "2",
                "-days", "2", "-extfile", extensions, "-extensions", "server", "-out", leaf)
        ca = leaf
    elif expired:
        config = directory / "issuer.cnf"
        index, serial = directory / "index", directory / "serial"
        index.touch()
        serial.write_text("02\n", encoding="ascii")
        config.write_text(
            "[ca]\ndefault_ca=issuer\n[issuer]\ndefault_md=sha256\npolicy=policy\n"
            f'certificate="{ca.as_posix()}"\nprivate_key="{ca_key.as_posix()}"\n'
            f'database="{index.as_posix()}"\nserial="{serial.as_posix()}"\n'
            f'new_certs_dir="{directory.as_posix()}"\n[policy]\ncommonName=supplied\n', encoding="ascii",
        )
        openssl("ca", "-batch", "-config", config, "-extfile", extensions, "-extensions", "server",
                "-startdate", "20000101000000Z", "-enddate", "20010101000000Z",
                "-in", csr, "-out", leaf, "-notext")
    else:
        openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-set_serial", "1",
                "-days", "2", "-extfile", extensions, "-extensions", "server", "-out", leaf)
    strict = ["-x509_strict"] if authority_id else []
    timeless = ["-no_check_time"] if expired else []
    openssl("verify", *strict, *timeless, "-purpose", "sslserver", "-CAfile", ca, leaf)
    return ca, leaf, leaf_key


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Client-side closure is an intentional part of timeout and stream cases.
        import sys

        exc = sys.exc_info()[1]
        if not isinstance(exc, OSError):
            super().handle_error(request, client_address)


@contextlib.contextmanager
def endpoint(cert_paths, script, *, host="127.0.0.1"):
    events = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *values):
            pass

        def exchange(self):
            size = int(self.headers.get("Content-Length", "0"))
            request = Request(self.command, self.path, self.rfile.read(size), dict(self.headers.items()),
                              self.client_address[1])
            with lock:
                events.append(request)
            reply = script(request)
            if callable(reply):
                reply(self)
            elif reply is None:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
            else:
                self.send_response(reply.status)
                length = len(reply.body) if reply.content_length is None else reply.content_length
                self.send_header("Content-Length", str(length))
                for name, value in (reply.headers or {}).items():
                    self.send_header(name, value)
                if reply.close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(reply.body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = exchange

    with _Server((host, 0), Handler) as server:
        if cert_paths is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert_paths[1], cert_paths[2])
            server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield (f"{host}:{server.server_port}", events)
        finally:
            server.shutdown()
            thread.join(2)


def emit(record, **values):
    """Write observed fixture measurements without recording credentials or real data."""
    path = os.environ.get("SDK_REVIEW_REPORT")
    if path:
        with open(path, "a", encoding="utf-8") as file:
            print(json.dumps({"record": record, **values}, ensure_ascii=False), file=file)


def unicode_corpus():
    base = ("é", "東京", "🙂", '"quoted"', "a=b", "$HOME", r"C:\\x", "a\tb", "a\nb", "∑")
    return {f"TEXT_{i:02}": value for i, value in enumerate(
        [sample for sample in base] + [f"first-{sample}" for sample in base]
        + [f"{sample}-last" for sample in base]
    )}


def unicode_bytes(size):
    sample = "水🙂"
    count, remainder = divmod(size, len(sample.encode("utf-8")))
    return sample * count + "x" * remainder
