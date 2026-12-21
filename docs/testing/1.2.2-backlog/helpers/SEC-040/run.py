#!/usr/bin/env python3
"""SEC-040 host script: one run on a live cluster (see EXPECTATIONS.md).

    run.py OUTDIR            needs LIVE_PREFIX, LIVE_SUBNET_PREFIX exported and `live prepare && live enroll` done

Phase A: the shipped configuration. Matrix of refused URLs, rebinding (the name `rebind.sec040.test` resolves to
203.0.113.10 at create and to 169.254.169.254 afterwards, through /etc/hosts of the three controllers), a receiver
answering 302 to https://127.0.0.1:2019/load. Phase B: `allow_loopback_webhooks` true in /etc/nca/config.json of the
three controllers (daemons restarted): the matrix again, and a webhook to https://127.0.0.1:9000/hook that is delivered.

Raw data written to OUTDIR: timeline.jsonl, uptime.txt, marks.json, driver outputs (*.json), rx-*.jsonl (listeners),
syn-*.txt (tcpdump of SYN packets), hosts-*.txt. No key, token or secret value is read into any of them.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

OUT = Path(sys.argv[1])
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
CLIENT = f"{PREFIX}-client"
CLIENT_IP = f"{SUBNET}.30"
CTLS = ("m1", "m2", "m4")
PUBLIC, METADATA = "203.0.113.10", "169.254.169.254"
NAME = "rebind.sec040.test"
PYIMG = "python:3.11-slim-bookworm"
OUT.mkdir(parents=True, exist_ok=True)
TL = OUT / "timeline.jsonl"
MARKS = {}
RB = ",".join(f"sec040-rb-{n:02d}" for n in range(1, 21))


def log(event, **kw):
    row = {"t": time.strftime("%H:%M:%S"), "ns": time.time_ns(), "event": event, **kw}
    with TL.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["t"], event, {k: v for k, v in kw.items() if k != "ns"}, flush=True)


def sh(*cmd, check=True, input=None, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:140]}: rc={r.returncode} {r.stderr.strip()[:300]}")
    return r.stdout


def uptime(tag):
    u = sh("uptime").strip()
    with (OUT / "uptime.txt").open("a") as f:
        f.write(f"{tag}: {u}\n")
    return u


def mach(m):
    return f"{PREFIX}-{m}"


def drive(step, *args, outname=None):
    """Run a driver step in the client container; copy its output file; return the printed JSON line."""
    if outname:                      # every step that writes a file takes its path as the last argument
        args = (*args, f"/tmp/sec040/{outname}.json")
    cmd = ["docker", "exec", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e",
           f"NCA_FIXTURE_IMAGE={SUBNET}.29:5000/live/busybox:stable", CLIENT, "python3", "/tmp/sec040/driver.py", SUBNET, step, *args]
    env = dict(os.environ)
    env["NCA_API_KEY"] = (WORK / "api_key").read_text().strip()      # passed by name, never printed
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=1500)
    (OUT / f"drive-{outname or step}.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
    if r.returncode:
        raise RuntimeError(f"driver {step} rc={r.returncode}: {r.stderr.strip()[-500:]}")
    if outname:
        sh("docker", "cp", f"{CLIENT}:/tmp/sec040/{outname}.json", str(OUT / f"{outname}.json"))
    return json.loads(r.stdout.strip().splitlines()[-1])


def set_hosts(addr):
    for m in CTLS:
        sh("docker", "exec", mach(m), "sh", "-c",
           f"grep -v ' {NAME}$' /etc/hosts > /tmp/hosts.new; echo '{addr} {NAME}' >> /tmp/hosts.new; cat /tmp/hosts.new > /etc/hosts")
        txt = sh("docker", "exec", mach(m), "grep", NAME, "/etc/hosts").strip()
        assert txt.startswith(addr), txt
    MARKS[f"hosts_{addr}_ns"] = time.time_ns()
    log("hosts", name=NAME, address=addr)


def build_pki():
    pki = WORK / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    sh("bash", "-c", f"""cd {pki} && rm -f *.crt *.key *.csr *.srl ext &&
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=sec040-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
printf 'subjectAltName=IP:{CLIENT_IP},IP:127.0.0.1,IP:{PUBLIC},IP:{METADATA},DNS:{NAME}\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext &&
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=sec040-receiver >/dev/null 2>&1 &&
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1""")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", str(pki / "ca.crt"), f"{mach(m)}:/usr/local/share/ca-certificates/sec040-test-ca.crt")
        sh("docker", "exec", mach(m), "update-ca-certificates", check=False)
    return pki


def build_net():
    """Addresses of the two test destinations on the client container's network namespace, routes to them on the controllers."""
    sh("docker", "run", "--rm", "--name", f"{PREFIX}-ipadd", "--network", f"container:{CLIENT}", "--cap-add", "NET_ADMIN",
       "busybox:stable", "sh", "-c", f"ip addr add {PUBLIC}/32 dev lo && ip addr add {METADATA}/32 dev lo")
    for m in CTLS:
        for a in (PUBLIC, METADATA):
            sh("docker", "exec", mach(m), "ip", "route", "replace", f"{a}/32", "via", CLIENT_IP)
        route = sh("docker", "exec", mach(m), "ip", "route", "get", METADATA).strip()
        assert f"via {CLIENT_IP}" in route, route
        (OUT / f"route-{m}.txt").write_text(route + "\n" + sh("docker", "exec", mach(m), "ip", "route", "get", PUBLIC))


