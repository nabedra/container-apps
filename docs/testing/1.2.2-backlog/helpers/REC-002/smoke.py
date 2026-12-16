#!/usr/bin/env python3
"""REC-002 step 1 on one machine with real systemd: a GitHub-hosted Ubuntu runner (or, for the trial,
a fixture machine container, SMOKE_EXEC="docker exec -i <container>").

    smoke.py

Install, init, one app (2 then 3 pods, so its history holds 2 revisions), then step 1 of REC-002 on
the one machine: the same release binary is placed again as a new file (new inode), `nca install`,
`nca restart`. Every item is read and compared with the functions of check.py (the expectations in
its docstring apply, with one machine and one voter), so the two runs use one definition of "equal".

Environment: SMOKE_OUT (output directory), PRODUCT_DIR (checkout with sdk/python), SMOKE_SRC (the
binary to place again: a file with the bytes of /usr/local/bin/nca, in the context where the
commands run), SMOKE_EXEC (command prefix, default none: commands run with sudo on this host),
SMOKE_IP (address to advertise, default the runner's route address), SMOKE_IMAGE (default nginx:stable-alpine).
Every printed line is scrubbed of the API key, which lives in memory and in a 0600 file under
$RUNNER_TEMP and is masked for GitHub Actions.
"""

from __future__ import annotations

import builtins
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("SMOKE_OUT") or "/tmp/rec002-smoke-out")
PRODUCT = Path(os.environ.get("PRODUCT_DIR") or "product")
PREFIX = shlex.split(os.environ.get("SMOKE_EXEC", ""))
SUDO = [] if PREFIX else ["sudo"]
SRC = os.environ.get("SMOKE_SRC", "/usr/local/bin/nca.src")
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")
_replace: list[tuple[str, str]] = []
_print = builtins.print


def scrub(text: str) -> str:
    for secret, shown in _replace:
        text = text.replace(secret, shown)
    return KEY_PATTERN.sub("nca_v1.<redacted>", text)


def safe_print(*args, **kw):
    _print(*[scrub(str(a)) for a in args], **kw)


builtins.print = safe_print
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(PRODUCT / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE.parent / "shared"))
sys.argv = ["check.py", str(OUT), "--steps", ""]
_spec = importlib.util.spec_from_file_location("rec002_check", HERE / "check.py")
C = importlib.util.module_from_spec(_spec)
sys.modules["rec002_check"] = C
_spec.loader.exec_module(C)


