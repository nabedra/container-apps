#!/usr/bin/env python3
"""IDM-001 (`nca setup` run twice changes nothing) on a GitHub-hosted runner: the runner itself is the machine.
A copy of ../check.py changed for the runner. Expectations: EXPECTED.md, fixed before the first dispatch.

    check.py product BINARY OUTDIR
    check.py control BINARY OUTDIR

`m1` is the runner. It records; each line `CHECK ... true|false` is one comparison. It gives no verdict.
"""
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../../shared"))
sys.path.insert(0, SHARED)

WORK = os.path.expanduser("~/idm001-work")  # holds the admin key; outside the checkout and RECORD_OUT
os.environ.update(FIX_WORK=WORK, PYTHONDONTWRITEBYTECODE="1",
                  NCA_FIXTURE_IMAGE="127.0.0.1:5000/live/busybox:stable")
HOSTNAME = open("/proc/sys/kernel/hostname").read().strip()
ADDRESS = None  # the address the runner advertises, known after the first `nca setup`

from clients import Direct, app, deploy, wait_ready  # noqa: E402

W = 90
SECRET = re.compile(r"nca_v1\.[A-Za-z0-9_.=-]{8,}|ncaj_[A-Za-z0-9_=-]{8,}|ncal_[A-Za-z0-9_-]{8,}")
PLAIN = ("machine_id", "install_id", "cluster_id", "block", "advertise")
MATERIAL = ("cert.pem", "key.pem", "ca.pem", "ca.key", "worker_ca.pem", "worker_ca.key", "data_key",
            "worker_secret_cache_key")

MODE, BINARY, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
RESULTS = {"mode": MODE, "checks": [], "runs": [], "windows": {}, "snapshots": {}}
LOG = None


def scrub(text):
    return SECRET.sub("<redacted>", text)


def say(*parts):
    line = scrub(" ".join(str(p) for p in parts))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        f.write(scrub(json.dumps(RESULTS, indent=1, default=str)))


