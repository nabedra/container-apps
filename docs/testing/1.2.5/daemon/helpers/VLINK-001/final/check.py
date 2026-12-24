#!/usr/bin/env python3
"""VLINK-001, "One command sets up the first machine and links the cluster to a website". Records what
happens; decides nothing. EXPECTED.md holds what counts. This is the final round's copy of the
second check's script, for a GitHub-hosted runner: runner.sh calls it. In every machine of check,
unlinked and control the firmware directory /sys/class/dmi/id is hidden before `nca` runs there.
Added for the final round: the cluster, the probe and the capture stay up until 16 minutes after the
`nca setup` of (2), with readings during that time (`hold`), a hash of /etc/docker/daemon.json around
each failing setup, and (5a) read once more for every link at the end.

    python3 check.py visible  BINARY     beside the pass criteria: one machine, firmware left visible
    python3 check.py check    BINARY     the whole record on the build under test (prefix nca-l1)
    python3 check.py unlinked BINARY     the cluster without a link of (4) (prefix nca-l1b)
    python3 check.py control  BINARY     (4) on the build of control.patch (prefix nca-l1c)
    python3 check.py compare  DIR DIR    two snapshots of listening sockets

Each run makes its cluster with helpers/shared/cluster.sh and removes it again. Results go to
~/nca127/live-PREFIX/vl1/ with credentials replaced; files that hold secrets go to vl1-raw/ there and
are deleted at the end.
"""
import collections
import gzip
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../../.."))
SHARED = os.path.join(ROOT, "docs/testing/1.2.5/daemon/helpers/shared")
sys.path.insert(0, SHARED)  # website.py and clients.py of the fixture
NCA127 = os.path.expanduser("~/nca127")
CLUSTERS = {"check": ("nca-l1", "172.31.181"), "unlinked": ("nca-l1b", "172.31.191"),
            "control": ("nca-l1c", "172.31.181"), "visible": ("nca-l1v", "172.31.171")}


# ── listening sockets ──

def normalize(lines, subnet):
    out = []
    for line in lines:
        match = re.match(r"^(\S+) (.*):([^: ]+) (\S+)$", line.strip())
        if not match:
            out.append(line.strip())
            continue
        proto, address, port, process = match.groups()
        address = address.replace(subnet + ".", "C.")
        if port.isdigit() and int(port) >= 32768:
            port = "eph"
        out.append(f"{proto} {address}:{port} {process}")
    return sorted(out)


def compare(first, second):
    """Per machine file: the lines only in one of the two, as multisets."""
    result = {}
    for name in sorted(os.listdir(first)):
        if not name.endswith(".norm"):
            continue
        a = collections.Counter(open(os.path.join(first, name)).read().splitlines())
        b = collections.Counter(open(os.path.join(second, name)).read().splitlines())
        result[name[:-5]] = {"only_first": sorted((a - b).elements()), "only_second": sorted((b - a).elements()),
                             "lines": [sum(a.values()), sum(b.values())]}
    return result


if sys.argv[1] == "compare":
    print(json.dumps(compare(sys.argv[2], sys.argv[3]), indent=1))
    sys.exit(0)

MODE, BINARY = sys.argv[1], os.path.abspath(sys.argv[2])
PREFIX, SUBNET = CLUSTERS[MODE]
WORK = os.path.join(NCA127, "live-" + PREFIX)
OUT, RAW = os.path.join(WORK, "vl1"), os.path.join(WORK, "vl1-raw")
os.environ.update(FIX_PREFIX=PREFIX, FIX_SUBNET=SUBNET, FIX_WORK=WORK, PYTHONDONTWRITEBYTECODE="1")
sys.dont_write_bytecode = True
os.umask(0o077)
for folder in (OUT, RAW):
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
TRANSCRIPT = open(os.path.join(OUT, "transcript.txt"), "w")
LOCK = threading.Lock()
PATTERNS = [(re.compile(r"nca_v1\.[A-Za-z0-9_.=-]+"), "<admin key>"), (re.compile(r"ncal_[A-Za-z0-9_-]+"), "<link token>"),
            (re.compile(r"ncaj_[A-Za-z0-9_=-]+"), "<join token>"), (re.compile(r"nca_tok_[A-Za-z0-9_-]+"), "<bearer>")]


def secret_values():
    """Codes and keys the websites hold: replaced in everything printed."""
    out = []
    web = os.path.join(WORK, "web")
    for name in (os.listdir(web) if os.path.isdir(web) else []):
        folder = os.path.join(web, name, "secrets")
        for file in (os.listdir(folder) if os.path.isdir(folder) else []):
            out.append(open(os.path.join(folder, file)).read().strip())
    return out


def redact(text):
    for pattern, with_ in PATTERNS:
        text = pattern.sub(with_, text)
    for value in secret_values():
        if value and value in text:
            text = text.replace(value, "<SECRET OF A LINK WAS HERE>")
    return text


def say(*parts):
    with LOCK:
        text = redact(" ".join(str(p) for p in parts))
        print(text, flush=True)
        TRANSCRIPT.write(text + "\n")
        TRANSCRIPT.flush()


def obs(*parts):
    say("OBS", *parts)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def head(title):
    say(f"\n======== {title}  [{time.strftime('%H:%M:%SZ', time.gmtime())}, {uptime().split('load average: ')[-1]}]")


def sh(command, timeout=600, stdin=None):
    """(exit, stdout+stderr, seconds)."""
    begin = time.monotonic()
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, errors="replace",
                              input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)
        rc, out = done.returncode, done.stdout + done.stderr
    except subprocess.TimeoutExpired:
        rc, out = 124, f"harness: no end within {timeout} s"
    return rc, out, time.monotonic() - begin


