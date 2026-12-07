#!/usr/bin/env python3
"""Direct registry, log, cron and daemon-webhook follow-up observations."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
from threading import Thread
import time

from concurrency_live import emit
from followup_core import signature, wait
from followup_state import current, mounted, path
from followup_workloads import expect, main


def registry(f, app):
    settings = Path.home() / "nca-review-dec07/followup/core/private-registry"
    endpoint = "172.31.229.30:5000"
    password = (settings / "password").read_text().strip()
    image = (settings / "image").read_text().strip()
    trust = settings / "root.crt"
    for node in f.voters:
        name = f"{f.prefix}-m{node}:/usr/local/share/ca-certificates/nca-followup-private.crt"
        subprocess.run(["docker", "cp", str(trust), name], check=True, timeout=12, capture_output=True)
        f.cli(node, "update-ca-certificates")
    secret = f"/v1/secrets/{app}"
    route = f"/v1/registries/{app}"
    tag = f"{endpoint}/fixture:v1"
    try:
        f.api("PUT", secret, {"value": password})
        f.api("POST", "/v1/registries", {"name": app, "url": f"https://{endpoint}",
                                         "auth": {"username": "fixture", "password": {"secret": app}}})
        revision = f.status(f.leader)["revision"]
        accepted = f.request(f.leader, "POST", route + ":test")
        expect(accepted.status == 200 and revision == f.status(f.leader)["revision"],
               {"reply": signature(accepted), "error": accepted.body.get("error")})
        emit(id="COR-061", stage="ordinary_registry_login", reply=signature(accepted), no_revision_change=True)
        resolved = f.request(f.leader, "POST", "/v1/images:resolve", {"image": tag})
        emit(id="COR-060", stage="private_registry_resolution", reply=signature(resolved), expected_digest=image.rsplit("@", 1)[-1],
             resolution=resolved.body, unchanged_revision=revision)
        f.apply(app, [f.sleeping_pod(3, image=tag, placement={"strategy": "spread", "distinct_machines": True})])
        rows = f.ready(path(app), 3, 60)
        emit(id="COR-061", stage="private_image_ready", rows=rows)
        f.api("PUT", secret, {"value": "fixture-wrong-password"})
        refused = f.request(f.leader, "POST", route + ":test")
        expect(refused.status >= 400, signature(refused))
        return {"ready": rows, "accepted_login": signature(accepted), "refused_login": signature(refused)}
    finally:
        f.request(f.leader, "DELETE", route)
        f.request(f.leader, "DELETE", secret)


def through_logs(f, app):
    candidates = [row for row in f.members if row["voter"] and row["id"] != f.status(f.leader)["leader"]]
    target = candidates[-1]
    node = f.endpoint_for(target["id"])
    outsiders = [candidate for candidate in f.voters if candidate != node]
    port = path(app)
    command = ["sh", "-ec", "trap 'exit 0' TERM; i=0; while [ \"$i\" -lt 600 ]; do "
               "i=$((i+1)); if [ $((i%2)) -eq 0 ]; then printf 'fixture-%03d %s\\n' \"$i\" \"$(date +%s)\" >&2; "
               "else printf 'fixture-%03d %s\\n' \"$i\" \"$(date +%s)\"; fi; sleep 0.1; done; "
               "head -c 16384 /dev/zero | tr '\\000' 'm'; printf '\\n'; while :; do sleep 0.3; done"]
    f.cli(f.leader, "nca", "machine", "label", target["id"], f"log-fixture={f.tag}")
    try:
        pod = f.sleeping_pod(command=command, placement={"selector": {"labels": {"log-fixture": f.tag}}})
        f.apply(app, [pod])
        ready = f.ready(port, 1, seconds=38)
        assert ready[0]["machine_id"] == target["id"]
        requests = ["docker", "exec", f"{f.prefix}-m{outsiders[0]}", "timeout", "85",
                    "nca", "pod", "logs", f"{app}/web/0", "--follow"]
        proc = subprocess.Popen(requests, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        lines = []

        def listen():
            for line in proc.stdout:
                lines.append((time.time(), line.rstrip("\n")))

        worker = Thread(target=listen, daemon=True)
        worker.start()
        try:
            wait(lambda: list(lines), lambda collected: any(len(line) == 16384 for _, line in collected), 78)
            engine = current(f, app)
            docker_lines = f.process(node, "docker", "logs", engine["container"], timeout=14)
            direct_engine_count = len([line for line in (docker_lines.stdout + docker_lines.stderr).splitlines()
                                       if line.startswith("fixture-")])
            finite = [f.cli(peer, "nca", "pod", "logs", f"{app}/web/0") for peer in outsiders]
            wanted = [f"fixture-{number:03d}" for number in range(1, 601)]
            assert direct_engine_count == 600
            sample = list(lines)
            pattern = [line.split()[0] for _, line in sample if line.startswith("fixture-")]
            files = [[line.split()[0] for line in data.splitlines() if line.startswith("fixture-")] for data in finite]
            missing = set(wanted) - set(pattern)
            lag = max(when - int(line.split()[1]) for when, line in sample if line.startswith("fixture-"))
            completed = (pattern == wanted and all(file == wanted for file in files) and lag < 5
                         and all(any(len(line) == 16384 for line in data.splitlines()) for data in finite))
            emit(id="COR-062", stage="streams_captured", sample_count=len(pattern), direct_engine_count=direct_engine_count,
                 missing=sorted(missing), finite_counts=list(map(len, files)), ordered=completed, last_line_sha256=
                 hashlib.sha256(next(line for _, line in sample if len(line) == 16384).encode()).hexdigest(), max_follow_lag_s=lag)
            expect(completed, {"expected": len(wanted), "observed": len(pattern), "order": pattern[:8], "lag": lag})
            began = time.monotonic()
            f.api("POST", port + ":scale", {"replicas": 0})
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError("streams ordered; scaling to zero did not close the stream within ten seconds") from error
            expect(proc.returncode == 0, {"follow_close_code": proc.returncode})
            return {"lines": len(pattern), "duration_s": time.monotonic() - began,
                    "finite_endpoint_nodes": outsiders, "host_node": node, "clean_close": True}
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)
    finally:
        f.cli(f.leader, "nca", "machine", "label", target["id"], "log-fixture-")


def previous_logs(f, app):
    volume, pod = mounted(f)
    write = ["sh", "-ec", "if [ ! -e /fixture-data/crashed ]; then touch /fixture-data/crashed; "
             "awk 'BEGIN {for (i=1;i<=28000;i++) printf \"old-%06d MMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMM\\n\",i}'; "
             "echo old-final-marker; exit 1; fi; echo new-current-marker; exec sleep 900"]
    f.apply(app, [{**pod, "command": write}], volumes=[volume])
    f.ready(path(app), 1, seconds=70)
    old = current(f, app)
    observer = next(node for node in f.voters if node != old["node"])
    result = wait(lambda: f.cli(observer, "nca", "pod", "logs", f"{app}/web/0"),
                  lambda stream: "new-current-marker" in stream, 25)
    lines = result.splitlines()
    old_lines = [line for line in lines if line.startswith("old-") and line[4:10].isdigit()]
    indexes = [int(line[4:10]) for line in old_lines]
    size = len("\n".join(old_lines).encode())
    tail = {"old_numbered_lines": len(old_lines), "old_tail_bytes": size, "old_final_marker": "old-final-marker" in lines,
            "new_current_marker": "new-current-marker" in lines, "sha256": hashlib.sha256(result.encode()).hexdigest()}
    emit(id="COR-063", stage="cross_machine_restart_log", **tail)
    expect(indexes and indexes == list(range(indexes[0], 28001)) and "old-final-marker" in lines and
           lines.index("old-final-marker") < lines.index("new-current-marker") and size >= (1 << 20) - 128, tail)
    return tail


def cron_paused(f, app):
    f.apply(app, jobs=[{"name": "job", "image": f.image, "command": ["sh", "-c", "sleep 0.2"]}],
            crons=[{"name": "clock", "job": "job", "schedule": "0/2 * * * * *"}])
    endpoint = path(app, "crons", "clock")

    def history():
        return f.api("GET", endpoint + "/history")["items"]

    before = wait(history, lambda rows: len(rows) >= 2, 24)
    f.api("POST", endpoint + ":pause")
    paused = int(time.time() * 1000)
    paused_history = history()
    time.sleep(8)
    verified = history()
    expect(paused_history == verified, {"initial": paused_history, "latest": verified})
    f.api("POST", endpoint + ":resume")
    resumed = int(time.time() * 1000)
    after = wait(history, lambda rows: len(rows) > len(verified), 24)
    known = {row["scheduled_at"] for row in before}
    new = [row for row in after if row["scheduled_at"] not in known and row["scheduled_at"] > paused]
    expect(new and all(row["scheduled_at"] >= resumed - 250 for row in new), {"new": new, "resumed": resumed})
    return {"paused_at": paused, "resumed_at": resumed, "paused_count": len(verified), "new": new}


class WebhookCapture(BaseHTTPRequestHandler):
    records = None

    def do_POST(self):
        payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        for event in json.loads(payload):
            self.records.append({"path": self.path, "type": event.get("type"), "seq": event.get("seq"),
                                 "received": time.time()})
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


def daemon_webhook(f, name):
    records = []
    handler = type("FixtureReceiver", (WebhookCapture,), {"records": records})
    server = ThreadingHTTPServer(("172.31.229.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    node, other = [n for n in f.voters if n != f.leader]
    url = f"http://172.31.229.1:{server.server_port}/{name}"
    def local(node, method, end, body=None):
        command = ["curl", "--silent", "--show-error", "--fail", "--unix-socket", "/run/nca/nca.sock",
                   "-X", method, "http://localhost/v1/local/webhooks" + end]
        if body:
            command.extend(["-H", "Content-Type: application/json", "--data-binary", json.dumps(body)])
        return json.loads(f.cli(node, *command))
    try:
        local(node, "POST", "", {"name": name, "url": url, "scope": "daemon", "events": [
            "daemon.stopping", "daemon.started", "daemon.ready"]})
        visible = local(node, "GET", "")["items"]
        invisible = local(other, "GET", "")["items"]
        expect(any(row.get("name", row.get("spec", {}).get("name")) == name for row in visible) and
               not any(row.get("name", row.get("spec", {}).get("name")) == name for row in invisible),
               {"owner": visible, "other": invisible})
        for machine in (node, other):
            f.cli(machine, "nca", "stop")
            f.cli(machine, "nca", "start")
        wait(lambda: list(records), lambda rows: len(rows) >= 3, 35)
        time.sleep(2)
        expect([row["type"] for row in records] == ["daemon.stopping", "daemon.started", "daemon.ready"], records)
        return {"owner": node, "other_restarted": other, "records": records}
    finally:
        try:
            local(node, "DELETE", "/" + name)
        finally:
            server.shutdown()
            server.server_close()


CASES = {"COR-061": registry, "COR-062": through_logs, "COR-063": previous_logs, "COR-102": cron_paused,
         "COR-113": daemon_webhook}


if __name__ == "__main__":
    main(CASES)
