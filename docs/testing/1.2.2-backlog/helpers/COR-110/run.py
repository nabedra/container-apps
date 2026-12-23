#!/usr/bin/env python3
"""COR-110 host script: test CA, receivers' host (the client container), the state service, one run of the driver, the raw data.

    run.py OUTDIR [SEED ...]       needs LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done

Writes to OUTDIR: timeline.jsonl, uptime.txt, drive.log, seed-NN.json, final.json. No key, token or secret value is read into any of them.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(sys.argv[1])
SEEDS = sys.argv[2:]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
CLIENT = f"{PREFIX}-client"
CLIENT_IP = f"{SUBNET}.30"
OUT.mkdir(parents=True, exist_ok=True)


def log(event, **kw):
    row = {"t": time.strftime("%H:%M:%S"), "ns": time.time_ns(), "event": event, **kw}
    with (OUT / "timeline.jsonl").open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["t"], event, {k: v for k, v in kw.items() if k != "ns"}, flush=True)


def sh(*cmd, check=True, timeout=900, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:120]}: rc={r.returncode} {r.stderr.strip()[:300]}")
    return r.stdout


def uptime(tag):
    u = sh("uptime").strip()
    with (OUT / "uptime.txt").open("a") as f:
        f.write(f"{tag}: {u}\n")
    return u


def main():
    log("start", uptime=uptime("start"), prefix=PREFIX)
    pki = WORK / "pki110"
    pki.mkdir(parents=True, exist_ok=True)
    if not (pki / "ca.crt").exists():
        sh("bash", "-c", f"""cd {pki} &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor110-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{CLIENT_IP}\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor110-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{PREFIX}-{m}:/usr/local/share/ca-certificates/cor110-test-ca.crt")
        sh("docker", "exec", f"{PREFIX}-{m}", "update-ca-certificates", check=False)
    sh("docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/pki /tmp/c110; mkdir -p /tmp/pki /tmp/c110/out")
    sh("docker", "cp", str(pki / "srv.crt"), f"{CLIENT}:/tmp/pki/srv.crt")
    sh("docker", "cp", str(pki / "srv.key"), f"{CLIENT}:/tmp/pki/srv.key")
    for f in ("plan.py", "receiver.py", "driver.py"):
        sh("docker", "cp", str(HERE / f), f"{CLIENT}:/tmp/c110/{f}")
    # the state service on the host, on the bridge address of this cluster's network
    svc = subprocess.Popen([sys.executable, str(HERE / "state_service.py"), f"{SUBNET}.1", "9810"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()          # passed by name, never printed
    try:
        log("driver start", seeds=SEEDS or "1-20")
        cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable",
               CLIENT, "python3", "/tmp/c110/driver.py", SUBNET, "/tmp/c110/out", *SEEDS]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=3 * 3600)
        (OUT / "drive.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
        log("driver end", rc=r.returncode, uptime=uptime("driver-end"))
        if r.returncode:
            raise RuntimeError(f"driver rc={r.returncode}: {r.stderr.strip()[-400:]}")
        sh("docker", "cp", f"{CLIENT}:/tmp/c110/out/.", str(OUT))
    finally:
        svc.terminate()
    log("end", uptime=uptime("end"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:500], uptime=uptime("failed"))
        raise
