#!/usr/bin/env python3
"""COR-113 driver: collects the raw data of one run on a live cluster (4 Docker machines, `live prepare && live enroll`).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... run.py OUTDIR

Writes OUTDIR/timeline.jsonl (every step with its time in ms), OUTDIR/cli/*.json (each command, its exit
status and output), OUTDIR/deliveries.jsonl (what the receiver recorded), OUTDIR/events-m2.json and
events-m3.json (each daemon's own event log). It judges nothing; check.py does.

Command names on 1.2.2: the record's `nca webhook create --scope daemon` is `nca local-webhook create`
(daemon/src/cli/args.rs `LocalWebhook`, served at /v3/local/webhooks with "scope": "daemon"), and
`nca webhook list` is now the cluster webhook list. Both lists are taken on machines 1, 2 and 3.
`nca local-webhook create` has no secret option, so the signing secret is set with a PUT of the same
webhook over the machine's local socket right after the create (the delivery position is kept).
"""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
OUT = Path(sys.argv[1])
HERE = Path(__file__).resolve().parent
CLIENT = f"{PREFIX}-client"
RECEIVER = f"http://{SUBNET}.30:9080"
RECV_FILE = "/tmp/hooks/deliveries.jsonl"
EVENTS = ["daemon.started", "daemon.ready", "daemon.stopping"]
NAME = {"m2": "cor113-m2", "m3": "cor113-m3"}

OUT.mkdir(parents=True, exist_ok=True)
(OUT / "cli").mkdir(exist_ok=True)
STEP = 0


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def mark(what: str, **extra) -> int:
    t = now_ms()
    with (OUT / "timeline.jsonl").open("a") as f:
        f.write(json.dumps({"t_ms": t, "mark": what, **extra}) + "\n")
    print(f"[{time.strftime('%H:%M:%S')}] {what} {extra if extra else ''}", flush=True)
    return t


def run(argv: list[str], stdin: str | None = None, timeout: int = 180) -> tuple[int, str, str]:
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def nca(machine: str, label: str, *args: str) -> tuple[int, str]:
    """Runs `nca ARGS` inside the machine's container and keeps command, status and output."""
    global STEP
    STEP += 1
    t0 = now_ms()
    rc, out, err = run(["docker", "exec", f"{PREFIX}-{machine}", "nca", *args])
    row = {"label": label, "machine": machine, "cmd": "nca " + " ".join(args), "rc": rc, "started_ms": t0,
           "ended_ms": now_ms(), "stdout": out, "stderr": err}
    (OUT / "cli" / f"{STEP:03d}-{label}-{machine}.json").write_text(json.dumps(row, indent=1))
    return rc, out


def deliveries() -> list[dict]:
    rc, out, _ = run(["docker", "exec", CLIENT, "sh", "-c", f"cat {RECV_FILE} 2>/dev/null || true"])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def snapshot(label: str) -> int:
    n = len(deliveries())
    mark("snapshot", label=label, deliveries=n)
    return n


def lists(label: str) -> None:
    for m in ("m1", "m2", "m3"):
        nca(m, f"{label}-local-webhook-list", "local-webhook", "list", "--json")
        nca(m, f"{label}-webhook-list", "webhook", "list", "--json")
    mark("lists", label=label)


def create_hook(machine: str, secret: str) -> None:
    name = NAME[machine]
    url = f"{RECEIVER}/{machine}"
    rc, _ = nca(machine, f"create-{name}", "local-webhook", "create", "--name", name, "--url", url,
                "--events", ",".join(EVENTS), "--json")
    mark("create", machine=machine, name=name, rc=rc)
    body = json.dumps({"name": name, "url": url, "events": EVENTS, "secret": {"secret": secret}, "scope": "daemon"})
    rc, out, err = run(["docker", "exec", "-i", f"{PREFIX}-{machine}", "curl", "-sS", "--unix-socket",
                        "/run/nca/nca.sock", "-X", "PUT", "-H", "content-type: application/json",
                        "--data-binary", "@-", f"http://localhost/v3/local/webhooks/{name}"], stdin=body)
    (OUT / "cli" / f"put-secret-{name}.json").write_text(json.dumps({"rc": rc, "stdout": out, "stderr": err}, indent=1))
    mark("put-secret", machine=machine, name=name, rc=rc, answer=out[:300])


