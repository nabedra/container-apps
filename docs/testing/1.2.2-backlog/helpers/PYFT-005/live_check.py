#!/usr/bin/env python3
"""PYFT-005, live part: `nca restart` of the controller a session uses, 20 times, between two calls.

    LIVE_PREFIX=nca-bl-pyft005 LIVE_SUBNET_PREFIX=172.31.240 python3 live_check.py [--out DIR] [--restarts 20]

Run on the WSL host (the host reaches the machines' addresses; ``docker exec`` runs ``nca`` in a machine).
SDK under test: $NCA_SDK_SRC, default sdk/python/src. The cluster is the Docker fixture of ``~/nca123/bin/live``
(3 controllers m1, m2, m4 and a worker m3), started with NCA_BIN=~/nca123/rel/nca-99c364ed.

DECISION AND EXPECTATIONS (fixed before the run).
One Cluster object, the endpoint of controller m4 (https://<subnet>.14:7400), is used for the whole run.
Iteration k (k = 1..20):
  1. prime: one read, ``cluster.status()``. It leaves one live kept-alive connection in the SDK's pool. The
     local port of that socket is recorded, with the state of the socket on this host and the connection the
     daemon of m4 sees (``ss`` in the container).
  2. ``docker exec <prefix>-m4 nca restart`` (the CLI command of this release: `systemctl restart nca`);
     the MainPID of the unit before and after must differ. At least 12 s pass between the starts of two
     restarts: the unit has systemd's default start limit (5 starts in 10 s, `StartLimitBurst=5`,
     `StartLimitIntervalUSec=10s`), and 6 restarts in 10 s leave the unit failed (first attempt, see the note).
  3. poll ``nca --json status`` on m4 every 1 s until ``daemon`` is ``running`` (at most 120 s): this is the
     restart "completed".
  4. dead evidence: the pooled socket's state on this host by ``ss`` and ``_Conn.stale()`` of the SDK.
  5. the test call, the next call of the same Cluster: a read ``cluster.status()`` for odd k, a write
     (``cluster.deploy(App(...), dry_run=True)``, POST /v3/deploy, repeatable, carries an Idempotency-Key and
     changes nothing) for even k. Timed from the call to its return.
E1  the test call returns without an exception in 20 of 20 iterations, no call is repeated by the harness;
E2  it returns within 35 s of ``nca status`` reporting running in 20 of 20 (the time is measured from that
    moment to the return of the call);
E3  the connection was dead at the start of the test call: in 20 of 20 iterations the pooled socket was not
    ESTABLISHED on this host after the restart (CLOSE-WAIT, FIN-WAIT or gone) and the SDK's ``stale()`` was
    true, the daemon of m4 listed no ESTABLISHED connection from that local port (the first attempt of this
    check expected "none" there; the kernel keeps a connection closed by the daemon as FIN-WAIT-2 until the
    peer closes, so the clause is "not ESTAB"), and the call was served on a socket with another local port;
E4  the MainPID of the unit changed in 20 of 20 restarts, and ``nca status`` reported running every time.
Control: the same script with an SDK copy that takes a dead pooled connection and has one attempt (run.sh of
the scripted part builds it): the test call raises in the iterations (the first is iteration 1).
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))
import live  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402

CONTROLLER = "m4"
BOUND = 35.0
SPACING = 12.0


def sh(*cmd, timeout=120):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def ss_lines(container=None):
    cmd = ["ss", "-tanH"]
    if container:
        cmd = ["docker", "exec", container, "ss", "-tanH"]
    return [line.split() for line in sh(*cmd)[1].splitlines()]


def host_state(local_port):
    """State of this host's socket with the given local port towards the controller, or 'gone'."""
    found = [f[0] for f in ss_lines() if len(f) >= 5 and f[3].endswith(f":{local_port}") and f[4].endswith(":7400")]
    return ",".join(found) or "gone"


def daemon_sees(container, local_port):
    """States of the connections the daemon of the controller lists with this peer port."""
    found = [f[0] for f in ss_lines(container) if len(f) >= 5 and f[3].endswith(":7400") and f[4].endswith(f":{local_port}")]
    return ",".join(found) or "none"