def check(tag, ident, what, ok, **data):
    RESULTS["checks"].append({"tag": tag, "id": ident, "what": what, "ok": bool(ok), **data})
    detail = "" if ok else " " + json.dumps(data, default=str)[:1500]
    say(f"CHECK {tag} {ident} {what}: {'true' if ok else 'false'}{detail}")


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def mx(m, *cmd, input="", timeout=200):
    """A command on the machine under test, the runner, as root (`sudo`)."""
    assert m == "m1", m
    r = subprocess.run(["sudo", "timeout", str(timeout - 10), *cmd], input=input, capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def must(result, what):
    rc, out, err = result
    if rc != 0:
        say(f"HARNESS: {what} exit {rc}: {out[-1500:]} {err[-1500:]}")
        save()
        sys.exit(3)
    return out


READ = r"""
for f in /etc/nca/config.json /etc/systemd/system/nca.service; do
  if [ -e "$f" ]; then echo "FILE|$f|$(stat -c '%a|%u:%g|%i|%s|%.9Y' "$f")|$(sha256sum <"$f" | cut -c1-64)"; else echo "FILE|$f|MISSING"; fi
done
systemctl list-unit-files 'nca*' --no-legend --no-pager | awk '{$1=$1; print "UNITFILE|" $0}'
find /etc/systemd /usr/lib/systemd /run/systemd -name 'nca*' 2>/dev/null | sort | sed 's/^/FOUND|/'
echo "BIN|$(sha256sum /usr/local/bin/nca | cut -c1-64)"
systemctl show nca -p MainPID -p NRestarts -p ActiveState -p SubState -p InvocationID -p ExecMainStartTimestampMonotonic | sed 's/^/UNIT|/'
echo "SHOWPID|$(systemctl show -p MainPID nca)"
pid=$(systemctl show nca -P MainPID)
[ "$pid" = 0 ] || echo "UNIT|StartTicks=$(sed 's/.*) //' /proc/$pid/stat | cut -d' ' -f20)"
db=/var/lib/nca/local.db
if [ -f $db ]; then
  q() { sqlite3 -cmd '.timeout 5000' -readonly $db "$1"; }
  for k in $(q "select key from identity order by key"); do
    case "$k" in
      machine_id|install_id|cluster_id|block|advertise) echo "IDENT|$k|$(q "select cast(value as text) from identity where key='$k'")" ;;
      *) echo "IDENT|$k|sha256:$(q "select hex(value) from identity where key='$k'" | sha256sum | cut -c1-16)" ;;
    esac
  done
  echo "CERTDER|$(q "select cast(value as text) from identity where key='cert.pem'" | openssl x509 -noout -fingerprint -sha256)"
fi
if [ -f /var/lib/nca/state.db ]; then
  sqlite3 -cmd '.timeout 5000' -readonly /var/lib/nca/state.db "select 'ROW|'||id||'|'||coalesce(install_id,'')||'|'||state||'|'||joined||'|'||coalesce(block,'')||'|'||changed_at from machine order by id"
fi
if [ -d /var/lib/nca/tls ]; then
  echo "TLSDIR|present"
  find /var/lib/nca/tls -type f | sort | while read -r f; do echo "TLS|$f|$(stat -c %a "$f")|$(sha256sum <"$f" | cut -c1-64)"; done
fi
find /var/lib/nca -maxdepth 4 -type f \( -name '*.pem' -o -name '*.crt' -o -name '*.key' -o -name '*.cert' \) | sort |
  while read -r f; do echo "PEM|$f|$(sha256sum <"$f" | cut -c1-64)"; done
ids=$(docker ps -aq --no-trunc)
[ -z "$ids" ] || docker inspect --format 'CTR|{{.Id}}|{{.Name}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.Pid}}|{{.RestartCount}}' $ids | sort
echo END
"""


def read_machine(m):
    out = must(mx(m, "bash", "-s", input=READ), f"reading {m}")
    s = {"files": {}, "unitfile": [], "found": [], "unit": {}, "ident": {}, "rows": [], "tls": [], "tlsdir": "absent",
         "pem": [], "containers": [], "certder": None, "showpid": None, "bin": None}
    lines = out.splitlines()
    if "END" not in lines:
        say(f"HARNESS: the read of {m} is incomplete: {out[-800:]}")
        sys.exit(3)
    for line in lines:
        kind, _, rest = line.partition("|")
        p = rest.split("|")
        if kind == "FILE":
            s["files"][p[0]] = ({"missing": True} if p[1] == "MISSING" else
                                dict(zip(("mode", "owner", "inode", "size", "mtime", "sha256"), p[1:])))
        elif kind == "UNITFILE":
            s["unitfile"].append(rest)
        elif kind == "FOUND":
            s["found"].append(rest)
        elif kind == "BIN":
            s["bin"] = rest
        elif kind == "UNIT":
            k, _, v = rest.partition("=")
            s["unit"][k] = v
        elif kind == "SHOWPID":
            s["showpid"] = rest
        elif kind == "IDENT":
            s["ident"][p[0]] = p[1]
        elif kind == "CERTDER":
            s["certder"] = rest
        elif kind == "ROW":
            s["rows"].append(p)
        elif kind == "TLSDIR":
            s["tlsdir"] = rest
        elif kind == "TLS":
            s["tls"].append(p)
        elif kind == "PEM":
            s["pem"].append(p)
        elif kind == "CTR":
            s["containers"].append(dict(zip(("id", "name", "status", "started", "pid", "restarts"), p)))
    return s


def presented(m):
    try:
        return sha(ssl.PEM_cert_to_DER_cert(ssl.get_server_certificate((ADDRESS, 7400), timeout=10)))
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}: {e}"


def daemon_events(m):
    out = must(mx(m, "nca", "--json", "events", "--daemon", "--limit", "100000"), f"daemon events of {m}")
    return json.loads(out)


def snap(tag, m, present=True):
    """The target machine and what the cluster holds (read through m1)."""
    direct = Direct.from_env()
    s = read_machine(m)
    s["load"] = open("/proc/loadavg").read().split()[0]
    s["presented"] = presented(m) if present else None
    s["machines"] = sorted(({k: x.get(k) for k in ("id", "role", "state", "address")}
                            for x in direct.json("GET", "/v3/machines")["items"]), key=lambda x: str(x["id"]))
    s["events"] = direct.events()
    s["daemon_events"] = daemon_events(m) if present else None
    s["state_rows"] = s["rows"] if m == "m1" else read_machine("m1")["rows"]
    RESULTS["snapshots"][tag] = s
    save()
    return s