def wait_up(machine: str, limit: int = 120) -> float:
    t0 = time.time()
    while time.time() - t0 < limit:
        rc, _, _ = run(["docker", "exec", f"{PREFIX}-{machine}", "nca", "local-webhook", "list", "--json"])
        if rc == 0:
            return time.time() - t0
        time.sleep(1)
    raise SystemExit(f"{machine} did not answer on its socket in {limit} s")


def socket_gone(machine: str) -> bool:
    rc, _, _ = run(["docker", "exec", f"{PREFIX}-{machine}", "nca", "local-webhook", "list", "--json"])
    return rc != 0


def restart(machine: str, tag: str, down_s: int, up_wait_s: int) -> None:
    mark(f"{tag}.stop_begin", machine=machine)
    nca(machine, f"{tag}-stop", "stop")
    mark(f"{tag}.stop_end", machine=machine, socket_refused=socket_gone(machine))
    time.sleep(down_s)
    snapshot(f"{tag}.while_down")
    mark(f"{tag}.start_begin", machine=machine)
    nca(machine, f"{tag}-start", "start")
    mark(f"{tag}.start_end", machine=machine)
    took = wait_up(machine)
    mark(f"{tag}.socket_up", machine=machine, seconds_after_start=round(took, 1))
    time.sleep(up_wait_s)
    snapshot(f"{tag}.end")


def main() -> None:
    mark("uptime", text=run(["uptime"])[1].strip())
    secrets_by_machine = {"m2": secrets.token_hex(16), "m3": secrets.token_hex(16)}
    os.environ["WH_SECRET_M2"] = secrets_by_machine["m2"]
    os.environ["WH_SECRET_M3"] = secrets_by_machine["m3"]
    run(["docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/hooks /tmp/receiver.py; mkdir -p /tmp/hooks"])
    run(["docker", "cp", str(HERE / "receiver.py"), f"{CLIENT}:/tmp/receiver.py"])
    run(["docker", "exec", "-d", "-e", "WH_SECRET_M2", "-e", "WH_SECRET_M3", CLIENT, "python3", "/tmp/receiver.py",
         "9080", RECV_FILE])
    for _ in range(30):
        if run(["docker", "exec", CLIENT, "test", "-e", RECV_FILE + ".ready"])[0] == 0:
            break
        time.sleep(1)
    mark("receiver_up", url=RECEIVER)
    nca("m1", "machines", "machines", "--json")

    # A. The record: a daemon webhook on machine 2, then stop and start machine 2, then machine 3.
    lists("L0-before")
    create_hook("m2", secrets_by_machine["m2"])
    lists("L1-created")
    time.sleep(5)
    snapshot("A1.after_create")
    restart("m2", "A2", down_s=20, up_wait_s=30)
    lists("L2-after-m2")
    restart("m3", "A3", down_s=20, up_wait_s=60)
    lists("L3-after-m3")

    # B. Beside the record: machine 3 gets its own daemon webhook; machine 3 restarts, then machine 2 again.
    create_hook("m3", secrets_by_machine["m3"])
    lists("L4-m3-created")
    restart("m3", "B1", down_s=20, up_wait_s=30)
    restart("m2", "B2", down_s=20, up_wait_s=30)
    lists("L5-end")

    for m in ("m2", "m3"):
        rc, out = nca(m, f"events-daemon", "events", "--daemon", "--json", "--limit", "1000")
        (OUT / f"events-{m}.json").write_text(out)
        nca(m, f"deliveries-{NAME[m]}", "local-webhook", "deliveries", NAME[m], "--json")
    rows = deliveries()
    (OUT / "deliveries.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    mark("done", deliveries=len(rows), uptime=run(["uptime"])[1].strip())


main()
