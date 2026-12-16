#!/usr/bin/env python3
"""COR-001 and COR-002 on a fresh GitHub-hosted runner (see evidence/COR-001.md and evidence/COR-002.md).

    smoke.py cor001 product|control      install on a host with only Docker (the 30 s items, the other
                                         sentences of the specification, the programs `nca` executes)
    smoke.py cor002 product|control      install, init, one app with scale=2, `sudo nca uninstall`, then
                                         `nca install` again (reported apart)

`control` is run with a mutant binary and succeeds (exit 0) only when exactly the checks marked as the
control's target fail and every other criterion still passes. `product` exits 0 when every criterion
passes. Every line printed is scrubbed of the API key (and the runner's private address); the key lives
only in memory and in a file of mode 0600 under $RUNNER_TEMP that is never uploaded.

Environment: SMOKE_OUT (output directory), PRODUCT_DIR (checkout of the product commit, for the SDK).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

NCA = "/usr/local/bin/nca"
OUT = Path(os.environ.get("SMOKE_OUT") or "/tmp/smoke-out")
PRODUCT = Path(os.environ.get("PRODUCT_DIR") or "product")
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")
STRACE = ["sudo", "strace", "--seccomp-bpf", "-f", "-e", "trace=execve"]

_replace: list[tuple[str, str]] = []
CHECKS: list[dict] = []
_log = None
T0 = 0.0


# ── output ─────────────────────────────────────────────────────────────────────────────────────


def scrub(text: str) -> str:
    for secret, shown in _replace:
        text = text.replace(secret, shown)
    return KEY_PATTERN.sub("nca_v1.<redacted>", text)


def say(message: str = "") -> None:
    line = scrub(message)
    print(line, flush=True)
    if _log:
        _log.write(line + "\n")
        _log.flush()


def check(name: str, ok: bool, detail: str = "", group: str = "criteria", target: bool = False) -> bool:
    """`group` is criteria (judged) or extra (reported). `target` marks what the control must fail."""
    CHECKS.append({"name": name, "ok": bool(ok), "detail": scrub(detail), "group": group, "target": target})
    say(f"CHECK [{group}] {name}: {'PASS' if ok else 'FAIL'}" + (f" ({detail})" if detail else ""))
    return bool(ok)


class R:
    def __init__(self, code: int, out: str, err: str, secs: float) -> None:
        self.code, self.out, self.err, self.secs = code, out, err, secs


def sh(cmd: list[str], timeout: float = 120, stdin: str | None = None) -> R:
    began = time.monotonic()
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        return R(124, "", "timeout", time.monotonic() - began)
    except FileNotFoundError as error:
        return R(127, "", str(error), time.monotonic() - began)
    return R(done.returncode, done.stdout, done.stderr, time.monotonic() - began)


def show(cmd: list[str] | str, limit: int = 4000) -> R:
    argv = shlex.split(cmd) if isinstance(cmd, str) else cmd
    r = sh(argv)
    say(f"$ {' '.join(argv)}   -> exit {r.code}")
    for text in (r.out, r.err):
        if text.strip():
            body = scrub(text.rstrip())
            say(body[:limit] + (" ..." if len(body) > limit else ""))
    return r


def first(text: str) -> str:
    return (scrub(text).strip().splitlines() or [""])[0][:300]


def exists(path: str, flag: str = "e") -> bool:
    return sh(["sudo", "test", f"-{flag}", path]).code == 0


def mask(secret: str, shown: str) -> None:
    _replace.append((secret, shown))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{secret}", flush=True)


def advertise_ip() -> str:
    route = sh(["ip", "-4", "route", "get", "1.1.1.1"]).out.split()
    ip = route[route.index("src") + 1]
    _replace.append((ip, "<runner-ip>"))
    return ip


# ── what is on the host ────────────────────────────────────────────────────────────────────────


def inventory() -> None:
    say("== host inventory (before anything of nca is installed)")
    say(f"runner image: {os.environ.get('ImageOS', '?')} {os.environ.get('ImageVersion', '?')}")
    show("uname -r")
    show("systemctl --version")
    r = sh(["sh", "-c", ". /etc/os-release; echo $PRETTY_NAME"])
    say("os: " + r.out.strip())
    show(["docker", "version", "--format", "client {{.Client.Version}} server {{.Server.Version}}"])
    show("systemctl is-active docker")
    show(["sh", "-c", "ls -l /var/run/docker.sock"])
    programs = ["systemctl", "journalctl", "nft", "ip", "iptables", "modprobe", "wg", "wg-quick", "blkid",
                "strace", "python3", "curl", "caddy", "coredns"]
    for program in programs:
        r = sh(["sh", "-c", f"command -v {program}"])
        say(f"  {program}: {r.out.strip() or 'absent'}")
    show(["sh", "-c", "lsmod | grep -E 'wireguard|br_netfilter|nf_tables|^nft' || echo 'no wireguard/br_netfilter/nf_tables module loaded'"])
    show(["sh", "-c", "modinfo -F filename wireguard br_netfilter nf_tables 2>&1 | head -5"])
    show(["sh", "-c", f"sha256sum {NCA}; file {NCA}; ldd {NCA}"])
    show([NCA, "version"])


def baseline() -> dict:
    return {
        "containers": set(sh(["docker", "ps", "-aq", "--no-trunc"]).out.split()),
        "networks": sorted(sh(["docker", "network", "ls", "--format", "{{.Name}}"]).out.split()),
        "links": sorted(l.split(":")[1].strip().split("@")[0] for l in sh(["ip", "-o", "link"]).out.splitlines()
                        if ":" in l),
        "tables": sorted(sh(["sudo", "nft", "list", "tables"]).out.splitlines()),
    }


def preconditions(base: dict) -> None:
    say("== preconditions: nothing of nca was on the host")
    units = sh(["systemctl", "list-unit-files", "nca.service", "--no-legend"])
    check("pre: `systemctl list-unit-files nca.service` lists nothing", units.out.strip() == "", units.out.strip())
    for path in ("/var/lib/nca", "/etc/nca", "/run/nca", "/etc/systemd/system/nca.service"):
        check(f"pre: {path} does not exist", not exists(path))
    check("pre: no nca process", sh(["pgrep", "-x", "nca"]).code != 0)
    check("pre: no Docker network or device or nftables table of nca",
          not any("nca" in n for n in base["networks"] + base["links"] + base["tables"]),
          f"networks {base['networks']}; devices {base['links']}; tables {base['tables']}")
    labelled = sh(["sh", "-c", "docker ps -a --format '{{.Labels}}' | grep -c 'nca\\.' || true"]).out.strip()
    check("pre: no container with an nca.* label", labelled == "0", f"{labelled} found")
    found = sh(["sudo", "find", "/etc", "/var/lib", "/run", "/usr/lib/systemd", "/usr/local", "/opt", "/var/log",
                "-maxdepth", "3", "-name", "nca*"]).out.split()
    say(f"files named nca* under /etc /var/lib /run /usr/lib/systemd /usr/local /opt /var/log: {found}")
    check("pre: the only file named nca* there is the binary just copied to /usr/local/bin/nca",
          [f for f in found if f != NCA] == [], str(found))


# ── execve traces ──────────────────────────────────────────────────────────────────────────────

EXEC = re.compile(r'execve\("([^"]*)", \[(.*)\], 0x[0-9a-f]+ /\* \d+ vars \*/\) = (-?\d+)(?: (\w+))?')


def exec_summary(path: Path, label: str) -> dict:
    """Which programs were executed (and which could not be found), from an strace -e trace=execve file."""
    sh(["sudo", "chmod", "a+r", str(path)])
    programs: dict[str, dict] = {}
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError as error:
        say(f"{label}: cannot read {path}: {error}")
        return {}
    for line in lines:
        m = EXEC.search(line)
        if not m:
            continue
        full, argv, result, errno = m.group(1), m.group(2), int(m.group(3)), m.group(4)
        name = full.rsplit("/", 1)[-1]
        entry = programs.setdefault(name, {"ok": 0, "missing": 0, "paths": set(), "argv": []})
        if result == 0:
            entry["ok"] += 1
            entry["paths"].add(full)
            if len(entry["argv"]) < 4 and argv not in entry["argv"]:
                entry["argv"].append(argv[:160])
        elif errno == "ENOENT":
            entry["missing"] += 1
    say(f"== programs executed ({label}; `strace -f -e trace=execve`, {len(lines)} lines)")
    for name, e in sorted(programs.items()):
        owner = ""
        if e["paths"]:
            shown = sorted(e["paths"])[0]
            real = sh(["realpath", shown]).out.strip()
            owner = "no package"
            for candidate in (shown, real, f"/usr/bin/{name}", f"/usr/sbin/{name}", f"/bin/{name}", f"/sbin/{name}"):
                found = first(sh(["dpkg", "-S", candidate]).out)
                if found:
                    owner = found
                    break
        state = f"ran {e['ok']}x" if e["ok"] else f"NOT FOUND ({e['missing']} lookups failed)"
        say(f"  {name}: {state}; {', '.join(sorted(e['paths']))}; {owner}")
        for a in e["argv"][:3]:
            say(f"      argv [{scrub(a)}]")
    return programs


# ── COR-001 ────────────────────────────────────────────────────────────────────────────────────


def within(name: str, probe, deadline: float, patience: float = 5.0, **kw) -> bool:
    """Reads `probe() -> (ok, detail)`; repeats for `patience` s at most while it is false, never past `deadline`."""
    stop = min(deadline, time.monotonic() + patience)
    while True:
        ok, detail = probe()
        now = time.monotonic()
        if ok or now >= stop:
            break
        time.sleep(0.5)
    return check(name, ok and now <= deadline + 0.5, f"{detail}; read {now - T0:.1f} s after the install command started", **kw)


def status_json() -> tuple[int, dict | None, str]:
    r = sh(["sudo", NCA, "status", "--json"])
    try:
        return r.code, json.loads(r.out), r.err
    except json.JSONDecodeError:
        return r.code, None, r.out + r.err


def key_file(answer_out: str, name: str) -> tuple[str, dict]:
    """Parses `nca --json init`, masks the key, stores it with mode 0600. Never prints the answer."""
    answer = json.loads(answer_out)
    key = answer["api_key"]
    mask(key, "<api key>")
    path = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / f"{name}-api-key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key)
    os.chmod(path, 0o600)
    return key, answer


def cor001(mode: str) -> int:
    global T0
    control = mode == "control"
    inventory()
    base = baseline()
    preconditions(base)
    events = open(OUT / "docker-events.jsonl", "w")
    watcher = subprocess.Popen(["docker", "events", "--format", "{{json .}}"], stdout=events, stderr=subprocess.DEVNULL)
    time.sleep(1.5)

    say("== sudo nca install (run under strace so that every program it executes is listed)")
    T0 = time.monotonic()
    install = sh(STRACE + ["-o", str(OUT / "install.strace"), NCA, "install"], timeout=120)
    say(f"exit {install.code} after {install.secs:.1f} s; stdout: {first(install.out)}; stderr: {first(install.err)}")
    deadline = T0 + 30
    check("`sudo nca install` exits 0", install.code == 0, first(install.err))
    within("systemctl is-active nca prints active",
           lambda: ((r := sh(["systemctl", "is-active", "nca"])).out.strip() == "active", f"printed {r.out.strip()!r}"), deadline)
    within("systemctl is-enabled nca prints enabled",
           lambda: ((r := sh(["systemctl", "is-enabled", "nca"])).out.strip() == "enabled", f"printed {r.out.strip()!r}"),
           deadline, target=True)
    unit = sh(["cat", "/etc/systemd/system/nca.service"])
    check("the unit file contains Restart=always", re.search(r"(?m)^Restart=always$", unit.out) is not None, f"{len(unit.out)} bytes")
    for path, flag, what in (("/etc/nca/config.json", "f", "file"), ("/var/lib/nca", "d", "directory"),
                             ("/run/nca", "d", "directory"), ("/run/nca/nca.sock", "S", "socket")):
        within(f"{path} exists ({what})", lambda p=path, f=flag: (exists(p, f), ""), deadline)

    def uninitialised() -> tuple[bool, str]:
        code, data, text = status_json()
        if data is None:
            return False, f"exit {code}, not JSON: {first(text)}"
        local = data.get("local") or {}
        ok = (code == 0 and data.get("daemon") == "running" and local.get("initialised") is False
              and data.get("cluster") is None)
        return ok, f"exit {code}, daemon {data.get('daemon')!r}, unit {data.get('unit')!r}, local.initialised {local.get('initialised')!r}, cluster {data.get('cluster')!r}, error {json.dumps(data.get('error'))}"

    within("`nca status --json` reports the daemon running and no cluster", uninitialised, deadline)
    cluster_commands = [("machines",), ("cluster", "status"), ("apps",), ("jobs",), ("volumes",)]
    for words in cluster_commands:
        r = sh(["sudo", NCA, *words])
        shown = first(r.err) or first(r.out)
        reason = re.match(r"^error: [a-z_]+: .+", shown) is not None
        check(f"`sudo nca {' '.join(words)}` exits 1 and names the reason", r.code == 1 and reason,
              f"exit {r.code}; stderr: {shown}; stdout {len(r.out)} bytes", group="criteria" if words == ("machines",) else "extra")
    alloc = sh(["docker", "ps", "--filter", "label=nca.alloc", "-q"]).out.split()
    check("`docker ps --filter label=nca.alloc` lists 0 containers", alloc == [], f"{len(alloc)} listed")
    now = set(sh(["docker", "ps", "-aq", "--no-trunc"]).out.split())
    check("no container of any kind was created (docker ps -a equals the list before install)", now == base["containers"],
          f"before {len(base['containers'])}, now {len(now)}")
    took = time.monotonic() - T0
    check("every item above was read within 30 s of the install command starting", took <= 30, f"{took:.1f} s")

    if control:
        return finish("control")

    # The other sentences of the specification, observed after the 30 s items.
    idle_until = T0 + 60
    say(f"== idle until {idle_until - T0:.0f} s after the install start (joins nothing by itself, opens no container)")
    time.sleep(max(0, idle_until - time.monotonic()))
    watcher.terminate()
    watcher.wait()
    events.close()
    seen: dict[str, int] = {}
    containers = 0
    for line in (OUT / "docker-events.jsonl").read_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = f"{event.get('Type')}/{event.get('Action')}"
        seen[key] = seen.get(key, 0) + 1
        containers += event.get("Type") == "container"
    say(f"docker events from {-1.5:.1f} s before the install start to the end of the idle time: {seen or 'none'}")
    check("Docker reports no container event from before the install until 60 s after its start", containers == 0, f"{containers} container events; all events {seen}")
    code, data, text = status_json()
    local = (data or {}).get("local") or {}
    check("still uninitialised 60 s after the install: no cluster, no machine identity, joined nothing",
          data is not None and local.get("initialised") is False and data.get("cluster") is None
          and not local.get("cluster_id") and not local.get("machine"), f"local keys {sorted(local)}")
    say("status --json (as printed by the daemon, no secrets in it): " + json.dumps(data))
    show(["sudo", NCA, "status"])
    show(["sudo", "find", "/var/lib/nca", "/etc/nca", "/run/nca", "-printf", "%y %m %s %p\n"])
    after = baseline()
    check("no Docker network, network device or nftables table was created",
          after["networks"] == base["networks"] and after["links"] == base["links"] and after["tables"] == base["tables"],
          f"networks {after['networks']}; tables {after['tables']}")
    show(["sh", "-c", "sudo ss -H -ltnup | grep -i 'nca' || echo 'no listening socket of nca'"])
    show(["sh", "-c", "sudo ss -H -tnp | grep -i 'nca' || echo 'no TCP connection of nca'"])
    show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -20"])
    exec_summary(OUT / "install.strace", "sudo nca install")

    # Restart=always, behaviourally: kill the daemon and see systemd start it again.
    say("== Restart=always: kill -9 the daemon")
    show(["systemctl", "show", "nca", "-p", "Restart", "-p", "RestartUSec", "-p", "MainPID", "-p", "NRestarts", "-p", "UnitFileState"])
    pid = sh(["systemctl", "show", "nca", "-p", "MainPID", "--value"]).out.strip()
    killed = time.monotonic()
    sh(["sudo", "kill", "-9", pid])
    back = None
    while time.monotonic() - killed < 30:
        new = sh(["systemctl", "show", "nca", "-p", "MainPID", "--value"]).out.strip()
        if new not in ("", "0", pid) and sh(["systemctl", "is-active", "nca"]).out.strip() == "active" and exists("/run/nca/nca.sock", "S"):
            back = time.monotonic() - killed
            break
        time.sleep(0.5)
    check("Restart=always: after kill -9 of the daemon systemd starts a new one and the socket is back",
          back is not None, f"old pid {pid}, new pid {new}, {back if back is None else round(back, 1)} s; NRestarts "
          + sh(["systemctl", "show", "nca", "-p", "NRestarts", "--value"]).out.strip())
    # Enabled at boot: the wants link and the unit file state (the runner is not rebooted).
    say("== enabled at boot (the runner is not rebooted)")
    show(["ls", "-l", "/etc/systemd/system/multi-user.target.wants/nca.service"])
    deps = sh(["systemctl", "list-dependencies", "multi-user.target", "--plain", "--no-pager"]).out
    check("nca.service is a dependency of multi-user.target (WantedBy)", "nca.service" in deps)
    show(["systemctl", "show", "nca", "-p", "UnitFileState", "-p", "WantedBy", "-p", "Wants", "-p", "After"])
    # The CLI processes: which programs do `status` and `machines` execute?
    for words in (("status", "--json"), ("machines",)):
        sh(STRACE + ["-o", str(OUT / f"cli-{words[0]}.strace"), NCA, *words])
        exec_summary(OUT / f"cli-{words[0]}.strace", f"sudo nca {' '.join(words)}")

    # The daemon's own programs: run it under strace through a drop-in (this is after every check above).
    say("== daemon under strace (systemd drop-in; observation only, after all criteria were read)")
    dropin = ("[Service]\nExecStart=\nExecStart=/usr/bin/strace --seccomp-bpf -f -e trace=execve "
              f"-o /var/log/nca-daemon.strace {NCA} daemon\n")
    sh(["sudo", "mkdir", "-p", "/etc/systemd/system/nca.service.d"])
    sh(["sudo", "tee", "/etc/systemd/system/nca.service.d/trace.conf"], stdin=dropin)
    sh(["sudo", "systemctl", "daemon-reload"])
    sh(["sudo", "systemctl", "restart", "nca"], timeout=120)
    for _ in range(40):
        if exists("/run/nca/nca.sock", "S"):
            break
        time.sleep(0.5)
    time.sleep(10)
    code, data, text = status_json()
    check("the traced daemon is uninitialised as well", data is not None and (data.get("local") or {}).get("initialised") is False, f"exit {code}", group="extra")
    sh(["sudo", "cp", "/var/log/nca-daemon.strace", str(OUT / "daemon-uninitialised.strace")])
    exec_summary(OUT / "daemon-uninitialised.strace", "the uninitialised daemon, from its start to 10 s later")

    # What happens next on this host (extra): `nca init` on a host with only Docker.
    say("== extra: sudo nca init on the same host (nothing else installed)")
    ip = advertise_ip()
    r = sh(["sudo", NCA, "--json", "init", "--name", "cor001", "--advertise", f"{ip}:7400"], timeout=300)
    if r.code == 0:
        key_file(r.out, "cor001")
        say(f"init exit 0 after {r.secs:.1f} s (answer not shown: it holds the API key; key saved with mode 0600 and masked)")
        listing = sh(["sudo", NCA, "machines"])
        check("after init `sudo nca machines` exits 0", listing.code == 0, f"exit {listing.code}", group="extra")
        time.sleep(10)
    else:
        say(f"init exit {r.code} after {r.secs:.1f} s; stderr: {first(r.err)}; stdout: {first(r.out)[:200] if 'api_key' not in r.out else '(withheld)'}")
        check("`sudo nca init` succeeds on a host with nothing but Docker, systemd and the kernel", False, first(r.err), group="extra")
    sh(["sudo", "cp", "/var/log/nca-daemon.strace", str(OUT / "daemon-after-init.strace")])
    exec_summary(OUT / "daemon-after-init.strace", "the daemon from its start through `nca init`")
    show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | grep -iE 'wg|wireguard|WARN|ERROR' | cut -c1-300 | head -20"], limit=6000)
    show(["sh", "-c", "docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'"])
    return finish("product")


# ── COR-002 ────────────────────────────────────────────────────────────────────────────────────


def inspect_all() -> dict[str, dict]:
    ids = sh(["docker", "ps", "-aq", "--no-trunc"]).out.split()
    if not ids:
        return {}
    r = sh(["docker", "inspect", *ids])
    result = {}
    for c in json.loads(r.out or "[]"):
        labels = {k: v for k, v in (c["Config"].get("Labels") or {}).items() if k.startswith("nca.")}
        nets = c["NetworkSettings"].get("Networks") or {}
        result[c["Id"]] = {
            "name": c["Name"].lstrip("/"), "image": c["Config"]["Image"], "status": c["State"]["Status"],
            "running": c["State"]["Running"], "started_at": c["State"]["StartedAt"], "pid": c["State"]["Pid"],
            "restarts": c["RestartCount"], "labels": labels,
            "ips": [n["IPAddress"] for n in nets.values() if n.get("IPAddress")],
        }
    return result


def pod_containers(snapshot: dict[str, dict]) -> dict[str, dict]:
    return {i: c for i, c in snapshot.items() if "nca.alloc" in c["labels"]}


def pod_of(container: dict) -> str:
    """Pod id as the API names it (`web:<slot>:<allocation>`) from the container's labels."""
    alloc = container["labels"]["nca.alloc"].split("/")
    return f"{alloc[0]}:{alloc[-1]}:{container['labels'].get('nca.allocated_at')}"