def pooled(cluster):
    """The SDK's idle connections (private attribute, evidence only)."""
    return list(cluster._transport._idle)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE))
    parser.add_argument("--restarts", type=int, default=20)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    box = live.container(CONTROLLER)
    endpoint = f"https://{live.ip_of(CONTROLLER)}:{live.ADMIN_PORT}"
    log = open(out / "live.log", "w")

    def say(text):
        print(text, flush=True)
        log.write(text + "\n")
        log.flush()

    say(f"start {time.strftime('%H:%M:%S')}  uptime {sh('uptime')[1]}")
    say(f"SDK source {os.environ.get('NCA_SDK_SRC') or 'sdk/python/src of the clone'}  endpoint {endpoint} (machine {CONTROLLER})")
    for machine in ("m1", "m2", "m4"):
        digest = sh("docker", "exec", live.container(machine), "sha256sum", "/usr/local/bin/nca")[1][:16]
        say(f"binary on {machine}: sha256 {digest}...  {sh('docker', 'exec', live.container(machine), 'nca', 'version')[1]}")
    say(f"nca restart is a command of this release: {'restart' in sh('docker', 'exec', box, 'nca', '--help')[1]}")
    say(f"controllers: {live.cli('m1', 'cluster', 'status')['voter_ids']}  leader {live.cli('m1', 'cluster', 'status')['leader_id']}")

    cluster = nca.Cluster(endpoint, api_key=live.api_key())
    cluster_object = id(cluster)
    app = nca.App(id="pyft005-probe", image=f"{live.SUBNET}.29:5000/live/busybox:stable")
    rows = []
    last_restart = None
    for k in range(1, args.restarts + 1):
        row = {"iteration": k}
        try:
            cluster.status()  # the prime
        except BaseException as exc:  # noqa: BLE001
            say(f"ABORT iteration {k}: the prime call raised {type(exc).__name__}: {str(exc)[:200]}")
            sys.exit(2)
        idle = pooled(cluster)
        row["pool_before_restart"] = len(idle)
        port = idle[-1].sock.getsockname()[1] if idle else None
        row["local_port_before"] = port
        row["host_state_before"] = host_state(port) if port else None
        row["daemon_sees_before"] = daemon_sees(box, port) if port else None
        pid_before = sh("docker", "exec", box, "systemctl", "show", "-p", "MainPID", "--value", "nca")[1]
        if last_restart is not None and time.monotonic() - last_restart < SPACING:
            time.sleep(SPACING - (time.monotonic() - last_restart))
        t0 = last_restart = time.monotonic()
        rc, _, err = sh("docker", "exec", box, "nca", "restart", timeout=120)
        row["restart_exit"], row["restart_s"] = rc, round(time.monotonic() - t0, 2)
        running = None
        polls = 0
        while time.monotonic() - t0 < 120:
            rc, text, _ = sh("docker", "exec", box, "nca", "--json", "status", timeout=30)
            polls += 1
            try:
                if rc == 0 and json.loads(text).get("daemon") == "running":
                    running = time.monotonic()
                    break
            except ValueError:
                pass
            time.sleep(1.0)
        row["status_polls"] = polls
        row["status_running_after_s"] = None if running is None else round(running - t0, 2)
        row["pid_before"], row["pid_after"] = pid_before, sh("docker", "exec", box, "systemctl", "show", "-p", "MainPID", "--value", "nca")[1]
        idle = pooled(cluster)
        row["pool_after_restart"] = len(idle)
        row["host_state_after"] = host_state(port) if port else None
        row["daemon_sees_after"] = daemon_sees(box, port) if port else None
        row["stale_after"] = [conn.stale() for conn in idle]
        kind = "read" if k % 2 else "write"
        row["kind"] = kind
        start = time.monotonic()
        error = None
        try:
            if kind == "read":
                cluster.status()
            else:
                cluster.deploy(app, dry_run=True)
        except BaseException as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
        end = time.monotonic()
        row["call_s"] = round(end - start, 3)
        row["from_running_s"] = None if running is None else round(end - running, 3)
        row["error"] = error
        idle = pooled(cluster)
        row["local_port_after"] = idle[-1].sock.getsockname()[1] if idle else None
        rows.append(row)
        say(json.dumps(row))
    cluster.close()
    failures = []
    for r in rows:
        k = r["iteration"]
        if r["error"]:
            failures.append(f"FAIL iteration {k}: E1 the {r['kind']} raised {r['error']}")
        if r["from_running_s"] is None or r["from_running_s"] > BOUND:
            failures.append(f"FAIL iteration {k}: E2 {r['from_running_s']} s from running to the end of the call")
        if not (r["host_state_after"] != "ESTAB" and r["stale_after"] == [True] and r["daemon_sees_after"] != "ESTAB"
                and r["local_port_after"] != r["local_port_before"]):
            failures.append(f"FAIL iteration {k}: E3 dead evidence host {r['host_state_after']} stale {r['stale_after']} "
                            f"daemon {r['daemon_sees_after']} port {r['local_port_before']} -> {r['local_port_after']}")
        if r["pid_before"] == r["pid_after"] or r["status_running_after_s"] is None or r["restart_exit"] != 0:
            failures.append(f"FAIL iteration {k}: E4 pid {r['pid_before']} -> {r['pid_after']}, running after {r['status_running_after_s']}")
    say(f"one Cluster object (id {cluster_object}) made all {2 * len(rows)} calls")
    errs = [r for r in rows if r["error"]]
    say(f"end {time.strftime('%H:%M:%S')}  uptime {sh('uptime')[1]}")
    say(f"{len(rows)} restarts, {len(errs)} test calls raised; call times from running (s): "
        f"min {min(r['from_running_s'] or 0 for r in rows)} max {max(r['from_running_s'] or 0 for r in rows)}")
    for line in failures[:40]:
        say(line)
    say(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failure lines")
    with open(out / "live.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
