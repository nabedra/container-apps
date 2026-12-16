#!/usr/bin/env python3
"""COR-007, COR-008 and COR-009 on fresh GitHub-hosted runners (see evidence/COR-007.md, COR-008.md, COR-009.md).

    smoke.py a product|ctl007|ctl009   defaults: `sudo nca init --name prod --advertise IP:7400`, the 30 s items,
                                       a one-pod HTTP app with routes=[Route("example.test", https=False)]
                                       (COR-007 and COR-009 share this runner)
    smoke.py b product|ctl008          defaults, then an app with scale=5 (COR-008, default block)
    smoke.py c product                 `--pod-cidr 10.200.0.0/16 --machine-prefix 24`, then scale=5 (COR-008)

A control is the same script run with a mutant binary. It behaves as intended (exit 0) only when at least one
check tagged with its name fails and no other criterion fails. A product run exits 0 when every criterion passes.
The API key is kept in memory only: it is never written to a file by this script, every line printed is scrubbed
of it, and before the script ends every file in the output directory is searched for it.

Environment: SMOKE_OUT (output directory), PRODUCT_DIR (checkout of the product commit, for the SDK).
"""

from __future__ import annotations

import ipaddress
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
IMAGE = "nginx:stable-alpine"
PODS_FOR_COR008 = 5

_replace: list[tuple[str, str]] = []
CHECKS: list[dict] = []
LEAKS: list[str] = []
KEY = ""
_log = None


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


def check(rec: str, name: str, ok: bool, detail: str = "", group: str = "criteria", target: str = "") -> bool:
    """`rec` is the record the sentence belongs to; `group` is criteria (judged) or extra (reported);
    `target` names the control that must fail this check."""
    CHECKS.append({"rec": rec, "name": name, "ok": bool(ok), "detail": scrub(detail), "group": group, "target": target})
    say(f"CHECK [{rec} {group}] {name}: {'PASS' if ok else 'FAIL'}" + (f" ({detail})" if detail else ""))
    return bool(ok)


class R:
    def __init__(self, code: int, out: str, err: str, secs: float) -> None:
        self.code, self.out, self.err, self.secs = code, out, err, secs


def sh(cmd: list[str], timeout: float = 120, stdin: str | None = None, key_ok: bool = False) -> R:
    began = time.monotonic()
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        return R(124, "", "timeout", time.monotonic() - began)
    except FileNotFoundError as error:
        return R(127, "", str(error), time.monotonic() - began)
    if KEY and not key_ok and (KEY in done.stdout or KEY in done.stderr):
        LEAKS.append(" ".join(cmd)[:120])
    return R(done.returncode, done.stdout, done.stderr, time.monotonic() - began)


def show(cmd: list[str] | str, limit: int = 3000) -> R:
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


def advertise_ip() -> str:
    route = sh(["ip", "-4", "route", "get", "1.1.1.1"]).out.split()
    ip = route[route.index("src") + 1]
    _replace.append((ip, "<runner-ip>"))
    return ip


def nca_json(*args: str, timeout: float = 60) -> tuple[R, dict | None]:
    r = sh(["sudo", NCA, "--json", *args], timeout=timeout)
    try:
        return r, json.loads(r.out)
    except json.JSONDecodeError:
        return r, None


def load() -> str:
    return Path("/proc/loadavg").read_text().split()[0]


# ── the host ───────────────────────────────────────────────────────────────────────────────────


def inventory() -> None:
    say("== host inventory")
    say(f"runner image: {os.environ.get('ImageOS', '?')} {os.environ.get('ImageVersion', '?')}; load {load()}")
    show("uname -r")
    show(["sh", "-c", ". /etc/os-release; echo $PRETTY_NAME"])
    show("systemctl --version")
    show(["docker", "version", "--format", "client {{.Client.Version}} server {{.Server.Version}}"])
    show(["nproc"])
    show(["sh", "-c", "free -m | head -2"])
    for program in ("wg", "wg-quick", "nft", "ip", "modprobe", "strace", "python3", "curl", "caddy", "coredns"):
        say(f"  {program}: {sh(['sh', '-c', f'command -v {program}']).out.strip() or 'absent'}")
    show(["sh", "-c", "dpkg -s wireguard-tools 2>/dev/null | grep -E '^(Package|Version|Status)' || echo 'wireguard-tools not installed'"])
    show(["sh", "-c", "lsmod | grep -E 'wireguard|br_netfilter|nf_tables' | cut -c1-80 || true"])
    show(["sh", "-c", f"sha256sum {NCA}"])
    show([NCA, "version"])
    show(["sh", "-c", "ip -4 -o addr | cut -c1-120; ip -4 route"])
    show(["sh", "-c", "docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}'"])


