"""VRLT-002 Docker quorum drill, with a test-only private TCP endpoint."""
import http.client
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid

from nabedra_container_apps._key import ApiKey

out = Path(sys.argv[1])
prefix = os.environ["LIVE_PREFIX"]
subnet = os.environ["LIVE_SUBNET_PREFIX"]
results = []
ids = {}


def observe(name, value, passed):
    row = {"check": name, "observed": value, "pass": bool(passed)}
    results.append(row)
    (out / "observations.json").write_text(json.dumps(results, indent=2) + "\n")
    print("PASS" if passed else "FAIL", name, json.dumps(value), flush=True)


def ip(m):
    return f"{subnet}.{10+m}"


def machine(m):
    return f"{prefix}-m{m}"


def proc(*args, stdin=None, timeout=180):
    p = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"{args[1]} returned {p.returncode}")
    return p.stdout


def cli(m, *args, stdin=None, timeout=180):
    return json.loads(proc("docker", "exec", "-i", machine(m), "nca", "--context", "local", "--json", *args, stdin=stdin, timeout=timeout))


def wait_for(operation, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            answer = operation()
            if answer:
                return answer
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise RuntimeError("deadline waiting for live observation")


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        # A local test fixture changes the backend when machines are paused. TLS
        # and the client request pass through unchanged to a real controller.
        try:
            with socket.create_connection((ip(self.server.target), 7400), timeout=5) as upstream:
                sockets = [self.request, upstream]
                while True:
                    ready, _, _ = select.select(sockets, [], [], 40)
                    if not ready:
                        break
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (upstream if source is self.request else self.request).sendall(data)
        except OSError:
            return


class Endpoint(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def request(key, endpoint, path, body=None, timeout=40):
    conn = http.client.HTTPSConnection("127.0.0.1", endpoint.server_address[1], context=key.tls_context(), timeout=timeout)
    headers = {"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3", "Accept": "application/json", "Connection": "close"}
    if body is not None:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())})
    try:
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        conn.close()


def status(m):
    return cli(m, "cluster", "status", timeout=30)


def quorum(m, voters):
    view = status(m)
    return view if view["quorum_available"] and set(view["voter_ids"]) == set(voters) else None


def labels(m, target):
    return cli(m, "machine", "get", target, timeout=30)["labels"]


def join(m, peer):
    invite = cli(peer, "machine", "invite", "--role", "controller", "--max-uses", "1", "--expires-in", "5m")["value"]
    cli(m, "join", "--peer", f"{ip(peer)}:7400", "--advertise", f"{ip(m)}:7400", "--token-stdin", stdin=invite + "\n")
    actual = cli(m, "status")["local"]["machine"]
    ids[m] = actual


def write(key, endpoint, target, label, value):
    code, _ = request(key, endpoint, f"/v3/machines/{target}:label", {"labels": {label: value}})
    return code


def main(endpoint):
    setup = cli(1, "setup", "--name", "vrlt002", "--advertise", f"{ip(1)}:7400", "--api-name", "127.0.0.1")
    key = ApiKey.parse(setup["api_key"])
    ids[1] = cli(1, "status")["local"]["machine"]
    join(2, 1)
    join(3, 1)
    voters = set(ids.values())
    view = wait_for(lambda: quorum(1, voters))
    observe("three local voters, quorum", {"voter_count": len(view["voter_ids"]), "quorum": view["quorum_available"]}, len(voters) == 3)
    endpoint.target = 1
    code, drain = request(key, endpoint, f"/v3/machines/{ids[1]}/drain")
    observe("controllers excluded from worker count", {"http_status": code, "worker_count": drain.get("worker_count")}, code == 200 and drain.get("worker_count") == 0)
    stable = endpoint.server_address
    target = ids[1]
    code = write(key, endpoint, target, "first", "committed")
    observe("first private endpoint write", {"http_status": code, "committed": labels(1, target).get("first") == "committed"}, code == 200 and labels(1, target).get("first") == "committed")
    leader = next(m for m in ids if ids[m] == view["leader_id"])
    healthy = [m for m in (1, 2, 3) if m != leader]
    proc("docker", "pause", machine(leader))
    endpoint.target = healthy[0]
    new = wait_for(lambda: quorum(healthy[0], voters) if status(healthy[0])["leader_id"] in [ids[m] for m in healthy] else None)
    code = write(key, endpoint, target, "second", "committed")
    committed = wait_for(lambda: labels(healthy[0], target).get("second") == "committed")
    observe("leader isolated, same endpoint writes via two voters", {"same_endpoint": endpoint.server_address == stable, "leader_changed": new["leader_id"] != ids[leader], "http_status": code, "committed": committed}, endpoint.server_address == stable and code == 200 and committed and new["leader_id"] != ids[leader])
    proc("docker", "unpause", machine(leader))
    restored = wait_for(lambda: labels(leader, target).get("second") == "committed" and labels(leader, target).get("first") == "committed")
    observe("restored voter catches up", restored, restored)
    sole = healthy[0]
    others = [m for m in (1, 2, 3) if m != sole]
    endpoint.target = sole
    for m in others:
        proc("docker", "pause", machine(m))
    lost = wait_for(lambda: not status(sole)["quorum_available"])
    try:
        refused = write(key, endpoint, target, "uncommitted", "forbidden")
    except (OSError, http.client.HTTPException):
        refused = "transport timeout/error"
    for m in others:
        proc("docker", "unpause", machine(m))
    wait_for(lambda: quorum(sole, voters))
    absent = all("uncommitted" not in labels(m, target) for m in (1, 2, 3))
    observe("sole remaining vote cannot commit", {"quorum_lost": lost, "write_status": refused, "absent_after_restore": absent}, lost and absent and (isinstance(refused, str) or refused >= 400))
    before = wait_for(lambda: quorum(sole, voters))
    observe("majority before replacement joins", {"voter_count": len(before["voter_ids"]), "quorum": before["quorum_available"]}, before["quorum_available"])
    join(4, sole)
    caught_up = wait_for(lambda: labels(4, target).get("second") == "committed" and labels(4, target).get("first") == "committed")
    code = write(key, endpoint, target, "join", "committed")
    joined_write = wait_for(lambda: labels(4, target).get("join") == "committed")
    observe("replacement catches up before retirement", {"historical_state": caught_up, "write_status": code, "new_write_on_replacement": joined_write}, caught_up and code == 200 and joined_write)
    retire = next(m for m in (2, 3) if m != sole)
    cli(retire, "machine", "leave", timeout=240)
    expected = voters - {ids[retire]} | {ids[4]}
    after = wait_for(lambda: quorum(sole, expected))
    code = write(key, endpoint, target, "retired", "committed")
    synced = wait_for(lambda: all(labels(m, target).get("retired") == "committed" and labels(m, target).get("first") == "committed" for m in ids if m != retire))
    observe("replacement seats after retirement, write retained", {"quorum": after["quorum_available"], "voter_count": len(after["voter_ids"]), "replacement_voted": ids[4] in after["voter_ids"], "http_status": code, "state_on_all_remaining": synced}, after["quorum_available"] and len(after["voter_ids"]) == 3 and code == 200 and synced)


with Endpoint(("127.0.0.1", 0), Relay) as endpoint:
    endpoint.target = 1
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    try:
        main(endpoint)
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print("FAIL check interrupted", type(exc).__name__, Path(frame.filename).name, frame.lineno, flush=True)
        if type(exc) is RuntimeError:
            print("FAIL operation", str(exc), flush=True)
        observe("all scenarios completed", False, False)
    finally:
        endpoint.shutdown()
sys.exit(0 if results and all(row["pass"] for row in results) else 1)
