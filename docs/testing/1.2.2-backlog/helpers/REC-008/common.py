#!/usr/bin/env python3
"""Shared parts of the REC-008 check (a removed machine cleans up and stops when it returns).

Everything runs on the WSL host with `docker exec` into the machine containers, so it works whatever happens to a
machine's daemon, network or inner Docker. Nothing here prints or logs the API key, a join token or a private key.

M, the machine under test, is set with `set_machine("m3")` (a worker) or `set_machine("m2")` (a controller and voter).
What M writes about itself (units in its writable layer, so they survive the stop and start of the machine container):

  rec008-sampler  once a second: `T <epoch>`, `docker ps` and `docker ps -a` each with its exit code, the number of TCP
                  listeners on port 7400
  rec008-events   `docker events` as JSON
  rec008-journal  the daemon's journal of this boot (`short-unix`)
  rec008-cut      applies the voter cut at boot (before docker and nca) when a flag file exists
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import lib  # noqa: E402
import live  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

M = "m3"
LOGDIR = "/var/log/rec008"
FLAG = "/etc/rec008/cut.enabled"
CERTDIR = "/root/rec008"
PLAIN = "rec008-plain"
TERM_APP = "term"
STUB_APP = "stubborn"
LABEL = ("rec008", "<run name>")  # the machine under test carries rec008=<run name>; the apps require it
GONE_LINE = "removed from the cluster: removing all nca containers"  # daemon/src/machine/view.rs:1712


def set_machine(m):
    global M
    M = m


def ip_of(m):
    return live.ip_of(m)


# ---------------------------------------------------------------------------------------------- units on M

CUT_SH = r"""#!/bin/sh
# rec008-cut.sh arm | apply [who] | lift | status
# The voter cut: for every address in /etc/rec008/cut.ips, drop every packet from it (INPUT) and to it (OUTPUT) in this
# machine's own network namespace. `apply` does nothing unless the flag file exists; the unit rec008-cut runs it at boot,
# before docker.service and nca.service, so the cut is in place before the daemon starts.
mkdir -p /var/log/rec008 /etc/rec008
case "$1" in
arm) touch /etc/rec008/cut.enabled ;;
apply)
  [ -e /etc/rec008/cut.enabled ] || { echo "no flag, nothing applied"; exit 0; }
  for ip in $(cat /etc/rec008/cut.ips); do
    iptables -C INPUT -s $ip -j DROP 2>/dev/null || iptables -I INPUT -s $ip -j DROP
    iptables -C OUTPUT -d $ip -j DROP 2>/dev/null || iptables -I OUTPUT -d $ip -j DROP
  done
  echo "$(date +%s.%N) applied by ${2:-?}" | tee -a /var/log/rec008/cut.log
  ;;
lift)
  echo "LIFT_BEGIN $(date +%s.%N)"
  rm -f /etc/rec008/cut.enabled
  for ip in $(cat /etc/rec008/cut.ips); do
    while iptables -C INPUT -s $ip -j DROP 2>/dev/null; do iptables -D INPUT -s $ip -j DROP; done
    while iptables -C OUTPUT -d $ip -j DROP 2>/dev/null; do iptables -D OUTPUT -d $ip -j DROP; done
  done
  echo "LIFT_END $(date +%s.%N)"
  echo "$(date +%s.%N) lifted" >> /var/log/rec008/cut.log
  ;;
status)
  iptables -nvxL INPUT; iptables -nvxL OUTPUT ;;
esac
"""

SAMPLER_SH = r"""#!/bin/sh
# One sample per second: `T <epoch>`; `RC R <exit code of docker ps>` and one `R` line per running container;
# `RC A <exit code of docker ps -a>` and one `A` line per container; `P7400 <n>` the TCP listeners on port 7400.
# A non-zero exit code keeps the text of the error as `ERR` lines.
while :; do
  echo "T $(date +%s.%N)"
  out=$(docker ps --no-trunc --format 'R {{.ID}} {{.Names}} nca={{if or (.Label "nca.alloc") (.Label "nca.op")}}1{{else}}0{{end}}' 2>&1); rc=$?
  echo "RC R $rc"
  if [ $rc -eq 0 ]; then [ -n "$out" ] && echo "$out"; else echo "$out" | sed 's/^/ERR /'; fi
  out=$(docker ps -a --no-trunc --format 'A {{.ID}} {{.State}} {{.Names}} nca={{if or (.Label "nca.alloc") (.Label "nca.op")}}1{{else}}0{{end}}' 2>&1); rc=$?
  echo "RC A $rc"
  if [ $rc -eq 0 ]; then [ -n "$out" ] && echo "$out"; else echo "$out" | sed 's/^/ERR /'; fi
  echo "P7400 $(ss -Hltn 'sport = :7400' | wc -l)"
  sleep 1
