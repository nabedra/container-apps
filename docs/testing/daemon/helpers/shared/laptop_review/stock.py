"""Recorded CLI, HTTPS and runtime probes for a disposable enrolled NCA fleet.

Set NCA_LAPTOP_PREFIX, NCA_LAPTOP_SUBNET and NCA_LAPTOP_PRIVATE to override the
isolated fixture. Start and install the daemon on three fresh machine containers
before running edge. Keep NCA_LAPTOP_PRIVATE outside the checkout.
"""

import http.client
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time


class Prerequisite(RuntimeError):
    pass


class Contradiction(RuntimeError):
    pass


PREFIX = os.environ.get("NCA_LAPTOP_PREFIX", "nca-dec07-breadth")
SUBNET = os.environ.get("NCA_LAPTOP_SUBNET", "172.31.228")
PRIVATE = Path(os.environ["NCA_LAPTOP_PRIVATE"])
STATE = PRIVATE / "access.json"
SOCKET = "/run/nca/nca.sock"
DRIVER_START = time.monotonic()


def emit(**record):
    print(json.dumps(record, sort_keys=True), flush=True)


def machine(number):
    return f"{PREFIX}-m{number}"


def ip(number):
    return f"{SUBNET}.{10 + number}"


def command(*args, input=None, timeout=10):
    started = time.monotonic()
    proc = subprocess.run(args, input=input, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr, round(time.monotonic() - started, 4)


def mx(number, *args, **kwargs):
    return command("docker", "exec", "-i", machine(number), *args, **kwargs)


def require_ok(result, description):
    code, stdout, stderr, elapsed = result
    if code:
        raise Prerequisite(f"{description}: rc={code} error={stderr.decode(errors='replace')[:350]}")
    return stdout, elapsed


def nca(number, *args, input=None, timeout=10, raw=False, successful=True):
    result = mx(number, "nca", "--json", *args, input=input, timeout=timeout)
    if not successful:
        return result
    stdout, elapsed = require_ok(result, f"m{number} nca {' '.join(args)}")
    if raw:
        return stdout, elapsed
    return json.loads(stdout) if stdout.strip() else None, elapsed


def put_file(number, path, data):
    require_ok(mx(number, "sh", "-c", 'cat > "$1"', "sh", path, input=data), path)


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def save_access(credentials):
    fd = os.open(STATE, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(credentials, stream)


def access():
    return json.loads(STATE.read_text())


def export_ca(number=1, name="ca.pem"):
    pem, _ = require_ok(
        mx(number, "sqlite3", "-readonly", "/var/lib/nca/local.db",
           "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'"),
        "cluster CA",
    )
    if b"BEGIN CERTIFICATE" not in pem:
        raise Prerequisite("cluster CA unavailable")
    (PRIVATE / name).write_bytes(pem)
    return str(PRIVATE / name)


def request(method, path, value=None, number=1, headers=None, token=None, timeout=8):
    credentials = access()
    tls = ssl.create_default_context(cafile=credentials["ca"])
    connection = http.client.HTTPSConnection(ip(number), 7400, timeout=timeout, context=tls)
    all_headers = {"Authorization": f"Bearer {credentials['admin'] if token is None else token}"}
    if value is not None:
        all_headers["Content-Type"] = "application/json"
    all_headers.update(headers or {})
    started = time.monotonic()
    try:
        connection.request(method, path, None if value is None else encode(value), all_headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, json.loads(payload) if payload else None, dict(response.getheaders()), round(time.monotonic() - started, 4)
    finally:
        connection.close()


def http_ok(method, path, *args, **kwargs):
    status, payload, headers, elapsed = request(method, path, *args, **kwargs)
    if not 200 <= status < 300:
        raise Prerequisite(f"{method} {path}: HTTP {status} {payload}")
    return payload, headers, elapsed


def items(value):
    return value["items"] if isinstance(value, dict) else value


def machine_rows():
    return items(nca(1, "machines", "list")[0])


def find_machine(number):
    return next(row for row in machine_rows() if ip(number) in json.dumps(row))


def wait(seconds, description, predicate):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except (Prerequisite, OSError, StopIteration) as error:
            last = str(error)
        time.sleep(0.5)
    raise Prerequisite(f"{description} timed out after {seconds}s; last error={last}")


def apply(number, blueprint, name="probe"):
    path = f"/tmp/{name}.json"
    put_file(number, path, encode(blueprint))
    return nca(number, "blueprint", "apply", path)


def pod(name, replicas=1, **fields):
    return {
        "name": name, "image": "busybox:stable", "replicas": replicas,
        "command": ["sleep", "1800"],
        "resources": {"cpu": 0.02, "memory": "24Mi"}, **fields,
    }


def pod_state(app, name, number=1):
    return nca(number, "pod", "get", f"{app}/{name}")[0]


def ready(app, name, count, seconds=120):
    last = []

    def pred():
        nonlocal last
        last = pod_state(app, name)["instances"]
        return last if sum(str(item.get("status", "")).lower() == "ready" for item in last) == count else None

    try:
        return wait(seconds, f"{app}/{name} Ready={count}", pred)
    except Prerequisite as error:
        raise Prerequisite(f"{error}; last instances={last}") from error


def containers(*numbers):
    out = {}
    for number in numbers:
        lines, _ = require_ok(
            mx(number, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
               "--format", '{{.Label "nca.alloc"}} {{.ID}} {{.Image}}'),
            f"m{number} workload snapshot",
        )
        out[number] = sorted(lines.decode().splitlines())
    return out


def probe(ident, seconds, operation):
    started = time.monotonic()
    try:
        status, observations, outstanding = operation()
    except Contradiction as error:
        status, observations, outstanding = "FAIL", [str(error)], "Repair and rerun the criterion, including any remaining witness."
    except (Prerequisite, subprocess.TimeoutExpired, OSError, KeyError) as error:
        status, observations, outstanding = "UNVERIFIED", [str(error)], "Fixture did not reach the remaining assertions."
    emit(id=ident, verdict=status, observations=observations, outstanding=outstanding,
         elapsed_s=round(time.monotonic() - started, 3), monitored_cap_s=seconds)


def require(condition, description):
    if not condition:
        raise Contradiction(description)


def initial_state():
    # Allow recovery with the previously saved credentials after interrupting a later case.
    if not STATE.exists():
        output, seconds = nca(1, "init", "--name", "dec07-breadth",
                              "--advertise", f"{ip(1)}:7400",
                              "--pod-cidr", "100.64.0.0/24", "--machine-prefix", "29")
        save_access({"admin": output["admin_token"], "ca": export_ca()})
        emit(setup="initialized m1 only", init_s=seconds, pod_cidr="100.64.0.0/24", machine_prefix=29)
    status, _ = nca(1, "cluster", "status")
    voters = status.get("voters") or []
    if len(voters) != 1:
        raise Prerequisite(f"one-voter precondition missing: {voters}")
    return voters[0]


def edge_015():
    plan, _, plan_s = http_ok("POST", "/v1/blueprint/plan", {})
    applied, apply_s = apply(1, {}, "empty")
    return "UNVERIFIED", [{"empty_plan": plan, "empty_apply": applied, "latency_s": [plan_s, apply_s]}], "Three-voter populated and prune-equivalence cases and matched altered build."


def edge_017():
    before, _, _ = http_ok("GET", "/v1/blueprint/history")
    code, stdout, stderr, elapsed = nca(1, "blueprint", "rollback", "999", successful=False)
    after, _, _ = http_ok("GET", "/v1/blueprint/history")
    require(code != 0 and not stdout and b"not_found" in stderr, f"CLI rollback 999 result {(code, stdout, stderr)}")
    require(before == after, "Invalid revision mutated blueprint history")
    return "UNVERIFIED", [{"missing_revision_cli_exit": code, "elapsed_s": elapsed, "unchanged_history": True}], "Three-voter history corpus, runtime event checks and altered-build control."


def single_pods():
    ctl = {
        "apps": [{
            "name": "edgeone",
            "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "16Mi"}],
            "pods": [
                pod("backend", image="nginx:stable-alpine", command=[], ports=[80],
                    readiness={"type": "http", "path": "/", "port": 80, "interval": "1s"}),
                pod("depend", depends_on=["backend"], mounts=[{"volume": "data", "path": "/probe"}]),
            ],
            "routes": [{"name": "one", "domain": "breadth.test", "target": "backend:80", "https": False}],
            "jobs": [{"name": "one", "image": "busybox:stable", "command": ["true"]}],
            "crons": [{"name": "one", "schedule": "* * * * *", "job": "one"}],
        }],
    }
    result, elapsed = apply(1, ctl, "edgeone")
    require(elapsed <= 2, f"single voter blueprint apply took {elapsed}s; 2s limit")
    ready("edgeone", "backend", 1, seconds=115)
    ready("edgeone", "depend", 1, seconds=115)
    return result, elapsed


def edge_001():
    result, elapsed = single_pods()
    scale, scale_s = nca(1, "pod", "scale", "edgeone/backend", "--replicas", "2")
    require(scale_s <= 2, f"single voter scale took {scale_s}s; 2s limit")
    ready("edgeone", "backend", 2)
    _, secret_s = nca(1, "secret", "set", "edgeone-key", input=b"disposable-fixture-value")
    require(secret_s <= 2, f"single voter secret write took {secret_s}s; 2s limit")
    _, backup_s = nca(1, "cluster", "backup", "/tmp/breadth-edgeone-backup.tar")
    require(backup_s <= 2, f"single voter backup took {backup_s}s; 2s limit")
    voters = nca(1, "cluster", "status")[0]["voters"]
    require(len(voters) == 1, f"voters changed: {voters}")
    return "UNVERIFIED", [{"apply": result, "scale": scale, "latency_s": [elapsed, scale_s, secret_s, backup_s],
                           "ready": containers(1), "voters": voters}], "Measured rollout surge, job terminal result, cron and signed webhook delivery, ingress route response and matched altered build."


def edge_005():
    id = find_machine(1)["id"]
    before_status = nca(1, "machines", "get", str(id))[0]
    before_runtime = containers(1)
    if not before_runtime[1]:
        raise Prerequisite("need a running workload before refusal")
    before_events, _, _ = http_ok("GET", "/v1/events?types=machine.left")
    replies = []
    for force in (False, True):
        cli = nca(1, "machine", "leave", str(id), *(["--force"] if force else []), successful=False)
        status, body, _, elapsed = request("POST", f"/v1/machines/{id}:leave", {"force": force})
        require(cli[0] != 0 and b"conflict" in cli[2], f"CLI leave force={force}: exit={cli[0]} error={cli[2]}")
        require(status == 409, f"HTTPS leave force={force}: {status} {body}")
        replies.append({"force": force, "cli_exit": cli[0], "http": status, "latency_s": [cli[-1], elapsed]})
    require(nca(1, "machines", "get", str(id))[0] == before_status, "machine changed after rejected leave")
    require(containers(1) == before_runtime, "runtime identity changed after rejected leave")
    require(http_ok("GET", "/v1/events?types=machine.left")[0] == before_events, "unexpected machine.left event")
    _, _, write_s = http_ok("PUT", "/v1/blueprint", {})
    return "UNVERIFIED", [*replies, {"runtime_unchanged": True, "subsequent_write_s": write_s}], "Twenty seeded single-voter cases and altered-build control."


def edge_025():
    before = len(items(nca(1, "token", "list")[0]))
    result = nca(1, "token", "create", "--scope", "join", "--max-uses", "0", successful=False)
    expected = len(items(nca(1, "token", "list")[0]))
    require(result[0] != 0 and before == expected, f"zero-use token exit {result[0]}, rows before={before} after={expected}")
    return "UNVERIFIED", [{"one_machine_cli_exit": result[0], "unchanged_token_count": expected, "elapsed_s": result[-1]}], "Combine with 3-voter invalid input corpus and matched altered build."


def join_token(uses):
    return nca(1, "token", "create", "--scope", "join", "--ttl", "30m", "--max-uses", str(uses))[0]["token"]


def join(number, token, *additional):
    answer, elapsed = nca(number, "join", "--peer", f"{ip(1)}:7400", "--token-stdin",
                          "--advertise", f"{ip(number)}:7400", *additional, input=token.encode())
    emit(setup=f"joined machine {number}", elapsed_s=elapsed)
    wait(85, f"machine {number} joined and reachable", lambda: find_machine(number)["reachable"])
    return answer


def edge_002():
    if len(machine_rows()) != 2:
        raise Prerequisite("exactly two enrolled machines required")
    status = nca(1, "cluster", "status")[0]
    if len(status["voters"]) != 1:
        raise Prerequisite(f"two-machine topology elected {len(status['voters'])} voters")
    ctl = {"apps": [{"name": "edgetwo", "pods": [
        pod("unique", 2, placement={"distinct_machines": True, "strategy": "spread"}),
        pod("spread", 4, placement={"strategy": "spread"}),
    ], "jobs": [{"name": "tiny", "image": "busybox:stable", "command": ["true"]}]}]}
    _, elapsed = apply(2, ctl, "edgetwo")
    ready("edgetwo", "unique", 2)
    ready("edgetwo", "spread", 4)
    snapshot = containers(1, 2)
    for number, rows in snapshot.items():
        require(sum(row.startswith("edgetwo/unique/") for row in rows) == 1, f"m{number} distinct distribution: {snapshot}")
        require(sum(row.startswith("edgetwo/spread/") for row in rows) == 2, f"m{number} spread distribution: {snapshot}")
    _, scale_s = nca(2, "pod", "scale", "edgetwo/spread", "--replicas", "3")
    immediate = [pod_state("edgetwo", "spread", number)["pod"] for number in (2, 1)]
    require(immediate[0] == immediate[1], f"immediate follower/voter spec mismatch: {immediate}")
    _, secret_s = nca(2, "secret", "set", "edgetwo-key", input=b"disposable-fixture-value")
    _, _, job_s = http_ok("POST", "/v1/apps/edgetwo/jobs/tiny:run", {}, number=2)
    return "UNVERIFIED", [{"runtime_distribution": snapshot, "latency_s": [elapsed, scale_s, secret_s, job_s],
                           "immediate_pod_spec_agreed": True}], "Untested negative voter-only scheduler and immediate secret/job rereads."


def phase_edge():
    initial_state()
    probe("EDGE-015", 30, edge_015)
    probe("EDGE-017", 30, edge_017)
    probe("EDGE-001", 390, edge_001)
    probe("EDGE-005", 75, edge_005)
    probe("EDGE-025", 40, edge_025)
    token = join_token(2)
    join(2, token, "--ingress")
    probe("EDGE-002", 330, edge_002)
    join(3, token)
    wait(90, "three voters", lambda: len(nca(1, "cluster", "status")[0]["voters"]) == 3)
    emit(setup="three voters ready", machines=sorted(row["id"] for row in machine_rows()))


def valid_blueprint():
    return {"apps": [
        {"name": name, "pods": [pod("front", 0), pod("backend", 0)]}
        for name in ("edgewire", "edgecontrol", "edgeanother")
    ]}


def validation_case(ident, blueprint, required, only_plan):
    want = encode(blueprint)
    path = "/tmp/edgewire.json"
    put_file(1, path, want)
    response = {}
    endpoints = [("POST", "/v1/blueprint/plan")]
    if not only_plan:
        endpoints.append(("PUT", "/v1/blueprint"))
    for method, route in endpoints:
        status, body, _, elapsed = request(method, route, blueprint)
        response[f"{method} {route}"] = {
            "status": status, "unexpected_effects": body.get("revision") if isinstance(body, dict) and status < 300 else None,
            "error": body.get("error", body) if isinstance(body, dict) and status >= 400 else None,
            "elapsed_s": elapsed,
        }
    for action in (("plan",) if only_plan else ("plan", "apply")):
        code, stdout, stderr, elapsed = nca(1, "blueprint", action, path, successful=False)
        response[f"nca blueprint {action}"] = {
            "exit": code, "error": stderr.decode(errors="replace")[:500] if code else None,
            "elapsed_s": elapsed,
        }
    def rejected(reply):
        error = reply["error"]
        if "status" in reply:
            return reply["status"] == 400 and isinstance(error, dict) and error.get("code") == "invalid" and required in error.get("message", "")
        return reply["exit"] != 0 and "invalid" in str(error) and required in str(error)
    return {
        "input": ident, "required_error_detail": required, "response": response,
        "as_documented": all(rejected(entry) for entry in response.values()),
    }


def edge_010(only_plan):
    measurements = []
    for case in ("nested unknown field", "nonexistent February date", "negative job timeout"):
        malformed = valid_blueprint()
        app = malformed["apps"][0]
        if case == "nested unknown field":
            app["pods"][0]["unexpected_option"] = True
            required = "unexpected_option"
        else:
            app["jobs"] = [{"name": "tiny", "image": "busybox:stable",
                            **({"timeout": "-5s"} if case == "negative job timeout" else {})}]
            if case == "nonexistent February date":
                app["crons"] = [{"name": "impossible", "schedule": "0 0 30 2 *", "job": "tiny"}]
                required = "schedule"
            else:
                required = "timeout"
        measurements.append(validation_case(case, malformed, required, only_plan))
    failures = [item["input"] for item in measurements if not item["as_documented"]]
    return ("FAIL" if failures else "UNVERIFIED"), measurements, (
        f"Required rejection or diagnostic missing for: {', '.join(failures)}. "
        if failures else ""
    ) + "Forty valid/invalid twins, committed snapshot invariance and altered-build control."


def edge_012(only_plan):
    choices = (
        ("missing dependency", {"depends_on": ["ghost"]}, "ghost"),
        ("self cycle", {"depends_on": ["front"]}, "front"),
        ("missing mounted volume", {"mounts": [{"volume": "ghost", "path": "/probe"}]}, "ghost"),
        ("missing placement cell", {"placement": {"cells": ["ghost"]}}, "ghost"),
    )
    measurements = []
    for description, updates, required in choices:
        invalid = valid_blueprint()
        invalid["apps"][0]["pods"][0].update(updates)
        measurements.append(validation_case(description, invalid, required, only_plan))
    loops = valid_blueprint()
    loops["apps"][0]["pods"][0]["depends_on"] = ["backend"]
    loops["apps"][0]["pods"][1]["depends_on"] = ["front"]
    measurements.append(validation_case("two-pod cycle", loops, "backend", only_plan))
    failures = [item["input"] for item in measurements if not item["as_documented"]]
    return ("FAIL" if failures else "UNVERIFIED"), measurements, (
        f"Required rejection or diagnostic missing for: {', '.join(failures)}. "
        if failures else ""
    ) + "Fifteen valid/invalid twins across all reference types, post-request snapshots and altered-build control."


def edge_013(only_plan):
    choices = (
        ("duplicate declared port", {"ports": [80, 80]}, "80"),
        ("requests greater than limits", {"resources": {"requests": {"cpu": 2}, "limits": {"cpu": 1}}}, "requests"),
        ("autoscaler min greater than max", {"autoscaling": {"min_replicas": 4, "max_replicas": 2}}, "replicas"),
    )
    measurements = []
    for description, updates, required in choices:
        invalid = valid_blueprint()
        invalid["apps"][0]["pods"][0].update(updates)
        measurements.append(validation_case(description, invalid, required, only_plan))
    invalid = valid_blueprint()
    invalid["apps"][0]["routes"] = [{"name": "badport", "domain": "edgewire.test", "target": "front:8088", "https": False}]
    measurements.append(validation_case("route to undeclared port", invalid, "8088", only_plan))
    failures = [item["input"] for item in measurements if not item["as_documented"]]
    return ("FAIL" if failures else "UNVERIFIED"), measurements, (
        f"Required rejection or diagnostic missing for: {', '.join(failures)}. "
        if failures else ""
    ) + "Full ten-case corpus, valid neighbours, committed and ingress snapshot invariance, and altered-build control."


def phase_edge_validation():
    only_plan = "plan-only" in sys.argv
    probe("EDGE-010", 90, lambda: edge_010(only_plan))
    probe("EDGE-012", 140, lambda: edge_012(only_plan))
    probe("EDGE-013", 115, lambda: edge_013(only_plan))



def main():
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    phases = {"edge": phase_edge, "edge-validation": phase_edge_validation}
    phases[sys.argv[1]]()
    emit(driver_elapsed_s=round(time.monotonic() - DRIVER_START, 3))


if __name__ == "__main__":
    main()