def preconditions(job: str) -> None:
    say("== preconditions: nothing of nca was on the host")
    units = sh(["systemctl", "list-unit-files", "nca.service", "--no-legend"])
    check("all", "pre: `systemctl list-unit-files nca.service` lists nothing", units.out.strip() == "", units.out.strip(), group="extra")
    for path in ("/var/lib/nca", "/etc/nca", "/run/nca", "/etc/systemd/system/nca.service"):
        check("all", f"pre: {path} does not exist", not exists(path), group="extra")
    nets = sh(["docker", "network", "ls", "--format", "{{.Name}}"]).out.split()
    check("all", "pre: no Docker network named nca", "nca" not in nets, str(nets), group="extra")
    listening = sh(["sudo", "ss", "-H", "-ltnp", "( sport = :80 or sport = :443 )"]).out.strip().splitlines()
    outside = [line for line in listening if not (line.split() + ["", "", "", ""])[3].startswith("127.")]
    say("listeners on 80 and 443 before anything: " + (" | ".join(listening) or "none"))
    check("all", "pre: nothing listens on TCP 80 or 443 outside 127.0.0.0/8", outside == [], "; ".join(outside) or "free", group="extra")
    if job == "c":
        routes = sh(["ip", "-4", "-o", "route"]).out + sh(["ip", "-4", "-o", "addr"]).out
        docker_subnets = sh(["sh", "-c",
                             "docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'"]).out
        wanted = ipaddress.ip_network("10.200.0.0/16")
        seen = []
        for token in re.findall(r"\b\d+\.\d+\.\d+\.\d+(?:/\d+)?\b", routes + " " + docker_subnets):
            try:
                net = ipaddress.ip_network(token, strict=False)
            except ValueError:
                continue
            if net.overlaps(wanted):
                seen.append(token)
        check("COR-008", "pre: no route, interface address or Docker network of the runner overlaps 10.200.0.0/16", not seen,
              f"overlapping: {sorted(set(seen))}" if seen else "none overlaps", group="extra")


# ── execve and connect traces ──────────────────────────────────────────────────────────────────

STRACE = ["sudo", "strace", "--seccomp-bpf", "-f", "-ttt", "-s", "0", "-e", "trace=connect,sendto,sendmsg,sendmmsg,execve"]
LINE = re.compile(r"^(?P<pid>\d+)\s+(?P<ts>\d+\.\d+)\s+(?P<call>\w+)\((?P<args>.*)$")
INET = re.compile(r'sa_family=AF_INET, sin_port=htons\((\d+)\), sin_addr=inet_addr\("([\d.]+)"\)')
INET6 = re.compile(r'sa_family=AF_INET6, sin6_port=htons\((\d+)\).*?inet_pton\(AF_INET6, "([0-9a-fA-F:.]+)"')
UNIX = re.compile(r'sa_family=AF_UNIX, sun_path=(@?"[^"]*")')
EXEC = re.compile(r'^"([^"]*)"')


def parse_trace(text: str, t_from: float, t_to: float) -> dict:
    """Destinations of connect, sendto, sendmsg and sendmmsg between two epoch times; pid -> program."""
    programs: dict[str, str] = {}
    dests: dict[tuple, dict] = {}
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        pid, ts, call, args = m.group("pid"), float(m.group("ts")), m.group("call"), m.group("args")
        if call == "execve":
            e = EXEC.match(args)
            if e and "ENOENT" not in line:
                programs[pid] = e.group(1).rsplit("/", 1)[-1]
            continue
        if not (t_from <= ts <= t_to):
            continue
        found = None
        i4, i6, un = INET.search(args), INET6.search(args), UNIX.search(args)
        if i4:
            found = ("inet", i4.group(2), int(i4.group(1)))
        elif i6:
            found = ("inet6", i6.group(2), int(i6.group(1)))
        elif un:
            found = ("unix", un.group(1), 0)
        elif "sa_family=AF_NETLINK" in args:
            found = ("netlink", "", 0)
        if found is None:
            continue
        entry = dests.setdefault(found, {"count": 0, "programs": set(), "calls": set()})
        entry["count"] += 1
        entry["programs"].add(programs.get(pid, "nca (thread)"))
        entry["calls"].add(call)
    return {"dests": dests, "programs": programs}


def classify(dests: dict, own_ips: set[str], local_nets: list) -> dict[str, list]:
    """loopback / this host / link-local / other. Unix and netlink sockets never leave the host."""
    groups: dict[str, list] = {"unix": [], "netlink": [], "loopback": [], "this-host": [], "link-local": [], "other": []}
    for (family, addr, port), info in sorted(dests.items()):
        row = (addr, port, info["count"], sorted(info["programs"]), sorted(info["calls"]))
        if family in ("unix", "netlink"):
            groups[family].append(row)
            continue
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            groups["other"].append(row)
            continue
        if ip.is_unspecified:
            # connect() to 0.0.0.0 or :: reaches this host; the wg tool does it on UDP port 51820 (pilot run, see the note)
            groups["this-host"].append(row)
        elif ip.is_loopback:
            groups["loopback"].append(row)
        elif addr in own_ips or any(ip in net for net in local_nets):
            groups["this-host"].append(row)
        elif ip.is_link_local:
            groups["link-local"].append(row)
        else:
            groups["other"].append(row)
    return groups