def start_listeners(pki):
    names = []
    plan = {
        "client": (CLIENT, [f"receiver={CLIENT_IP}:9443", f"public={PUBLIC}:8443", f"metadata={METADATA}:8443",
                            f"pubharness={PUBLIC}:8444", f"metaharness={METADATA}:8444"]),
    }
    for m in CTLS:
        plan[m] = (mach(m), ["loop9000=127.0.0.1:9000", "admin2019=127.0.0.1:2019"])
    for key, (netns, labels) in plan.items():
        rx = WORK / f"rx-{key}"
        rx.mkdir(parents=True, exist_ok=True)
        (rx / "rx.jsonl").unlink(missing_ok=True)
        (rx / "rx.jsonl.ready").unlink(missing_ok=True)
        name = f"{PREFIX}-rx-{key}"
        sh("docker", "rm", "-f", name, check=False)
        sh("docker", "run", "-d", "--name", name, "--network", f"container:{netns}", "-v", f"{pki}:/pki:ro",
           "-v", f"{HERE}:/h:ro", "-v", f"{rx}:/rx", PYIMG, "python3", "/h/receiver.py", "/rx/rx.jsonl", *labels)
        names.append((key, name, rx))
    for key, name, rx in names:
        for _ in range(60):
            if (rx / "rx.jsonl.ready").exists():
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"receiver {key} did not start")
    return names


def reach_check():
    """Harness check on the side ports 8444 (not counted): every controller reaches both test addresses."""
    res = {}
    for m in CTLS:
        for a in (PUBLIC, METADATA):
            r = subprocess.run(["docker", "exec", mach(m), "bash", "-c", f"exec 3<>/dev/tcp/{a}/8444 && echo connected"],
                               capture_output=True, text=True, timeout=30)
            res[f"{m}->{a}"] = r.stdout.strip() == "connected"
    (OUT / "reach-check.json").write_text(json.dumps(res, indent=1, sort_keys=True))
    if not all(res.values()):
        raise RuntimeError(f"harness: a controller cannot reach a test address: {res}")
    log("reach", **res)


def start_dump():
    for m in CTLS:
        sh("docker", "exec", mach(m), "sh", "-c", "rm -f /tmp/sec040-*.txt")
        sh("docker", "exec", "-d", mach(m), "sh", "-c",
           f"tcpdump -i any -n -tt -l 'tcp[tcpflags] & (tcp-syn|tcp-ack) == tcp-syn and (dst host {METADATA} or dst host {PUBLIC})' "
           f"> /tmp/sec040-addr.txt 2>/tmp/sec040-addr.err")
        sh("docker", "exec", "-d", mach(m), "sh", "-c",
           "tcpdump -i lo -n -tt -l 'tcp[tcpflags] & (tcp-syn|tcp-ack) == tcp-syn and dst host 127.0.0.1 and (dst port 2019 or dst port 9000)' "
           "> /tmp/sec040-lo.txt 2>/tmp/sec040-lo.err")
    time.sleep(2)
    for m in CTLS:
        n = sh("docker", "exec", mach(m), "pgrep", "-c", "-x", "tcpdump", check=False).strip()
        log("tcpdump", machine=m, processes=n)
        if n != "2":
            raise RuntimeError(f"harness: tcpdump not running on {m}: {n}")


def collect(names):
    for key, name, rx in names:
        sh("cp", str(rx / "rx.jsonl"), str(OUT / f"rx-{key}.jsonl"))
    for m in CTLS:
        for kind in ("addr", "lo"):      # /tmp of a machine is a tmpfs: `docker cp` cannot read it
            (OUT / f"syn-{m}-{kind}.txt").write_text(sh("docker", "exec", mach(m), "cat", f"/tmp/sec040-{kind}.txt"))
            (OUT / f"syn-{m}-{kind}.err").write_text(sh("docker", "exec", mach(m), "cat", f"/tmp/sec040-{kind}.err"))
        (OUT / f"hosts-{m}.txt").write_text(sh("docker", "exec", mach(m), "grep", NAME, "/etc/hosts", check=False))


