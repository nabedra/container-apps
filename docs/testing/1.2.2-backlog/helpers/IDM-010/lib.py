#!/usr/bin/env python3
"""IDM-010 helpers: a live cluster of 5 Docker machines (``up.sh``), the raft log of a voter read as it grows, packet
rules inside a machine's own container that lose the answers of a voter, a bpftrace on the machines' status sender,
and small readers of the voters' stored state. Standard library only, plus the SDK of the branch for the app calls.

Environment (as for the other live checks): LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE. The admin key is read by
the SDK from the fixture's key file and never printed or written.

Machines: m1 (leader at the start), m2, m3 (voters, followers), m4, m5 (standbys, not voters).
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

SUB = live.SUBNET
PREFIX = live.PREFIX
IMAGE = f"{SUB}.29:5000/live/busybox:stable"
# a tiny web server that stops at once on SIGTERM (busybox httpd, health file /h)
COMMAND = ["sh", "-c", "mkdir -p /www; echo ok > /www/h; trap 'exit 0' TERM; httpd -f -p 8080 -h /www & wait"]
VOTERS = ["m1", "m2", "m3"]
ALL = ["m1", "m2", "m3", "m4", "m5"]


def ip(m):
    return live.ip_of(m)


def mid(m):
    return f"{int(m[1:]):016d}"


def sh(*cmd, timeout=120, input=None):
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, input=input)


def mx(m, *cmd, check=True, timeout=120, input=None):
    return live.mx(m, *cmd, check=check, timeout=timeout, input=input)


def loadavg():
    return open("/proc/loadavg").read().split()[0:3]


def wall():
    return time.time()


def mono_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def cluster_status():
    return live.cli("m1", "cluster", "status")


def leader():
    return "m" + str(int(cluster_status()["leader_id"], 16))


# ------------------------------------------------------------------------------------------------ packet rules
def lossy_set(m):
    """The voters whose answers machine ``m`` loses: all three for a standby (m4, m5), which only calls the voters.
    A voter machine is not used: it answers the Raft calls of the leader and forwards proposals to the leader on
    connections whose answers the same rule would lose."""
    if m in ("m4", "m5"):
        return list(VOTERS)
    return []


def nft_install(m):
    """Table ``inet idm010`` in the machine container. Chain ``in`` drops (with a counter) what a voter answers from
    its port 7400 on a connection that is a member of the set ``lossy`` (the connection of this machine, by its
    local port); the set starts empty. Chain ``out`` is empty until a reset is pulsed."""
    script = ("table inet idm010 {\n"
              "  set lossy { type ipv4_addr . inet_service; }\n"
              "  chain in { type filter hook input priority -300; policy accept;\n"
              "    ip saddr . tcp dport @lossy tcp sport 7400 counter drop\n  }\n"
              "  chain out { type filter hook output priority -300; policy accept;\n  }\n}\n")
    mx(m, "nft", "delete", "table", "inet", "idm010", check=False)
    mx(m, "nft", "-f", "-", input=script)


def connections(m, lossy):
    """The established connections of machine ``m`` to port 7400 of the voters in ``lossy``: [(voter, local port)]."""
    out = mx(m, "ss", "-tn", "state", "established", "( dport = :7400 )", check=False)
    want = {ip(v): v for v in lossy}
    rows = []
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) < 4:
            continue
        local, peer = f[2], f[3]
        pip, pport = peer.rsplit(":", 1)
        if pip in want and pport == "7400":
            rows.append((want[pip], int(local.rsplit(":", 1)[1])))
    return rows


def nft_arm(m, lossy):
    """From now on the answers on every connection that exists now to a voter in ``lossy`` are lost. A connection that
    the machine opens later is not in the set (its answers arrive). Returns the connections armed."""
    rows = connections(m, lossy)
    if rows:
        elems = ", ".join(f"{ip(v)} . {port}" for v, port in rows)
        mx(m, "nft", "add", "element", "inet", "idm010", "lossy", "{", elems, "}")
    return rows


def nft_counters(m):
    """Packets dropped so far (the counter of the drop rule), or None when the table is absent."""
    r = mx(m, "nft", "-j", "list", "chain", "inet", "idm010", "in", check=False)
    try:
        for item in json.loads(r)["nftables"]:
            rule = item.get("rule")
            if rule:
                for e in rule["expr"]:
                    if "counter" in e:
                        return e["counter"]["packets"]
    except (ValueError, KeyError):
        pass
    return None


def nft_lift(m):
    """Stop losing answers (the set emptied); returns the dropped packets counted before."""
    c = nft_counters(m)
    mx(m, "nft", "flush", "set", "inet", "idm010", "lossy", check=False)
    return c


def nft_reset_pulse(m, lossy, seconds):
    """Reject, for ``seconds``, every packet this machine sends to the voters in ``lossy`` on port 7400 with a TCP
    reset: the connection that waits for a lost answer fails at once, as it would at its own timeout."""
    ips = ", ".join(ip(v) for v in lossy)
    mx(m, "nft", "add", "rule", "inet", "idm010", "out", "ip", "daddr", "{", ips, "}", "tcp", "dport", "7400", "reject", "with", "tcp", "reset")
    time.sleep(seconds)
    mx(m, "nft", "flush", "chain", "inet", "idm010", "out", check=False)


def nft_remove(m):
    mx(m, "nft", "delete", "table", "inet", "idm010", check=False)


# ------------------------------------------------------------------------------------------------ the raft log
def parse_entry(idx, text):
    """The commands of one raft log entry that a machine's status report makes, as flat dicts."""
    e = json.loads(text)
    normal = e["payload"].get("Normal")
    if not normal:
        return []
    cmd = normal["command"]
    cmds = cmd["commands"] if cmd.get("type") == "batch" else [cmd]
    out = []
    for c in cmds:
        t = c.get("type")
        if t in ("record_status", "release", "record_pod_detail"):
            out.append({"idx": idx, "at": normal["at"], "type": t, "instance": c.get("instance"), "generation": c.get("generation"),
                        "machine": c.get("machine"), "allocated_at": c.get("allocated_at"), "status": c.get("status"),
                        "confirmed": c.get("confirmed"), "batch": len(cmds)})
        elif t == "record_pod_start":
            st = c.get("start") or {}
            out.append({"idx": idx, "at": normal["at"], "type": t, "instance": st.get("instance"), "generation": st.get("generation"),
                        "machine": c.get("machine"), "allocated_at": st.get("allocated_at"), "status": None, "confirmed": None, "batch": len(cmds)})
    return out