def fx(*args, timeout=900, show=False, check=False):
    rc, out, _ = sh(["bash", os.path.join(SHARED, "cluster.sh"), *args], timeout=timeout)
    if show or rc != 0:
        say(f"[cluster.sh {args[0]} {' '.join(a for a in args[1:])}] exit {rc}\n{out.rstrip()}")
    if check and rc != 0:
        raise RuntimeError(f"cluster.sh {args[0]} failed")
    return out


def dx(machine, *command, timeout=120):
    return sh(["docker", "exec", "-i", f"{PREFIX}-{machine}", *command], timeout=timeout)


def nca_json(machine, *args):
    rc, out, _ = dx(machine, "nca", "--json", *args)
    try:
        return json.loads(out)
    except ValueError:
        say(f"harness/product: nca --json {' '.join(args)} on {machine}: exit {rc}: {out[:600]}")
        return None


def items(value):
    if isinstance(value, dict):
        return value.get("items") or []
    return value or []


def keep(name, text):
    with open(os.path.join(RAW, name), "w") as file:
        file.write(text)


def wait_load():
    for i in range(61):
        if os.getloadavg()[0] < 8:
            obs("load below 8 before the counted part:", uptime())
            return
        if i == 0:
            say("waiting for a 1-minute load below 8:", uptime())
        if i < 60:
            time.sleep(30)
    obs("load NOT below 8 after 30 minutes, running anyway:", uptime())


SETUPS = [0]
HOLD_SECONDS = 16 * 60      # the watch lasts at least 15 minutes after the `nca setup` of (2)


def setup(machine, label=None, web="web", extra=()):
    """`cluster.sh setup`: (exit, raw output, seconds as the fixture measured around `nca setup`)."""
    args = ["setup", machine]
    if label:
        args += ["--token", label, "--web", web]
    if extra:
        args += ["--", *extra]
    rc, out, _ = sh(["bash", os.path.join(SHARED, "cluster.sh"), *args], timeout=400)
    say(f"[{machine}]$ nca setup{' <token ' + label + '>' if label else ''} {' '.join(extra)}\n{out.rstrip()}")
    with LOCK:
        SETUPS[0] += 1
        number = SETUPS[0]
    path = os.path.join(WORK, f"setup-{machine}.out")
    raw = open(path).read() if os.path.exists(path) else ""
    keep(f"setup-{number:02d}-{machine}.out", raw)
    match = re.search(r"exit (\d+) after ([0-9.]+) s", out)
    seconds = float(match.group(2)) if match else None
    if not match:
        obs("harness: cluster.sh setup printed no exit line, exit", rc)
    return rc, raw, seconds


def environment():
    for line in fx("env").splitlines():        # `export A=... B='x y'`, several on a line
        words = shlex.split(line)
        if words[:1] == ["export"]:
            os.environ.update(word.split("=", 1) for word in words[1:])


def residue(machine):
    return fx("residue", machine).strip()


def docker_diff(machine):
    return set(sh(["docker", "diff", f"{PREFIX}-{machine}"])[1].splitlines())


def listening(tag, machines=("m1", "m2", "m3")):
    folder = os.path.join(OUT, "listening-" + tag)
    os.makedirs(folder, exist_ok=True)
    for m in machines:
        lines = fx("listening", m).splitlines()
        open(os.path.join(folder, m + ".raw"), "w").write("\n".join(lines) + "\n")
        open(os.path.join(folder, m + ".norm"), "w").write("\n".join(normalize(lines, SUBNET)) + "\n")
        say(f"listening sockets of {m} ({tag}), normalized:\n  " + "\n  ".join(normalize(lines, SUBNET)))
    return folder


def open_ports(targets):
    out = {}
    for host, port in targets:
        try:
            socket.create_connection((host, port), timeout=3).close()
            out[f"{host}:{port}"] = "open"
        except OSError as error:
            out[f"{host}:{port}"] = type(error).__name__
    return out


def join(machine):
    out = fx("join", machine, "--role", "controller", timeout=400)
    say(f"[{machine}]$ nca join (after `nca machine invite --role controller` on m1)\n{out.rstrip()}")


def all_active(count):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        machines = items(nca_json("m1", "machines"))
        status = nca_json("m1", "cluster", "status") or {}
        if len(machines) == count and all(m.get("state") == "active" for m in machines) \
                and len(status.get("voter_ids") or []) == count:
            return True
        time.sleep(3)
    return False


def machines_of(machine="m1"):
    return sorted((m.get("id"), m.get("address"), m.get("role"), m.get("state"), m.get("raft_role"))
                  for m in items(nca_json(machine, "machines")))


def app_containers():
    out = {}
    for m in ("m1", "m2", "m3"):
        ids = dx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc")[1].split()
        rows = []
        for cid in ids:
            rows.append(dx(m, "docker", "inspect", "-f",
                           '{{index .Config.Labels "nca.alloc"}} {{.Id}} {{.State.StartedAt}} {{.State.Running}}',
                           cid)[1].strip())
        out[m] = sorted(rows)
    return out


def link_list(machine, tag):
    rc, table, _ = dx(machine, "nca", "link", "list")
    rc2, data, _ = dx(machine, "nca", "--json", "link", "list")
    keep(f"link-list-{tag}-{machine}.txt", table + "\n" + data)
    try:
        rows = items(json.loads(data))
    except ValueError:
        rows = []
    say(f"[{machine}]$ nca link list   (exit {rc})\n{table.rstrip()}")
    return rows


def calls_of(web, label):
    return web.calls(label=label)


