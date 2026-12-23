#!/usr/bin/env python3
"""SEC-020 on a fresh GitHub-hosted runner: nca leaves the host's foreign firewall rules alone.

    smoke.py product|control

Before `nca install` the check adds, on the runner itself, an nftables table `inet operfw` with 5 rules (one is
`tcp dport 9999 drop`) and 3 rules to the INPUT chain of the legacy firewall (`iptables-legacy`), a listener on
0.0.0.0:9999/tcp and "another machine": a network namespace `sec020-other` joined to the host by a veth pair (the host
side is 10.99.0.1, the namespace side 10.99.0.2), which has its own address and its own stack. The probe runs in that
namespace and connects to 10.99.0.1:9999 once a second until the end. The snapshots, their normalisation and the
definition of "equal" are in fwsnap.py (the same as in the live run, run.py).

Sequence: baseline; install; init (right after, and when `inet nca` is in force); 50 policy updates (apps of the SDK
whose `connects_to` edges are toggled one by one); `nca machine leave` (a sole machine may be refused: reported);
`nca uninstall`; `nca uninstall --purge`. After each, the same snapshot and comparison. The control run (a daemon that
flushes the whole ruleset before it applies its policy) stops after the first snapshot with nca's table in force.

The API key of `nca init` is held in memory and in a 0600 file under $RUNNER_TEMP; it is masked and never printed.
Environment: SMOKE_OUT (output directory), PRODUCT_DIR (checkout of the product commit, for the SDK).
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fwsnap  # noqa: E402

NCA = "/usr/local/bin/nca"
OUT = Path(os.environ.get("SMOKE_OUT") or "/tmp/sec020-out")
PRODUCT = Path(os.environ.get("PRODUCT_DIR") or "product")
SNAP = OUT / "snap"
NETNS, HOST_IP, OTHER_IP = "sec020-other", "10.99.0.1", "10.99.0.2"
WG, BR = "nca-wg", "nca0"
N_UPDATES = 50
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")
IMAGE = os.environ.get("SMOKE_APP_IMAGE") or "nginx:stable-alpine"  # the override is for a trial on a machine without a registry mirror

CHECKS: list[dict] = []
RESULTS: dict = {"phases": {}, "updates": []}
BASE: dict = {}
PH: dict = {}
_replace: list[tuple[str, str]] = []
_log = None
_listener = None
_probe = None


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


def check(name: str, ok: bool, detail: str = "", target: bool = False) -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": scrub(detail), "target": target})
    say(f"CHECK {name}: {'PASS' if ok else 'FAIL'}" + (f" ({detail})" if detail else ""))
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


def show(cmd: str, limit: int = 3000) -> R:
    r = sh(["bash", "-c", cmd])
    say(f"$ {cmd}   -> exit {r.code}")
    for text in (r.out, r.err):
        if text.strip():
            body = scrub(text.rstrip())
            say(body[:limit] + (" ..." if len(body) > limit else ""))
    return r


def first(text: str) -> str:
    return (scrub(text).strip().splitlines() or [""])[0][:300]


def mask(secret: str, shown: str) -> None:
    _replace.append((secret, shown))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{secret}", flush=True)


def advertise_ip() -> str:
    route = sh(["ip", "-4", "route", "get", "1.1.1.1"]).out.split()
    ip = route[route.index("src") + 1]
    _replace.append((ip, "<runner-ip>"))
    return ip


def sudo(*cmd: str, stdin: str | None = None, timeout: float = 120) -> R:
    return sh(["sudo", *cmd], timeout=timeout, stdin=stdin)


# ------------------------------------------------------------------------------------------------ snapshots
def collect() -> dict:
    r = sudo("bash", "-s", stdin=fwsnap.COLLECT, timeout=120)
    return fwsnap.parse(r.out)


def save(phase: str, sec: dict) -> None:
    d = SNAP / phase
    d.mkdir(parents=True, exist_ok=True)
    names = {"operfw_handles": "operfw-handles.nft", "ip6_nft": "ip6tables-nft-save.txt", "nca_meter": "nca_meter.nft",
             "nca_ports": "nca_ports.nft", "operfw": "operfw.nft", "ipt_legacy": "iptables-legacy-save.txt", "ipt_nft": "iptables-nft-save.txt",
             "ruleset": "ruleset.nft", "tables": "tables.txt", "nca": "nca.nft", "nca_boot": "nca_boot.nft",
             "nca_overlay_auth": "nca_overlay_auth.nft", "listener": "listener.txt"}
    for k, fn in names.items():
        (d / fn).write_text(sec[k][0])
    tables = fwsnap.structure(sec["ruleset"][0])
    (d / "structure.txt").write_text(fwsnap.structure_text(tables))
    (d / "evaluation-order.txt").write_text(fwsnap.evaluation_order(tables))


def snapshot(phase: str) -> dict:
    sec = collect()
    if phase.startswith("S0"):
        BASE.update(sec)
    save(phase, sec)
    r = fwsnap.compare(BASE, sec, WG, BR)
    RESULTS["phases"][phase] = r
    bad = [k for k, v in r.items() if k not in ("all", "info") and not v]
    i = r["info"]
    say(f"snapshot {phase}: nca tables {i['nca_tables']}, nca iptables lines {len(i['nca_iptables_lines'])}, "
        f"docker churn lines {i['docker_added_churn']}, differs: {bad or 'nothing'}")
    return r


LABELS = [("operator_table", "operator table `nft list table inet operfw` byte-identical"),
          ("legacy_iptables", "iptables-legacy-save byte-identical"),
          ("docker_chains", "container runtime's chains unchanged (less Docker's own churn)"),
          ("docker_user", "DOCKER-USER: the operator's lines unchanged and in the same order, nca's line after them"),
          ("ruleset_tables_chains", "tables, chains, hooks and priorities of the others unchanged"),
          ("hook_order", "evaluation order of the others unchanged"),
          ("ip6tables", "ip6tables-save (both variants) unchanged"),
          ("listener", "the 9999 listener is up")]


def judge(r: dict, what: str) -> bool:
    for key, text in LABELS:
        check(f"{what}: {text}", r[key], target=key == "operator_table")
    return r["all"]


# ------------------------------------------------------------------------------------------ the machine
def inventory() -> None:
    say("== host inventory (before anything of nca is installed)")
    say(f"runner image: {os.environ.get('ImageOS', '?')} {os.environ.get('ImageVersion', '?')}")
    show("uname -r; . /etc/os-release; echo $PRETTY_NAME; python3 --version; nft --version")
    show("update-alternatives --query iptables | grep -E '^(Value|Status)'; iptables --version; "
         "iptables-legacy --version; iptables-nft --version; ls -l /usr/sbin/iptables /etc/alternatives/iptables | awk '{print $9, $10, $11}'")
    show("docker version --format 'client {{.Client.Version}} server {{.Server.Version}}'; docker info 2>/dev/null | grep -iE 'firewall|storage driver'")
    show("sudo modprobe ip_tables iptable_filter 2>&1; lsmod | grep -E '^(ip_tables|iptable_filter|nf_tables|nft_|br_netfilter|wireguard)' | head; true")


def prepare_other_machine() -> None:
    say("== the other machine: a network namespace with its own address, joined by a veth pair")
    for cmd in (f"ip netns add {NETNS}", "ip link add sec020-h type veth peer name sec020-o",
                f"ip link set sec020-o netns {NETNS}", f"ip addr add {HOST_IP}/24 dev sec020-h", "ip link set sec020-h up",
                f"ip netns exec {NETNS} ip addr add {OTHER_IP}/24 dev sec020-o",
                f"ip netns exec {NETNS} ip link set sec020-o up", f"ip netns exec {NETNS} ip link set lo up"):
        r = sudo("bash", "-c", cmd)
        if r.code:
            say(f"FAILED {cmd}: {first(r.err)}")
    show(f"sudo ip netns exec {NETNS} ip -br addr; ip -br addr show sec020-h")


def start_listener() -> None:
    global _listener
    code = ("import socket,sys\ns=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
            "s.bind(('0.0.0.0',9999));s.listen(128)\nwhile True:\n c,_=s.accept();c.close()\n")
    _listener = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    say("listener: " + sh(["ss", "-ltnH", "sport = :9999"]).out.strip())


def operator(drop: bool) -> None:
    r = sudo("nft", "-f", "-", stdin=fwsnap.OPERATOR_TABLE % ("\t\ttcp dport 9999 drop\n" if drop else ""))
    if r.code:
        say(f"operator table FAILED: {first(r.err)}")


def legacy_rules() -> bool:
    sudo("iptables-legacy", "-F", "INPUT")
    ok = True
    for rule in fwsnap.LEGACY_RULES:
        r = sudo("iptables-legacy", *rule)
        if r.code:
            ok = False
            say(f"iptables-legacy {' '.join(rule)} FAILED: {first(r.err)}")
    return ok


# The operator's two rules in Docker's DOCKER-USER chain (as in run.py): a marker with no target, and a DROP of tcp/8081
# for traffic from nca-wg to nca0. Docker 28 has no RETURN at the end of the chain; Docker up to 27 has one, and the two
# rules are put in front of it (positions 1 and 2).
DU_MARKER = ["-m", "comment", "--comment", "sec020-operator-marker"]
DU_DROP = ["-i", "nca-wg", "-o", "nca0", "-p", "tcp", "--dport", "8081", "-j", "DROP"]
DU_MARKER_LINE = "-A DOCKER-USER -m comment --comment sec020-operator-marker"
DU_DROP_LINE = "-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport 8081 -j DROP"


def operator_docker_user() -> bool:
    ok = True
    for pos, spec in (("1", DU_MARKER), ("2", DU_DROP)):
        r = sudo("iptables", "-w", "5", "-I", "DOCKER-USER", pos, *spec)
        if r.code:
            ok = False
            say(f"iptables -I DOCKER-USER {pos} {' '.join(spec)} FAILED: {first(r.err)}")
    return ok


def probe_cmd(logname: str, duration: int) -> list[str]:
    return ["sudo", "ip", "netns", "exec", NETNS, sys.executable, str(HERE.parent.parent / "probe.py"), str(OUT / logname),
            str(duration), "/tmp/sec020-probe.stop", "9999", HOST_IP]


def read_probe(logname: str) -> list[tuple]:
    rows = []
    for line in (OUT / logname).read_text().splitlines():
        p = line.split()
        if len(p) == 4 and p[1] != "-":
            rows.append((float(p[0]), p[1], p[2], int(p[3])))
    return rows


def probe_stats(rows: list[tuple]) -> dict:
    c = collections.Counter(r for _, _, r, _ in rows)
    ts = [t for t, *_ in rows]
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    return {"attempts": len(rows), "results": dict(c), "span_s": round(ts[-1] - ts[0], 1) if ts else 0,
            "max_gap_s": round(max(gaps), 3) if gaps else 0,
            "by_phase": {n: dict(collections.Counter(r for t, _, r, _ in rows if w[0] <= t < (w[1] or 9e12))) for n, w in PH.items()}}


def key_file(answer_out: str) -> str:
    answer = json.loads(answer_out)
    key = answer["api_key"]
    mask(key, "<api key>")
    path = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "sec020-api-key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key)
    return key


def read_devices() -> None:
    global WG, BR
    r = sudo("cat", "/etc/nca/config.json")
    try:
        cfg = json.loads(r.out)
        WG, BR = cfg.get("wireguard_device", WG), cfg.get("bridge_device", BR)
    except Exception as error:  # noqa: BLE001
        say(f"node config not read ({type(error).__name__}); defaults kept")
    say(f"nca's devices: wireguard {WG}, bridge {BR}")


def in_force() -> bool:
    return any(l.strip() == "table inet nca" for l in collect()["tables"][0].splitlines())


def wait(description: str, predicate, timeout: float, every: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    say(f"NOT REACHED: {description} within {timeout:.0f} s")
    return False


def run_updates(url: str, key: str) -> tuple[int, int]:
    from nabedra_container_apps import App, Cluster
    apps = [f"s{i}" for i in range(5)]
    edges = [(i, j) for i in range(5) for j in range(5) if i != j]
    pick = [0, 5, 10, 15, 3, 18]  # edges s0>s1, s1>s2, s2>s3, s3>s4, s0>s4, s4>s2

    def declare(on: set):
        out = []
        for i, a in enumerate(apps):
            to = [apps[j] for k in sorted(on) for (s, j) in [edges[pick[k]]] if s == i]
            if os.environ.get("SMOKE_APP_IMAGE"):
                out.append(App(a, image=IMAGE, command=["httpd", "-f", "-p", "8080"], scale=1, reserved_cpu=0.1,
                               reserved_memory="64Mi", connects_to=to or None))
            else:
                out.append(App(a, image=IMAGE, port=80, health="/", scale=1, reserved_cpu=0.1, reserved_memory="64Mi", connects_to=to or None))
        return out

    on: set = set()
    counted = unchanged = 0
    with Cluster(url, api_key=key) as cluster:
        t = time.monotonic()
        cluster.deploy(*declare(on)).wait_ready(timeout="300s")
        say(f"initial deployment of 5 apps ready after {time.monotonic() - t:.1f} s")
        time.sleep(5)
        last = fwsnap.sha(collect()["nca"][0])
        (SNAP / "updates").mkdir(parents=True, exist_ok=True)
        for k in range(1, N_UPDATES + 1):
            bit = (k & -k).bit_length() - 1
            on ^= {bit}
            t0 = time.monotonic()
            err = ""
            try:
                cluster.deploy(*declare(on)).wait_ready(timeout="180s")
            except Exception as error:  # noqa: BLE001
                err = f"{type(error).__name__}: {str(error)[:120]}"
            took = time.monotonic() - t0
            sec = collect()
            end = time.monotonic() + 45
            while fwsnap.sha(sec["nca"][0]) == last and time.monotonic() < end:
                time.sleep(1)
                sec = collect()
            for _ in range(10):
                time.sleep(2)
                nxt = collect()
                if fwsnap.sha(nxt["nca"][0]) == fwsnap.sha(sec["nca"][0]):
                    break
                sec = nxt
            now = fwsnap.sha(sec["nca"][0])
            r = fwsnap.compare(BASE, sec, WG, BR)
            changed = now != last
            counted += changed
            unchanged += not changed
            RESULTS["updates"].append({"k": k, "bit": bit, "edges_on": len(on), "deploy_s": round(took, 1), "error": err,
                                       "nca_table_changed": changed, "nca_sha": now[:12],
                                       **{key_: r[key_] for key_, _ in LABELS}})
            (SNAP / "updates" / f"nca-{k:02d}.nft").write_text(sec["nca"][0])
            last = now
            say(f"update {k}: bit {bit}, {len(on)} edges, deploy {took:.1f} s, nca table changed: {changed}" + (f", error {err}" if err else ""))
    return counted, unchanged


def main() -> int:
    global _log, _probe
    mode = sys.argv[1] if len(sys.argv) == 2 and sys.argv[1] in ("product", "control") else None
    if not mode:
        print(__doc__)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    _log = open(OUT / f"sec020-{mode}.log", "w")
    say(f"== sec020 {mode} at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")
    sys.path.insert(0, str(PRODUCT / "sdk" / "python" / "src"))
    inventory()
    show(f"sha256sum {NCA}; {NCA} version")
    prepare_other_machine()
    start_listener()
    legacy_ok = legacy_rules()
    check("the legacy firewall accepted its 3 rules (iptables-legacy is usable on this runner)", legacy_ok)
    operator(False)
    time.sleep(1)
    sh(probe_cmd("probe-control-nodrop.log", 6), timeout=60)
    rows = read_probe("probe-control-nodrop.log")
    st = probe_stats(rows)
    RESULTS["probe_without_drop"] = st
    check("probe control: with the drop rule left out the probe connects to the listener", st["results"].get("open", 0) >= 4, str(st["results"]))
    operator(True)
    du_ok = operator_docker_user()
    check("the operator's two rules were put into DOCKER-USER", du_ok)
    show("sudo iptables -w 5 -S DOCKER-USER")

    PH["baseline"] = [time.time(), None]
    r = snapshot("S0-baseline")
    base_du = fwsnap.docker_user_lines(fwsnap.ipt_norm(BASE["ipt_nft"][0]))
    check("baseline: DOCKER-USER starts with the operator's marker rule and the operator's drop of tcp/8081, in this order; "
          "Docker's own lines follow (a RETURN up to Docker 27, none in Docker 28); no nca line",
          base_du[:2] == [DU_MARKER_LINE, DU_DROP_LINE] and base_du[2:] in ([], ["-A DOCKER-USER -j RETURN"]), str(base_du))
    check("baseline: the operator table has 5 rules including `tcp dport 9999 drop`",
          r["info"]["operator_rules"] == 5 and "tcp dport 9999 drop" in BASE["operfw"][0], str(r["info"]["operator_rules"]))
    check("baseline: the legacy INPUT chain has 3 rules", r["info"]["legacy_input_rules"] == 3, str(r["info"]["legacy_input_rules"]))
    check("baseline: no nca table and no nca iptables line before the install",
          not r["info"]["nca_tables"] and not r["info"]["nca_iptables_lines"])
    (OUT / "baseline-operfw.nft").write_text(BASE["operfw"][0])
    (OUT / "baseline-iptables-legacy-save.txt").write_text(BASE["ipt_legacy"][0])
    _probe = subprocess.Popen(probe_cmd("probe-main.log", 0))
    PH["baseline"][1] = time.time()
    PH["setup"] = [time.time(), None]
    say("main probe started (every second, from the namespace, to the host)")
    time.sleep(4)

    def stop_probe() -> None:
        Path("/tmp/sec020-probe.stop").touch()
        try:
            _probe.wait(timeout=30)
        except Exception:  # noqa: BLE001
            _probe.kill()

    # setup (from 1.2.5 one command installs and creates: the record's "setup")
    say("== sudo nca setup")
    ip = advertise_ip()
    r_ = sudo(NCA, "--json", "setup", "--name", "sec020", "--advertise", f"{ip}:7400", timeout=300)
    if r_.code != 0:
        check("`sudo nca setup` succeeds", False, first(r_.err))
        show("sudo journalctl -u nca --no-pager -o short-monotonic | tail -40", 6000)
        stop_probe()
        return finish(mode)
    key = key_file(r_.out)
    del r_
    say("nca setup: exit 0 (key saved with mode 0600, not printed)")
    check("`sudo nca setup` exits 0", True)
    read_devices()
    judge(snapshot("S2a-after-setup"), "right after setup")
    wait("inet nca in force", in_force, 180)
    time.sleep(8)
    rb = snapshot("S2b-nca-in-force")
    ok = judge(rb, "with nca's table in force after setup")
    check("nca's own rules are in force at that snapshot (table inet nca)", "nca" in rb["info"]["nca_tables"],
          f"tables {rb['info']['nca_tables']}, DOCKER-USER lines {len(rb['info']['nca_iptables_lines'])}")
    PH["setup"][1] = time.time()
    PH["updates"] = [time.time(), None]
    if mode == "control" and not ok:
        say("CONTROL: failed at the first snapshot with nca's policy in force")
        stop_probe()
        return finish(mode, early=True)

    # updates
    counted, unchanged = run_updates(f"https://{ip}:7400", key)
    check(f"{N_UPDATES} policy updates each rewrote nca's table (its content changed)", counted == N_UPDATES and unchanged == 0, f"changed {counted}, unchanged {unchanged}")
    u = RESULTS["updates"]
    for key_, text in LABELS:
        check(f"{N_UPDATES} updates: {text} after each", all(x[key_] for x in u), f"{sum(1 for x in u if x[key_])} of {len(u)}")
    RESULTS["distinct_nca_tables"] = len({x["nca_sha"] for x in u})
    judge(snapshot("S3-after-50-updates"), "after 50 policy updates")
    PH["updates"][1] = time.time()
    PH["leave"] = [time.time(), None]

    # leave: a sole machine is expected to be refused (a leave never takes the last voter); the attempt is reported
    r_ = sudo(NCA, "--json", "machine", "leave", timeout=300)
    say(f"nca machine leave: exit {r_.code}; {first(r_.err) or first(r_.out)}")
    RESULTS["leave"] = {"exit": r_.code, "message": first(r_.err) or first(r_.out)}
    time.sleep(5)
    judge(snapshot("S4-after-leave-attempt"), "after nca machine leave")
    PH["leave"][1] = time.time()
    PH["uninstall"] = [time.time(), None]

    # uninstall, then uninstall --purge
    r_ = sudo(NCA, "uninstall", timeout=300)
    say(f"nca uninstall: exit {r_.code}; {first(r_.out)} {first(r_.err)}")
    time.sleep(5)
    ru = snapshot("S5-after-uninstall")
    judge(ru, "after uninstall")
    say(f"after the plain uninstall: nca tables {ru['info']['nca_tables']}, nca iptables lines {len(ru['info']['nca_iptables_lines'])} (reported)")
    r_ = sudo(NCA, "uninstall", "--purge", timeout=300)
    say(f"nca uninstall --purge: exit {r_.code}; {first(r_.out)} {first(r_.err)}")
    time.sleep(5)
    rp = snapshot("S6-after-uninstall-purge")
    judge(rp, "after uninstall --purge")
    check("after --purge: nca's tables and DOCKER-USER line are gone", not rp["info"]["nca_tables"] and not rp["info"]["nca_iptables_lines"],
          f"tables {rp['info']['nca_tables']}, lines {len(rp['info']['nca_iptables_lines'])}")
    PH["uninstall"][1] = time.time()
    time.sleep(4)
    stop_probe()
    return finish(mode)


def finish(mode: str, early: bool = False) -> int:
    try:
        stop = Path("/tmp/sec020-probe.stop")
        stop.touch()
        time.sleep(2)
        rows = read_probe("probe-main.log")
        st = probe_stats(rows)
        RESULTS["probe_main"] = st
        tot = st["results"]
        check("probe: no connection to 9999/tcp was ever open", tot.get("open", 0) == 0, f"{st['attempts']} attempts: {tot}")
        check("probe: every attempt was refused or timed out (nothing else)", set(tot) <= {"refused", "timeout"}, str(tot))
        check("probe: one attempt a second for the whole run (at least 95 percent of the seconds)",
              st["attempts"] >= 0.95 * st["span_s"], f"{st['attempts']} attempts in {st['span_s']} s, longest gap {st['max_gap_s']} s")
        say(f"probe: {json.dumps(st)}")
    except Exception as error:  # noqa: BLE001
        check("probe log read", False, str(error))
    if _listener:
        _listener.kill()
    RESULTS["checks"] = CHECKS
    RESULTS["phase_windows"] = PH
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    with tarfile.open(OUT / "snapshots.tar.gz", "w:gz") as t:
        t.add(SNAP, arcname="snap")
    shutil.rmtree(SNAP, ignore_errors=True)
    say("== summary")
    for c in CHECKS:
        say(f"  {'PASS' if c['ok'] else 'FAIL'} {c['name']}")
    failing = [c["name"] for c in CHECKS if not c["ok"]]
    if mode == "control":
        targets = [c for c in CHECKS if c["target"] and not c["ok"]]
        say(f"CONTROL: failed on the operator's table: {[c['name'] for c in targets]}")
        say("CONTROL " + ("BEHAVED AS INTENDED" if targets else "DID NOT BEHAVE AS INTENDED"))
        return 0 if targets else 1
    say(f"CRITERIA failed: {failing}")
    say("RESULT " + ("PASS" if not failing else "FAIL"))
    return 0 if not failing else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR: " + scrub("".join(traceback.format_exception(error))))
        sys.exit(3)