class RaftPoller(threading.Thread):
    """Follows ``log`` of a voter's ``raft.db`` (read only, inside the machine container) and keeps every status
    command about an app whose id starts with ``app_prefix``. Each kept command remembers when it was first seen."""

    def __init__(self, machine, app_prefix):
        super().__init__(daemon=True)
        self.machine, self.app_prefix = machine, app_prefix
        self.entries = []
        self.lock = threading.Lock()
        self.last = 0
        self.stop_flag = threading.Event()
        self.errors = []
        self.p = subprocess.Popen(["docker", "exec", "-i", f"{PREFIX}-{machine}", "stdbuf", "-oL", "sqlite3", "-readonly", "/var/lib/nca/raft.db"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.p.stdin.write(".timeout 2000\n")
        self.p.stdin.flush()
        # start after the entries that exist now
        self.last = self._query("select coalesce(max(idx),0) from log;")[0]
        self.last = int(self.last)

    def _query(self, sql):
        self.p.stdin.write(sql + "\nselect 'END-OF-QUERY';\n")
        self.p.stdin.flush()
        rows = []
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("sqlite3 of the raft poller ended")
            line = line.rstrip("\n")
            if line == "END-OF-QUERY":
                return rows
            rows.append(line)

    def poll_once(self):
        top = int(self._query("select coalesce(max(idx),0) from log;")[0])
        if top <= self.last:
            return
        rows = self._query(f"select idx, cast(entry as text) from log where idx > {self.last} and idx <= {top} and cast(entry as text) like '%\"{self.app_prefix}%';")
        seen = time.time()
        got = []
        for line in rows:
            idx, _, text = line.partition("|")
            try:
                for c in parse_entry(int(idx), text):
                    c["seen"] = seen
                    got.append(c)
            except (ValueError, KeyError) as e:
                self.errors.append(f"{idx}: {e}")
        with self.lock:
            self.entries.extend(got)
            self.last = top

    def run(self):
        while not self.stop_flag.is_set():
            try:
                self.poll_once()
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{type(e).__name__}: {e}")
                time.sleep(1)
            time.sleep(0.12)

    def snapshot(self):
        with self.lock:
            return list(self.entries)

    def stop(self):
        self.stop_flag.set()
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.terminate()
        except OSError:
            pass


def sql_rows(m, db, sql, timeout=60):
    """Rows of a query on a voter's database (read only)."""
    r = mx(m, "sqlite3", "-readonly", f"/var/lib/nca/{db}", sql, timeout=timeout)
    return [line for line in r.splitlines() if line]


# ------------------------------------------------------------------------------------------------ bpftrace
def host_pid(m):
    main = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()
    for line in sh("docker", "top", live.container(m), "-eo", "pid").stdout.split()[1:]:
        try:
            ns = re.search(r"NSpid:\s+(.*)", open(f"/proc/{line}/status").read()).group(1).split()
        except OSError:
            continue
        if ns[-1] == main:
            return int(line), main
    raise RuntimeError(f"no host pid for the daemon of {m}")


def symbols(binary):
    a = sh("nm", "-n", binary).stdout.splitlines()
    b = sh("nm", "-n", "-C", binary).stdout.splitlines()
    want = {"persist": "nabedra_container_apps::machine::volume_observer::persist",
            "peer_client": "nabedra_container_apps::machine::peer_client",
            "report": "nabedra_container_apps::machine::status::StatusSender::report"}
    syms = {}
    for x, y in zip(a, b):
        xs, ys = x.split(None, 2), y.split(None, 2)
        if len(xs) < 3 or xs[1] not in "Tt":
            continue
        for k, d in want.items():
            if ys[2] == d:
                syms[k] = xs[2]
    missing = set(want) - set(syms)
    if missing:
        raise RuntimeError(f"symbols not found: {missing}")
    return syms


def _pattern(mangled):
    return "*" + mangled.split("$GT$")[-1] if "$" in mangled else mangled


class StatusTrace:
    """bpftrace on one machine's daemon: every post of its status sender (``persist`` runs once before each post) and
    the address of the voter the next ``peer_client`` call names (the sender's call, 70 microseconds later), with the
    kernel's monotonic clock, and every call of ``StatusSender::report`` (a report queued by the machine)."""

    def __init__(self, m, binary, outdir, tag=""):
        self.m = m
        syms = symbols(binary)
        pid, _ = host_pid(m)
        binp = f"/proc/{pid}/root/usr/local/bin/nca"
        prog = (f'uprobe:{binp}:{_pattern(syms["persist"])} {{ printf("%llu persist\\n", nsecs); }}\n'
                f'uprobe:{binp}:{_pattern(syms["report"])} {{ printf("%llu report\\n", nsecs); }}\n'
                f'uprobe:{binp}:{_pattern(syms["peer_client"])} {{ $p = (uint8*)arg2; printf("%llu peer %d.%d.%d.%d\\n", nsecs, *($p+2), *($p+3), *($p+4), *($p+5)); }}\n')
        self.path = os.path.join(outdir, f"trace-{m}{tag}.bt")
        open(self.path, "w").write(prog)
        self.out = open(os.path.join(outdir, f"trace-{m}{tag}.txt"), "w")
        self.t_wall, self.t_mono = time.time(), mono_ns()
        self.p = subprocess.Popen(["sudo", "bpftrace", self.path], stdout=self.out, stderr=subprocess.PIPE, text=True)
        self.ready = threading.Event()
        self.err = []
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_err(self):
        for line in self.p.stderr:
            self.err.append(line)
            if "Attached" in line:
                self.ready.set()

    def stop(self):
        sh("sudo", "pkill", "-INT", "-f", self.path)
        try:
            self.p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            sh("sudo", "pkill", "-KILL", "-f", self.path)
        self.out.close()
        open(self.path.replace(".bt", ".err"), "w").write("".join(self.err))
        return {"t_wall": self.t_wall, "t_mono": self.t_mono}


def log_entries(m, app):
    """Every status command about ``app`` in the raft log of voter ``m`` (read now, whole log), flat dicts with the
    index and the time the leader stamped on the entry."""
    out = []
    for line in sql_rows(m, "raft.db", f"select idx, cast(entry as text) from log where cast(entry as text) like '%\"{app}/%' order by idx;"):
        idx, _, text = line.partition("|")
        out.extend(parse_entry(int(idx), text))
    return out