def run(cmd, timeout=120, input=None, sudo=True):
    argv = [*PREFIX, *(SUDO if sudo else []), *cmd]
    r = subprocess.run(argv, input=input, capture_output=True, text=True, errors="replace", timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def show(cmd, limit=3000):
    rc, so, se = run(cmd if isinstance(cmd, list) else shlex.split(cmd))
    print(f"$ {cmd if isinstance(cmd, str) else ' '.join(cmd)}   -> exit {rc}")
    for t in (so, se):
        if t.strip():
            print(t.rstrip()[:limit])
    return rc, so, se


def dx(m, *cmd, timeout=120, input=None):
    return run(list(cmd), timeout=timeout, input=input)


def place_binary(m, src):
    script = ("cp %s /usr/local/bin/.nca.rec002 && chmod 755 /usr/local/bin/.nca.rec002 && "
              "echo before_inode $(stat -c %%i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64) && "
              "mv -f /usr/local/bin/.nca.rec002 /usr/local/bin/nca && "
              "echo after_inode $(stat -c %%i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64) && nca --version") % shlex.quote(src)
    rc, so, se = run(["sh", "-c", script])
    return {"out": so.strip().splitlines(), "rc": rc, "err": se.strip()[:200]}


def healthy1(apps):
    def f(c):
        ms = c.machines.list()
        st = c.status()
        if len(ms) != 1 or ms[0].state != "active" or not st.quorum_available:
            return False
        for a, n in apps.items():
            ps = c.apps.pods(a)
            if len(ps) != n or not all(p.ready and p.state == "ready" for p in ps):
                return False
        return True
    return C.api(f)


def advertise_ip():
    if os.environ.get("SMOKE_IP"):
        return os.environ["SMOKE_IP"]
    route = subprocess.run(["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True).stdout.split()
    ip = route[route.index("src") + 1]
    _replace.append((ip, "<runner-ip>"))
    return ip


def main() -> int:
    C.dx = dx
    C.place_binary = place_binary
    C.healthy = healthy1
    C.MACHINES = ["m1"]
    C.CTRL = ["m1"]
    C.MID = {"m1": "0000000000000001"}
    C.N_MACHINES = 1
    C.N_VOTERS = 1
    ip = advertise_ip()
    C.live.ip_of = lambda m: ip
    print("== host")
    for cmd in ("uname -r", "systemctl --version", "systemctl is-system-running", "ps -p 1 -o comm=", "systemctl is-active docker"):
        show(cmd)
    show(["docker", "version", "--format", "client {{.Client.Version}} server {{.Server.Version}}"])
    show(["sh", "-c", "command -v sqlite3 openssl python3 || true"])
    show(["sh", "-c", f"sha256sum {shlex.quote(SRC)} /usr/local/bin/nca; ls -li /usr/local/bin/nca"])
    print("== nca install, nca init")
    rc, so, se = run([ "nca", "install"], timeout=180)
    C.check("sudo nca install exits 0", rc == 0, err=se.strip()[:200])
    rc, so, se = run(["nca", "--json", "init", "--name", "rec002", "--advertise", f"{ip}:7400"], timeout=300)
    if rc:
        C.check("nca init succeeds", False, err=se.strip()[:300])
        show(["sh", "-c", "journalctl -u nca --no-pager -o short-monotonic | tail -40"], 6000)
        return 1
    answer = json.loads(so)
    key = answer["api_key"]
    _replace.append((key, "<api key>"))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        _print(f"::add-mask::{key}", flush=True)
    kp = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "rec002-api-key"
    fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    C.KEY = key
    print(f"init ok: cluster {answer.get('cluster_id')} machine {answer.get('machine')}; key saved 0600 and masked")
    from nabedra_container_apps import App, Cluster
    IMG = os.environ.get("SMOKE_IMAGE", "nginx:stable-alpine")   # the trial on a fixture machine has busybox only
    kw = {"command": ["sh", "-c", C.HTTPD], "port": 8080} if "busybox" in IMG else {"port": 80}
    apps = {"web": 2}
    c = Cluster(f"https://{ip}:7400", api_key=key, timeout="8s")
    c.deploy(App("web", image=IMG, health="/", scale=2, **kw))
    C.check("web (2 pods) ready", C.wait_healthy(apps, 300) is not None)
    c.deploy(App("web", image=IMG, health="/", scale=3, **kw))
    apps["web"] = 3
    C.APPS.update(apps)
    C.check("web (3 pods, second revision) ready", C.wait_healthy(apps, 300) is not None)
    for _ in range(90):  # the ingress proxy containers start after init
        names = [r["name"] for r in C.collect_machine("m1")["containers"]]
        if "nca-caddy" in names and "nca-caddy-dns" in names:
            break
        time.sleep(1)
    time.sleep(5)
    cfg = json.loads(dx("m1", "cat", "/etc/nca/config.json")[1])
    W = max(cfg["propose_timeout"]["secs"], 2 * cfg["election_timeout_max"]["secs"])
    print(f"leader wait W = {W} s (propose_timeout, election_timeout_max of /etc/nca/config.json)")

    print("== step 1 on the one machine")
    before = C.collect_all("smoke-before")
    C.precondition("smoke step 1")
    ub = before["machines"]["m1"]["unit"]
    placed = C.place_binary("m1", SRC)
    out = placed.get("out", [])
    C.check("the binary is a new file (new inode) with the same bytes", len(out) >= 3 and out[0].split()[1] != out[1].split()[1] and out[0].split()[2] == out[1].split()[2], placed=out)
    t = time.monotonic()
    rc, so, se = run(["nca", "install"], timeout=120)
    C.check("nca install exits 0", rc == 0, seconds=round(time.monotonic() - t, 2), out=so.strip()[:200], err=se.strip()[:200])
    ai = C.collect_machine("m1")
    C.check("nca install leaves the running daemon (same main pid), the unit text and the config unchanged",
            ub.get("MainPID") == ai["unit"].get("MainPID") and ub.get("sha256 /etc/systemd/system/nca.service") == ai["unit"].get("sha256 /etc/systemd/system/nca.service")
            and ub.get("sha256 /etc/nca/config.json") == ai["unit"].get("sha256 /etc/nca/config.json"), pid=[ub.get("MainPID"), ai["unit"].get("MainPID")],
            exe_of_running_daemon=ai["unit"].get("exe"), binary_inode=ai["unit"].get("binary_inode"))
    since = dx("m1", "date", "-u", "+%Y-%m-%d %H:%M:%S")[1].strip()
    res = {}
    t0 = time.monotonic()
    load0 = C.load()
    rs = C.timed("m1", "nca", "restart")
    t_ret = time.monotonic() - t0
    th = threading.Thread(target=C.write_loop, args=("smoke", "m1", t0, res))
    th.start()
    t_run = C.wait_running("m1", t0)
    th.join()
    C.check("nca restart exits 0 and nca status reports the daemon running with the cluster id", rs["rc"] == 0 and t_run is not None, restart=rs, running_after=t_run and round(t_run, 2), load=load0)
    r = res.get("m1", {})
    C.check(f"a write through the restarted machine succeeds within the leader wait {W} s of the restart command", bool(r.get("ok")) and r["seconds_from_command"] <= W,
            seconds_from_command=r.get("seconds_from_command"), seconds_from_return=r.get("seconds_from_command") and round(r["seconds_from_command"] - t_ret, 3),
            attempts=r.get("attempts"), load_start=load0, load_end=r.get("load"), early_errors=res.get("m1_errors", [])[:3])
    C.check("cluster healthy again (machine active, every pod ready)", C.wait_healthy(apps) is not None)
    time.sleep(10)
    after = C.collect_all("smoke-after")
    ua = after["machines"]["m1"]["unit"]
    C.check("the restarted daemon is a new process running from the new inode", ua.get("MainPID") != ub.get("MainPID") and ua.get("exe", "").split()[1:2] == [ua.get("binary_inode")],
            exe=ua.get("exe"), binary_inode=ua.get("binary_inode"), pid=[ub.get("MainPID"), ua.get("MainPID")], nrestarts=[ub.get("NRestarts"), ua.get("NRestarts")])
    print("journal:", json.dumps(C.journal("m1", since)))
    show(["sh", "-c", f"journalctl -u nca --no-pager -o short-monotonic --utc --since '{since} UTC' | grep -i 'stopping\\|stopped\\|started\\|nca daemon' | head -20"])
    C.compare(before, after, "smoke step 1", 1)
    C.RESULTS["meta"] = {"W": W, "load_start": load0, "load_end": C.load(), "timings": {"restart_return_s": t_ret, "running_s": t_run, "write": r}}
    C.save()
    bad = [x for x in C.RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in C.RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("  FAIL", x["name"])
    print("RESULT " + ("PASS" if not bad else "FAIL"))
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        import traceback
        print("HARNESS ERROR: " + "".join(traceback.format_exc()))
        C.save()
        sys.exit(3)