def items(listing):
    return listing.get("items", []) if isinstance(listing, dict) else (listing or [])


def brief_events(events):
    return [(e.get("cursor", e.get("id")), e.get("type")) for e in events]


def config_of(m):
    return json.loads(must(mx(m, "cat", "/etc/nca/config.json"), f"config of {m}"))


EDITS = {}


def edit(m, key):
    cfg = config_of(m)
    old = cfg[key]
    cfg[key] = {**old, "secs": old["secs"] + 1}
    must(mx(m, "sh", "-c", "cat > /etc/nca/config.json", input=json.dumps(cfg, indent=2)), f"editing {m}")
    EDITS.setdefault(m, {})[key] = cfg[key]
    say(f"EDIT {m} config.json {key}: {old} -> {cfg[key]} (written in place by the operator)")


def nca_setup(tag, m):
    started = time.monotonic()
    rc, out, err = mx(m, "nca", "setup", input="")
    seconds = round(time.monotonic() - started, 2)
    rec = {"tag": tag, "machine": m, "command": "nca setup", "rc": rc, "stdout": scrub(out), "stderr": scrub(err),
           "seconds": seconds, "load": open("/proc/loadavg").read().split()[0]}
    RESULTS["runs"].append(rec)
    say(f"RUN {tag}: `nca setup` on {m}: exit {rc} in {seconds} s (load {rec['load']}); "
        f"stdout={json.dumps(rec['stdout'])} stderr={json.dumps(rec['stderr'])}")
    return rec


FIRST_UNIT = {}


