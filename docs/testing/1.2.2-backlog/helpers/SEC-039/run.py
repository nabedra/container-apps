#!/usr/bin/env python3
"""SEC-039 host script: the capture receiver and the driver on a live cluster, then the replay wait.

    run.py OUTDIR MODE        MODE product: one webhook `sec039` at /hook
                              MODE control: `sec039-nots` at /m-nots/hook and `sec039-reser` at /m-reser/hook
                                            (the mutant daemon signs those two paths wrongly, see signing-mutants.patch)
    env: LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done; SEC039_N (default 200),
         SEC039_TRIAL=1 skips the replay wait and writes no judgement.

Raw data in OUTDIR: plan.json, timeline.jsonl, uptime.txt, events.json (the 200 calls with controller and times),
test-*.json, deliveries.json, rx.jsonl (every request the receiver saw), cluster-status.json, machines.json.
No key, token or secret value is read into any of them (the signing key is the plain test value of plan.py).
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import plan as P  # noqa: E402

OUT = Path(sys.argv[1])
MODE = sys.argv[2]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
CLIENT = f"{PREFIX}-client"
N = int(os.environ.get("SEC039_N", P.TOTAL))
TRIAL = os.environ.get("SEC039_TRIAL") == "1"
HOOKS = {"product": [("sec039", "/hook")],
         "control": [("sec039-nots", "/m-nots/hook"), ("sec039-reser", "/m-reser/hook")]}[MODE]
REPLAY_AGE_S = 301
OUT.mkdir(parents=True, exist_ok=True)
TL = OUT / "timeline.jsonl"


def uptime(tag):
    u = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    with (OUT / "uptime.txt").open("a") as f:
        f.write(f"{tag}: {u}\n")
    return u


def log(event, **kw):
    row = {"t": time.strftime("%H:%M:%S"), "ns": time.time_ns(), "event": event, **kw}
    with TL.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["t"], event, {k: v for k, v in kw.items() if k != "ns" and k != "rows"}, flush=True)


def sh(*cmd, check=True, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:120]}: rc={r.returncode} {r.stderr.strip()[:300]}")
    return r.stdout


def drive(step, *args):
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()      # passed by name, never printed
    cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", f"SEC039_N={N}",
           "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable",
           CLIENT, "python3", "/tmp/s039/driver.py", SUBNET, step, *args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=1200)
    if r.returncode:
        raise RuntimeError(f"driver {step} rc={r.returncode}: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def cli(machine, *args):
    return json.loads(sh("docker", "exec", f"{PREFIX}-{machine}", "nca", "--json", *args))


def main():
    log("start", uptime=uptime("start"), prefix=PREFIX, mode=MODE, n=N)
    plan = P.plan()
    (OUT / "plan.json").write_text(json.dumps(plan, indent=1))
    # 1. the test CA, trusted by the machines (system store), the receiver in the client container
    pki = WORK / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    if not (pki / "ca.crt").exists():
        sh("bash", "-c", f"""cd {pki} &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=sec039-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{SUBNET}.30\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=sec039-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{PREFIX}-{m}:/usr/local/share/ca-certificates/sec039-test-ca.crt")
        sh("docker", "exec", f"{PREFIX}-{m}", "update-ca-certificates", check=False)
    sh("docker", "exec", CLIENT, "sh", "-c", "pkill -f '[/]tmp/s039/receiver.py'; rm -rf /tmp/pki /tmp/s039 /tmp/hooks; mkdir -p /tmp/pki /tmp/s039 /tmp/hooks", check=False)
    sh("docker", "cp", str(pki / "srv.crt"), f"{CLIENT}:/tmp/pki/srv.crt")
    sh("docker", "cp", str(pki / "srv.key"), f"{CLIENT}:/tmp/pki/srv.key")
    for f in ("plan.py", "receiver.py", "driver.py"):
        sh("docker", "cp", str(HERE / f), f"{CLIENT}:/tmp/s039/{f}")
    sh("docker", "exec", "-d", "-e", "PYTHONPATH=/sdk/src", CLIENT, "python3", "/tmp/s039/receiver.py", "/tmp/hooks/rx.jsonl")
    for _ in range(30):
        if sh("docker", "exec", CLIENT, "sh", "-c", "test -e /tmp/hooks/rx.jsonl.ready && echo y", check=False).strip() == "y":
            break
        time.sleep(1)
    else:
        raise RuntimeError("receiver did not start")
    log("receiver up", url=f"https://{SUBNET}.30:{P.PORT}")

    # 2. who leads, the webhooks, the 200 events through the three controllers
    status = cli("m1", "cluster", "status")
    (OUT / "cluster-status.json").write_text(json.dumps(status, indent=1, sort_keys=True))
    (OUT / "machines.json").write_text(json.dumps(cli("m1", "machines"), indent=1, sort_keys=True))
    log("leader", leader_id=status.get("leader_id"), voters=status.get("voter_ids"))
    log("setup", **drive("setup", *[f"{h}:{p}" for h, p in HOOKS]))
    ev = drive("events", str(N))
    (OUT / "events.json").write_text(json.dumps(ev, indent=1))
    log("events", calls=ev["calls"], seconds=round((ev["t_end_ns"] - ev["t_start_ns"]) / 1e9, 2), uptime=uptime("events-sent"))
    w = drive("wait", *[h for h, _ in HOOKS])
    log("wait", **w, uptime=uptime("delivered"))
    # 3. the test sends, one per webhook
    for h, _ in HOOKS:
        t = drive("test", h)
        (OUT / f"test-{h}.json").write_text(json.dumps(t, indent=1))
        log("test", webhook=h, ok=t["ok"], message=t["message"])
    time.sleep(3)
    drive("deliveries", "/tmp/s039/deliveries.json", *[h for h, _ in HOOKS])
    sh("docker", "cp", f"{CLIENT}:/tmp/s039/deliveries.json", str(OUT / "deliveries.json"))
    sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "rx.jsonl"))
    rows = [json.loads(line) for line in (OUT / "rx.jsonl").read_text().splitlines()]
    last = max(r["t_out_ns"] for r in rows)
    log("captured", requests=len(rows), statuses={s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})})
    if TRIAL:
        return
    # 4. the replay check needs every capture older than max_skew (5 minutes): wait, do not touch the clock
    left = REPLAY_AGE_S - (time.time_ns() - last) / 1e9
    if left > 0:
        log("waiting for the oldest-allowed replay age", seconds=round(left, 1))
        time.sleep(left)
    log("replay age reached", seconds_since_last_capture=round((time.time_ns() - last) / 1e9, 1), uptime=uptime("replay-age"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:500], uptime=uptime("failed"))
        raise