def after_first_answer(web, label, since_t=None):
    first = web.state()["links"][label]["first_ok_ms"]
    calls = calls_of(web, label)
    later = [c for c in calls if first and c["t"] > first and (since_t is None or c["t"] > since_t)]
    return {"first_ok_ms": first, "calls_total": len(calls), "calls_after": len(later),
            "check_calls_after": sum(c["kind"] == "check" for c in later),
            "with_code_field": sum(bool(c.get("has_code")) for c in later),
            "mentioning_a_token": sum(bool(c.get("mentions_token")) for c in later),
            "mentioning_a_code_elsewhere": sum(bool(c.get("mentions_code_elsewhere")) for c in later),
            "before_first_answer": [{"kind": c["kind"], "has_code": c.get("has_code"), "key_len": c.get("key_len"),
                                     "status": (c.get("sent") or {}).get("status")}
                                    for c in calls if not first or c["t"] <= first]}


def brief(calls):
    return [{k: c.get(k) for k in ("seq", "kind", "link", "peer", "has_code", "key_len", "refused", "cert", "error",
                                   "version", "cluster_id") if c.get(k) is not None}
            | {"status": (c.get("sent") or {}).get("status")} for c in calls]


def section(function):
    try:
        function()
    except Exception:
        obs("harness: the section ended with an error:\n" + traceback.format_exc())


def hide_firmware(machine):
    """An empty read-only directory over the runner's firmware, which the container otherwise sees."""
    rc, out, _ = dx(machine, "sh", "-ec",
                    'if [ -e /sys/hypervisor/uuid ]; then mount -t tmpfs -o ro,size=4k tmpfs /sys/hypervisor; fi\n'
                    'mount -t tmpfs -o ro,size=4k tmpfs /sys/class/dmi/id\n'
                    'echo "entries of /sys/class/dmi/id: $(ls -A /sys/class/dmi/id | wc -l); /sys/hypervisor/uuid: '
                    '$([ -e /sys/hypervisor/uuid ] && echo present || echo absent); tmpfs mounts over dmi: '
                    '$(grep -c " /sys/devices/virtual/dmi/id tmpfs " /proc/mounts)"')
    obs(f"firmware hidden on {machine}: exit {rc}: {out.strip()}")
    if rc != 0:
        raise RuntimeError("could not hide the firmware")


def firmware(machines):
    """What each daemon sees of the firmware and what it logged about it."""
    head("firmware as each daemon saw and logged it")
    for m in machines:
        if sh(["docker", "inspect", f"{PREFIX}-{m}"])[0] != 0:
            continue
        view = dx(m, "sh", "-c", 'p=$(systemctl show nca -P MainPID); echo "daemon pid $p, entries of '
                                 '/sys/class/dmi/id as it sees it: $(ls -A /proc/$p/root/sys/class/dmi/id | wc -l)"')[1]
        journal = dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise")[1]
        lines = [line for line in journal.splitlines() if "firmware_cloud" in line]
        kinds = collections.Counter(
            "no supported cloud" if "names no supported cloud" in line else
            "a supported cloud" if "names a supported cloud" in line else
            "configured metadata_url" if "configured metadata_url" in line else "other" for line in lines)
        obs(f"firmware {m}: {view.strip()}; log lines with firmware_cloud: {dict(kinds)}; "
            f"lines naming 169.254: {sum('169.254' in line for line in journal.splitlines())}")
        say("\n".join(lines))


def keep_logs():
    """Redacted journals, website logs and capture texts into the results, before the teardown."""
    folder = os.path.join(OUT, "journals")
    os.makedirs(folder, exist_ok=True)
    for m in ("m1", "m2", "m3", "m4", "m5"):
        if sh(["docker", "inspect", f"{PREFIX}-{m}"])[0] != 0:
            continue
        text = dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise")[1]
        with gzip.open(os.path.join(folder, m + ".log.gz"), "wt") as file:
            file.write(redact(text))
    for name in ("web", "web2"):
        path = os.path.join(WORK, "web", name, "calls.jsonl")
        if os.path.exists(path):
            with gzip.open(os.path.join(OUT, f"calls-{name}.jsonl.gz"), "wt") as file:
                file.write(redact(open(path).read()))
    captures = os.path.join(WORK, "out")
    for name in (os.listdir(captures) if os.path.isdir(captures) else []):
        if name.endswith(".packets.txt"):
            with gzip.open(os.path.join(OUT, name + ".gz"), "wt") as file:
                file.write(open(os.path.join(captures, name)).read())


def start(count):
    head(f"start ({MODE})")
    obs("start:", time.strftime("%FT%TZ", time.gmtime()), uptime())
    obs("clone commit", sh(["git", "-C", ROOT, "rev-parse", "--short=8", "HEAD"])[1].strip())
    obs("binary", BINARY, sh(["sha256sum", BINARY])[1].split()[0])
    obs("nca version:", sh([BINARY, "version"])[1].strip())
    fx("down")
    fx("machines", str(count), "--binary", BINARY, check=True)
    environment()
    for n in range(1, count + 1):
        hide_firmware(f"m{n}")


def finish():
    head("teardown")
    if MODE != "visible" and not os.path.isdir(os.path.join(OUT, "journals")):
        section(keep_logs)
    say(fx("down").strip())
    shutil.rmtree(RAW, ignore_errors=True)
    left = [line for command in (["docker", "ps", "-a", "--format", "{{.Names}}"], ["docker", "volume", "ls", "-q"],
                                 ["docker", "network", "ls", "--format", "{{.Name}}"])
            for line in sh(command)[1].splitlines() if line.startswith(PREFIX + "-")]
    obs(f"left with prefix {PREFIX}-:", left)
    obs("end:", time.strftime("%FT%TZ", time.gmtime()), uptime())


def deploy_direct(direct):
    from clients import app, deploy, wait_ready
    a = direct.request("POST", "/v3/deploy", deploy(app("web", scale=3, domain="web.test")))
    obs("POST /v3/deploy (direct)", a["status"], a["body"][:300])
    done = wait_ready(lambda m, p: direct.request(m, p), a["json"]["id"])
    obs("deployment", done["json"].get("state"))