def local_view() -> tuple[set[str], list]:
    """The addresses of this host's interfaces and the subnets of its Docker networks (pods live there)."""
    own = set()
    for line in sh(["ip", "-4", "-o", "addr"]).out.splitlines():
        parts = line.split()
        if "inet" in parts:
            own.add(parts[parts.index("inet") + 1].split("/")[0])
    nets = []
    ids = sh(["docker", "network", "ls", "-q"]).out.split()
    if ids:
        out = sh(["docker", "network", "inspect", *ids, "--format", "{{range .IPAM.Config}}{{.Subnet}} {{end}}"]).out
        for token in out.split():
            try:
                nets.append(ipaddress.ip_network(token, strict=False))
            except ValueError:
                pass
    return own, nets


# ── the key ────────────────────────────────────────────────────────────────────────────────────


def mask_key(key: str) -> None:
    global KEY
    KEY = key
    _replace.append((key, "<api key>"))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{key}", flush=True)


def files_with_key(paths: list[str], extra: list[str] | None = None) -> list[str]:
    """Files under `paths` that contain the key (grep -rlaF, the pattern read from stdin)."""
    cmd = ["sudo", "grep", "-rlaF", "-D", "skip", "-f", "-", *(extra or []), *paths]
    r = sh(cmd, stdin=KEY + "\n", key_ok=True, timeout=600)
    return sorted(line for line in r.out.splitlines() if line)


# ── the checks both runner kinds share ─────────────────────────────────────────────────────────


def setup_host(job: str) -> None:
    inventory()
    preconditions(job)
    say("== sudo nca install")
    r = sh(["sudo", NCA, "install"], timeout=120)
    check("all", "`sudo nca install` exits 0", r.code == 0, first(r.err), group="extra")


def parse_init(out: str) -> dict:
    text = out
    key = re.search(r"^api key\s+(\S+)", text, re.M)
    cluster = re.search(r"^initialised cluster\s+(\S+)", text, re.M)
    machine = re.search(r"^machine\s+(\S+)", text, re.M)
    ca = re.search(r"^ca fingerprint\s+(\S+)", text, re.M)
    return {"key": key.group(1) if key else "", "cluster": cluster.group(1) if cluster else "",
            "machine": machine.group(1) if machine else "", "ca": ca.group(1) if ca else "",
            "key_count": len(KEY_PATTERN.findall(text))}


def run_init(args: list[str], traced: Path | None) -> tuple[R, dict, float, float]:
    """Runs `sudo nca init ...` (plain output, as a person sees it). Returns the result, the parsed answer and the
    wall-clock start and end (epoch seconds). The answer is never printed."""
    cmd = ["sudo"]
    if traced is not None:
        cmd += ["strace", "--seccomp-bpf", "-f", "-ttt", "-s", "0", "-e", "trace=connect,sendto,sendmsg,sendmmsg,execve", "-o", str(traced)]
    cmd += [NCA, "init", *args]
    t_from = time.time()
    r = sh(cmd, timeout=300, key_ok=True)
    t_to = time.time()
    parsed = parse_init(r.out)
    if parsed["key"]:
        mask_key(parsed["key"])
    return r, parsed, t_from, t_to


def sdk_cluster(url: str):
    from nabedra_container_apps import Cluster

    return Cluster(url, api_key=KEY)


def caddy_ports() -> set[int]:
    """TCP ports that a process named caddy listens on (any address)."""
    ports = set()
    for line in sh(["sudo", "ss", "-H", "-ltnp"]).out.splitlines():
        parts = line.split()
        if len(parts) > 3 and "caddy" in line:
            ports.add(int(parts[3].rsplit(":", 1)[1]))
    return ports


def docker_network_nca() -> dict | None:
    r = sh(["docker", "network", "inspect", "nca"])
    try:
        return json.loads(r.out)[0]
    except (json.JSONDecodeError, IndexError):
        return None


def pod_summary(pods: list) -> list[dict]:
    return [{"id": p.id, "state": p.state, "ready": p.ready, "machine": p.machine_id, "addresses": list(p.addresses)} for p in pods]


# ── job a: COR-007 and COR-009 ────────────────────────────────────────────────────────────────


