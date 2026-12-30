"""The cluster's side of native.py. Run only inside the private controller namespace.

serve.py SYSTEMS SECONDS

It gives each expected job one administrator's key of this throwaway cluster, sealed to the public
half that the person who started the job put into inbox/, and it revokes keys when asked. The key
ends by itself after 45 minutes, earlier when the job has used it, and every key ends with this program.
"""
import base64
from contextlib import closing
import hashlib
import hmac
import http.server
import json
from pathlib import Path
import secrets
import ssl
import subprocess as sp
import sys
import threading
import time

sys.path.insert(0, str(Path.cwd() / "bin"))
from fixture import Local, api, controller

SYSTEMS, SECONDS = sys.argv[1].split(","), int(sys.argv[2])
JOBS, DONE = {}, set()


def delete(token):
    with closing(Local("localhost", timeout=20)) as c:
        c.request("DELETE", "/v3/tokens/" + token, headers={"X-NCA-API-Version": "3"})
        return c.getresponse().status


def listeners():
    """The TCP ports that the controller's namespace offers beyond loopback."""
    ports = set()
    for table in ("tcp", "tcp6"):
        for row in Path("/proc/net", table).read_text().splitlines()[1:]:
            address, port = row.split()[1].split(":")
            if row.split()[3] == "0A" and address not in ("0100007F", "0" * 24 + "01000000"):
                ports.add(int(port, 16))
    return sorted(ports)


def seal(system, certificate):
    token = api("tokens", {"scope": "admin", "expires_in": 45 * 60_000})
    api("tokens/" + token["id"] + ":confirm", {})
    word = secrets.token_urlsafe(24)
    p = sp.run(["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER", "-recip", certificate,
                "-keyopt", "rsa_padding_mode:oaep"], capture_output=True,
               input=json.dumps(dict(key=token["value"], word=word)).encode())
    if p.returncode:
        delete(token["id"])
        raise RuntimeError("sealing failed")
    JOBS[system] = dict(sealed=p.stdout, word=word, id=token["id"])
    print("sealed one key for", system, hashlib.sha256(certificate.read_bytes()).hexdigest(), flush=True)


class Side(http.server.BaseHTTPRequestHandler):
    timeout = 20

    def answer(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        name = self.path.strip("/")
        if name == "clock":
            return self.answer(200, json.dumps(dict(now=time.time())).encode())
        if name == "listeners":
            return self.answer(200, json.dumps(dict(ports=listeners(), api=7400)).encode())
        if name == "image":
            return self.answer(200, (Path("repository").read_text().strip() + ":default").encode())
        job = JOBS.get(name.removesuffix(".cms"))
        return self.answer(200, job["sealed"]) if job else self.answer(404)

    def do_POST(self):
        system, _, verb = self.path.strip("/").partition("/")
        job = JOBS.get(system)
        size = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(size)) if 0 < size < 4096 else {}
        if not job or not hmac.compare_digest(str(body.get("word", "")).encode(), job["word"].encode()):
            return self.answer(403)
        if verb == "done":
            DONE.add(system)
            return self.answer(200)
        if verb not in ("revoke", "revoke-owner"):
            return self.answer(404)
        status = delete(job["id"] if verb == "revoke-owner" else str(body["id"]))
        print(system, verb, status, flush=True)
        return self.answer(200 if status in (200, 204) else 502)

    def log_message(self, *_):
        pass


def main():
    end = time.monotonic() + SECONDS
    alone = None  # until when the first system has the cluster to itself
    with controller() as key:
        meta = key.split(".")[1]
        ca = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]
        der = ssl.PEM_cert_to_DER_cert(ca) if "BEGIN" in ca else base64.b64decode(ca)
        server = http.server.ThreadingHTTPServer(("10.90.23.1", 8080), Side)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        Path("ready.tmp").write_text(json.dumps(dict(ca=hashlib.sha256(der).hexdigest())))
        Path("ready.tmp").rename("ready.json")
        print("serving", ",".join(SYSTEMS), flush=True)
        try:
            while not DONE.issuperset(SYSTEMS) and time.monotonic() < end:
                for system in SYSTEMS:
                    if system != SYSTEMS[0] and SYSTEMS[0] not in DONE and (not alone or time.monotonic() < alone):
                        continue
                    given = Path("inbox") / (system + ".pem")
                    if system not in JOBS and given.exists():
                        seal(system, given)
                        alone = alone or time.monotonic() + 720
                time.sleep(1)
        finally:
            ids = [t["id"] for t in api("tokens?page_size=200")["items"]]
            print("done", sorted(DONE), "keys revoked at the end", [delete(i) for i in ids].count(200),
                  "of", len(ids), flush=True)
            left = [b["name"] for b in api("sandboxes")["items"]]
            print("sandboxes left", left, flush=True)
    sys.exit(not DONE.issuperset(SYSTEMS))


if __name__ == "__main__":
    main()
