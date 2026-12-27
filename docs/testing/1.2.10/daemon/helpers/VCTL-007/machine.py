"""Inside an isolated test machine. Only the parent simulator sees the private pipe."""
import json
import http.client
import os
import socket
import sqlite3
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace


def metadata(instance, zone):
    facts = {"instance-id": instance, "availability-zone": zone, "instance-type": "m7i.large"}

    class Local(BaseHTTPRequestHandler):
        def answer(self, data):
            self.send_response(200 if data else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data.encode())

        def do_PUT(self):
            self.answer("simulation" if self.path == "/latest/api/token" else "")

        def do_GET(self):
            self.answer(facts.get(self.path.split("/")[-1], ""))

        def log_message(self, *_):
            pass

    HTTPServer(("127.0.0.1", 8999), Local).serve_forever()


def population(insert):
    with sqlite3.connect("/var/lib/nca/state.db", timeout=10) as db:
        if insert:
            assert db.execute("SELECT COUNT(*) FROM machine").fetchone()[0] == 1
            base = json.loads(db.execute("SELECT info FROM machine").fetchone()[0])
            for i in range(500):
                mid = f"{i+2:016x}"
                ip = f"10.253.{i//250}.{1+i%250}"
                base.update(hostname="worker-" + mid, ingress=False, labels={},
                            addresses=[ip], advertise=ip + ":7400")
                base["facts"].update(instance_id=f"i-{i+1000:017x}", zone="us-east-1a")
                block = f"100.{70+i//256}.{i%256}.0/24"
                db.execute("""INSERT INTO machine(id,install_id,info,state,reachable,joined,block,changed_at)
                              VALUES(?,?,?,'active',1,1,?,1)""",
                           (mid, str(uuid.uuid4()), json.dumps(base), block))
                db.execute("INSERT INTO machine_identity(machine,recipient_key,control_plane) VALUES(?,?,0)",
                           (mid, os.urandom(32).hex()))
        print(json.dumps(db.execute("""SELECT count(*),sum(control_plane),
            (SELECT count(*) FROM machine_automatic), (SELECT count(*) FROM machine_placement)
            FROM machine JOIN machine_identity ON machine=id WHERE joined""").fetchone()))


def probe():
    request = json.load(sys.stdin)
    headers = {"Content-Type": "application/json", "X-NCA-API-Version": "3",
               "Idempotency-Key": uuid.uuid4().hex}
    if "bearer" in request:
        headers["Authorization"] = "Bearer " + request["bearer"]
    connection = http.client.HTTPConnection("localhost", timeout=10)
    connection.sock = socket.socket(socket.AF_UNIX)
    connection.sock.settimeout(10)
    connection.sock.connect("/run/nca/nca.sock")
    now = time.time_ns() // 1_000_000
    connection.request("POST", "/v3/machines:" + request["op"], json.dumps(request["body"]), headers)
    response = connection.getresponse()
    body = json.loads(response.read())
    result = dict(status=response.status, code=body.get("error", {}).get("code"),
                  placements=len(body.get("placements", [])), now=now)
    if "scope" in body:
        result.update(scope=body["scope"], uses=body["uses_left"], issued=bool(body.get("value")))
    print(json.dumps(result))


def node():
    # The bundle normally uses boto3. Route its secret store to a private, in-memory channel.
    request = json.load(sys.stdin)
    p = request["parameters"]
    namespace = {"__name__": "node"}
    exec(compile(request["source"], "node.py", "exec"), namespace)
    reply = {}

    def put(**kw):
        assert kw["SecretId"] == p["admin" if p["op"] == "setup" else "secret"]
        if p["op"] == "claim":
            assert kw["ClientRequestToken"] == p["reservation"]
        reply["private"] = kw["SecretString"]

    def get(SecretId):
        assert SecretId == p["secret"] and p["op"] == "join"
        reply["read"] = True
        return {"SecretString": request["private"]}

    def deploy(*args, stdin="", **kw):
        assert args[0] == "deploy"
        reply["batch"] = json.loads(stdin)

    namespace["secrets"] = lambda _: SimpleNamespace(put_secret_value=put, get_secret_value=get)
    if p["op"] == "scale":
        original = namespace["nca"]
        namespace["nca"] = lambda *a, **k: (
            deploy(*a, **k) if a[0] == "deploy" else original(*a, **k))
    reply["result"] = namespace["dispatch"](p)
    print(json.dumps(reply))


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "metadata":
        metadata(*sys.argv[2:])
    elif sys.argv[1] == "node":
        node()
    elif sys.argv[1] == "probe":
        probe()
    else:
        population(sys.argv[1] == "insert")