done
"""

UNITS = {
    "/etc/systemd/system/rec008-cut.service": """[Unit]
Description=REC-008 voter cut at boot
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target docker.service nca.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/rec008-cut.sh apply boot

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec008-sampler.service": """[Unit]
Description=REC-008 container sampler
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
ExecStart=/bin/sh /usr/local/bin/rec008-sampler.sh
StandardOutput=append:/var/log/rec008/samples.txt
StandardError=append:/var/log/rec008/samples.txt
Restart=always

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec008-journal.service": """[Unit]
Description=REC-008 daemon journal of this boot
Before=nca.service

[Service]
ExecStart=/usr/bin/journalctl -b -u nca -n all -f -o short-unix --no-pager
StandardOutput=append:/var/log/rec008/nca.log
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec008-events.service": """[Unit]
Description=REC-008 docker events
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
ExecStart=/usr/bin/docker events --format '{{json .}}'
StandardOutput=append:/var/log/rec008/events.jsonl
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
}


def mx(machine, *cmd, **kw):
    return live.mx(machine, *cmd, **kw)


def put(machine, path, text, mode="644"):
    live.mx(machine, "sh", "-c", f"mkdir -p $(dirname {path}); cat > {path}; chmod {mode} {path}", input=text)


def units_installed(machine):
    r = run(machine, "test", "-e", "/etc/systemd/system/rec008-sampler.service")
    return r["rc"] == 0


def install_units(machine, cut_voters):
    """Install the four units on `machine`. `cut_voters` are the machines the cut drops (never the machine itself)."""
    live.mx(machine, "mkdir", "-p", LOGDIR, "/etc/rec008")
    put(machine, "/usr/local/bin/rec008-cut.sh", CUT_SH, "755")
    put(machine, "/usr/local/bin/rec008-sampler.sh", SAMPLER_SH, "755")
    put(machine, "/etc/rec008/cut.ips", "".join(ip_of(v) + "\n" for v in cut_voters))
    for path, body in UNITS.items():
        put(machine, path, body)
    live.mx(machine, "systemctl", "daemon-reload")
    live.mx(machine, "systemctl", "enable", "rec008-cut.service")
    live.mx(machine, "systemctl", "enable", "--now", "rec008-events.service", "rec008-sampler.service", "rec008-journal.service")


def clear_logs(machine):
    run(machine, "sh", "-c", f": > {LOGDIR}/samples.txt; : > {LOGDIR}/events.jsonl; : > {LOGDIR}/nca.log; : > {LOGDIR}/cut.log")


def pull(machine, path):
    return live.mx(machine, "cat", path, check=False)


# ---------------------------------------------------------------------------------------------- running things

def run(machine, *cmd, timeout=90, input=None):
    t = time.time()
    try:
        r = subprocess.run(["docker", "exec", "-i", live.container(machine), *cmd], capture_output=True, text=True, timeout=timeout, input=input)
        return {"rc": r.returncode, "out": r.stdout.strip(), "err": r.stderr.strip(), "t0": t, "t1": time.time()}
    except subprocess.TimeoutExpired:
        return {"rc": None, "out": "", "err": f"timed out after {timeout} s", "t0": t, "t1": time.time()}


def sh(machine, script, timeout=90):
    return run(machine, "sh", "-c", script, timeout=timeout)


def nca(machine, *args, timeout=60):
    r = run(machine, "nca", "--json", *args, timeout=timeout)
    try:
        r["json"] = json.loads(r["out"])
    except ValueError:
        r["json"] = None
    return r


