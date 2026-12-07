#!/usr/bin/env python3
"""Drive stock autoscaling transitions through an isolated ordinary receiver."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
from threading import Thread
import time

from concurrency_live import emit
from followup_core import signature, wait
from followup_state import path
from followup_workloads import expect, main


class Receiver(BaseHTTPRequestHandler):
    deliveries = None

    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        item = payload[0]["data"]
        previous = sum(row["request"] == item.get("request") for row in self.deliveries)
        self.deliveries.append({"request": item.get("request"), "kind": item.get("kind"), "machine": item.get("machine"),
                               "cell": item.get("cell"), "join_token": item.get("join_token"), "received": time.monotonic()})
        self.send_response(503 if item.get("kind") == "expand" and previous == 0 else 204)
        self.end_headers()

    def log_message(self, *_):
        pass


def configured_server(f):
    deliveries = []
    handler = type("CapabilityFixture", (Receiver,), {"deliveries": deliveries})
    server = ThreadingHTTPServer(("172.31.229.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://172.31.229.1:{server.server_port}"
    f.cli(f.leader, "curl", "--silent", "--fail", "--max-time", "2", endpoint + "/health")
    return server, endpoint, deliveries


def requests(f, name):
    return [row for row in f.api("GET", "/v1/autoscaling/requests?limit=1000")["items"] if row["autoscaling"] == name]


def candidate_join(f, node, token, cell):
    proc = subprocess.run(["docker", "exec", "-i", f"{f.prefix}-m{node}", "nca", "--json", "join",
         "--peer", f"{f.hosts[f.leader - 1]}:7400", "--advertise", f"172.31.229.{node + 10}:7400",
         "--cell", cell, "--token-stdin"], text=True, input=token, capture_output=True, timeout=32)
    return {"exit": proc.returncode, "body": json.loads(proc.stdout or proc.stderr)}


def expand(f, name):
    server, endpoint, arrivals = configured_server(f)
    cell = "fup-capacity-cell"
    autoscaling = f"{name}-policy"
    policy_path = f"/v1/autoscaling/{autoscaling}"
    f.api("PUT", f"/v1/cells/{cell}", {"name": cell})
    result = {}
    try:
        f.api("PUT", policy_path, {"name": autoscaling, "cell": cell, "min_machines": 0, "max_machines": 10,
                                   "idle_timeout": "3s", "on_expand": {"name": "fixture", "url": endpoint + "/expand"}})
        f.api("POST", policy_path + ":pause")
        pod = f.sleeping_pod(1, placement={"cells": [cell]})
        paused_at = time.monotonic()
        f.apply(name, [pod])
        time.sleep(12)
        paused = requests(f, autoscaling)
        paused_events = [message["kind"] for message in arrivals]
        expect(not paused and not paused_events, {"requests": paused, "deliveries": paused_events})
        emit(id="COR-120", stage="paused_ordinary_shortage", paused_seconds=time.monotonic() - paused_at,
             requests_while_paused=len(paused), deliveries_while_paused=len(paused_events),
             instances=f.api("GET", path(name) + "/instances")["items"])
        f.api("POST", policy_path + ":resume")
        resumed_at = time.monotonic()
        first = wait(lambda: requests(f, autoscaling), lambda rows: any(row["state"] == "requested" for row in rows), 45)[0]
        emit(id="COR-120", stage="ordinary_pause_resume", paused_seconds=resumed_at - paused_at,
             requests_while_paused=len(paused), deliveries_while_paused=len(paused_events), request_after_resume=first["id"],
             request_detected_s=time.monotonic() - resumed_at)
        route = f"/v1/autoscaling/requests/{first['id']}"
        other = next(node for node in f.voters if node != f.leader)
        first_ack = f.request(f.leader, "POST", route + ":acknowledge")
        first_ack.require(200)
        acknowledged = f.api("GET", route)
        repeated_ack = f.request(other, "POST", route + ":acknowledge")
        repeated_ack.require(200)
        assert f.api("GET", route) == acknowledged
        failure = f.request(f.leader, "POST", route + ":fail", {"reason": "first isolated fixture reason"})
        failure.require(200)
        failed = f.api("GET", route)
        late = f.request(other, "POST", route + ":acknowledge")
        repeated_fail = f.request(other, "POST", route + ":fail", {"reason": "later isolated fixture reason"})
        same = f.api("GET", route) == failed
        expect(acknowledged["state"] == "acknowledged" and failed["state"] == "failed" and
               failed["reason"] == "first isolated fixture reason" and signature(late) == (409, "conflict")
               and signature(repeated_fail) == (409, "conflict") and same,
               {"acknowledged": acknowledged, "failed": failed, "late": signature(late), "repeat": signature(repeated_fail)})
        emit(id="COR-118", stage="ack_fail_state", acknowledged=acknowledged, failed=failed, after_failure_ack=signature(late))
        emit(id="IDM-013", stage="cross_voter_repeats", repeated_ack=signature(repeated_ack),
             repeated_fail=signature(repeated_fail), original_reason=failed["reason"], state_unchanged=same)
        result["ack_fail"] = True

        f.api("POST", path(name) + ":scale", {"replicas": 2})
        def duplicate_ids():
            values = [item["request"] for item in arrivals if item["request"] != first["id"] and item["join_token"]]
            return {request: values.count(request) for request in set(values)}

        duplicates = wait(duplicate_ids, lambda counts: any(count >= 2 for count in counts.values()), 80)
        chosen = next(request for request, count in duplicates.items() if count >= 2)
        same_request = [part for part in arrivals if part["request"] == chosen]
        received = same_request[0]
        assert received["join_token"] == same_request[1]["join_token"]
        route = f"/v1/autoscaling/requests/{received['request']}"
        f.api("POST", route + ":acknowledge")
        begun = time.monotonic()
        live = candidate_join(f, 8, received["join_token"], cell)
        assert live["exit"] == 0, live
        joined = wait(lambda: f.api("GET", route), lambda row: row["state"] == "fulfilled", 7)
        found = wait(lambda: f.api("GET", path(name) + "/instances")["items"],
                     lambda rows: any(r["status"] == "Ready" for r in rows), 48)
        emit(id="COR-118", stage="provisioner_real_join", request_id=joined["id"], fulfilled_s=time.monotonic() - begun,
             rows=found, duplicate_deliveries=len(same_request))
        result["joined"] = True
        return result
    finally:
        f.request(f.leader, "DELETE", policy_path)
        server.shutdown()
        server.server_close()


def shrink(f, name):
    server, endpoint, arrivals = configured_server(f)
    cell = "fup-capacity-cell"
    path = f"/v1/autoscaling/{name}"
    member = next(row for row in f.machine_list(f.leader) if row["info"].get("cell") == cell and not row["voter"])
    try:
        wait(lambda: f.api("GET", f"/v1/machines/{member['id']}"), lambda row: not row["instances"], 45)
        f.api("PUT", path, {"name": name, "cell": cell, "min_machines": 0, "max_machines": 2,
                            "idle_timeout": "10s", "on_shrink": {"name": "fixture", "url": endpoint + "/shrink"}})
        beg = time.monotonic()
        messages = wait(lambda: list(arrivals), lambda rows: any(row["kind"] == "shrink" for row in rows), 38)
        state = f.api("GET", f"/v1/machines/{member['id']}")
        observed = [msg for msg in messages if msg["kind"] == "shrink"]
        expect(len(observed) == 1 and observed[0]["machine"] == member["id"] and state["state"] == "draining" and
               not state["instances"], {"observed": observed, "machine": state})
        return {"elapsed_until_shrink_s": time.monotonic() - beg, "target": state["id"], "state": state["state"],
                "request": observed[0]["request"], "still_enrolled": True}
    finally:
        f.request(f.leader, "DELETE", path)
        f.request(f.leader, "POST", f"/v1/machines/{member['id']}:uncordon")
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main({"COR-118": expand, "COR-119": shrink})
