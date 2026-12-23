#!/usr/bin/env python3
"""COR-109 host script: the receiver outside the machines, then the 20 seeds one after the other, then the live part.

    run.py OUTDIR            needs LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done
                             C109_SEEDS (for example `1-7` or `3,5`; default all 20) and C109_LIVE (0 leaves the live part out)
                             split the run over several clusters; seeds.json says what this one ran

Raw data written to OUTDIR: timeline.jsonl, plan.json, round-NN.json (events, deliveries, plan of a seed), state-NN.json
(the webhook's stored cursor, delivery counts and the newest event on each controller), live.json, rx.jsonl (every request
the receiver got, bodies included), uptime.txt. No key, token or secret value is read into any of them.
"""
import json
import os
import subprocess
import sys
import threading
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
DB = "/var/lib/nca/state.db"


def chosen(text):
    if not text:
        return list(P.SEEDS)
    out = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    assert out and set(out) <= set(P.SEEDS), text
    return out


SEEDS = chosen(os.environ.get("C109_SEEDS"))
LIVE = os.environ.get("C109_LIVE", "1") != "0"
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


GATE_LOAD = 8.0          # QUIET.md: start a counted part when the 1-minute load average is below 8
GATE_STEP_S = 30         # checked every 30 s
GATE_MAX_S = 1800        # for up to 30 minutes; then the part runs anyway and the timeline says so


def wait_quiet(tag):
    """The load gate of QUIET.md before a counted part with a bound in time."""
    t0 = time.time()
    while True:
        load1 = float(open("/proc/loadavg").read().split()[0])
        waited = round(time.time() - t0)
        if load1 < GATE_LOAD:
            log("gate open", part=tag, load1=load1, waited_s=waited)
            return
        if waited >= GATE_MAX_S:
            log("gate timed out, running anyway", part=tag, load1=load1, waited_s=waited)
            return
        time.sleep(GATE_STEP_S)


def leaders():
    """The leader as each controller names it (`nca cluster status`); None when it names none or does not answer."""
    res = {}
    for m in P.CONTROLLERS:
        try:
            res[m] = json.loads(sh("docker", "exec", f"{PREFIX}-{m}", "nca", "--json", "cluster", "status", timeout=60)).get("leader_id")
        except Exception:  # noqa: BLE001
            res[m] = None
    return res


def sample_load():
    with (OUT / "load.txt").open("a") as f:
        while True:
            f.write(f"{time.time_ns()} {open('/proc/loadavg').read().split()[0]}\n")
            f.flush()
            time.sleep(5)


def client_env():
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()      # passed by name, never printed
    return env


def drive(step, *args, timeout=1500):
    cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable",
           CLIENT, "python3", "/tmp/c109/driver.py", SUBNET, step, *args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=client_env(), timeout=timeout)
    tag = os.path.basename(args[0]).replace(".json", "") if args else ""
    (OUT / f"drive-{step}-{tag}.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
    if r.returncode:
        raise RuntimeError(f"driver {step} rc={r.returncode}: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def sql(machine, query):
    r = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "sqlite3", "-readonly", "-json", DB, query],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"{machine}: sqlite3: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout) if r.stdout.strip() else []


def stored(hook):
    res = {}
    for m in P.CONTROLLERS:
        res[m] = {"cursor": sql(m, f"SELECT seq FROM webhook_cursor WHERE webhook='{hook}'"),
                  "delivery": sql(m, f"SELECT state, attempts, count(*) AS n FROM webhook_delivery WHERE webhook='{hook}' GROUP BY state, attempts"),
                  "dead_letters": sql(m, f"SELECT count(*) AS n FROM webhook_dead_letter WHERE webhook='{hook}'"),
                  "claims": sql(m, f"SELECT count(*) AS n FROM webhook_claim WHERE webhook='{hook}'"),
                  "newest_event": sql(m, "SELECT COALESCE(MAX(seq),0) AS seq FROM event")}
    return res


def main():
    log("start", uptime=uptime("start"), prefix=PREFIX)
    (OUT / "seeds.json").write_text(json.dumps({"seeds": SEEDS, "live": LIVE}))
    (OUT / "plan.json").write_text(json.dumps([P.plan(s) for s in SEEDS], indent=1))
    threading.Thread(target=sample_load, daemon=True).start()
    pki = WORK / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    if not (pki / "ca.crt").exists():
        sh("bash", "-c", f"""cd {pki} &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor109-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{CLIENT_IP}\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor109-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{PREFIX}-{m}:/usr/local/share/ca-certificates/cor109-test-ca.crt")
        sh("docker", "exec", f"{PREFIX}-{m}", "update-ca-certificates", check=False)
    sh("docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/pki /tmp/hooks /tmp/c109; mkdir -p /tmp/pki /tmp/hooks /tmp/c109")
    sh("docker", "cp", str(pki / "srv.crt"), f"{CLIENT}:/tmp/pki/srv.crt")
    sh("docker", "cp", str(pki / "srv.key"), f"{CLIENT}:/tmp/pki/srv.key")
    for f in ("plan.py", "receiver.py", "driver.py"):
        sh("docker", "cp", str(HERE / f), f"{CLIENT}:/tmp/c109/{f}")
    sh("docker", "exec", "-d", CLIENT, "python3", "/tmp/c109/receiver.py", "9500", "/tmp/hooks/rx.jsonl")
    for _ in range(30):
        if sh("docker", "exec", CLIENT, "sh", "-c", "test -e /tmp/hooks/rx.jsonl.ready && echo y", check=False).strip() == "y":
            break
        time.sleep(1)
    else:
        raise RuntimeError("receiver did not start")
    log("receiver up", url=f"https://{CLIENT_IP}:9500")
    log("setup", **drive("setup"))

    for seed in SEEDS:
        wait_quiet(f"seed {seed}")
        t0 = time.time()
        log("seed start", seed=seed, uptime=uptime(f"seed {seed} start"), leaders=leaders())
        r = drive("round", str(seed), f"/tmp/c109/round-{seed:02d}.json")
        sh("docker", "cp", f"{CLIENT}:/tmp/c109/round-{seed:02d}.json", str(OUT / f"round-{seed:02d}.json"))
        time.sleep(1)
        (OUT / f"state-{seed:02d}.json").write_text(json.dumps(stored(P.wid(seed)), sort_keys=True))
        drive("finish", str(seed))
        log("seed done", seed=seed, seconds=round(time.time() - t0, 1), uptime=uptime(f"seed {seed} end"), leaders=leaders(), **{k: v for k, v in r.items() if k not in ("step", "seed")})
        sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "rx.jsonl"))

    if LIVE:
        wait_quiet("live")
        log("live", uptime=uptime("live start"), leaders=leaders())
        log("live done", leaders=leaders(), **drive("live", "/tmp/c109/live.json"))
        sh("docker", "cp", f"{CLIENT}:/tmp/c109/live.json", str(OUT / "live.json"))
        sh("docker", "cp", f"{CLIENT}:/tmp/hooks/rx.jsonl", str(OUT / "rx.jsonl"))
    log("end", uptime=uptime("end"))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:500], uptime=uptime("failed"))
        raise
