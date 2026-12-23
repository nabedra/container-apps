#!/usr/bin/env python3
"""COR-111 host script: receiver and 20 seeds on the live cluster, the err run and the refuse run, one after the other.

    run.py OUTDIR            needs LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done
                             COR111_SEEDS=1,2 runs only those seeds (the uncounted shake-out)

Raw data written to OUTDIR: timeline.jsonl, plan.json, phase-err.json, phase-refuse.json, receiver.jsonl,
localdb-<machine>.json, uptime.txt, run.log. No key, token or secret value is read into any of them.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
CLIENT = f"{PREFIX}-client"
CLIENT_IP = f"{SUBNET}.30"
GATE_LOAD = 8.0
GATE_WAIT_S = 30 * 60
OUT.mkdir(parents=True, exist_ok=True)
TL = OUT / "timeline.jsonl"


def log(event, **kw):
    row = {"t": time.strftime("%H:%M:%S"), "ns": time.time_ns(), "event": event, **kw}
    with TL.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["t"], event, {k: v for k, v in kw.items() if k != "ns"}, flush=True)


def sh(*cmd, check=True, input=None, timeout=900):
    r = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:120]}: rc={r.returncode} {r.stderr.strip()[:300]}")
    return r.stdout


def uptime(tag):
    u = sh("uptime").strip()
    with (OUT / "uptime.txt").open("a") as f:
        f.write(f"{tag}: {u}\n")
    return u


def load1():
    return float(Path("/proc/loadavg").read_text().split()[0])


def gate(tag):
    """Wait for a 1-minute load average below 8, checking every 30 s for up to 30 minutes, then run anyway."""
    t0 = time.time()
    while True:
        l1 = load1()
        if l1 < GATE_LOAD:
            log("gate open", tag=tag, load1=l1, waited_s=round(time.time() - t0))
            return {"opened": True, "load1": l1, "waited_s": round(time.time() - t0)}
        if time.time() - t0 >= GATE_WAIT_S:
            log("gate timed out, running anyway", tag=tag, load1=l1, waited_s=round(time.time() - t0))
            return {"opened": False, "load1": l1, "waited_s": round(time.time() - t0)}
        time.sleep(30)


def client_env():
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()      # passed by name, never printed
    return env


def clock_offset_ms():
    """Realtime minus monotonic clock of the host, in ms: a step of the realtime clock shows as a change."""
    return round((time.clock_gettime(time.CLOCK_REALTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)) * 1000, 3)


def start_capture():
    """A second, independent record of the receiver's traffic: tcpdump on the cluster network's bridge (headers only)."""
    netid = sh("docker", "network", "inspect", f"{PREFIX}-net", "--format", "{{.Id}}").strip()
    pcap = (OUT / "capture.pcap").open("wb")
    proc = subprocess.Popen(["sudo", "-n", "tcpdump", "-i", f"br-{netid[:12]}", "-s", "96", "-B", "8192", "-U", "-w", "-",
                             "--time-stamp-precision=nano",
                             f"tcp and host {CLIENT_IP} and (port {P.ERR_PORT} or portrange {P.REFUSE_PORT_BASE + 1}-{P.REFUSE_PORT_BASE + 20})"],
                            stdout=pcap, stderr=(OUT / "capture.log").open("wb"), start_new_session=True)
    time.sleep(2)
    if proc.poll() is not None:
        raise RuntimeError("tcpdump did not start")
    return proc


def stop_capture(proc):
    proc.send_signal(signal.SIGINT)      # sudo passes it on to tcpdump, which writes its counters and ends
    proc.wait(timeout=30)


def drive(step, *args, log_name=None):
    cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable",
           "-e", f"COR111_SEEDS={','.join(str(s) for s in P.SEEDS)}", CLIENT, "python3", "/tmp/c111/driver.py", SUBNET, step, *args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=client_env(), timeout=1200)
    (OUT / f"drive-{log_name or step}.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
    if r.returncode:
        raise RuntimeError(f"driver {step} rc={r.returncode}: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def main():
    log("start", uptime=uptime("start"), prefix=PREFIX, seeds=P.SEEDS)
    (OUT / "plan.json").write_text(json.dumps([P.plan(s) for s in P.SEEDS], indent=1))
    # 1. the test CA, trusted by the machines, and the receiver in the client container (outside the machines)
    pki = WORK / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    if not (pki / "ca.crt").exists():
        sh("bash", "-c", f"""cd {pki} &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor111-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{CLIENT_IP}\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor111-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{PREFIX}-{m}:/usr/local/share/ca-certificates/cor111-test-ca.crt")
        sh("docker", "exec", f"{PREFIX}-{m}", "update-ca-certificates", check=False)
    sh("docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/pki /tmp/hooks /tmp/c111; mkdir -p /tmp/pki /tmp/hooks /tmp/c111")
    sh("docker", "cp", str(pki / "srv.crt"), f"{CLIENT}:/tmp/pki/srv.crt")
    sh("docker", "cp", str(pki / "srv.key"), f"{CLIENT}:/tmp/pki/srv.key")
    for f in ("plan.py", "receiver.py", "driver.py"):
        sh("docker", "cp", str(HERE / f), f"{CLIENT}:/tmp/c111/{f}")
    sh("docker", "exec", "-d", CLIENT, "python3", "/tmp/c111/receiver.py", "/tmp/hooks/rx.jsonl", CLIENT_IP, ",".join(str(s) for s in P.SEEDS))
    for _ in range(30):
        if sh("docker", "exec", CLIENT, "sh", "-c", "test -e /tmp/hooks/rx.jsonl.ready && test -e /tmp/hooks/rx.jsonl.sniffer && echo y", check=False).strip() == "y":
            break
        time.sleep(1)
    else:
        raise RuntimeError("receiver did not start")
    log("receiver up", url=f"https://{CLIENT_IP}:{P.ERR_PORT}")
    drive("secret")

    # 2. the two runs, one after the other, each behind the load gate
    capture = start_capture()
    gates = {}
    for mode in P.MODES:
        gates[mode] = gate(mode)
        log(f"{mode} run start", uptime=uptime(f"{mode}-start"), load1=load1(), realtime_minus_monotonic_ms=clock_offset_ms())
        res = drive("phase", mode, f"/tmp/c111/phase-{mode}.json", log_name=f"phase-{mode}")
        log(f"{mode} run end", uptime=uptime(f"{mode}-end"), result=res, realtime_minus_monotonic_ms=clock_offset_ms())
        sh("docker", "cp", f"{CLIENT}:/tmp/c111/phase-{mode}.json", str(OUT / f"phase-{mode}.json"))
        sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "receiver.jsonl"))

    stop_capture(capture)

    # 3. the stored per-attempt rows of every controller (the leader's are the ones that count)
    time.sleep(3)
    for m in ("m1", "m2", "m4"):
        rows = sh("docker", "exec", f"{PREFIX}-{m}", "sqlite3", "-readonly", "-json", "/var/lib/nca/local.db",
                  "SELECT id, webhook, scope, event_seq, attempt, status, error, at FROM delivery WHERE webhook LIKE 'cor111-%' ORDER BY id").strip()
        (OUT / f"localdb-{m}.json").write_text(rows or "[]")
    sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "receiver.jsonl"))
    (OUT / "gates.json").write_text(json.dumps(gates))
    log("end", uptime=uptime("end"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:500], uptime=uptime("failed"))
        raise
