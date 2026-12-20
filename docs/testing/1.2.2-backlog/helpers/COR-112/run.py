#!/usr/bin/env python3
"""COR-112 host script: brings the receiver and the 63 webhooks up on the live cluster, takes the baseline,
runs the 20 seeds, waits 30 s, takes the state again, then makes real events and reads what each webhook delivers.

    run.py OUTDIR            needs LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done

Raw data written to OUTDIR: timeline.jsonl, plan.json, receiver.jsonl, test.json, api-*.json, state-*.json,
tables-*.json, drive-*.log, uptime.txt. No key, token or secret value is read into any of them.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plan as P  # noqa: E402
import state  # noqa: E402

OUT = Path(sys.argv[1])
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
CLIENT = f"{PREFIX}-client"
CLIENT_IP = f"{SUBNET}.30"
WINDOW_S = 30          # the record: no further request within 30 s
PROBE_WAIT_S = 25
OUT.mkdir(parents=True, exist_ok=True)
TL = OUT / "timeline.jsonl"


def log(event, **kw):
    row = {"t": time.strftime("%H:%M:%S"), "ns": time.time_ns(), "event": event, **kw}
    with TL.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["t"], event, {k: v for k, v in kw.items() if k != "ns"}, flush=True)


def sh(*cmd, check=True, input=None, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:120]}: rc={r.returncode} {r.stderr.strip()[:300]}")
    return r.stdout


def uptime(tag):
    u = sh("uptime").strip()
    with (OUT / "uptime.txt").open("a") as f:
        f.write(f"{tag}: {u}\n")
    return u


def client_env():
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()      # passed by name, never printed
    return env


def drive(step, *args, env_extra=None, log_name=None):
    cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable"]
    for k, v in (env_extra or {}).items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [CLIENT, "python3", "/tmp/c112/driver.py", SUBNET, step, *args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=client_env(), timeout=900)
    (OUT / f"drive-{log_name or step}.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
    if r.returncode:
        raise RuntimeError(f"driver {step} rc={r.returncode}: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def take_state(tag):
    snap = state.snapshot(PREFIX)
    (OUT / f"state-{tag}.json").write_text(json.dumps(snap, sort_keys=True))
    tables = {m: {t: state.dump(PREFIX, m, t) for t in ("webhook_cursor", "webhook_claim", "webhook_delivery", "webhook_dead_letter")}
              for m in state.CONTROLLERS}
    (OUT / f"tables-{tag}.json").write_text(json.dumps(tables, sort_keys=True))
    return snap


def take_api(tag):
    inside = f"/tmp/c112/api-{tag}.json"
    res = drive("snapshot", inside, log_name=f"snapshot-{tag}")
    sh("docker", "cp", f"{CLIENT}:{inside}", str(OUT / f"api-{tag}.json"))
    return res


def main():
    log("start", uptime=uptime("start"), prefix=PREFIX)
    (OUT / "plan.json").write_text(json.dumps([P.plan(s) for s in P.SEEDS], indent=1))
    # 1. the test CA, trusted by the machines, and the receiver in the client container (outside the machines)
    pki = WORK / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    if not (pki / "ca.crt").exists():
        sh("bash", "-c", f"""cd {pki} &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor112-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{CLIENT_IP}\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor112-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{PREFIX}-{m}:/usr/local/share/ca-certificates/cor112-test-ca.crt")
        sh("docker", "exec", f"{PREFIX}-{m}", "update-ca-certificates", check=False)
    sh("docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/pki /tmp/hooks /tmp/c112; mkdir -p /tmp/pki /tmp/hooks /tmp/c112")
    sh("docker", "cp", str(pki / "srv.crt"), f"{CLIENT}:/tmp/pki/srv.crt")
    sh("docker", "cp", str(pki / "srv.key"), f"{CLIENT}:/tmp/pki/srv.key")
    for f in ("plan.py", "receiver.py", "driver.py"):
        sh("docker", "cp", str(HERE / f), f"{CLIENT}:/tmp/c112/{f}")
    sh("docker", "exec", "-d", CLIENT, "python3", "/tmp/c112/receiver.py", "9500", "/tmp/hooks/rx.jsonl")
    for _ in range(30):
        if sh("docker", "exec", CLIENT, "sh", "-c", "test -e /tmp/hooks/rx.jsonl.ready && echo y", check=False).strip() == "y":
            break
        time.sleep(1)
    else:
        raise RuntimeError("receiver did not start")
    log("receiver up", url=f"https://{CLIENT_IP}:9500")

    # 2. the 200 webhooks, real events delivered to them, then the 503 and closed-port webhooks
    s1 = drive("setup1")
    log("setup1", **{k: v for k, v in s1.items() if k != "step"})
    log("pre", **drive("pre"))
    wd = drive("wait-delivered", env_extra={"H0": s1["head_before"]})
    log("wait-delivered", **{k: v for k, v in wd.items() if k != "step"})
    if not wd.get("ok"):
        raise RuntimeError("the 200 webhooks did not receive their real events")
    log("setup2", **drive("setup2"))

    # 3. baseline after a quiet period
    time.sleep(15)
    api_b = take_api("baseline")
    st_b = take_state("baseline")
    time.sleep(10)
    st_b2 = state.snapshot(PREFIX)
    idle_changed = {m: state.diff(st_b[m], st_b2[m]) for m in state.CONTROLLERS}
    log("baseline", events=api_b["events"], head=api_b["head"], idle_changes_in_10s=idle_changed, uptime=uptime("baseline"))

    # 4. the 20 seeds in parallel, three tests each
    mark = time.time_ns()
    t = drive("test", "/tmp/c112/api-baseline.json", "/tmp/c112/test.json")
    sh("docker", "cp", f"{CLIENT}:/tmp/c112/test.json", str(OUT / "test.json"))
    log("test done", calls=t["calls"], uptime=uptime("test-end"))
    # 5. no further request within 30 s of the last answer
    left = WINDOW_S - (time.time_ns() - t["ended_ns"]) / 1e9
    if left > 0:
        time.sleep(left + 1)
    log("window over", seconds_since_last_answer=round((time.time_ns() - t["ended_ns"]) / 1e9, 1))
    sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "receiver-window.jsonl"))
    api_a = take_api("after")
    take_state("after")
    log("after", head=api_a["head"])

    # 6. real events now: what does each webhook deliver next
    log("probe", **drive("probe"))
    time.sleep(PROBE_WAIT_S)
    api_p = take_api("probe")
    take_state("probe")
    sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "receiver.jsonl"))
    log("probe read", head=api_p["head"], uptime=uptime("end"))
    (OUT / "marks.json").write_text(json.dumps({"test_mark_ns": mark}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:500], uptime=uptime("failed"))
        raise