def job_a(mode: str) -> int:
    from_dropin = Path("/var/log/nca-daemon.strace")
    say(f"== COR-007 and COR-009 on a fresh runner, defaults; mode {mode}")
    setup_host("a")
    # The daemon runs under strace from before `nca init` (a systemd drop-in), so that its connects during init are listed.
    say("== daemon under strace: systemd drop-in, observation of connect, sendto, sendmsg, execve (no payloads)")
    dropin = ("[Service]\nExecStart=\nExecStart=/usr/bin/strace --seccomp-bpf -f -ttt -s 0 -e trace=connect,sendto,sendmsg,sendmmsg,execve "
              f"-o {from_dropin} {NCA} daemon\n")
    sh(["sudo", "mkdir", "-p", "/etc/systemd/system/nca.service.d"])
    sh(["sudo", "tee", "/etc/systemd/system/nca.service.d/trace.conf"], stdin=dropin)
    sh(["sudo", "systemctl", "daemon-reload"])
    sh(["sudo", "systemctl", "restart", "nca"], timeout=120)
    for _ in range(60):
        if exists("/run/nca/nca.sock", "S"):
            break
        time.sleep(0.5)
    show(["systemctl", "is-active", "nca"])
    ip = advertise_ip()
    url = f"https://{ip}:7400"
    own, local_nets = local_view()

    # ── sudo nca init: the 30 s clock starts here ──
    say(f"== sudo nca init --name prod --advertise <runner-ip>:7400   (load {load()})")
    t0 = time.monotonic()
    cli_trace = OUT / "init-cli.strace"
    r, init, wall_from, wall_to = run_init(["--name", "prod", "--advertise", f"{ip}:7400"], cli_trace)
    init_secs = time.monotonic() - t0
    say(f"init exit {r.code} after {init_secs:.1f} s; stderr: {first(r.err)}")
    for line in r.out.splitlines():
        if not line.startswith("api key"):
            say("  init stdout: " + line)
    say("  init stdout: api key         <api key> (shown once, masked here)")
    if not check("COR-007", "`sudo nca init --name prod --advertise IP:7400` exits 0 and prints a key, a cluster id and a machine id",
                 r.code == 0 and bool(init["key"] and init["cluster"] and init["machine"]),
                 f"exit {r.code}; key {'printed' if init['key'] else 'missing'}; cluster {init['cluster']}; machine {init['machine']}"):
        show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -40"], limit=6000)
        return finish(mode)
    check("COR-007", "the key is printed once: it appears exactly once in the stdout of init, and not on stderr",
          init["key_count"] == 1 and KEY not in r.err, f"{init['key_count']} key-shaped strings in stdout; on stderr: {KEY in r.err}")
    check("COR-007", "the printed key is a self-contained credential `nca_v1.<...>`", KEY.startswith("nca_v1.") and KEY.count(".") >= 2,
          f"prefix {KEY[:7]}, {len(KEY)} characters, {KEY.count('.')} dots")
    machine_id, cluster_id = init["machine"], init["cluster"]

    # ── the first command after init: nca machine get (COR-009: no other command before it) ──
    gap = time.monotonic() - t0 - init_secs
    mget, machine = nca_json("machine", "get", machine_id)
    say(f"first command after init: `nca machine get {machine_id}` started {gap:.2f} s after init returned; exit {mget.code}")
    say("machine: " + json.dumps({k: (machine or {}).get(k) for k in ("id", "role", "raft_role", "ingress", "state", "last_seen", "labels", "daemon_version")}))
    check("COR-009", "`nca machine get` right after init, with no other command, shows `ingress` true",
          machine is not None and machine.get("ingress") is True, f"ingress {(machine or {}).get('ingress')!r}", target="ctl009")
    check("COR-007", "`nca machine get` shows the machine `active` and reachable (state `active`, not `suspect` or `unreachable`; last_seen set)",
          machine is not None and machine.get("state") == "active" and machine.get("last_seen") is not None,
          f"state {(machine or {}).get('state')!r}, last_seen {(machine or {}).get('last_seen')!r}")
    check("COR-007", "the machine of `machine get` is the machine init printed, and it is the leader of the cluster",
          machine is not None and machine.get("id") == machine_id and machine.get("raft_role") == "leader",
          f"id {(machine or {}).get('id')}, raft_role {(machine or {}).get('raft_role')!r}")

    cs, status = nca_json("cluster", "status")
    say("cluster status --json: " + json.dumps(status))
    voters = (status or {}).get("voter_ids") or []
    check("COR-007", "`nca cluster status --json` shows name prod, exactly one voter equal to the leader, 1 machine, 0 apps and 0 pods",
          status is not None and status.get("name") == "prod" and len(voters) == 1 and voters[0] == status.get("leader_id")
          and status.get("machine_count") == 1 and status.get("app_count") == 0 and status.get("pod_count") == 0,
          f"name {(status or {}).get('name')!r}, voters {voters}, leader {(status or {}).get('leader_id')!r}, machines "
          f"{(status or {}).get('machine_count')}, apps {(status or {}).get('app_count')}, pods {(status or {}).get('pod_count')}",
          target="ctl007")
    check("COR-007", "the voter is the init machine and the cluster id is the one init printed",
          status is not None and voters == [machine_id] and status.get("id") == cluster_id,
          f"voter {voters}, machine {machine_id}; status id {(status or {}).get('id')}, printed {cluster_id}", group="extra")

    # The SDK over TLS from the runner itself (the live part of the record uses a client container).
    began = time.monotonic()
    sdk_ok, sdk_detail = False, ""
    try:
        with sdk_cluster(url) as cluster:
            st = cluster.status()
            sdk_ok = st.name == "prod" and st.id == cluster_id and st.machine_count == 1
            sdk_detail = f"name {st.name!r}, voters {st.voter_ids}, leader {st.leader_id!r}, machines {st.machine_count}, apps {st.app_count}, pods {st.pod_count}"
    except Exception as error:  # noqa: BLE001
        sdk_detail = f"{type(error).__name__}: {first(str(error))}"
    sdk_secs = time.monotonic() - began
    check("COR-007", "`Cluster(url, api_key=key).status()` with the printed key succeeds over TLS from the runner",
          sdk_ok, f"{sdk_secs:.2f} s; {sdk_detail}", group="extra")
    elapsed = time.monotonic() - t0
    check("COR-007", "every item above (init, machine get, cluster status) was read within 30 s of the start of `nca init`",
          elapsed <= 30.0, f"{elapsed:.1f} s after the start of init (init {init_secs:.1f} s; load {load()})")

    # ── deploy a one-pod app that serves HTTP, with a route ──
    from nabedra_container_apps import App, Route

    say("== deploy: one pod, routes=[Route(\"example.test\", https=False)]")
    app = App("web", image=IMAGE, port=80, health="/", scale=1, routes=[Route("example.test", https=False)])
    deployment, ready_secs, pod, pods_now = None, None, None, []
    began = time.monotonic()
    try:
        with sdk_cluster(url) as cluster:
            deployment = cluster.deploy(app)
            answered = time.monotonic() - began
            say(f"deployment {deployment.id}: revision {deployment.revision}, action {deployment.action}, answered {answered:.2f} s after the call")
            while time.monotonic() - began < 60:
                pods_now = cluster.apps.pods("web")
                if len(pods_now) == 1 and pods_now[0].state == "ready" and pods_now[0].ready:
                    ready_secs = time.monotonic() - began
                    pod = pods_now[0]
                    break
                time.sleep(0.5)
            after = cluster.status()
    except Exception as error:  # noqa: BLE001
        say(f"deploy error: {type(error).__name__}: {first(str(error))}")
        after = None
    check("COR-007", "deploying a one-pod app returns a deployment with a revision",
          deployment is not None and isinstance(deployment.revision, int) and deployment.revision >= 1 and bool(deployment.id),
          f"id {getattr(deployment, 'id', None)}, revision {getattr(deployment, 'revision', None)}, action {getattr(deployment, 'action', None)}")
    check("COR-007", "its pod is ready, on this machine, within 60 s of the deploy call",
          pod is not None and pod.machine_id == machine_id,
          f"ready after {ready_secs if ready_secs is None else round(ready_secs, 1)} s; pods {json.dumps(pod_summary(pods_now))}; machine {machine_id}")
    check("COR-007", "afterwards the cluster counts 1 app and 1 pod (still one voter, one machine)",
          after is not None and after.app_count == 1 and after.pod_count == 1 and len(after.voter_ids) == 1 and after.machine_count == 1,
          f"apps {getattr(after, 'app_count', None)}, pods {getattr(after, 'pod_count', None)}", group="extra")
    if pod is None:
        show(["sh", "-c", "docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'; sudo journalctl -u nca --no-pager -o short-monotonic | tail -40"], limit=8000)

    # ── COR-009: the route answers, the proxy runs with host networking ──
    say("== COR-009: curl through the ingress proxy")
    ready_mono = began + ready_secs if ready_secs is not None else time.monotonic()
    pod_ip = ""
    if pod is not None and pod.addresses:
        pod_ip = str(ipaddress.ip_interface(pod.addresses[0]).ip)
    direct = sh(["curl", "-sS", "--max-time", "5", "-o", "-", f"http://{pod_ip}:80/"]) if pod_ip else R(1, "", "no pod", 0.0)
    say(f"the pod answers directly on its own address: exit {direct.code}, {len(direct.out)} bytes")
    ok_curl, curl_secs, status_code, body = False, None, "", ""
    c = R(0, "", "", 0.0)
    while time.monotonic() - ready_mono < 60:
        c = sh(["curl", "-sS", "--max-time", "5", "-o", "/tmp/cor009-body", "-w", "%{http_code}", "-H", "Host: example.test", "http://127.0.0.1/"], timeout=20)
        status_code = c.out.strip()
        if status_code == "200":
            ok_curl, curl_secs = True, time.monotonic() - ready_mono
            body = Path("/tmp/cor009-body").read_text(errors="replace")
            break
        time.sleep(1)
    check("COR-009", "within 60 s of the pod becoming ready, `curl -H 'Host: example.test' http://127.0.0.1/` returns status 200",
          ok_curl, f"{'first 200 after ' + format(curl_secs, '.1f') + ' s' if ok_curl else 'last status ' + repr(status_code) + ', exit ' + str(c.code) + ': ' + first(c.err)}",
          target="ctl009")
    check("COR-009", "the curl returns the pod's response (the body equals the body the pod gives on its own address)",
          ok_curl and direct.code == 0 and body == direct.out and "nginx" in body.lower(),
          f"{len(body)} bytes through the proxy, {len(direct.out)} bytes direct; first line {first(body)!r}", target="ctl009")
    proxies = {}
    for name in ("nca-caddy", "nca-caddy-dns"):
        i = sh(["docker", "inspect", name, "--format", "{{.HostConfig.NetworkMode}} {{.State.Running}} {{.Config.Image}} {{.Id}}"])
        proxies[name] = i.out.split() if i.code == 0 else []
    say(f"proxy containers (network mode, running, image, id): { {k: v[:3] + [v[3][:12]] if v else 'absent' for k, v in proxies.items()} }")
    caddy = proxies["nca-caddy"]
    check("COR-009", "the ingress proxy container (nca-caddy) runs with host networking",
          len(caddy) >= 3 and caddy[0] == "host" and caddy[1] == "true", f"{caddy[:3] if caddy else 'no such container'}", target="ctl009")
    dns = proxies["nca-caddy-dns"]
    check("COR-009", "the proxy's resolver container (nca-caddy-dns) also runs with host networking", len(dns) >= 3 and dns[0] == "host" and dns[1] == "true",
          f"{dns[:3] if dns else 'no such container'}", group="extra", target="ctl009")
    ss = sh(["sudo", "ss", "-H", "-ltnp", "( sport = :80 or sport = :443 )"]).out
    say("listeners on 80 and 443:\n" + ss.rstrip())
    ports = caddy_ports()
    check("COR-009", "caddy listens on TCP 80 (the only route is plain HTTP)", 80 in ports, f"caddy listens on {sorted(ports)}", group="extra", target="ctl009")
    check("COR-009", "caddy also listens on TCP 443 while the only route is plain HTTP (the specification names ports 80 and 443)", 443 in ports,
          f"caddy listens on {sorted(ports)}", group="extra")
    m2, machine2 = nca_json("machine", "get", machine_id)
    check("COR-009", "`nca machine get` still shows ingress true after the deploy (and the machine carries the label ingress=true)",
          machine2 is not None and machine2.get("ingress") is True and (machine2.get("labels") or {}).get("ingress") == "true",
          f"ingress {(machine2 or {}).get('ingress')!r}, labels {(machine2 or {}).get('labels')}", group="extra", target="ctl009")

    # ── COR-007: printed once, and contacts no other machine ──
    say("== COR-007: the key is nowhere afterwards")
    for words in (("status", "--json"), ("machines",), ("cluster", "status"), ("context", "list"), ("apps",), ("token", "list")):
        sh(["sudo", NCA, *words])  # sh() records a leak when the key shows in the output of a command
    say(f"commands run after init: status, machines, cluster status, machine get (twice), context list, apps, token list; leaks in their output: {LEAKS}")
    check("COR-007", "no command after init shows the key (its output and the output of all the commands of this run, except init)",
          LEAKS == [], f"commands whose output held the key: {LEAKS}")
    in_state = files_with_key(["/etc/nca", "/var/lib/nca", "/run/nca"])
    check("COR-007", "no file under /etc/nca, /var/lib/nca or /run/nca contains the key", in_state == [], f"files: {in_state}")
    journal = sh(["sudo", "journalctl", "--no-pager", "-o", "cat"], timeout=300, key_ok=True)
    check("COR-007", "the journal (all units, since boot) does not contain the key", KEY not in journal.out and KEY not in journal.err,
          f"{len(journal.out)} bytes of journal searched")
    wide = files_with_key(["/root", "/home/runner", "/etc", "/var/log", "/tmp", "/var/tmp", "/run", "/var/lib/docker/containers"],
                          extra=["--exclude-dir=work", "--exclude-dir=_temp", "--exclude-dir=proc"])
    say(f"files elsewhere on the host that contain the key (reported, not judged): {wide}")
    for f in wide:
        show(["sudo", "stat", "-c", "%n mode %a owner %U size %s", f])
    check("COR-007", "reported: no other file on the host holds the key (/root, /home/runner, /etc, /var/log, /tmp, /run, container logs)",
          wide == [], f"files: {wide}", group="extra")
    show(["sudo", NCA, "context", "list"])

    say("== COR-007: init contacts no other machine (connect, sendto, sendmsg of the daemon and of the CLI)")
    window_to = wall_to + 30.0
    sh(["sudo", "cp", str(from_dropin), str(OUT / "daemon.strace")])
    sh(["sudo", "chmod", "a+r", str(OUT / "daemon.strace"), str(cli_trace)])
    own, local_nets = local_view()
    own.add(ip)
    summaries = {}
    for label, path, lo, hi in (("daemon, idle before init", OUT / "daemon.strace", 0.0, wall_from),
                                ("daemon, from the start of init to 30 s after it returned", OUT / "daemon.strace", wall_from, window_to),
                                ("CLI, `nca init`", cli_trace, wall_from - 1, window_to)):
        parsed = parse_trace(path.read_text(errors="replace"), lo, hi)
        groups = classify(parsed["dests"], own, local_nets)
        summaries[label] = groups
        say(f"-- {label}: " + ", ".join(f"{k} {len(v)}" for k, v in groups.items()))
        for kind in ("unix", "loopback", "this-host", "link-local", "other"):
            for addr, port, count, progs, calls in groups[kind]:
                say(f"     {kind:10s} {addr}:{port} x{count} {','.join(progs)} {','.join(calls)}")
    outside = {k: v["other"] for k, v in summaries.items() if v["other"]}
    meta = {k: v["link-local"] for k, v in summaries.items() if v["link-local"]}
    check("COR-007", "init contacts no other machine: from the start of `nca init` to 30 s after it, neither the daemon nor the CLI connects or sends to an address "
          "that is not loopback, not an address of this host (interfaces, Docker networks, the wildcard 0.0.0.0 and ::) and not link-local", not outside, f"other destinations: {outside}; link-local: {meta}")
    check("COR-007", "init needs no other machine to be up: the cluster was created with no other machine in existence",
          r.code == 0 and status is not None and status.get("machine_count") == 1, f"exit {r.code}, one machine", group="extra")
    show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | grep -E 'WARN|ERROR' | cut -c1-260 | head -30"], limit=6000)

    # extra, after every criterion was read: does caddy listen on 443 once a route asks for TLS from the proxy's own CA?
    say("== extra: a second app with a route https=\"internal\" (no certificate authority outside is asked)")
    tls_ports: set[int] = set()
    try:
        with sdk_cluster(url) as cluster:
            cluster.deploy(App("tls", image=IMAGE, port=80, health="/", scale=1, routes=[Route("tls.example.test", https="internal")]))
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                tls_ports = caddy_ports()
                if 443 in tls_ports:
                    break
                time.sleep(1)
    except Exception as error:  # noqa: BLE001
        say(f"tls app error: {type(error).__name__}: {first(str(error))}")
    check("COR-009", "caddy listens on TCP 443 once a second route has https=\"internal\"", 443 in tls_ports, f"caddy listens on {sorted(tls_ports)}", group="extra")
    show(["sh", "-c", "docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'"])
    return finish(mode)


