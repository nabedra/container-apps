#!/usr/bin/env python3
"""Small helpers of the SEC-047 check: commands in the machine containers, the cluster CLI, clocks, the cut rules.

Standard library only. Nothing here prints or stores a key, a token or a secret value.
"""
import json
import os
import subprocess
import sys
import time

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec047")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.242")
VOTERS = ["m1", "m2", "m3"]


def ctr(machine):
    return f"{PREFIX}-{machine}"


def ip(machine):
    return f"{SUBNET}.1{machine[1:]}"


def mid(machine):
    """The machine ID of m<n>: the 16-digit join number (m4 is 0000000000000004)."""
    return f"{int(machine[1:]):016d}"


def run(*args, input=None, timeout=60, check=True):
    r = subprocess.run(list(args), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args[:6])} exited {r.returncode}: {r.stderr[-400:]}")
    return r.stdout


def dx(machine, *args, input=None, timeout=60, check=True):
    return run("docker", "exec", "-i", ctr(machine), *args, input=input, timeout=timeout, check=check)


def nca(machine, *args, timeout=120, check=True):
    """`nca --json ...` on a machine's socket, parsed (the text when it is no JSON)."""
    out = dx(machine, "nca", "--json", *args, timeout=timeout, check=check)
    try:
        return json.loads(out)
    except ValueError:
        return out


def wall_ns():
    return time.time_ns()


def boot_ms():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def clock_offset_ms():
    """Wall clock minus CLOCK_BOOTTIME, milliseconds: what turns a lease's boot-time milliseconds into wall time."""
    a = time.time_ns()
    b = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    c = time.time_ns()
    return ((a + c) // 2 - b) / 1e6


def loadavg():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def wait_until(description, predicate, timeout=120, every=2):
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = predicate()
            if value:
                return value
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{description}: not true after {timeout} s")
        time.sleep(every)


def cut_rules(peers):
    addresses = ", ".join(ip(p) for p in peers)
    return ("table inet sec047_cut {\n"
            f" chain incoming {{ type filter hook input priority -200; policy accept; ip saddr {{ {addresses} }} counter drop; }}\n"
            f" chain outgoing {{ type filter hook output priority -200; policy accept; ip daddr {{ {addresses} }} counter drop; }}\n"
            "}\n")


def cut(machine, peers):
    """Drop every packet between the machine's own network namespace and `peers`, both directions (nft in the machine's
    own container; nothing outside it)."""
    dx(machine, "nft", "-f", "-", input=cut_rules(peers))
    listing = dx(machine, "nft", "list", "table", "inet", "sec047_cut")
    missing = [p for p in peers if ip(p) not in listing]
    if missing:
        raise RuntimeError(f"{machine}: cut rule lacks {missing}")


def cut_counters(machine):
    """(packets dropped incoming, packets dropped outgoing) by the cut table."""
    data = json.loads(dx(machine, "nft", "-j", "list", "table", "inet", "sec047_cut"))
    totals = {"incoming": 0, "outgoing": 0}
    for item in data["nftables"]:
        rule = item.get("rule")
        if rule:
            for expr in rule.get("expr", []):
                if isinstance(expr.get("counter"), dict):
                    totals[rule["chain"]] += expr["counter"].get("packets", 0)
    return totals["incoming"], totals["outgoing"]


def heal(machine):
    dx(machine, "nft", "delete", "table", "inet", "sec047_cut")


def reachable(machine, target):
    """Whether an HTTPS connection from `machine` to `target`'s peer port gets any answer within 3 s (curl exit status)."""
    r = subprocess.run(["docker", "exec", ctr(machine), "curl", "-sk", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}",
                        f"https://{ip(target)}:7400/"], capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout.strip()


def lease_row(machine):
    """The worker authorization the machine saved in its local.db: proof times and epoch (no key material)."""
    text = dx(machine, "sqlite3", "-readonly", "/var/lib/nca/local.db",
              "select cast(value as text) from identity where key='worker_authorization_lease'").strip()
    proof = json.loads(text)["proof"]
    req = proof["request"]
    return {"started_ms": req["started_ms"], "valid_ms": proof["valid_ms"], "issued_at": proof["issued_at"],
            "epoch": proof["epoch"], "boot_id": req["boot_id"], "deadline_ms": req["started_ms"] + proof["valid_ms"]}


def journal(machine, pattern, since_ns=None, timeout=120):
    """Journal lines of the daemon's unit that match `pattern` (journalctl -g), as dicts."""
    args = ["journalctl", "-u", "nca.service", "--no-pager", "-o", "json", "-g", pattern]
    if since_ns:
        args += ["--since", f"@{since_ns / 1e9:.3f}"]
    out = dx(machine, *args, timeout=timeout, check=False)
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def parse_lease_line(row):
    """(realtime_ns, issued_at, started_ms, deadline_ms) of a `worker authorization accepted` journal line."""
    message = row.get("MESSAGE", "")
    values = {}
    for part in message.split():
        if "=" in part:
            k, _, v = part.partition("=")
            values[k] = v
    return (int(row["__REALTIME_TIMESTAMP"]) * 1000, int(values["issued_at"]), int(values["started_ms"]), int(values["deadline_ms"]))