def compare(tag, m, b, a, run=None, cluster_id=None):
    """E1 to E11 and E13 between the snapshots before and after. With `run` None it is a control window."""
    cfg, unit = "/etc/nca/config.json", "/etc/systemd/system/nca.service"
    if run is not None:
        check(tag, "E1", "exit 0", run["rc"] == 0, rc=run["rc"], stderr=run["stderr"])
        check(tag, "E2", f"stdout names the cluster (name \"{HOSTNAME}\" and its id)",
              bool(cluster_id) and cluster_id in run["stdout"] and f'"{HOSTNAME}"' in run["stdout"],
              stdout=run["stdout"], cluster_id=cluster_id)
    one = (len(a["unitfile"]) == 1 and a["unitfile"][0].split()[0] == "nca.service" and a["unitfile"] == b["unitfile"]
           and a["found"] == b["found"])
    check(tag, "E3", "list-unit-files 'nca*' lists one unit, nca.service, as before", one, before=b["unitfile"],
          after=a["unitfile"], found_before=b["found"], found_after=a["found"])
    key = lambda s, f: {k: s["files"][f].get(k) for k in ("mode", "owner", "sha256")}  # noqa: E731
    check(tag, "E4", "nca.service byte-identical (before, and the first)",
          key(b, unit) == key(a, unit) and a["files"][unit].get("sha256") == FIRST_UNIT.get(m),
          before=key(b, unit), after=key(a, unit), first=FIRST_UNIT.get(m))
    check(tag, "E4r", "nca.service inode and mtime unchanged (reported)",
          all(b["files"][unit].get(k) == a["files"][unit].get(k) for k in ("inode", "mtime")))
    now = config_of(m)
    edited = {k: now.get(k) for k in EDITS.get(m, {})}
    check(tag, "E5", "config.json unchanged and holds the operator's edits",
          key(b, cfg) == key(a, cfg) and edited == EDITS.get(m, {}), before=key(b, cfg), after=key(a, cfg),
          edited=EDITS.get(m, {}), found=edited)
    check(tag, "E5r", "config.json inode, size, mtime unchanged (reported)",
          all(b["files"][cfg].get(k) == a["files"][cfg].get(k) for k in ("inode", "size", "mtime")))
    keys = ("MainPID", "StartTicks", "InvocationID", "NRestarts", "ExecMainStartTimestampMonotonic")
    check(tag, "E6", "daemon not restarted: same MainPID, start time, invocation",
          all(b["unit"].get(k) == a["unit"].get(k) for k in keys) and a["unit"].get("MainPID") not in (None, "0")
          and a["unit"].get("ActiveState") == "active",
          before={k: b["unit"].get(k) for k in keys}, after={k: a["unit"].get(k) for k in keys},
          state=a["unit"].get("ActiveState"))
    plain = {k: (b["ident"].get(k), a["ident"].get(k)) for k in PLAIN}
    check(tag, "E7", "cluster id, machine id, address block (install id, advertise) unchanged",
          all(x == y for x, y in plain.values()) and all(a["ident"].get(k) for k in ("cluster_id", "machine_id", "block")),
          values=plain)
    mat = {k: (b["ident"].get(k), a["ident"].get(k)) for k in MATERIAL if k in b["ident"] or k in a["ident"]}
    check(tag, "E8", "certificates and keys unchanged (tls/, pem files, local.db, the one on 7400)",
          b["tlsdir"] == a["tlsdir"] and b["tls"] == a["tls"] and b["pem"] == a["pem"] and b["certder"] == a["certder"]
          and {"cert.pem", "key.pem", "ca.pem"} <= set(mat) and all(x == y for x, y in mat.values())
          and b["presented"] == a["presented"] and not str(a["presented"]).startswith("error"),
          tls=(b["tls"], a["tls"]), material=mat, certder=(b["certder"], a["certder"]),
          presented=(b["presented"], a["presented"]))
    check(tag, "E9", "containers (id, name, status, StartedAt, Pid, RestartCount) unchanged",
          b["containers"] == a["containers"], before=b["containers"], after=a["containers"])
    row = lambda rows: [r[:5] for r in rows]  # noqa: E731
    check(tag, "E10", "no machine record added: /v3/machines and state.db machine rows equal",
          b["machines"] == a["machines"] and row(b["state_rows"]) == row(a["state_rows"]) and a["state_rows"],
          machines=(b["machines"], a["machines"]), rows=(b["state_rows"], a["state_rows"]))
    check(tag, "E10r", "state.db machine rows, changed_at too (reported)", b["state_rows"] == a["state_rows"])
    old, new = brief_events(b["events"]), brief_events(a["events"])
    check(tag, "E11", f"no cluster event added: {len(old)} before, {len(new)} after",
          old == new and len(old) > 0, added=[x for x in new if x not in old], count=(len(old), len(new)))
    dold, dnew = brief_events(items(b["daemon_events"])), brief_events(items(a["daemon_events"]))
    check(tag, "E11d", f"no daemon event added on {m}: {len(dold)} before, {len(dnew)} after", dold == dnew,
          added=[x for x in dnew if x not in dold])
    check(tag, "E13", "binary at /usr/local/bin/nca is the build's", a["bin"] == b["bin"] == RESULTS["binary_sha256"],
          found=a["bin"])


def shown(tag):
    """The record's own commands, as it writes them, with what they print."""
    for cmd in (["sudo", "sha256sum", "/etc/systemd/system/nca.service", "/etc/nca/config.json"],
                ["systemctl", "show", "-p", "MainPID", "nca"],
                ["systemctl", "list-unit-files", "nca*", "--no-pager"]):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        shell = " ".join(f"'{c}'" if "*" in c else c for c in cmd)
        say(f"RESULT {tag}: $ {shell}   (exit {r.returncode})")
        for line in (r.stdout + r.stderr).splitlines():
            if line.strip():
                say(f"RESULT {tag}:   {line}")
        RESULTS.setdefault("shown", []).append({"tag": tag, "command": shell, "rc": r.returncode,
                                                "output": scrub(r.stdout + r.stderr)})