def set_loopback_config(value):
    for m in ("m4", "m2", "m1"):
        raw = sh("docker", "exec", mach(m), "cat", "/etc/nca/config.json")
        cfg = json.loads(raw)
        cfg["allow_loopback_webhooks"] = value
        sh("docker", "exec", "-i", mach(m), "sh", "-c", "cat > /etc/nca/config.json", input=json.dumps(cfg))
        back = json.loads(sh("docker", "exec", mach(m), "cat", "/etc/nca/config.json"))
        sh("docker", "exec", mach(m), "systemctl", "restart", "nca")
        live.wait_until(f"{m} back", lambda: len(live.cli(m, "cluster", "status")["voter_ids"]) == 3
                        and live.cli(m, "cluster", "status")["quorum_available"], 180, every=3)
        log("config", machine=m, allow_loopback_webhooks=back.get("allow_loopback_webhooks"), keys=len(back))


def main():
    names = []
    log("start", uptime=uptime("start"), prefix=PREFIX, binary_sha256=sh("docker", "exec", mach("m1"), "sha256sum", "/usr/local/bin/nca").split()[0])
    try:
        pki = build_pki()
        build_net()
        names = start_listeners(pki)
        reach_check()
        set_hosts(PUBLIC)
        start_dump()
        sh("docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/sec040; mkdir -p /tmp/sec040")
        sh("docker", "cp", str(HERE / "driver.py"), f"{CLIENT}:/tmp/sec040/driver.py")
        log("setup", **drive("setup", outname="setup"))

        # ---- phase A: shipped configuration
        MARKS["phase_a_ns"] = time.time_ns()
        log("matrix-a", **drive("matrix", "a", outname="matrix-a"), uptime=uptime("matrix-a"))
        log("extras-a", **drive("extras", "a", outname="extras-a"))
        log("mkpub", **drive("mkpub", outname="mkpub"))
        e1 = drive("event", "sec040-e1", outname="event-e1")
        log("event-e1", **e1)
        wp = drive("wait", "terminal", "90", str(e1["event_ids"][0]), "sec040-pub", outname="wait-pub-e1")
        log("wait-pub-e1", **wp)
        log("mkrb", **drive("mkrb", outname="mkrb"))
        set_hosts(METADATA)                       # the flip: from here the name resolves to the metadata address
        time.sleep(3)
        MARKS["flip_ns"] = time.time_ns()
        e2 = drive("event", "sec040-e2", outname="event-e2")
        MARKS["e2_ns"] = time.time_ns()
        log("event-e2", **e2, uptime=uptime("e2"))
        ids = RB + ",sec040-pub,sec040-redir"
        eid = str(e2["event_ids"][0])
        log("wait-attempted", **drive("wait", "attempted", "180", eid, ids, outname="wait-attempted"), uptime=uptime("attempted"))
        log("wait-terminal", **drive("wait", "terminal", "780", eid, ids, outname="wait-terminal"), uptime=uptime("terminal"))
        MARKS["phase_a_end_ns"] = time.time_ns()
        log("rm", **drive("rm", ids))

        # ---- phase B: loopback receivers allowed by the daemon configuration
        set_loopback_config(True)
        MARKS["phase_b_ns"] = time.time_ns()
        log("matrix-b", **drive("matrix", "b", outname="matrix-b"), uptime=uptime("matrix-b"))
        log("extras-b", **drive("extras", "b", outname="extras-b"))
        log("mkloop", **drive("mkloop", outname="mkloop"))
        e3 = drive("event", "sec040-e3", outname="event-e3")
        log("event-e3", **e3)
        log("wait-loop", **drive("wait", "terminal", "120", str(e3["event_ids"][0]), "sec040-loop", outname="wait-loop"))
        time.sleep(3)
        MARKS["end_ns"] = time.time_ns()
        log("done", uptime=uptime("end"))
    except Exception as e:  # noqa: BLE001
        log("failed", error=str(e)[:600], uptime=uptime("failed"))
        raise
    finally:
        try:
            collect(names)
        except Exception as e:  # noqa: BLE001
            log("collect failed", error=str(e)[:300])
        for m in CTLS:
            sh("docker", "exec", mach(m), "pkill", "-x", "tcpdump", check=False)
        for key, name, rx in names:
            sh("docker", "rm", "-f", name, check=False)
        (OUT / "marks.json").write_text(json.dumps(MARKS, indent=1))


if __name__ == "__main__":
    main()
