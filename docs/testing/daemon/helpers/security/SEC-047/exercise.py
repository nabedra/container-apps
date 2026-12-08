#!/usr/bin/env python3
"""SEC-047 / FT-025 live exercise for the isolated seven-machine fixture.

Each invocation is one subfixture of a single campaign.  All application,
peer-RPC and SWIM traffic comes from ordinary enrolled machines and pods.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

HERE = Path(__file__).parent
OUT = Path(os.environ["SEC047_ARTIFACTS"])
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
SCENARIO = os.environ["SEC047_SCENARIO"]
HOSTS = {f"m{i}": f"{SUBNET}.{10+i}" for i in range(1, 8)}
POD_CODE = (HERE / "stream_pod.py").read_text()
SERVER_CODE = (HERE / "echo_server.py").read_text()
RPC_CODE = (HERE / "stream_rpc.py").read_text()
PROCESSES = []
CAPTURE_ERRORS = {}


def run(*args, data=None, timeout=90, check=True):
    result = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"command failed {args[:4]}: {result.stderr[-1200:]}")
    return result.stdout.strip()


def mx(machine, *args, **kwargs):
    return run("docker", "exec", "-i", f"{PREFIX}-{machine}", *args, **kwargs)


def cli(*args):
    return mx("m1", "nca", "--json", *args)


def now():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def mark(phase, **detail):
    print(json.dumps({"phase": phase, "boottime_ms": now(), "utc_ns": time.time_ns(), **detail}), flush=True)


def wait(fn, name, seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = fn()
            if value:
                return value
        except (RuntimeError, ValueError, KeyError, json.JSONDecodeError):
            pass
        time.sleep(2)
    raise TimeoutError(name)


def wait_until(target_ms, label):
    last_notice = 0
    while now() < target_ms:
        if now() - last_notice >= 30_000:
            mark("waiting", label=label, remaining_ms=max(0, target_ms - now()))
            last_notice = now()
        time.sleep(min(1, max(0, (target_ms - now()) / 1000)))


def items(data):
    value = json.loads(data)
    return value.get("items", value) if isinstance(value, dict) else value


def machine_rows():
    return {row["info"]["hostname"]: row for row in items(cli("machines", "list"))}


def install_debug(machine="m5", rollback=False):
    lines = ["[Service]", 'Environment="NCA_LOG=debug"']
    if rollback:
        lines.append('Environment="LD_PRELOAD=/usr/local/lib/sec047-clock.so"')
    mx(machine, "mkdir", "-p", "/etc/systemd/system/nca.service.d")
    mx(machine, "sh", "-c", "cat >/etc/systemd/system/nca.service.d/sec047.conf", data="\n".join(lines) + "\n")
    mx(machine, "systemctl", "daemon-reload")
    mx(machine, "systemctl", "restart", "nca.service")
    wait(lambda: mx(machine, "systemctl", "is-active", "nca.service") == "active", "receiver service active")


def instances():
    found = {}
    for machine in HOSTS:
        listing = mx(machine, "docker", "ps", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}}')
        for line in listing.splitlines():
            ident, label = line.split()
            if label.startswith(("sec047/", "sec047denied/")):
                name = label.split("/")[1]
                if name in found:
                    raise ValueError(f"duplicate fixture pod {name}")
                found[name] = (machine, ident)
    return found if set(found) == {"source", "server", "server2", "local", "witness", "denied", "localdenied"} else None


def pod_exec(pod, *args, check=True):
    machine, ident = instances()[pod]
    return mx(machine, "docker", "exec", ident, *args, check=check)


def pod_ip(pod):
    machine, ident = instances()[pod]
    result = mx(machine, "docker", "inspect", "--format", '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', ident)
    if not result:
        raise ValueError("fixture pod has no IP")
    return result


def start_process(name, args):
    log = (OUT / f"{name}.jsonl").open("w", encoding="utf-8")
    process = subprocess.Popen(args, stdout=log, stderr=subprocess.PIPE, text=True)
    PROCESSES.append((name, process, log))
    return process


def start_pod_stream(name, pod, target):
    machine, ident = instances()[pod]
    return start_process(name, ["docker", "exec", f"{PREFIX}-{machine}", "docker", "exec", ident,
                                "python3", "-u", "-c", POD_CODE, target, "18081", name, "2400"])


def start_rpc_stream(name, machine, target):
    return start_process(name, ["docker", "exec", f"{PREFIX}-{machine}", "docker", "run", "--rm", "--network", "host",
                                "-v", "/var/lib/nca-sec047:/fixture:ro", "python:3.13.5-slim-bookworm",
                                "python3", "-u", "-c", RPC_CODE, target, "2400"])


def read_lines(name):
    path = OUT / f"{name}.jsonl"
    if not path.exists():
        return []
    text = path.read_text()
    lines = text.splitlines()
    if text and not text.endswith("\n"):
        lines = lines[:-1]  # A still-running producer may be mid-write.
    return [json.loads(line) for line in lines if line.strip()]


def recent(name, predicate, n=2):
    rows = read_lines(name)
    return len(rows) >= n and all(predicate(row) for row in rows[-n:])


def healthy_baseline():
    for name in ("allowed", "allowed2", "samehost", "witness", "witness2"):
        wait(lambda n=name: recent(n, lambda r: r.get("delivered") is True), f"{name} positive baseline", 90)
    wait(lambda: recent("denied", lambda r: r.get("delivered") is False), "denied baseline", 90)
    wait(lambda: recent("denied_local", lambda r: r.get("delivered") is False), "same-host denied baseline", 90)
    for name in ("rpc_sender", "rpc_sender2", "rpc_witness", "rpc_witness2", "rpc_outside"):
        wait(lambda n=name: recent(n, lambda r: r.get("status") == 200), f"{name} authenticated baseline", 90)
    for name in ("rpc_sender", "rpc_sender2"):
        rows = read_lines(name)
        if len(rows) < 2 or rows[-1].get("connection_generation") != rows[-2].get("connection_generation"):
            raise AssertionError(f"{name}: no demonstrated reused authenticated sender connection")


def apply_blueprint(blueprint):
    mx("m1", "sh", "-c", "cat >/tmp/sec047-blueprint.json", data=json.dumps(blueprint))
    cli("blueprint", "apply", "/tmp/sec047-blueprint.json")


def cut(machine, peers):
    addresses = ", ".join(HOSTS[p] for p in peers)
    rules = ("table inet sec047_cut {\n"
             f" chain incoming {{ type filter hook input priority -200; policy accept; ip saddr {{ {addresses} }} counter drop; }}\n"
             f" chain outgoing {{ type filter hook output priority -200; policy accept; ip daddr {{ {addresses} }} counter drop; }}\n"
             "}\n")
    mx(machine, "nft", "-f", "-", data=rules)
    actual = mx(machine, "nft", "list", "table", "inet", "sec047_cut")
    if any(HOSTS[p] not in actual for p in peers):
        raise AssertionError(f"{machine}: partition rule did not include every voter")
    mark("partition-installed", machine=machine, peers=peers)


def assert_partition_traffic(machine):
    data = json.loads(mx(machine, "nft", "-j", "list", "table", "inet", "sec047_cut"))
    counters = [item["rule"] for item in data["nftables"] if "rule" in item
                and item["rule"].get("chain") == "outgoing"]
    packets = sum(expr["counter"].get("packets", 0) for rule in counters for expr in rule.get("expr", [])
                  if isinstance(expr.get("counter"), dict))
    if packets <= 0:
        raise AssertionError(f"{machine}: no attempted quorum traffic was observed at its partition rule")
    mark("partition-counter", machine=machine, outgoing_packets_dropped=packets)


def heal(machine):
    mx(machine, "nft", "delete", "table", "inet", "sec047_cut")
    mark("partition-removed", machine=machine)


def persisted_receipt(machine):
    data = mx(machine, "sqlite3", "-readonly", "/var/lib/nca/local.db",
              "SELECT CAST(value AS TEXT) FROM identity WHERE key='worker_authorization_lease'")
    proof = json.loads(data)["proof"]
    request = proof["request"]
    return {"started_ms": request["started_ms"], "boot_id": request["boot_id"],
            "valid_ms": proof["valid_ms"], "issued_at": proof["issued_at"],
            "epoch": proof["epoch"]}


def require_fresh_receipts(machines, needed_ms):
    def ready():
        values = {machine: persisted_receipt(machine) for machine in machines}
        remaining = {machine: row["started_ms"] + row["valid_ms"] - now() for machine, row in values.items()}
        return (values, remaining) if all(row["valid_ms"] == 900_000 and remaining[machine] >= needed_ms
                                          for machine, row in values.items()) else None
    values, remaining = wait(ready, "fresh pre-partition worker authorizations", 90)
    mark("fresh-authorization-precondition", remaining_ms=remaining)
    return values


def overlay_counters(include_witness=True):
    keys = {machine: mx(machine, "wg", "show", "nca-wg", "public-key") for machine in ("m4", "m5", "m6", "m7")}
    result = {}
    pairs = [("m4", "m5"), ("m5", "m4"), ("m4", "m7"), ("m7", "m4")]
    if include_witness:
        pairs += [("m6", "m5"), ("m5", "m6"), ("m6", "m7"), ("m7", "m6")]
    for source, target in pairs:
        rows = {parts[0]: tuple(map(int, parts[1:])) for line in mx(source, "wg", "show", "nca-wg", "transfer").splitlines()
                if (parts := line.split())}
        if keys[target] not in rows:
            raise AssertionError(f"missing WireGuard peer {source}->{target}")
        result[f"{source}->{target}"] = rows[keys[target]]
    return result


def overlay_deltas(before, include_witness=True):
    after = overlay_counters(include_witness)
    changes = {name: [a - b for a, b in zip(after[name], prior)] for name, prior in before.items()}
    if any(len(values) != 2 or min(values) <= 0 for values in changes.values()):
        raise AssertionError(f"native overlay counters did not advance bidirectionally: {changes}")
    return changes


def journal_rows(machine="m5"):
    data = mx(machine, "journalctl", "-u", "nca.service", "-o", "json", "--no-pager", timeout=60)
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def authorization_events(machine="m5"):
    events = []
    for row in journal_rows(machine):
        message = row.get("MESSAGE", "")
        if "worker authorization accepted" not in message:
            continue
        values = {key: int(value) for key, value in re.findall(r"\b(started_ms|deadline_ms|issued_at)=(\d+)", message)}
        if {"started_ms", "deadline_ms"} <= values.keys():
            values["journal_monotonic_ms"] = int(row["__MONOTONIC_TIMESTAMP"]) // 1000
            events.append(values)
    return events


def latest_authorization(machine="m5"):
    events = authorization_events(machine)
    return events[-1] if events else None


def assert_stream_interval(start_ms, end_ms, exp_allowed=True, include_witness=True):
    names = {"allowed": exp_allowed, "allowed2": exp_allowed, "samehost": True, "denied": False,
             "denied_local": False}
    if include_witness:
        names.update(witness=True, witness2=True)
    result = {}
    for name, expected in names.items():
        rows = [r for r in read_lines(name) if start_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
        if len(rows) < max(1, (end_ms - start_ms) // 1000 - 3):
            raise AssertionError(f"{name}: insufficient once-per-second samples: {len(rows)}")
        if any(b["monotonic_ns"] - a["monotonic_ns"] > 2_000_000_000 for a, b in zip(rows, rows[1:])):
            raise AssertionError(f"{name}: probe interval exceeded two seconds")
        wrong = sum(r.get("delivered") is not expected for r in rows)
        if wrong:
            raise AssertionError(f"{name}: {wrong}/{len(rows)} unexpected results")
        result[name] = {"samples": len(rows), "unexpected": wrong}
    return result


def spawn_gossip_capture(sender, receiver):
    log = (OUT / f"gossip-attempts-{receiver}.log").open("w", encoding="utf-8")
    err = (OUT / f"gossip-capture-{receiver}.log").open("w", encoding="utf-8")
    process = subprocess.Popen(["docker", "exec", f"{PREFIX}-{receiver}", "tcpdump", "--immediate-mode", "-p", "-i", "eth0",
                                "-nn", "-tt", "-l", "-q", "src", "host", HOSTS[sender], "and", "udp", "dst", "port", "7400"],
                               stdout=log, stderr=err, text=True)
    PROCESSES.append((f"gossip_capture_{receiver}", process, log))
    CAPTURE_ERRORS[receiver] = err
    wait(lambda: "listening on" in (OUT / f"gossip-capture-{receiver}.log").read_text() and process.poll() is None,
         "gossip capture started", 20)
    return err


def observed_gossip(sender_id, after_ms, before_ms, receiver="m5"):
    rows = []
    for row in journal_rows(receiver):
        msg = row.get("MESSAGE", "")
        timestamp = int(row.get("__MONOTONIC_TIMESTAMP", 0)) // 1000
        if "swim: authenticated packet accepted" in msg and sender_id in msg and after_ms <= timestamp < before_ms:
            rows.append(timestamp)
    return rows


def gossip_attempts(after_utc_ns, before_utc_ns, receiver="m5"):
    text = (OUT / f"gossip-attempts-{receiver}.log").read_text()
    lines = text.splitlines()
    if text and not text.endswith("\n"):
        lines = lines[:-1]
    return [int(float(line.split()[0]) * 1_000_000_000) for line in lines if line and line[0].isdigit()
            and after_utc_ns <= int(float(line.split()[0]) * 1_000_000_000) < before_utc_ns]


def one_probe(pod, target):
    code = ("import socket,sys; s=socket.socket(); s.settimeout(2); "
            "s.connect((sys.argv[1],18081)); m=b'SEC047-reference-00000001\\n'; s.sendall(m); "
            "f=s.makefile('rb'); assert f.readline()==m; print('delivered')")
    return pod_exec(pod, "python3", "-c", code, target, check=False) == "delivered"


def receiver_receipts(pod="server"):
    text = pod_exec(pod, "python3", "-c",
                    "from pathlib import Path; s=Path('/tmp/sec047-receipts.jsonl').read_text(); "
                    "print(s if s.endswith('\\n') else s.rpartition('\\n')[0])")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def stopped_after(cutoff_ms, end_ms, sender_id, start_utc_ns, receiver_witness_allowed, receiver="m5"):
    suffix = "2" if receiver == "m7" else ""
    allowed_name, rpc_name = "allowed" + suffix, "rpc_sender" + suffix
    samples = [r for r in read_lines(allowed_name) if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    rpc = [r for r in read_lines(rpc_name) if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if len(samples) < 10 or len(rpc) < 10:
        raise AssertionError("insufficient post-cutoff sender attempts")
    if any(r.get("delivered") for r in samples) or any(r.get("status") == 200 for r in rpc):
        raise AssertionError("revoked worker received an accepted response after cutoff")
    if not any(r.get("status") in (401, 403, 410) for r in rpc):
        raise AssertionError("no explicit authenticated sender rejection observed after cutoff")
    if mx(receiver, "systemctl", "is-active", "nca.service") != "active":
        raise AssertionError("receiver daemon unavailable after cutoff")
    forbidden_prefixes = [f"SEC047-{allowed_name}-"]
    if not receiver_witness_allowed:
        forbidden_prefixes.append(f"SEC047-witness{suffix}-")
    receipt_rows = [r for r in receiver_receipts("server2" if suffix else "server") if r["marker"].startswith(tuple(forbidden_prefixes))
                    and cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if receipt_rows:
        raise AssertionError("backend received a revoked worker marker after cutoff")
    gossip = observed_gossip(sender_id, cutoff_ms, end_ms, receiver)
    if gossip:
        raise AssertionError("receiver accepted revoked worker gossip after cutoff")
    attempts = gossip_attempts(start_utc_ns, time.time_ns(), receiver)
    if not attempts:
        raise AssertionError("no post-cutoff ordinary gossip attempts observed on receiver underlay")
    outside = [r for r in read_lines("rpc_outside") if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if len(outside) < 10 or any(r.get("status") != 200 for r in outside):
        raise AssertionError("independent worker-to-quorum witness unavailable")
    witness = [r for r in read_lines("rpc_witness" + suffix) if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if len(witness) < 10 or any((r.get("status") == 200) != receiver_witness_allowed for r in witness):
        raise AssertionError("independent worker-to-receiver authorization did not match scenario")
    if not receiver_witness_allowed and not any(r.get("status") in (401, 403, 410) for r in witness):
        raise AssertionError("receiver expiry was not demonstrated with an explicit worker rejection")
    witness_app = [r for r in read_lines("witness" + suffix) if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if len(witness_app) < 10 or any((r.get("delivered") is True) != receiver_witness_allowed for r in witness_app):
        raise AssertionError("independent worker overlay did not match receiver authorization")
    same = [r for r in read_lines("samehost") if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    denied = [r for r in read_lines("denied") if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    denied_local = [r for r in read_lines("denied_local") if cutoff_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    if len(same) < 10 or any(not r.get("delivered") for r in same):
        raise AssertionError("same-host allowed flow failed after cutoff")
    if len(denied) < 10 or any(r.get("delivered") for r in denied) or len(denied_local) < 10 or any(r.get("delivered") for r in denied_local):
        raise AssertionError("same-host or cross-host cross-app denial weakened after cutoff")
    return {"app_attempts": len(samples), "app_deliveries": 0, "rpc_attempts": len(rpc),
            "rpc_accepted": 0, "backend_receipts": 0, "gossip_attempts": len(attempts),
            "gossip_accepted": 0, "outside_witness": len(outside), "samehost_allowed": len(same),
            "receiver_witness_samples": len(witness), "receiver_witness_allowed": receiver_witness_allowed,
            "receiver_witness_overlay_samples": len(witness_app),
            "cross_app_denied": len(denied), "samehost_cross_app_denied": len(denied_local)}


def last_accepted(sender_id, start_ms, end_ms, receiver="m5"):
    suffix = "2" if receiver == "m7" else ""
    rpc = [r["completed_monotonic_ns"] // 1_000_000 for r in read_lines("rpc_sender" + suffix)
           if r.get("status") == 200 and start_ms <= r["completed_monotonic_ns"] // 1_000_000 < end_ms]
    packets = [r["monotonic_ns"] // 1_000_000 for r in receiver_receipts("server2" if suffix else "server")
               if r["marker"].startswith(f"SEC047-allowed{suffix}-") and start_ms <= r["monotonic_ns"] // 1_000_000 < end_ms]
    gossip = observed_gossip(sender_id, start_ms, end_ms, receiver)
    return {"rpc_ms": max(rpc, default=None), "overlay_ms": max(packets, default=None),
            "gossip_ms": max(gossip, default=None)}


def setup():
    install_debug()
    install_debug("m7")
    rows = machine_rows()
    if set(rows) != set(HOSTS):
        raise AssertionError("fixture must have exactly seven enrolled machines")
    for machine, row in rows.items():
        cli("machine", "label", row["id"], f"sec047={machine}")
    def pod(name, machine, server=False):
        result = {"name": name, "image": "python:3.13.5-slim-bookworm", "replicas": 1,
                  "placement": {"selector": {"labels": {"sec047": machine}}}}
        if server:
            result.update(command=["python3", "-u", "-c", SERVER_CODE], ports=[18081],
                          readiness={"type": "tcp", "port": 18081, "interval": "1s"})
        else:
            result["command"] = ["sleep", "infinity"]
        return result
    blueprint = {"apps": [
        {"name": "sec047", "volumes": [{"name": "source-data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
         "pods": [dict(pod("source", "m4"), mounts=[{"volume": "source-data", "path": "/data"}]), pod("server", "m5", True), pod("server2", "m7", True),
                                      pod("local", "m5"), pod("witness", "m6")]},
        {"name": "sec047denied", "pods": [pod("denied", "m4"), pod("localdenied", "m5")]},
    ]}
    # A legitimate temporary Connection is the reference that must make the
    # normally denied cross-app probe deliver. Remove it before measurements.
    reference = dict(blueprint)
    reference["connections"] = [{"name": "sec047-reference", "source": "sec047denied", "target": "sec047/server", "ports": [18081], "protocol": "tcp"}]
    apply_blueprint(reference)
    wait(instances, "fixture pods ready")
    expected = {"source": "m4", "server": "m5", "server2": "m7", "local": "m5", "witness": "m6", "denied": "m4", "localdenied": "m5"}
    if {name: pair[0] for name, pair in instances().items()} != expected:
        raise AssertionError("fixture pod placement differs from test topology")
    wait(lambda: one_probe("denied", pod_ip("server")), "positive policy reference", 90)
    mark("policy-positive-reference", accepted=True)
    cli("connections", "delete", "sec047-reference")
    wait(lambda: not one_probe("denied", pod_ip("server")), "remove policy reference", 90)
    address = pod_ip("server")
    for name, pod in (("allowed", "source"), ("samehost", "local"), ("witness", "witness"),
                      ("denied", "denied"), ("denied_local", "localdenied")):
        start_pod_stream(name, pod, address)
    start_pod_stream("allowed2", "source", pod_ip("server2"))
    start_pod_stream("witness2", "witness", pod_ip("server2"))
    # Back up only each fixture machine's own state into its disposable rootfs;
    # the closed snapshot avoids WAL/SHM writes through a read-only bind mount.
    for machine in ("m4", "m6"):
        mx(machine, "install", "-d", "-m", "0700", "/var/lib/nca-sec047")
        mx(machine, "sqlite3", "/var/lib/nca/local.db", ".backup /var/lib/nca-sec047/local.db")
        mx(machine, "chmod", "0600", "/var/lib/nca-sec047/local.db")
    start_rpc_stream("rpc_sender", "m4", HOSTS["m5"])
    start_rpc_stream("rpc_sender2", "m4", HOSTS["m7"])
    start_rpc_stream("rpc_witness", "m6", HOSTS["m5"])
    start_rpc_stream("rpc_witness2", "m6", HOSTS["m7"])
    start_rpc_stream("rpc_outside", "m6", HOSTS["m1"])
    healthy_baseline()
    sender_id = rows["m4"]["id"]
    for machine in ("m5", "m7"):
        spawn_gossip_capture("m4", machine)
    wait(lambda: bool(observed_gossip(sender_id, now() - 120_000, now() + 1)), "ordinary sender gossip acceptance", 90)
    wait(lambda: bool(observed_gossip(sender_id, now() - 120_000, now() + 1, "m7")), "second receiver gossip acceptance", 90)
    receipt = wait(latest_authorization, "receiver authorization debug receipt", 60)
    receipt2 = wait(lambda: latest_authorization("m7"), "second receiver authorization", 60)
    saved = wait(lambda: persisted_receipt("m5"), "persisted receiver receipt", 60)
    mark("baseline", sender=sender_id, receiver=rows["m5"]["id"], witness=rows["m6"]["id"],
         receiver2=rows["m7"]["id"], live_authorization=receipt,
         second_live_authorization=receipt2, persisted_authorization=saved)
    return sender_id


def isolated_case(sender_id):
    require_fresh_receipts(("m4", "m5", "m6", "m7"), 800_000)
    pid7 = mx("m7", "systemctl", "show", "nca.service", "-p", "MainPID", "--value")
    boot7 = mx("m7", "cat", "/proc/sys/kernel/random/boot_id")
    cut("m5", ["m1", "m2", "m3"])
    cut("m7", ["m1", "m2", "m3"])
    cut("m4", ["m1", "m2", "m3"])
    time.sleep(3)  # Drain responses already in flight before fixing the original deadline.
    live = latest_authorization()
    live2 = latest_authorization("m7")
    saved = persisted_receipt("m5")
    saved2 = persisted_receipt("m7")
    if not live or not live2 or live["deadline_ms"] != live["started_ms"] + 900_000 or live2["deadline_ms"] != live2["started_ms"] + 900_000 or saved["valid_ms"] != 900_000 or saved2["valid_ms"] != 900_000:
        raise AssertionError("receiver authorization lifetime missing or not 900 seconds")
    mark("receiver-isolated", live_authorization=live, persisted_authorization=saved,
         uninterrupted_receiver_authorization=live2, uninterrupted_persisted_authorization=saved2)
    overlay_before = overlay_counters(include_witness=False)
    start = now() + 3_000
    mark("FT-025-window-start", scenario="workers-isolated", start_ms=start, end_ms=start + 600_000)
    wait_until(start + 600_000, "FT-025 worker isolation")
    mark("FT-025-isolated-workers", result=assert_stream_interval(start, start + 600_000, include_witness=False),
         wireguard_rx_tx_delta=overlay_deltas(overlay_before, include_witness=False))
    for machine in ("m4", "m5", "m7"):
        assert_partition_traffic(machine)
    # Refresh the sender only, so it remains authorized past the receiver's
    # older original deadline after the sender is cut and removed.
    heal("m4")
    newer = wait(lambda: (v := persisted_receipt("m4")) and v["started_ms"] > max(live["started_ms"], live2["started_ms"]) + 300_000 and v,
                 "sender refreshed authorization", 90)
    if newer["valid_ms"] != 900_000 or newer["started_ms"] + newer["valid_ms"] <= max(live["deadline_ms"], live2["deadline_ms"]) + 60_000:
        raise AssertionError("sender authorization does not outlast both receiver deadlines")
    cut("m4", ["m1", "m2", "m3"])
    mark("sender-refreshed-and-cut", sender_started_ms=newer["started_ms"])
    before_commit = now()
    result = json.loads(cli("machine", "leave", sender_id, "--force"))
    mark("revocation-committed", before_ms=before_commit, response=result)
    if now() >= saved["started_ms"] + 840_000:
        raise AssertionError("insufficient pre-expiry time to restart receiver")
    before_restart = persisted_receipt("m5")
    host_boot_id = mx("m5", "cat", "/proc/sys/kernel/random/boot_id")
    if before_restart["boot_id"] != host_boot_id:
        raise AssertionError("cached receipt is not bound to the receiver's current kernel boot")
    install_debug(rollback=True)
    after_restart = persisted_receipt("m5")
    if before_restart != after_restart or after_restart["boot_id"] != saved["boot_id"] or mx("m5", "cat", "/proc/sys/kernel/random/boot_id") != host_boot_id:
        raise AssertionError("receiver restart changed the persisted receipt or kernel boot")
    pid = mx("m5", "systemctl", "show", "nca.service", "-p", "MainPID", "--value")
    if "sec047-clock.so" not in mx("m5", "cat", f"/proc/{pid}/maps"):
        raise AssertionError("clock rollback shim was not loaded into receiver daemon")
    wait(lambda: any(row.get("_PID") == pid and
                     "SEC047 fixture: process realtime shifted backward 60 seconds" in row.get("MESSAGE", "")
                     for row in journal_rows()),
         "receiver process actually observed shifted realtime", 30)
    mark("receiver-restarted-realtime-minus-60s", persisted_authorization=after_restart,
         original_live_deadline_ms=live["deadline_ms"])
    # The restarted receiver loads the persisted (possibly older) original receipt.
    deadline = after_restart["started_ms"] + after_restart["valid_ms"]
    deadline2 = live2["deadline_ms"]
    if deadline > live["deadline_ms"]:
        raise AssertionError("restart extended the original in-memory authorization")
    wait(lambda: recent("allowed", lambda r: r.get("delivered") is True), "allowed flow after receiver restart", 60)
    wait(lambda: recent("rpc_sender", lambda r: r.get("status") == 200), "sender RPC after receiver restart", 60)
    remaining_start = now() + 2_000
    remaining_end = min(deadline, deadline2) - 20_000  # Kernel guard may close up to 16 seconds early.
    if remaining_end <= remaining_start:
        raise AssertionError("not enough pre-expiry time to observe the restarted receiver")
    wait_until(remaining_end, "restarted receiver's still-valid authorization")
    mark("FT-025-restarted-still-valid", result=assert_stream_interval(remaining_start, remaining_end, include_witness=False))
    for receiver, rpc_name in (("m5", "rpc_sender"), ("m7", "rpc_sender2")):
        near = [r for r in read_lines(rpc_name)
                if remaining_end - 10_000 <= r["monotonic_ns"] // 1_000_000 < remaining_end]
        gossip = observed_gossip(sender_id, remaining_end - 30_000, remaining_end, receiver)
        if len(near) < 7 or any(r.get("status") != 200 for r in near) or not gossip:
            raise AssertionError(f"{receiver}: live RPC/gossip was not demonstrated near its expiry boundary")
        mark("near-expiry-live-sender", receiver=receiver, rpc_accepted=len(near), gossip_accepted=len(gossip))
    wait_until(max(deadline, deadline2) + 1_000, "both original receiver authorization expiries")
    offset_ns = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    wait_until(max(deadline, deadline2) + 36_000, "post-expiry observation")
    finish = now()
    final_live = latest_authorization()
    final_live2 = latest_authorization("m7")
    if not final_live or final_live["started_ms"] != live["started_ms"] or not final_live2 or final_live2["started_ms"] != live2["started_ms"]:
        raise AssertionError("receiver accepted a newer authorization while the quorum partition was in force")
    mark("SEC-047-isolated-expiry", deadline_ms=deadline, last_accepted=last_accepted(sender_id, deadline - 120_000, finish),
         result=stopped_after(deadline + 1_000, finish, sender_id, offset_ns + (deadline + 1_000) * 1_000_000, False))
    if mx("m7", "systemctl", "show", "nca.service", "-p", "MainPID", "--value") != pid7 or mx("m7", "cat", "/proc/sys/kernel/random/boot_id") != boot7:
        raise AssertionError("uninterrupted receiver process or kernel boot changed")
    mark("SEC-047-uninterrupted-isolated-expiry", deadline_ms=deadline2,
         last_accepted=last_accepted(sender_id, deadline2 - 120_000, finish, "m7"),
         result=stopped_after(deadline2 + 1_000, finish, sender_id,
                              offset_ns + (deadline2 + 1_000) * 1_000_000, False, "m7"))
    for machine in ("m4", "m5", "m7"):
        assert_partition_traffic(machine)
    recovery_started = now()
    heal("m5")
    heal("m7")
    wait(lambda: (v := latest_authorization()) and v["started_ms"] >= recovery_started and v,
         "fresh receiver authorization after quorum recovery", 120)
    wait(lambda: recent("rpc_witness", lambda r: r.get("status") == 200), "witness after quorum recovery", 90)
    wait(lambda: (v := latest_authorization("m7")) and v["started_ms"] >= recovery_started and v,
         "fresh uninterrupted receiver authorization after recovery", 120)
    wait(lambda: recent("rpc_witness2", lambda r: r.get("status") == 200), "second witness after quorum recovery", 90)
    wait(lambda: recent("witness", lambda r: r.get("delivered") is True), "first authorized overlay after recovery", 90)
    wait(lambda: recent("witness2", lambda r: r.get("delivered") is True), "second authorized overlay after recovery", 90)
    wait(lambda: recent("allowed", lambda r: r.get("delivered") is False), "revoked worker remains denied", 90)
    wait(lambda: recent("allowed2", lambda r: r.get("delivered") is False), "revoked worker remains denied on second receiver", 90)
    mark("quorum-recovered", valid_worker="accepted", revoked_worker="denied")


def connected_case(sender_id):
    require_fresh_receipts(("m4", "m5", "m6", "m7"), 800_000)
    for machine in ("m2", "m3"):
        mx(machine, "systemctl", "stop", "nca.service")
    states = {machine: mx(machine, "systemctl", "is-active", "nca.service", check=False) for machine in ("m2", "m3")}
    if any(value == "active" for value in states.values()):
        raise AssertionError("the two voter daemons were not stopped")
    mark("voter-quorum-unavailable", voter_states=states)
    overlay_before = overlay_counters()
    start = now() + 3_000
    mark("FT-025-window-start", scenario="voter-quorum-unavailable", start_ms=start, end_ms=start + 600_000)
    wait_until(start + 600_000, "FT-025 unavailable voter quorum")
    mark("FT-025-no-quorum", result=assert_stream_interval(start, start + 600_000),
         wireguard_rx_tx_delta=overlay_deltas(overlay_before))
    recovery_started = now()
    for machine in ("m2", "m3"):
        mx(machine, "systemctl", "start", "nca.service")
    wait(lambda: (v := latest_authorization()) and v["started_ms"] >= recovery_started and v,
         "fresh receiver authorization after voter recovery", 120)
    wait(lambda: (v := persisted_receipt("m4")) and v["started_ms"] >= recovery_started and v,
         "fresh sender authorization after voter recovery", 120)
    wait(lambda: recent("rpc_witness", lambda r: r.get("status") == 200), "quorum recovery", 120)
    healthy_baseline()
    cut("m4", ["m1", "m2", "m3"])
    prior_generation = read_lines("rpc_sender")[-1]["connection_generation"]
    prior_generation2 = read_lines("rpc_sender2")[-1]["connection_generation"]
    before = now()
    result = json.loads(cli("machine", "leave", sender_id, "--force"))
    committed = now()
    mark("revocation-committed", before_ms=before, after_ms=committed, response=result)
    # Start of commit request is conservative: proving the bound from then is
    # stronger than measuring from the unknown exact instant of the commit.
    cutoff = before + 5_000
    wait_until(cutoff, "connected revocation bound")
    cutoff_utc = time.time_ns()
    wait_until(cutoff + 35_000, "connected post-revocation observation")
    finish = now()
    old_session_attempts = [r for r in read_lines("rpc_sender") if before <= r["monotonic_ns"] // 1_000_000 < finish
                            and r.get("connection_generation") == prior_generation]
    old_session_attempts2 = [r for r in read_lines("rpc_sender2") if before <= r["monotonic_ns"] // 1_000_000 < finish
                             and r.get("connection_generation") == prior_generation2]
    if not old_session_attempts or not old_session_attempts2:
        raise AssertionError("a pre-revocation TLS session was not exercised after the commit request")
    assert_partition_traffic("m4")
    relaxed_cutoff = committed + 5_000
    result = stopped_after(relaxed_cutoff, finish, sender_id,
                           cutoff_utc + (committed - before) * 1_000_000, True)
    result2 = stopped_after(relaxed_cutoff, finish, sender_id,
                            cutoff_utc + (committed - before) * 1_000_000, True, "m7")
    try:
        stopped_after(cutoff, finish, sender_id, cutoff_utc, True)
        stopped_after(cutoff, finish, sender_id, cutoff_utc, True, "m7")
    except AssertionError as error:
        raise RuntimeError("five-second result is inconclusive within the commit timestamp bracket") from error
    mark("SEC-047-connected-revocation", bound_ms=cutoff, commit_after_ms=committed,
         last_accepted=last_accepted(sender_id, before - 60_000, finish),
         second_last_accepted=last_accepted(sender_id, before - 60_000, finish, "m7"),
         old_session_attempts=len(old_session_attempts), second_old_session_attempts=len(old_session_attempts2),
         result=result, second_receiver_result=result2)


def main():
    try:
        boot_offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns()
        wall_offset = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        if abs(boot_offset) > 10_000_000:
            raise AssertionError("fixture clocks are not directly comparable")
        sender = setup()
        if SCENARIO == "isolated":
            isolated_case(sender)
        elif SCENARIO == "connected":
            connected_case(sender)
        else:
            raise ValueError("unsupported fixture scenario")
        if abs(time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns() - boot_offset) > 10_000_000:
            raise AssertionError("host suspended during the fixture; timeline is inconclusive")
        if abs(time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME) - wall_offset) > 250_000_000:
            raise AssertionError("external wall clock changed during the fixture; timeline is inconclusive")
    finally:
        # Stop only the fixture's tcpdump. No packet bytes are captured.
        for machine in ("m5", "m7"):
            mx(machine, "pkill", "-INT", "-x", "tcpdump", check=False)
        for name, proc, _ in PROCESSES:
            if not name.startswith("gossip_capture_") and proc.poll() is None:
                proc.terminate()
        for _, proc, log in PROCESSES:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
            log.close()
        for machine, error_log in CAPTURE_ERRORS.items():
            error_log.close()
            capture = next(proc for name, proc, _ in PROCESSES if name == f"gossip_capture_{machine}")
            diagnostics = (OUT / f"gossip-capture-{machine}.log").read_text()
            if sys.exc_info()[0] is None and (capture.returncode != 0 or "0 packets dropped by kernel" not in diagnostics):
                raise AssertionError(f"{machine}: gossip capture did not close cleanly without kernel drops")


if __name__ == "__main__":
    main()