def window(tag, m, run=True, cluster_id=None):
    b = snap(tag + "-before", m)
    say(f"PID {tag} before: {b['showpid']}; unit sha256 {b['files']['/etc/systemd/system/nca.service'].get('sha256')}; "
        f"config sha256 {b['files']['/etc/nca/config.json'].get('sha256')}; {len(b['containers'])} containers, "
        f"{len(b['events'])} cluster events")
    rec = nca_setup(tag, m) if run else None
    if not run:
        say(f"WINDOW {tag}: nothing is done for {W} s on {m} ({uptime()})")
    time.sleep(W)
    a = snap(tag + "-after", m)
    if run:
        shown(tag + "-after")
    say(f"PID {tag} after:  {a['showpid']}; unit sha256 {a['files']['/etc/systemd/system/nca.service'].get('sha256')}; "
        f"config sha256 {a['files']['/etc/nca/config.json'].get('sha256')}; {len(a['containers'])} containers, "
        f"{len(a['events'])} cluster events")
    if run:
        compare(tag, m, b, a, rec, cluster_id)
    else:
        added = [x for x in brief_events(a["events"]) if x not in brief_events(b["events"])]
        dadded = [x for x in brief_events(items(a["daemon_events"])) if x not in brief_events(items(b["daemon_events"]))]
        RESULTS["windows"][tag] = {"events_added": added, "daemon_events_added": dadded,
                                   "containers_equal": a["containers"] == b["containers"]}
        say(f"WINDOW {tag} (no setup): cluster events added {added}; daemon events added {dadded}; "
            f"containers equal {a['containers'] == b['containers']}")
    save()
    return b, a


def wait_socket(m):
    for _ in range(60):
        if mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0:
            return
        time.sleep(1)