def serves(ip: str) -> str:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{ip}:80/", timeout=5) as response:
            return str(response.status)
    except Exception as error:  # noqa: BLE001
        return type(error).__name__


def etc_hashes() -> dict[str, str]:
    r = sh(["sudo", "sh", "-c", "find /etc/nca -type f -exec sha256sum {} +"])
    return {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in r.out.splitlines() if "  " in line}


def data_listing() -> list[str]:
    r = sh(["sudo", "find", "/var/lib/nca", "-printf", "%y %p\n"])
    return sorted(r.out.splitlines())


def wait_two_pods_ready(cluster, limit: float) -> tuple[list, float | None]:
    began = time.monotonic()
    pods: list = []
    while time.monotonic() - began < limit:
        try:
            pods = cluster.apps.pods("web")
        except Exception as error:  # noqa: BLE001
            say(f"  waiting: {type(error).__name__}: {first(str(error))}")
            time.sleep(2)
            continue
        if len(pods) == 2 and all(p.state == "ready" and p.ready for p in pods):
            return pods, time.monotonic() - began
        time.sleep(1)
    return pods, None


def cor002(mode: str) -> int:
    control = mode == "control"
    sys.path.insert(0, str(PRODUCT / "sdk" / "python" / "src"))
    from nabedra_container_apps import App, Cluster

    inventory()
    base = baseline()
    preconditions(base)
    say("== sudo nca install")
    r = sh(["sudo", NCA, "install"], timeout=120)
    check("`sudo nca install` exits 0", r.code == 0, first(r.err))
    ip = advertise_ip()
    say("== sudo nca init")
    r = sh(["sudo", NCA, "--json", "init", "--name", "cor002", "--advertise", f"{ip}:7400"], timeout=300)
    if r.code != 0:
        check("`sudo nca init` succeeds", False, first(r.err))
        show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -40"], limit=6000)
        return finish(mode)
    key, answer = key_file(r.out, "cor002")
    cluster_id, machine_id = str(answer.get("cluster_id")), str(answer.get("machine"))
    say(f"init exit 0 after {r.secs:.1f} s; cluster {cluster_id}, machine {machine_id} (key saved with mode 0600 and masked)")
    url = f"https://{ip}:7400"

    say("== deploy one app with scale=2 through the SDK: cluster.deploy(App(...)) [1.2.2 name of apps.deploy]")
    app = App("web", image="nginx:stable-alpine", port=80, health="/", scale=2)
    began = time.monotonic()
    with Cluster(url, api_key=key) as cluster:
        deployment = cluster.deploy(app)
        say(f"deployment {deployment.id} answered {time.monotonic() - began:.1f} s after the call")
        pods, took = wait_two_pods_ready(cluster, 240)
        say("pods: " + json.dumps([{"id": p.id, "state": p.state, "ready": p.ready, "machine": p.machine_id} for p in pods]))
    ready_after = time.monotonic() - began
    if not check("both pods are ready", took is not None, f"{ready_after:.1f} s after the deploy call" if took is not None else "not ready within 240 s"):
        show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -60"], limit=8000)
        show(["sh", "-c", "docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'"])
        return finish(mode)

    # The init machine is also an ingress machine: its Caddy and DNS containers start after the init.
    # They are not pods; wait for them (at most 90 s) so that the uninstall does not meet them half started.
    for _ in range(90):
        names = {c["name"]: c["running"] for c in inspect_all().values()}
        if names.get("nca-caddy") and names.get("nca-caddy-dns"):
            break
        time.sleep(1)
    say(f"ingress containers before the uninstall: {sorted(n for n in names if n.startswith('nca-caddy'))}")
    time.sleep(3)

    # Everything recorded before the uninstall.
    before = inspect_all()
    pods_before = pod_containers(before)
    check("two running containers carry the pods' nca.alloc labels", len(pods_before) == 2 and all(c["running"] for c in pods_before.values()),
          f"{len(pods_before)} containers")
    say("containers before the uninstall (id, name, image, started_at, restarts, nca labels):")
    for cid, c in sorted(before.items(), key=lambda kv: kv[1]["name"]):
        say(f"  {cid[:12]} {c['name']} {c['image']} {c['status']} started {c['started_at']} restarts {c['restarts']} labels {c['labels']}")
    pod_ids = sorted(p.id for p in pods)
    say(f"pod ids {pod_ids}; nca.alloc labels {sorted(c['labels']['nca.alloc'] for c in pods_before.values())}")
    check("each pod of the API is one of the two containers (pod id web:<slot>:<allocation> = nca.alloc and nca.allocated_at)",
          sorted(pod_of(c) for c in pods_before.values()) == pod_ids, f"pods {pod_ids}", group="extra")
    hashes_before = etc_hashes()
    listing_before = data_listing()
    for path, digest in sorted(hashes_before.items()):
        say(f"  sha256 {digest}  {path}")
    say(f"/var/lib/nca before: {len(listing_before)} entries")
    for entry in listing_before:
        say("   " + entry)
    web_before = {cid: [serves(ip_) for ip_ in c["ips"]] for cid, c in pods_before.items()}
    say(f"HTTP GET / on each pod before: {web_before}")
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    boot_time = sh(["uptime", "-s"]).out.strip()
    holders = sh(["sudo", "grep", "-rlaF", cluster_id, "/var/lib/nca"]).out.split()
    say(f"files under /var/lib/nca that name the cluster before the uninstall: {sorted(holders)}")
    unit_before = sh(["cat", "/etc/systemd/system/nca.service"]).out
    code, status_before, _ = status_json()
    say("status --json local before: " + json.dumps((status_before or {}).get("local")))

    say("== sudo nca uninstall (no --purge)")
    events = open(OUT / "docker-events.jsonl", "w")
    watcher = subprocess.Popen(["docker", "events", "--format", "{{json .}}"], stdout=events, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    un = sh(STRACE + ["-o", str(OUT / "uninstall.strace"), NCA, "uninstall"], timeout=180)
    say(f"exit {un.code} after {un.secs:.1f} s; stdout: {scrub(un.out).strip()}; stderr: {first(un.err)}")
    time.sleep(3)
    watcher.terminate()
    watcher.wait()
    events.close()
    check("`sudo nca uninstall` exits 0", un.code == 0, first(un.err))

    # The criteria.
    check("the unit file is absent", not exists("/etc/systemd/system/nca.service"))
    units = sh(["systemctl", "list-unit-files", "nca.service", "--no-legend"]).out.strip()
    check("`systemctl list-unit-files nca.service` lists nothing; no wants link", units == "" and not exists("/etc/systemd/system/multi-user.target.wants/nca.service"), units)
    active = sh(["systemctl", "is-active", "nca"])
    check("`systemctl is-active nca` is not active", active.out.strip() != "active", f"printed {active.out.strip()!r}, exit {active.code}")
    check("no nca daemon process is left", sh(["pgrep", "-f", "nca daemon"]).code != 0)
    for path in ("/var/lib/nca/state.db", "/var/lib/nca/tls", "/etc/nca/config.json"):
        check(f"{path} exists", exists(path))
    check("/run/nca is gone", not exists("/run/nca"))
    hashes_after = etc_hashes()
    changed = {p: (hashes_before.get(p), hashes_after.get(p)) for p in set(hashes_before) | set(hashes_after) if hashes_before.get(p) != hashes_after.get(p)}
    check("every file under /etc/nca keeps its sha256 (and none was added or removed)", hashes_before == hashes_after and bool(hashes_before),
          f"{len(hashes_before)} files compared; differences {sorted(changed)}")
    listing_after = data_listing()
    def sidecar(entry: str) -> bool:
        return entry.endswith(("-wal", "-shm"))

    lost = sorted(e for e in set(listing_before) - set(listing_after) if not sidecar(e))
    gone_sidecars = sorted(e for e in set(listing_before) - set(listing_after) if sidecar(e))
    added = sorted(set(listing_after) - set(listing_before))
    check("no file or directory under /var/lib/nca was deleted (SQLite -wal and -shm files that a clean stop folds into the database are not counted)",
          lost == [], f"{len(listing_before)} entries before, {len(listing_after)} after; deleted {lost[:10]}; "
          f"sidecars folded at stop {gone_sidecars}; new {added[:10]}")
    after = inspect_all()
    missing = [c[:12] for c in pods_before if c not in after]
    not_running = [c[:12] for c in pods_before if c in after and not after[c]["running"]]
    check("both pod containers are running with the recorded ids", not missing and not not_running and len(pods_before) == 2,
          f"missing {missing}, not running {not_running}; ids {[c[:12] for c in pods_before]}", target=True)
    moved = {c[:12]: (pods_before[c]["started_at"], after[c]["started_at"]) for c in pods_before if c in after and after[c]["started_at"] != pods_before[c]["started_at"]}
    check("their start times (docker inspect State.StartedAt) are unchanged and restart counts are 0",
          not missing and not moved and all(after[c]["restarts"] == pods_before[c]["restarts"] == 0 for c in pods_before if c in after),
          f"changed {moved}; started {[pods_before[c]['started_at'] for c in pods_before]}", target=True)
    other_before = {i: c for i, c in before.items() if i not in pods_before}
    other_after = {i: after.get(i) for i in other_before}
    check("every other container (Caddy, DNS) is also still the same container, running", all(
        other_after[i] and other_after[i]["running"] == c["running"] and other_after[i]["started_at"] == c["started_at"] for i, c in other_before.items()),
          f"{len(other_before)} others: " + ", ".join(f"{c['name']}={'kept' if other_after[i] else 'removed'}" for i, c in other_before.items()),
          group="extra", target=True)
    ev: dict[str, int] = {}
    bad = 0
    for line in (OUT / "docker-events.jsonl").read_text().splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        key_ = f"{event.get('Type')}/{event.get('Action')}"
        ev[key_] = ev.get(key_, 0) + 1
        if event.get("Type") == "container" and event.get("Action", "").split(":")[0] in ("kill", "stop", "die", "destroy", "pause", "restart", "oom"):
            bad += 1
    check("Docker reports no kill, stop, die, destroy, pause, restart or oom of a container during the uninstall", bad == 0, f"events {ev or 'none'}", target=True)
    web_after = {cid: [serves(ip_) for ip_ in pods_before[cid]["ips"]] for cid in pods_before}
    check("each pod still answers HTTP 200 on its address after the uninstall", all(v and all(x == "200" for x in v) for v in web_after.values()) and len(web_after) == 2,
          f"{web_after}", group="extra", target=True)
    check("the host was not powered off or rebooted (same boot id and boot time)", Path("/proc/sys/kernel/random/boot_id").read_text().strip() == boot_id and sh(["uptime", "-s"]).out.strip() == boot_time,
          f"boot {boot_time}")
    holders_after = sh(["sudo", "grep", "-rlaF", cluster_id, "/var/lib/nca"]).out.split()
    main_before = sorted(h for h in holders if not h.endswith(("-wal", "-shm")))
    check("the machine was not removed from the cluster: every database file that named the cluster id still names it (state.db among them)",
          bool(main_before) and set(main_before) <= set(holders_after) and "/var/lib/nca/state.db" in holders_after,
          f"before {sorted(holders)}; after {sorted(holders_after)}")
    exec_summary(OUT / "uninstall.strace", "sudo nca uninstall")
    say("after the uninstall: " + json.dumps({c[:12]: {"running": a["running"], "started_at": a["started_at"]} for c, a in after.items() if c in pods_before}))

    if control:
        return finish("control")

    # Reported apart: nca install again.
    say("== apart: sudo nca install again")
    began = time.monotonic()
    again = sh(STRACE + ["-o", str(OUT / "reinstall.strace"), NCA, "install"], timeout=180)
    say(f"exit {again.code} after {again.secs:.1f} s; stdout: {scrub(again.out).strip()}; stderr: {first(again.err)}")
    check("reinstall: `sudo nca install` exits 0", again.code == 0, first(again.err), group="extra")
    check("reinstall: unit active and enabled again", sh(["systemctl", "is-active", "nca"]).out.strip() == "active" and sh(["systemctl", "is-enabled", "nca"]).out.strip() == "enabled", "", group="extra")
    same_machine = False
    detail = ""
    for _ in range(120):
        code, data, _t = status_json()
        local = (data or {}).get("local") or {}
        detail = f"initialised {local.get('initialised')!r}, machine {local.get('machine')!r}, cluster {local.get('cluster_id')!r}"
        if local.get("initialised") is True and local.get("machine") == machine_id and local.get("cluster_id") == cluster_id:
            same_machine = True
            break
        time.sleep(1)
    check("reinstall: the machine comes back with the same machine id and cluster id", same_machine, f"{detail}; {time.monotonic() - began:.1f} s after the install started", group="extra")
    pods_now: list = []
    ready_in = None
    with Cluster(url, api_key=key) as cluster:
        pods_now, ready_in = wait_two_pods_ready(cluster, 120)
        machines = [(m.id, m.state) for m in cluster.machines.list()] if same_machine else []
    check("reinstall: the daemon lists the same machine as active, with the same API key", [m for m in machines if m[0] == machine_id and m[1] == "active"] != [], str(machines), group="extra")
    check("reinstall: both pods are ready again", ready_in is not None, f"{ready_in if ready_in is None else round(ready_in, 1)} s after the daemon answered", group="extra")
    final = inspect_all()
    pods_final = pod_containers(final)
    check("reinstall: the containers are the same ones (same ids, same start times, running), and no new pod container exists",
          sorted(pods_final) == sorted(pods_before) and all(final[c]["running"] and final[c]["started_at"] == pods_before[c]["started_at"] for c in pods_before if c in final),
          f"ids before {[c[:12] for c in pods_before]}, ids now {[c[:12] for c in pods_final]}", group="extra")
    check("reinstall: the pods the cluster lists are those containers (pod id = nca.alloc and nca.allocated_at)",
          sorted(p.id for p in pods_now) == sorted(pod_of(c) for c in pods_final.values()) == pod_ids,
          f"pods {sorted(p.id for p in pods_now)}, before {pod_ids}", group="extra")
    show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -25"], limit=5000)
    exec_summary(OUT / "reinstall.strace", "sudo nca install (second time)")
    return finish("product")


# ── verdict ────────────────────────────────────────────────────────────────────────────────────


def finish(mode: str) -> int:
    criteria = [c for c in CHECKS if c["group"] == "criteria"]
    failed = [c["name"] for c in criteria if not c["ok"]]
    say("== summary")
    for c in CHECKS:
        say(f"  {'PASS' if c['ok'] else 'FAIL'} [{c['group']}] {c['name']}")
    (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=1))
    extras = [c["name"] for c in CHECKS if c["group"] == "extra" and not c["ok"]]
    if mode == "control":
        targets = [c for c in CHECKS if c["target"]]
        wrong_pass = [c["name"] for c in targets if c["ok"] and c["group"] == "criteria"]
        outside = [c["name"] for c in criteria if not c["ok"] and not c["target"]]
        ok = bool(targets) and any(not c["ok"] for c in targets if c["group"] == "criteria") and not outside
        say(f"CONTROL: failed as intended {[c['name'] for c in targets if not c['ok']]}; "
            f"criteria that should have failed but passed {wrong_pass}; criteria that failed outside the target {outside}")
        say("CONTROL " + ("BEHAVED AS INTENDED" if ok else "DID NOT BEHAVE AS INTENDED"))
        return 0 if ok else 1
    say(f"CRITERIA failed: {failed}; extras failed: {extras}")
    say("RESULT " + ("PASS" if not failed else "FAIL"))
    return 0 if not failed else 1


def main() -> int:
    global _log
    if len(sys.argv) != 3 or sys.argv[1] not in ("cor001", "cor002") or sys.argv[2] not in ("product", "control"):
        print(__doc__)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    _log = open(OUT / f"{sys.argv[1]}-{sys.argv[2]}.log", "w")
    say(f"== {sys.argv[1]} {sys.argv[2]} at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")
    try:
        return {"cor001": cor001, "cor002": cor002}[sys.argv[1]](sys.argv[2])
    except Exception as error:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR: " + scrub("".join(traceback.format_exception(error))))
        return 3


if __name__ == "__main__":
    sys.exit(main())