# ═════════════════════════════ the record ═════════════════════════════

def run_check():
    start(3)
    from clients import Direct, via, app, deploy, wait_ready, scan
    from website import Website, cluster_call
    web = Website(os.environ["WEB"])
    keys = {}
    TARGETS = [f"{SUBNET}.{n}:{p}" for n in (11, 12, 13) for p in (80, 443, 7400)]

    def s1_setup():
        head("S1 the fixture before anything")
        say(fx("fw", "rules"))
        for m in ("m1", "m2", "m3"):
            say(f"-- {m}\n{residue(m)}")
            say("images:", " ".join(dx(m, "docker", "images", "--format", "{{.Repository}}:{{.Tag}}")[1].split()))
            say("nca on PATH:", dx(m, "sh", "-c", "command -v nca; command -v wg nft ip; nca version")[1].split())

    section(s1_setup)
    web.probe_start(TARGETS + ["127.0.0.1:443"], interval=1.0, timeout=1.0)
    obs("probe from the website's container started:", time.strftime("%H:%M:%SZ", time.gmtime()))
    fx("fw", "capture", "start", "n1", check=True)

    # ── (1) ──
    def fault(tag, label, begin, end, words):
        head(f"(1{tag})")
        mark = web.mark()
        before, diff_before = residue("m1"), docker_diff("m1")
        daemon_json = dx("m1", "sha256sum", "/etc/docker/daemon.json")[1].split()[:1]
        begin()
        try:
            rc, raw, seconds = setup("m1", label)
        finally:
            end()
        after, diff_after = residue("m1"), docker_diff("m1")
        obs(f"(1{tag}) /etc/docker/daemon.json unchanged:",
            daemon_json == dx("m1", "sha256sum", "/etc/docker/daemon.json")[1].split()[:1])
        low = raw.lower()
        obs(f"(1{tag}) exit {rc} after {seconds} s; {uptime()}")
        obs(f"(1{tag}) words in the message:", {w: (w.lower() in low) for w in words})
        say(f"residue of m1 before:\n{before}\nresidue of m1 after:\n{after}")
        obs(f"(1{tag}) residue lines that differ:", sorted(set(before.splitlines()) ^ set(after.splitlines())))
        new, gone = sorted(diff_after - diff_before), sorted(diff_before - diff_after)
        obs(f"(1{tag}) docker diff: {len(new)} new entries, {len(gone)} gone")
        say("new:\n  " + "\n  ".join(new[:80]) + ("\ngone:\n  " + "\n  ".join(gone[:40]) if gone else ""))
        say("calls the website saw:", json.dumps(brief(web.calls(since=mark["seq"]))))

    def faults():
        fault("a, stopped website", "a", web.stop, web.start, ["platform.test", "refused"])
        fault("b, certificate for another host", "a", lambda: web.cert("wrong_host"), lambda: web.cert("good"),
              ["platform.test", "certificate", "host"])
        web.token("r")
        fault("c, refused token", "r", lambda: web.revoke("r"), lambda: None, ["platform.test", "token", "refused"])
        fault("d, wg missing", "a", lambda: fx("hide", "m1", "wg", show=True),
              lambda: fx("unhide", "m1", "wg", show=True), ["wg"])

    section(faults)

    # ── (2) ──
    def two():
        head("(2) nca setup <token>")
        wait_load()
        obs("before (2):", uptime())
        rc, raw, seconds = setup("m1", "a")
        ended = time.monotonic()
        keys["setup_end"], keys["setup_end_ms"] = ended, int(time.time() * 1000)
        obs("(2) nca setup ended at", time.strftime("%H:%M:%SZ", time.gmtime()))
        connected_after, rows = None, []
        while time.monotonic() - ended <= 30:
            data = nca_json("m1", "link", "list")
            rows = items(data)
            if any(r.get("state") == "connected" for r in rows):
                connected_after = time.monotonic() - ended
                break
            time.sleep(0.5)
        obs("after (2):", uptime())
        obs(f"(2) exit {rc} after {seconds} s")
        obs("(2) link list showed connected", connected_after, "s after setup ended; rows:", json.dumps(rows))
        link_list("m1", "after-2")
        found = re.findall(r"nca_v1\.", raw)
        match = re.search(r"cluster\s+(\S+) \(id ([0-9a-f-]+)\)", raw)
        keys["cluster"] = match.group(2) if match else None
        obs("(2) admin keys in the output:", len(found), "; website host named:", "platform.test" in raw,
            "; website's cluster name named:", "acme-prod" in raw, "; scope line:",
            [line for line in raw.splitlines() if line.startswith("scope")])
        direct = Direct.from_env()
        good = direct.request("GET", "/v3/apps", endpoint=SUBNET + ".11")
        bearer = direct.key.bearer()
        wrong = bearer[:-4] + ("A" if bearer[-4] != "A" else "B") + bearer[-3:]
        bad = direct.request("GET", "/v3/apps", endpoint=SUBNET + ".11", headers={"Authorization": "Bearer " + wrong})
        obs("(2) the printed key: GET /v3/apps", good["status"], "; with one character changed", bad["status"])
        info = via(web, "a", "GET", "/v3/info")
        obs("(2) GET /v3/info through the link:", info["status"], "after", info.get("latency_ms"), "ms; cluster_id",
            (info["json"] or {}).get("cluster_id"), "; setup printed", keys["cluster"])
        status = nca_json("m1", "cluster", "status") or {}
        obs("spec: cluster name", status.get("name"), "; machines", machines_of(), "; default route:",
            dx("m1", "ip", "route", "get", "192.0.2.1")[1].split("\n")[0])
        obs("(2) files of the daemon:", residue("m1").replace("\n", " | "))

    section(two)

    # ── (3) ──
    def three():
        head("(3) two joins and a deploy by the website")
        join("m2")
        join("m3")
        obs("(3) all 3 machines active and voters:", all_active(3))
        obs("(3) machines:", machines_of())
        a = via(web, "a", "POST", "/v3/deploy", deploy(app("web", scale=3, domain="web.test")))
        obs("(3) POST /v3/deploy through the link:", a["status"], a["body"][:300])
        done = wait_ready(lambda m, p: via(web, "a", m, p), a["json"]["id"])
        obs("(3) deployment through the link:", done["status"], (done["json"] or {}).get("state"))
        direct = Direct.from_env()
        pods = items(direct.json("GET", "/v3/apps/web/pods"))
        obs("(3) pods:", [(p["id"], p["machine_id"], p["state"], p["ready"]) for p in pods])
        obs("(3) running containers of the app per machine:", json.dumps(app_containers()))

    section(three)

    def sockets_one():
        head("(4) listening sockets with one link")
        time.sleep(20)
        listening("linked-1")
        obs("(4) from the WSL host, inside the cluster's network:",
            open_ports([(SUBNET + ".11", 80), (SUBNET + ".11", 443), (SUBNET + ".11", 7400),
                        (SUBNET + ".12", 7400), (SUBNET + ".13", 7400)]))

    section(sockets_one)

    # ── (5) first half ──
    def five():
        head("(5) calls, another key, the same command again")
        obs("(5) link a, calls after the first answer:", json.dumps(after_first_answer(web, "a")))
        mark = web.mark()
        rc, raw, seconds = setup("m1", "a")
        time.sleep(6)
        obs(f"(5) the same `nca setup <token>` on m1 again: exit {rc} after {seconds} s")
        later = web.calls(since=mark["seq"])
        obs("(5) calls since then:", len(later), "; kinds",
            dict(collections.Counter(c["kind"] for c in later)), "; with code",
            sum(bool(c.get("has_code")) for c in later))
        obs("(5) links after it:", [r.get("id") for r in items(nca_json("m1", "link", "list"))])
        code = open(os.path.join(WORK, "web/web/secrets/a.code")).read().strip()
        where = (os.environ["FIX_PLATFORM"].split()[0], 443)
        url = web.state()["url"]
        ca = os.path.join(WORK, "pki/ca.crt")
        status, _ = cluster_call(url, {"code": code, "cluster_id": "x", "version": "x", "wait": 0, "running": [],
                                       "answers": []}, key="A" * 43, connect=where, cafile=ca)
        check_status, _ = cluster_call(url, {"check": True, "code": code}, connect=where, cafile=ca)
        obs("(5) the same code with another key:", status, "; as a check call:", check_status)
        obs("(5) website violations:", web.state()["violations"])

    section(five)

    fx("fw", "capture", "stop")
    obs("first capture stopped:", time.strftime("%H:%M:%SZ", time.gmtime()))
    fx("fw", "capture", "start", "n2", check=True)

    # ── (6) ──
    def six():
        head("(6) a second website on the running cluster")

        def snapshot():
            direct = Direct.from_env()
            return {"cluster_id": direct.json("GET", "/v3/info")["cluster_id"],
                    "machines": [(i, a, r) for i, a, r, _, _ in machines_of()],
                    "pods": sorted((p["id"], p["machine_id"]) for p in items(direct.json("GET", "/v3/apps/web/pods"))),
                    "containers": app_containers()}

        before = snapshot()
        rows_before = link_list("m1", "before-6")
        rc, raw, seconds = setup("m1", "b", web="web2")
        ended = time.monotonic()
        rows = []
        while time.monotonic() - ended <= 10:
            rows = items(nca_json("m1", "link", "list"))
            if len(rows) == 2 and all(r.get("state") == "connected" for r in rows):
                break
            time.sleep(0.5)
        obs(f"(6) exit {rc} after {seconds} s; {uptime()}")
        after = snapshot()
        obs("(6) before:", json.dumps(before))
        obs("(6) after:", json.dumps(after))
        obs("(6) equal:", {k: before[k] == after[k] for k in before})
        rows = link_list("m1", "after-6")
        obs("(6) links before:", json.dumps(rows_before))
        obs("(6) links after:", json.dumps(rows))
        web2 = Website(os.environ["WEB2"])
        for name, site, label in (("first", web, "a"), ("second", web2, "b")):
            info = via(site, label, "GET", "/v3/info")
            obs(f"(6) GET /v3/info through the {name} link:", info["status"], (info["json"] or {}).get("cluster_id"))
        obs("(6) link b, calls after the first answer:", json.dumps(after_first_answer(web2, "b")))
        time.sleep(5)
        listening("linked-2")

    section(six)

    # ── (7) ──
    def interrupted(machine, label, extra, signal_first):
        """Start `nca setup <token>`, signal it when the website has the second check call."""
        web.token(label)
        web.set(label=label, check_delay_ms=7000)
        result = {}
        runner = threading.Thread(target=lambda: result.update(zip(("rc", "raw", "seconds"),
                                                                   setup(machine, label, extra=extra))))
        runner.start()
        deadline = time.monotonic() + 90
        checks = 0
        while time.monotonic() < deadline and runner.is_alive():
            checks = web.state()["links"][label]["checks"]
            if checks >= 2:
                break
            time.sleep(0.05)
        script = 'p=$(pgrep -f "^nca setup"); echo "pid: $p"; for i in $p; do grep -E "^Sig(Ign|Cgt)" /proc/$i/status; done\n'
        if signal_first == "INT":
            script += ('pkill -INT -f "^nca setup"; echo "sent SIGINT"\n'
                       'for i in $(seq 30); do sleep 0.1; pgrep -f "^nca setup" >/dev/null || { echo "gone after ${i}00 ms"; exit 0; }; done\n'
                       'echo "STILL RUNNING 3 s after SIGINT"; pkill -9 -f "^nca setup"; echo "sent SIGKILL"')
        else:
            script += 'pkill -9 -f "^nca setup"; echo "sent SIGKILL, pkill exit $?"'
        killed_at = time.strftime("%H:%M:%SZ", time.gmtime())
        out = dx(machine, "sh", "-c", script)[1]
        runner.join(200)
        obs(f"{machine}: check calls of token {label} when signalled: {checks}; at {killed_at}\n{out.rstrip()}")
        obs(f"{machine}: the interrupted command: exit {result.get('rc')}")
        status = nca_json(machine, "cluster", "status") or {}
        rows = items(nca_json(machine, "link", "list"))
        obs(f"{machine}: after the interruption: cluster", status.get("id"), status.get("name"), "; links",
            json.dumps(rows))
        web.set(label=label, check_delay_ms=None)
        return status.get("id")

    def seven():
        head("(7) another clean machine, setup killed after the cluster was created")
        say(fx("add", timeout=600).strip())
        hide_firmware("m4")
        say(residue("m4"))
        cluster = interrupted("m4", "c", (), "KILL")
        rc, raw, seconds = setup("m4", "c")
        obs(f"(7) the same command again: exit {rc} after {seconds} s; {uptime()}")
        status = nca_json("m4", "cluster", "status") or {}
        obs("(7) cluster after:", status.get("id"), status.get("name"), "; same as after the kill:",
            status.get("id") == cluster)
        obs("(7) machines:", machines_of("m4"))
        rows = link_list("m4", "after-7")
        obs("(7) links:", json.dumps(rows))
        info = via(web, "c", "GET", "/v3/info")
        obs("(7) GET /v3/info through the link:", info["status"], (info["json"] or {}).get("cluster_id"))
        calls = calls_of(web, "c")
        obs("(7) cluster IDs in the calls of this token:", sorted({c["cluster_id"] for c in calls if c.get("cluster_id")}),
            "; website bound:", web.state()["links"]["c"]["bound"])
        say("calls of link c (first 8):", json.dumps(brief(calls[:8])))

    section(seven)

    # ── extras ──
    def extras():
        head("extra: the used token on a bare machine; --advertise and Ctrl-C")
        say(fx("add", timeout=600).strip())
        hide_firmware("m5")
        before = residue("m5")
        rc, raw, seconds = setup("m5", "a")
        after = residue("m5")
        obs(f"extra: the used token on m5: exit {rc} after {seconds} s; residue lines that differ:",
            sorted(set(before.splitlines()) ^ set(after.splitlines())))
        extra_address = SUBNET + ".75"
        say(dx("m5", "sh", "-c", f"ip addr add {extra_address}/24 dev eth0; ip -4 -o addr show eth0; "
                                 "ip route get 192.0.2.1")[1].rstrip())
        option = ("--advertise", extra_address + ":7400")
        interrupted("m5", "d", option, "INT")
        rc, raw, seconds = setup("m5", "d", extra=option)
        obs(f"extra: the same command with --advertise again: exit {rc} after {seconds} s")
        obs("extra: links:", json.dumps(items(nca_json("m5", "link", "list"))))
        if rc != 0:
            rc, raw, seconds = setup("m5", "d")
            obs(f"extra: then without the option: exit {rc} after {seconds} s")
            obs("extra: links:", json.dumps(items(nca_json("m5", "link", "list"))))
        obs("extra: machines of m5's cluster:", machines_of("m5"))

    section(extras)

    # ── the watch goes on until HOLD_SECONDS after the setup of (2) ──
    def hold():
        head("(4) the cluster stays up, with the probe and the capture, until 16 minutes after the setup of (2)")
        if "setup_end" not in keys:
            obs("harness: (2) did not get to the end of its setup: nothing to wait for")
            return
        machines = ("m1", "m2", "m3")

        def sockets():
            return {m: collections.Counter(normalize(fx("listening", m).splitlines(), SUBNET)) for m in machines}

        first, samples, differing, states = sockets(), 0, [], collections.Counter()
        end = keys["setup_end"] + HOLD_SECONDS
        while True:
            time.sleep(max(0.0, min(30.0, end - time.monotonic())))
            now = sockets()
            samples += 1
            for m in machines:
                if now[m] != first[m]:
                    differing.append((round(time.monotonic() - keys["setup_end"]), m,
                                      {"new": sorted((now[m] - first[m]).elements()),
                                       "gone": sorted((first[m] - now[m]).elements())}))
            rows = items(nca_json("m1", "link", "list"))
            states[tuple(sorted(str(r.get("state")) for r in rows))] += 1
            say(f"  {round(time.monotonic() - keys['setup_end'])} s after setup, load {os.getloadavg()[0]:.2f}: "
                f"links of m1 {[r.get('state') for r in rows]}; sockets differ from the first sample: "
                f"{[m for m in machines if now[m] != first[m]]}")
            if time.monotonic() >= end:
                break
        obs("(4) listening sockets of m1-m3 sampled every 30 s:", samples, "samples; differing from the first:",
            len(differing), json.dumps(differing[:20]))
        obs("(4) states of m1's links over those samples:", json.dumps([[list(k), v] for k, v in states.items()]))
        obs("(4) seconds since the setup of (2) ended:", round(time.monotonic() - keys["setup_end"]))
        listening("linked-late")
        obs("(4) at the end, from the WSL host, inside the cluster's network:",
            open_ports([(SUBNET + ".11", 80), (SUBNET + ".11", 443), (SUBNET + ".11", 7400),
                        (SUBNET + ".12", 7400), (SUBNET + ".13", 7400)]))
        link_list("m1", "end")
        for name, site, label in (("first", web, "a"), ("second", Website(os.environ["WEB2"]), "b")):
            info = via(site, label, "GET", "/v3/info")
            obs(f"(4) at the end, GET /v3/info through the {name} link:", info["status"],
                (info["json"] or {}).get("cluster_id"))
        for site, label in ((web, "a"), (Website(os.environ["WEB2"]), "b"), (web, "c"), (web, "d")):
            obs(f"(5) at the end, link {label}, calls after the first answer:",
                json.dumps(after_first_answer(site, label)))

    section(hold)

    # ── the watch from outside ──
    def outside():
        head("(4) probe and captures")
        probe = web.probe_stop()
        obs("probe:", json.dumps(probe))
        fx("fw", "capture", "stop")
        if probe and "setup_end_ms" in keys:
            obs("(4) seconds the probe ran:", round((probe["to_ms"] - probe["from_ms"]) / 1000),
                "; of them after the setup of (2) ended:", round((probe["to_ms"] - keys["setup_end_ms"]) / 1000))
            obs("(4) the second capture stopped this many seconds after the setup of (2) ended:",
                round(time.time() - keys["setup_end_ms"] / 1000))
        for name in ("n1", "n2"):
            text = fx("fw", "flows", name)
            obs(f"flows {name}:", text.strip())
            open(os.path.join(OUT, f"flows-{name}.json"), "w").write(text)
        say(fx("fw", "rules"))

    section(lambda: firmware(("m1", "m2", "m3", "m4", "m5")))
    section(outside)

    def detector():
        head("(4) after every counted capture: does the capture see a packet to the metadata address?")
        fx("fw", "capture", "start", "d1", check=True)
        obs("detector: curl on m1 to 169.254.169.254: exit",
            dx("m1", "curl", "-s", "-m", "3", "-o", "/dev/null", "http://169.254.169.254/")[0])
        fx("fw", "capture", "stop")
        obs("flows d1:", fx("fw", "flows", "d1").strip())

    section(detector)

    # ── (5) the search ──
    def search():
        head("(5) search for keys and tokens")
        admin = {}
        for m in ("m1", "m2", "m3", "m4", "m5"):
            if sh(["docker", "inspect", f"{PREFIX}-{m}"])[0] != 0:
                continue
            keep(f"journal-nca-{m}.log", dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso-precise")[1])
            keep(f"journal-all-{m}.log", dx(m, "journalctl", "--no-pager", "-o", "short-iso-precise")[1])
            keep(f"events-daemon-{m}.json", dx(m, "nca", "--json", "events", "--daemon", "--limit", "10000")[1])
            keep(f"events-cluster-{m}.json", dx(m, "nca", "--json", "events", "--limit", "10000")[1])
            fx("databases", m, os.path.join(RAW, "db-" + m))
        direct = Direct.from_env()
        events = direct.events()
        keep("events-api.json", json.dumps(events))
        keep("links-api.json", direct.request("GET", "/v3/links")["body"])
        obs("(5) events of the first cluster:", len(events), "; types",
            dict(collections.Counter(e.get("type") for e in events)))
        webs = [os.path.join(WORK, "web", n) for n in sorted(os.listdir(os.path.join(WORK, "web")))]
        found = scan([RAW], webs)
        obs("(5) secrets searched for:", found["secrets"])
        obs("(5) files searched:", len(found["files"]), "; bytes:", sum(found["files"].values()))
        for path, size in sorted(found["files"].items()):
            say(f"  {os.path.relpath(path, RAW)} {size}")
        obs("(5) hits:", json.dumps({name: {os.path.relpath(p, RAW): n for p, n in where.items()}
                                     for name, where in found["hits"].items()}))
        control = scan([os.path.join(w, "secrets") for w in webs], webs)
        obs("(5) control, the website's own secret files: secrets found", len(control["hits"]), "of",
            len(control["secrets"]))
        needle = collections.OrderedDict()
        for folder, _, names in os.walk(RAW):
            for name in sorted(names):
                data = open(os.path.join(folder, name), "rb").read()
                rel = os.path.relpath(os.path.join(folder, name), RAW)
                if ".db" in name:
                    needle[rel] = data.count(b"platform.test")
                elif name.startswith("journal-nca"):
                    needle[rel] = data.count(b"link.added")
        obs("(5) control, `platform.test` in the database copies and `link.added` in the journals:", json.dumps(needle))

    section(search)

    def secrets_in_results():
        keep_logs()
        webs = [os.path.join(WORK, "web", n) for n in sorted(os.listdir(os.path.join(WORK, "web")))]
        extra = {}
        for file in os.listdir(WORK):
            if file.startswith("api_key"):
                extra[file] = open(os.path.join(WORK, file)).read().strip()
        TRANSCRIPT.flush()
        obs("secrets in the results that are kept:", scan([OUT], webs, extra=extra)["hits"])

    section(secrets_in_results)


def run_unlinked():
    start(3)
    from clients import Direct

    def body():
        head("a cluster of the same build without a link")
        setup("m1")
        join("m2")
        join("m3")
        obs("all 3 machines active and voters:", all_active(3))
        direct = Direct.from_env()
        deploy_direct(direct)
        time.sleep(20)
        obs("links:", direct.request("GET", "/v3/links")["body"])
        obs("machines:", machines_of())
        obs("containers:", json.dumps(app_containers()))
        listening("unlinked")
        firmware(("m1", "m2", "m3"))

    section(body)


def run_control():
    start(3)
    from clients import Direct, via
    from website import Website

    def body():
        web = Website(os.environ["WEB"])
        head("control: the cluster before the link")
        setup("m1")
        join("m2")
        join("m3")
        obs("all 3 machines active and voters:", all_active(3))
        direct = Direct.from_env()
        deploy_direct(direct)
        time.sleep(20)
        listening("unlinked")
        head("control: the link added")
        targets = [f"{SUBNET}.{n}:{p}" for n in (11, 12, 13) for p in (80, 443, 7400, 7401)]
        web.probe_start(targets + ["127.0.0.1:443"], interval=1.0, timeout=1.0)
        fx("fw", "capture", "start", "nc", check=True)
        rc, raw, seconds = setup("m1", "a")
        obs(f"control: nca setup <token> exit {rc} after {seconds} s")
        link_list("m1", "control")
        info = via(web, "a", "GET", "/v3/info")
        obs("control: GET /v3/info through the link:", info["status"])
        time.sleep(20)
        listening("linked")
        obs("control: from the WSL host:", open_ports([(f"{SUBNET}.{n}", 7401) for n in (11, 12, 13)]))
        obs("control: probe:", json.dumps(web.probe_stop()))
        fx("fw", "capture", "stop")
        obs("control: flows:", fx("fw", "flows", "nc").strip())
        firmware(("m1", "m2", "m3"))
        obs("control: compare (first: before the link, second: with it):",
            json.dumps(compare(os.path.join(OUT, "listening-unlinked"), os.path.join(OUT, "listening-linked"))))

    section(body)


def filled(value, names, found):
    """Which of the fields `names` hold something anywhere in `value`; never the values."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names:
                found[key] = "empty" if item in (None, "") else "filled"
            else:
                filled(item, names, found)
    elif isinstance(value, list):
        for item in value:
            filled(item, names, found)
    return found


def run_visible():
    """One machine as a machine of the runner's cloud would be: the firmware visible, on an ordinary
    Docker network from which the metadata address can be reached. Nothing that could identify the
    runner's virtual machine is printed or kept: no journal, no command output of `nca`."""
    head("beside the pass criteria: one machine with the firmware left visible")
    obs("start:", time.strftime("%FT%TZ", time.gmtime()), uptime())
    obs("binary", BINARY, sh(["sha256sum", BINARY])[1].split()[0])
    fx("down")
    script = f'''set -e
export LIVE_PREFIX={PREFIX} LIVE_SUBNET_PREFIX={SUBNET} LIVE_CPUS=4 LIVE_MEMORY=4g
source {ROOT}/scripts/live/lib.sh
HERE={ROOT}/scripts/live
LOG={WORK}/visible.log
LIVE_IMAGE=nca-live-machine:1
MACHINES=(vm)
ip_of() {{ echo {SUBNET}.11; }}
docker save -o {WORK}/images.tar "$CADDY_IMAGE" "$RESOLVER_IMAGE"
start_machines
wait_until 90 "inner Docker" inner_docker_up vm
mx vm docker load -q <{WORK}/images.tar
rm -f {WORK}/images.tar
docker cp {BINARY} "$(ctr vm):/usr/local/bin/nca"
'''
    rc, out, _ = sh(["bash", "-c", script], timeout=600)
    obs("visible: machine started: exit", rc, out.strip()[-600:])
    if rc != 0:
        return
    obs("visible:", dx("vm", "sh", "-c", 'echo "entries of /sys/class/dmi/id: $(ls -A /sys/class/dmi/id | wc -l); '
                                         'sys_vendor: $(cat /sys/class/dmi/id/sys_vendor)"')[1].strip())
    rules = ("nft -f - <<'E'\n"
             "table inet l1v {\n"
             " chain out { type filter hook output priority -10;\n"
             "  ip daddr 169.254.169.254 tcp flags & (syn | ack) == syn counter comment \"syn\"\n"
             "  ip daddr 169.254.169.254 counter comment \"all sent\"\n"
             " }\n"
             " chain in { type filter hook input priority -10;\n"
             "  ip saddr 169.254.169.254 counter comment \"answers\"\n"
             " }\n"
             "}\n"
             "E")
    rc, out, _ = dx("vm", "sh", "-c", rules)
    obs("visible: counters set before nca setup: exit", rc, out.strip())
    rc, _, seconds = dx("vm", "nca", "setup", timeout=300)
    obs(f"visible: nca setup (output not printed or kept): exit {rc} after {seconds:.2f} s")
    time.sleep(20)
    say(dx("vm", "nft", "list", "table", "inet", "l1v")[1].rstrip())
    journal = dx("vm", "journalctl", "-u", "nca", "--no-pager", "-o", "cat")[1]
    lines = [line for line in journal.splitlines() if "firmware_cloud" in line]
    obs("visible: log lines with firmware_cloud:", len(lines))
    for line in lines:
        line = re.sub(r"\bi-[0-9a-f]{8,17}\b", "<instance id>", line)
        say(re.sub(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", "<uuid>", line))
    fields = ("cloud", "zone", "instance_id", "instance_type")
    try:
        ids = [m["id"] for m in items(json.loads(dx("vm", "nca", "--json", "machines")[1]))]
        rc, out, _ = dx("vm", "nca", "--json", "machine", "get", ids[0])
        obs(f"visible: nca machine get: exit {rc}; machines {len(ids)}; cloud fields:",
            json.dumps({name: found.get(name, "not in the answer") for found in [filled(json.loads(out), fields, {})]
                        for name in fields}))
    except (ValueError, KeyError, IndexError) as error:
        obs("harness: could not read the machine:", type(error).__name__)
    obs("visible: afterwards, HTTP status a request from the machine to the metadata address gets "
        "(000: none):", dx("vm", "curl", "-s", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}",
                           "http://169.254.169.254/")[1].strip())


try:
    {"check": run_check, "unlinked": run_unlinked, "control": run_control, "visible": run_visible}[MODE]()
except Exception:
    obs("harness: the run ended with an error:\n" + traceback.format_exc())
finally:
    finish()