def first_setup():
    global ADDRESS
    started = time.monotonic()
    rc, out, err = mx("m1", "nca", "setup", timeout=600)
    say(f"FIRST `sudo nca setup`: exit {rc} in {time.monotonic() - started:.2f} s")
    say("FIRST", scrub(out.strip()), scrub(err.strip()))
    if rc != 0:
        say(f"HARNESS OR PRODUCT: the first nca setup exit {rc}")
        save()
        sys.exit(3)
    key = re.search(r"nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+", out)
    if not key:
        say("HARNESS: the first nca setup printed no API key")
        sys.exit(3)
    with open(os.open(os.path.join(WORK, "api_key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(key.group(0) + "\n")
    wait_socket("m1")
    s = read_machine("m1")
    ADDRESS = s["ident"]["advertise"].rsplit(":", 1)[0]
    os.environ["FIX_CONTROLLERS"] = ADDRESS
    say(f"the runner advertises {s['ident']['advertise']}; its host name is {HOSTNAME!r}")
    for _ in range(60):
        try:
            Direct.from_env().json("GET", "/v3/machines")
            break
        except Exception:  # noqa: BLE001
            time.sleep(2)
    say("settle 60 s")
    time.sleep(60)
    s = read_machine("m1")
    FIRST_UNIT["m1"] = s["files"]["/etc/systemd/system/nca.service"]["sha256"]
    cid = s["ident"]["cluster_id"]
    printed = re.search(r"cluster\s+(\S+) \(id ([0-9a-f-]+)\)", out)
    say(f"the first setup printed cluster name {printed and printed.group(1)} id {printed and printed.group(2)}; "
        f"local.db cluster_id {cid}")
    say("unit files after the first setup:", s["unitfile"], s["found"])
    say("config.json sha256 as written:", s["files"]["/etc/nca/config.json"]["sha256"])
    shown("first-setup")
    return cid, s


def deploy_and_wait(name, **more):
    direct = Direct.from_env()
    a = direct.request("POST", "/v3/deploy", deploy(app(name, scale=2, **more)))
    say(f"POST /v3/deploy {name} scale 2 {more}: {a['status']}")
    if a["status"] >= 300:
        say(a["body"][:800])
        sys.exit(3)
    done = wait_ready(lambda meth, p: direct.request(meth, p), a["json"]["id"], timeout=240)
    state = (done["json"] or {}).get("state")
    say(f"deployment of {name}: {state}")
    if state != "ready":
        sys.exit(3)


def pods(name):
    out = must(mx("m1", "nca", "--json", "app", "pods", name), f"pods of {name}")
    got = [(p.get("id"), p.get("state"), p.get("ready"), p.get("machine_id")) for p in items(json.loads(out))]
    say(f"pods of {name}: {got}")
    return got


def instances(tag, m, expected_names, s):
    found = [c["name"].lstrip("/") for c in s["containers"] if c["status"] == "running"]
    ok = all(sum(1 for n in found if n.startswith(f"nca-{a}-")) == 2 for a in expected_names)
    check(tag, "F", f"{m} holds 2 running instances of {', '.join(expected_names)}", ok, running=found)


def before_setup():
    """What the runner holds of NCA before the first `nca setup`."""
    rc, out, err = mx("m1", "bash", "-c",
                      "echo \"units: $(find /etc/systemd /usr/lib/systemd /run/systemd -name 'nca*' 2>/dev/null | tr '\\n' ' ')\"; "
                      "for p in /etc/nca /var/lib/nca /run/nca; do [ -e $p ] && echo \"$p: present\" || echo \"$p: absent\"; done; "
                      "echo \"containers: $(docker ps -a --format '{{.Names}}' | sort | tr '\\n' ' ')\"")
    say("BEFORE the first setup:", (out + err).strip().replace("\n", "; "))


def product():
    before_setup()
    say("PART 1:", uptime())
    cid, _ = first_setup()
    edit("m1", "housekeeping_interval")
    shown("before-run2")
    window("c0", "m1", run=False)
    window("m1-run2", "m1", cluster_id=cid)
    say("PART 2:", uptime())
    deploy_and_wait("web")
    pods("web")
    say("settle 30 s")
    time.sleep(30)
    edit("m1", "resync_interval")
    b, _ = window("c1", "m1", run=False)
    instances("c1", "m1", ["web"], b)
    b, _ = window("m1-run3", "m1", cluster_id=cid)
    instances("m1-run3", "m1", ["web"], b)
    edit("m1", "reschedule_delay")
    window("m1-run4", "m1", cluster_id=cid)

    say("PART 5 (recorded, not judged):", uptime())
    must(mx("m1", "systemctl", "stop", "nca"), "stopping the daemon")
    time.sleep(10)
    b = read_machine("m1")
    rec = nca_setup("m1-stopped", "m1")
    wait_socket("m1")
    time.sleep(W)
    a = read_machine("m1")
    recorded = {
        "rc": rec["rc"], "stdout": rec["stdout"], "stderr": rec["stderr"],
        "pid_before": b["unit"].get("MainPID"), "pid_after": a["unit"].get("MainPID"),
        "state_before": b["unit"].get("ActiveState"), "state_after": a["unit"].get("ActiveState"),
        "unit_same": b["files"]["/etc/systemd/system/nca.service"] == a["files"]["/etc/systemd/system/nca.service"],
        "config_same": b["files"]["/etc/nca/config.json"] == a["files"]["/etc/nca/config.json"],
        "containers_same": b["containers"] == a["containers"], "ident_same_material":
        all(b["ident"].get(k) == a["ident"].get(k) for k in (*PLAIN, *MATERIAL))}
    RESULTS["stopped_daemon"] = recorded
    say("RECORDED daemon stopped, then `sudo nca setup`:", json.dumps(recorded))


def control():
    before_setup()
    cid, first = first_setup()
    edit("m1", "housekeeping_interval")
    shown("before-run2")
    window("control-run2", "m1", cluster_id=cid)
    say("config.json sha256 as first written:", first["files"]["/etc/nca/config.json"]["sha256"])
    now = config_of("m1")
    say("CONTROL housekeeping_interval after the control's second setup:", now.get("housekeeping_interval"))


def main():
    global LOG
    os.makedirs(OUT, exist_ok=True)
    os.makedirs(WORK, mode=0o700, exist_ok=True)
    LOG = open(os.path.join(OUT, "run.log"), "w")
    with open(BINARY, "rb") as f:
        RESULTS["binary_sha256"] = sha(f.read())
    version = subprocess.run([BINARY, "version"], capture_output=True, text=True).stdout.strip()
    say(f"IDM-001 {MODE}: binary {BINARY} sha256 {RESULTS['binary_sha256']}; `nca version`: {version!r}; W={W} s")
    say("START:", uptime())
    try:
        {"product": product, "control": control}[MODE]()
    except Exception:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR:", traceback.format_exc())
        save()
        return 3
    say("END:", uptime())
    bad = [c for c in RESULTS["checks"] if not c["ok"] and not c["id"].endswith("r")]
    say(f"SUMMARY {MODE}: {len(RESULTS['checks'])} comparisons; false (not counting reported ones): {len(bad)}")
    for c in bad:
        say(f"  false: {c['tag']} {c['id']} {c['what']}")
    save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