# ── jobs b and c: COR-008 ─────────────────────────────────────────────────────────────────────


def job_b(job: str, mode: str) -> int:
    custom = job == "c"
    parent = ipaddress.ip_network("10.200.0.0/16" if custom else "100.64.0.0/10")
    flags = ["--pod-cidr", "10.200.0.0/16", "--machine-prefix", "24"] if custom else []
    say(f"== COR-008 on a fresh runner: {'--pod-cidr 10.200.0.0/16 --machine-prefix 24' if custom else 'defaults'}; mode {mode}")
    setup_host(job)
    ip = advertise_ip()
    url = f"https://{ip}:7400"
    say(f"== sudo nca init --name prod --advertise <runner-ip>:7400 {' '.join(flags)}   (load {load()})")
    t0 = time.monotonic()
    r, init, _, _ = run_init(["--name", "prod", "--advertise", f"{ip}:7400", *flags], None)
    say(f"init exit {r.code} after {time.monotonic() - t0:.1f} s; stderr: {first(r.err)}")
    if not check("COR-008", "`sudo nca init` succeeds", r.code == 0 and bool(init["key"]), f"exit {r.code}", group="extra"):
        show(["sh", "-c", "sudo journalctl -u nca --no-pager -o short-monotonic | tail -40"], limit=6000)
        return finish(mode)

    from nabedra_container_apps import App

    say(f"== deploy: scale={PODS_FOR_COR008} ({IMAGE})")
    app = App("web", image=IMAGE, port=80, health="/", scale=PODS_FOR_COR008)
    early: list = []
    final: list = []
    began = time.monotonic()
    limit = 45 if mode.startswith("ctl") else 240
    with sdk_cluster(url) as cluster:
        deployment = cluster.deploy(app)
        say(f"deployment {deployment.id}: revision {deployment.revision}, action {deployment.action}")
        while time.monotonic() - began < limit:
            final = cluster.apps.pods("web")
            if not early and len(final) == PODS_FOR_COR008 and all(p.addresses for p in final):
                early = list(final)
                say(f"all {PODS_FOR_COR008} pods listed with addresses after {time.monotonic() - began:.1f} s: " + json.dumps(pod_summary(early)))
            if len(final) == PODS_FOR_COR008 and all(p.state == "ready" and p.ready for p in final):
                break
            time.sleep(1)
        final = cluster.apps.pods("web")
    ready_after = time.monotonic() - began
    all_ready = len(final) == PODS_FOR_COR008 and all(p.state == "ready" and p.ready for p in final)
    say(f"pods after {ready_after:.1f} s: " + json.dumps(pod_summary(final)))
    check("COR-008", f"the app with scale={PODS_FOR_COR008} has {PODS_FOR_COR008} pods, all ready", all_ready, f"{ready_after:.1f} s after the deploy call", group="extra")

    net = docker_network_nca()
    (OUT / f"docker-network-nca-{job}.json").write_text(json.dumps(net, indent=1))
    cfg = ((net or {}).get("IPAM") or {}).get("Config") or []
    subnet_text = cfg[0].get("Subnet") if cfg else None
    gateway_text = cfg[0].get("Gateway") if cfg else None
    say(f"docker network inspect nca: driver {(net or {}).get('Driver')}, subnet {subnet_text}, gateway {gateway_text}, "
        f"options {(net or {}).get('Options')}")
    subnet = ipaddress.ip_network(subnet_text) if subnet_text else None
    check("COR-008", f"`docker network inspect nca` shows a /24 as the subnet, inside {parent}",
          subnet is not None and subnet.prefixlen == 24 and subnet.subnet_of(parent), f"subnet {subnet_text}, parent {parent}")
    nca0 = re.findall(r"inet (\S+)", sh(["ip", "-4", "-o", "addr", "show", "dev", "nca0"]).out)
    check("COR-008", "the machine's bridge network has this block as its subnet: the gateway is the block's first host and the bridge nca0 holds it",
          subnet is not None and gateway_text == str(subnet.network_address + 1) and nca0 == [f"{gateway_text}/24"],
          f"gateway {gateway_text}; nca0 addresses {nca0}", group="extra")

    judged = final if all_ready else (early or final)
    addresses = [(p.id, a) for p in judged for a in p.addresses]
    problems = []
    if subnet is not None:
        gateway = ipaddress.ip_address(gateway_text) if gateway_text else None
        for pid, a in addresses:
            ip_ = ipaddress.ip_interface(a).ip
            if ip_ not in subnet:
                problems.append((pid, str(ip_), "outside the block"))
            if ip_ == subnet.network_address:
                problems.append((pid, str(ip_), "network address"))
            if ip_ == subnet.broadcast_address:
                problems.append((pid, str(ip_), "broadcast address"))
            if gateway is not None and ip_ == gateway:
                problems.append((pid, str(ip_), "gateway address"))
    say(f"pod addresses judged ({'all pods ready' if all_ready else 'taken when the pods were first listed'}): {addresses}")
    check("COR-008", f"every pod address (`Pod.addresses` of `apps.pods`) lies inside the block {subnet_text}",
          bool(addresses) and len(judged) == PODS_FOR_COR008 and not any(p[2] == "outside the block" for p in problems),
          f"{len(addresses)} addresses of {len(judged)} pods; outside: {[p for p in problems if p[2] == 'outside the block']}")
    check("COR-008", "no pod address is the network, the broadcast or the gateway address of the block",
          bool(addresses) and not any(p[2] != "outside the block" for p in problems),
          f"network {subnet.network_address if subnet else None}, broadcast {subnet.broadcast_address if subnet else None}, gateway {gateway_text}; offending: "
          f"{[p for p in problems if p[2] != 'outside the block']}", target="ctl008")
    check("COR-008", "the pod addresses are all different", len({a for _, a in addresses}) == len(addresses) == PODS_FOR_COR008,
          f"{len({a for _, a in addresses})} distinct of {len(addresses)}", group="extra")
    docker_ips = sh(["docker", "ps", "--filter", "label=nca.alloc", "--format", "{{.ID}}"]).out.split()
    seen = []
    if docker_ips:
        seen = sorted(sh(["docker", "inspect", *docker_ips, "--format", "{{(index .NetworkSettings.Networks \"nca\").IPAddress}}"]).out.split())
    api = sorted(str(ipaddress.ip_interface(a).ip) for _, a in addresses)
    check("COR-008", "the addresses of the pods in the API are the addresses of the running containers on the nca network",
          all_ready and seen == api, f"API {api}; Docker {seen}", group="extra")
    show(["sh", "-c", "docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'"])
    return finish(mode)