def sdk(machine="m1", timeout="20s"):
    return Cluster(f"https://{ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout=timeout)


def machines(via="m1"):
    r = nca(via, "machines")
    return (r["json"] or {}).get("items", [])


def machine_record(m, via="m1"):
    """The record in `nca machines` whose address is machine m's (an id changes when a machine joins again)."""
    for rec in machines(via):
        if rec["address"].split(":")[0] == ip_of(m):
            return rec
    return None


def container_up(m):
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", live.container(m)], capture_output=True, text=True)
    return r.stdout.strip() == "true"


def docker_up(m):
    r = subprocess.run(["docker", "exec", live.container(m), "systemctl", "is-active", "docker"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "active"


def wait_docker(m, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if docker_up(m):
                return time.time()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return None


# ---------------------------------------------------------------------------------------------- the apps

def apps(value):
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    req = {LABEL[0]: value}
    # httpd (no -f) forks into the background; the shell stays PID 1.
    term = "trap 'exit 0' TERM; httpd -p 8080 -h /etc; while :; do sleep 1; done"
    stub = "trap '' TERM; httpd -p 8080 -h /etc; while :; do sleep 1; done"
    return [
        App(TERM_APP, image=img, port=8080, scale=2, reserved_cpu=0.05, reserved_memory="32Mi", command=["sh", "-c", term], requires=req),
        App(STUB_APP, image=img, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi", command=["sh", "-c", stub], requires=req),
    ]


def pods(c):
    out = {}
    for a in (TERM_APP, STUB_APP):
        out[a] = [lib.pod_row(p) for p in c.apps.pods(a)]
    return out


def ready_on(snap, machine_id):
    want = {TERM_APP: 2, STUB_APP: 1}
    for a, n in want.items():
        rows = [r for r in snap[a] if r["ready"] and r["machine_id"] == machine_id]
        if len(rows) != n:
            return False
    return True


def plain_create(m):
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    r = run(m, "docker", "inspect", "-f", "{{.Id}}", PLAIN)
    if r["rc"] == 0:
        return r["out"]
    r = run(m, "docker", "run", "-d", "--restart", "always", "--name", PLAIN, "--label", "rec008.plain=1", img, "sleep", "86400")
    if r["rc"] != 0:
        raise RuntimeError(f"plain container: {r['err']}")
    return run(m, "docker", "inspect", "-f", "{{.Id}}", PLAIN)["out"]


def save_identity(m):
    """Copy this machine's client certificate and key out of local.db, for peer calls after its removal."""
    script = (f"mkdir -p {CERTDIR} && chmod 700 {CERTDIR} && cd {CERTDIR} && "
              "for k in cert key; do sqlite3 -readonly /var/lib/nca/local.db "
              "\"select cast(value as text) from identity where key='$k.pem'\" > $k.pem; done; "
              "cp /var/lib/nca/tls/ca.pem ca.pem; chmod 600 *.pem; "
              "openssl x509 -in cert.pem -noout -subject -issuer")
    return sh(m, script)


# ---------------------------------------------------------------------------------------------- peer calls with M's certificate

# (method, path, body). Paths are the routes of daemon/src/api/peer.rs `routes()` (commit e7c08286).
PEER_ROUTES = [
    ("GET", "/peer/v1/ping", None),
    ("GET", "/peer/v1/view?machine={mid}&cursor=0&base=0&sections=0&reach=0", None),
    ("GET", "/peer/v1/view?machine={mid}&cursor=0&base=0&sections=0&reach=0&confirm=1", None),
    ("POST", "/peer/v1/status", "{}"),
    ("POST", "/peer/v1/propose", "{}"),
    ("POST", "/peer/v1/wake", "{}"),
    ("POST", "/peer/v1/overlay", "{}"),
    ("POST", "/peer/v1/assignment-secrets", "{}"),
    ("POST", "/peer/v1/ingress-certificate-keys", "{}"),
    ("POST", "/peer/v1/usage-report", "{}"),
    ("POST", "/peer/v1/authorization", "{}"),
    ("POST", "/peer/v1/raft", "{}"),
    ("GET", "/peer/v1/webhook-protocol", None),
    ("POST", "/peer/v1/usage", "{}"),
    ("POST", "/peer/v1/metric", "{}"),
    ("GET", "/peer/v1/instances/a/p/0/logs", None),
    ("POST", "/peer/v1/instances/a/p/0/exec", "{}"),
    ("GET", "/peer/v1/jobs/a/p/0/logs", None),
    ("GET", "/peer/v1/volumes/usage?app=a&name=n&scope=s", None),
    ("GET", "/peer/v1/termination", None),
    ("GET", "/peer/v1/admin/v3/machines", None),
]


def peer_matrix(m, mid_str, voters, version):
    """From inside machine m, every peer route of every voter, with m's own certificate. Returns rows
    {voter, method, path, status, body}. `status` is the HTTP code, 0 when the connection failed."""
    lines = []
    for v in voters:
        for method, path, body in PEER_ROUTES:
            p = path.format(mid=mid_str)
            data = "" if body is None else f"-H 'content-type: application/json' --data '{body}'"
            lines.append(
                f"printf '%s %s %s ' {v} {method} '{p}'; "
                f"code=$(curl -s -m 8 --cacert {CERTDIR}/ca.pem --cert {CERTDIR}/cert.pem --key {CERTDIR}/key.pem "
                f"-H 'x-nca-daemon-version: {version}' -X {method} {data} -o /tmp/rec008-body -w '%{{http_code}}' "
                f"'https://{ip_of(v)}:7400{p}'); "
                f"printf 'HTTP=%s ' \"$code\"; head -c 160 /tmp/rec008-body | tr '\\n' ' '; echo")
    r = sh(m, "\n".join(lines), timeout=600)
    rows = []
    for line in r["out"].splitlines():
        mm = re.match(r"(\S+) (\S+) (\S+) HTTP=(\d+) ?(.*)$", line)
        if mm:
            rows.append({"voter": mm.group(1), "method": mm.group(2), "path": mm.group(3), "body": mm.group(5).strip()[:200], "status": int(mm.group(4))})
        else:
            rows.append({"raw": line[:240], "status": None})
    return rows, r


# ---------------------------------------------------------------------------------------------- parsers

def is_nca(flag):
    """`nca=1`: the container has label `nca.alloc` (a workload) or `nca.op` (the ingress proxy and its DNS). The daemon lists a
    container as its own when any label key starts with `nca.` (`daemon/src/docker.rs:1498`, commit e7c08286); the workloads carry
    `nca.alloc` and the proxy only `nca.op` (the comment at `docker.rs:1470`). `inventory` keeps the full labels once per run."""
    return flag == "nca=1"


def parse_samples(text):
    out = []
    cur = None
    for line in text.splitlines():
        if line.startswith("T "):
            try:
                cur = {"t": float(line[2:]), "rc_r": None, "rc_a": None, "run": {}, "all": {}, "p7400": None, "err": []}
            except ValueError:
                cur = None
                continue
            out.append(cur)
        elif cur is None:
            continue
        elif line.startswith("RC R "):
            cur["rc_r"] = int(line.split()[2])
        elif line.startswith("RC A "):
            cur["rc_a"] = int(line.split()[2])
        elif line.startswith("R "):
            f = line.split(None, 3)
            cur["run"][f[1]] = {"name": f[2], "labels": f[3] if len(f) > 3 else ""}
        elif line.startswith("A "):
            f = line.split(None, 4)
            cur["all"][f[1]] = {"state": f[2], "name": f[3], "labels": f[4] if len(f) > 4 else ""}
        elif line.startswith("P7400 "):
            cur["p7400"] = int(line.split()[1])
        elif line.startswith("ERR "):
            cur["err"].append(line[4:200])
    return out


def nca_ids(sample, which):
    d = sample["run"] if which == "run" else sample["all"]
    return sorted(i for i, v in d.items() if is_nca(v["labels"]))


def parse_events(text):
    out = []
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e.get("id", e.get("Actor", {}).get("ID", "")),
                    "name": a.get("name", ""), "exit": a.get("exitCode"), "signal": a.get("signal"), "nca": any(k.startswith("nca.") for k in a)})
    return out


def parse_journal(text):
    """[(epoch, message)] from `journalctl -o short-unix`."""
    out = []
    for line in text.splitlines():
        mm = re.match(r"(\d+\.\d+) \S+ (\S+?)(?:\[\d+\])?: (.*)", line)
        if mm:
            out.append((float(mm.group(1)), mm.group(2), mm.group(3)))
    return out