# ── verdict ────────────────────────────────────────────────────────────────────────────────────


def finish(mode: str) -> int:
    # The key must be in no file of the output directory.
    if KEY:
        sh(["sudo", "chown", "-R", str(os.getuid()), str(OUT)])
        if files_with_key([str(OUT)]):
            for f in OUT.glob("*"):
                f.unlink()
            say("the key was in the output directory: it was emptied")
            return 4
    criteria = [c for c in CHECKS if c["group"] == "criteria"]
    say("== summary")
    for c in CHECKS:
        say(f"  {'PASS' if c['ok'] else 'FAIL'} [{c['rec']} {c['group']}] {c['name']}")
    (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=1))
    extras = [c["name"] for c in CHECKS if c["group"] == "extra" and not c["ok"]]
    say(f"load at the end: {load()}")
    if mode.startswith("ctl"):
        targets = [c for c in CHECKS if c["target"] == mode]
        failed_targets = [c["name"] for c in targets if not c["ok"] and c["group"] == "criteria"]
        outside = [c["name"] for c in criteria if not c["ok"] and c["target"] != mode]
        ok = bool(failed_targets) and not outside
        say(f"CONTROL {mode}: failed as intended {failed_targets}; criteria that failed outside the target {outside}")
        say("CONTROL " + ("BEHAVED AS INTENDED" if ok else "DID NOT BEHAVE AS INTENDED"))
        return 0 if ok else 1
    for rec in sorted({c["rec"] for c in criteria if c["rec"] != "all"}):
        bad = [c["name"] for c in criteria if c["rec"] == rec and not c["ok"]]
        say(f"RESULT {rec} {'PASS' if not bad else 'FAIL'} failed criteria: {bad}")
    say(f"extras failed: {extras}")
    return 0 if all(c["ok"] for c in criteria) else 1


def main() -> int:
    global _log
    if len(sys.argv) != 3 or sys.argv[1] not in ("a", "b", "c"):
        print(__doc__)
        return 2
    job, mode = sys.argv[1], sys.argv[2]
    if mode not in {"a": ("product", "ctl007", "ctl009"), "b": ("product", "ctl008"), "c": ("product",)}[job]:
        print(__doc__)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(PRODUCT / "sdk" / "python" / "src"))
    _log = open(OUT / f"cor007-{job}-{mode}.log", "w")
    say(f"== job {job} mode {mode} at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")
    try:
        return job_a(mode) if job == "a" else job_b(job, mode)
    except Exception as error:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR: " + scrub("".join(traceback.format_exception(error))))
        return 3


if __name__ == "__main__":
    sys.exit(main())
