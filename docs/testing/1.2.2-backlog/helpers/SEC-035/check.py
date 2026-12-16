#!/usr/bin/env python3
"""SEC-035 live check: the local socket enforces machine-local authority.

    check.py PHASE [PHASE...]        (see run.sh; the cluster must be up: live prepare && live enroll)

Phases: tools, ctl, socket, setup, permitted, tcp, wtls, wsock, peer, idle, audit, ratelimit, auditctl, cleanup, leave.
Expectations are fixed in the code below before the run (see the EXPECT_ constants and each ``result``).
Keys, tokens and private keys stay in memory or in $LIVE_WORK/sec035 (mode 0600); the logs name credentials by label.
"""

import collections
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib35 import *  # noqa: E402,F401,F403
import lib35 as L  # noqa: E402
import routes as R  # noqa: E402
import live  # noqa: E402

CTLSOCK = """import os, socket, time
p = "/run/nca2/c.sock"
s = socket.socket(socket.AF_UNIX); s.bind(p); os.chmod(p, 0o666); s.listen(4); s.settimeout(25)
end = time.time() + 25
while time.time() < end:
    try:
        c, _ = s.accept(); c.close()
    except Exception:
        pass
"""
SOCK = "/run/nca/nca.sock"
RUNDIR = "/run/nca"
MARKER = {"x-nca-local-operator": "1"}
PEERVER = {"x-nca-daemon-version": "1.2.2"}
PRODUCT_COMMIT = "b1112ce3"
EXPECT_LOCAL_MSG = "only on the local Unix socket"
EXPECT_WORKER_TLS_MSG = "this machine is a worker: it serves no admin API"
EXPECT_WORKER_SOCKET_MSG = "this machine is a worker: its local socket serves only"
EXPECT_PEER_MSG = "this peer operation requires a control-plane identity"
# What a worker's socket answers for each machine-local route (fixed before the run).
EXPECT_WORKER_LOCAL = {
    ("GET", "/v3/local/status"): {200},
    ("POST", "/v3/local/init"): {409},
    ("POST", "/v3/local/join"): {409},
    ("POST", "/v3/local/backup"): {503},
    ("POST", "/v3/local/webhooks"): {200},
    ("GET", "/v3/local/webhooks"): {200},
    ("GET", "/v3/local/webhooks/{name}"): {200},
    ("PUT", "/v3/local/webhooks/{name}"): {200},
    ("POST", "/v3/local/webhooks/{name}:test"): {200},
    ("GET", "/v3/local/webhooks/{name}/deliveries"): {200},
    ("DELETE", "/v3/local/webhooks/{name}"): {200},
    ("GET", "/v3/events?scope=daemon"): {200},
}
LOCAL_ORDER = ["GET /v3/local/status", "POST /v3/local/init", "POST /v3/local/join", "POST /v3/local/backup",
               "POST /v3/local/webhooks", "GET /v3/local/webhooks", "GET /v3/local/webhooks/{name}", "PUT /v3/local/webhooks/{name}",
               "POST /v3/local/webhooks/{name}:test", "GET /v3/local/webhooks/{name}/deliveries", "DELETE /v3/local/webhooks/{name}",
               "GET /v3/events?scope=daemon", "POST /v3/local/leave"]


def src_text():
    return open(L.SRC).read()


def ids(S=None):
    S = S or Secrets()
    return {"app_id": "s35app", "deployment_id": "s35dep", "machine": S.get("id_m3", "0000000000000003"),
            "token": S.get("id_tok", "s35tok"), "cron_id": "s35job", "run_id": "s35run", "volume_id": "s35vol",
            "secret": "s35sec", "webhook": "s35wh", "local_webhook": "s35lw", "certificate": "s35cert",
            "image": L.IMAGE, "backup_path": f"{L.W}/probe-backup.db"}


def all_requests():
    return R.requests(src_text(), ids())


def local_sort_key(r):
    k = f"{r['method']} {r['template']}" + (f":{r['verb']}" if r["verb"] else "")
    return LOCAL_ORDER.index(k)


def row_of(r, status, hdr, body, **extra):
    d = L.describe(status, hdr, body)
    d.update({"method": r["method"], "path": r["path"], "template": r["template"], "verb": r["verb"], **extra})
    return d


def summ(rows):
    c = collections.Counter(r["status"] for r in rows)
    return ", ".join(f"{k}: {v}" for k, v in sorted(c.items()))


def expect_refused(name, rows, status=403, code="forbidden", msg=None):
    bad = [r for r in rows if r["status"] != status or r.get("code") != code or (msg and msg not in r.get("message", ""))]
    ex = f"; first mismatch {bad[0]['method']} {bad[0]['path']} -> {bad[0]['status']} {bad[0].get('code')} {bad[0].get('message', bad[0].get('body', ''))[:100]!r}" if bad else ""
    one = rows[0] if rows else {}
    return result(name, rows and not bad,
                  f"{len(rows)} requests, statuses {summ(rows)}{ex}; e.g. {one.get('method')} {one.get('path')} -> {one.get('status')} "
                  f"{one.get('code')} {one.get('message', '')[:90]!r}")


def same_answers(name, rows, key=lambda r: (r.get("machine"), r["method"], r["path"])):
    """The answer (status, error code, message, body size) of one request is the same whatever credential it carried."""
    groups = collections.defaultdict(dict)
    for r in rows:
        groups[key(r)][r["credential"]] = (r["status"], r.get("code"), r.get("message"), r.get("size"))
    bad = {k: v for k, v in groups.items() if len(set(v.values())) != 1 or len(v) < 2}
    ex = ""
    if bad:
        k, v = next(iter(bad.items()))
        ex = f"; first difference {k}: {v}"
    return result(name, groups and not bad, f"{len(groups)} requests each sent with {sorted({c for v in groups.values() for c in v})}: "
                                            f"{len(groups) - len(bad)} answered identically{ex}")


def save_rows(name, rows):
    with open(os.path.join(L.OUT, name + ".jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


# ===================================================================== prep and tools

def prep(machines=L.ALL):
    for m in machines:
        dxs(m, f"mkdir -p {L.W} && chmod 700 {L.W}")
        for fn, mode in (("sampler.py", "0644"), ("unixcall.py", "0644"), ("snap.sh", "0755"), ("scn.sh", "0755"),
                         ("finish.sh", "0755")):
            push(m, f"{L.W}/{fn}", open(os.path.join(L.HERE, fn), "rb").read(), mode)
        # uid 1000 owns /usr/local/bin/nca (mode 0700) in the fixture images, so the test users get other uids; they run a copy of the CLI
        rc, out, err = dxs(m, "for u in s35user s35dock; do id $u >/dev/null 2>&1 && userdel -r $u >/dev/null 2>&1; done; "
                              "useradd -m -u 2001 -s /bin/bash s35user; useradd -m -u 2002 -s /bin/bash -G docker s35dock; "
                              "mkdir -p /opt/s35 && cp /usr/local/bin/nca /opt/s35/nca && chmod 755 /opt/s35 /opt/s35/nca; id s35user; id s35dock; "
                              "stat -c '%U:%G %a %n' /usr/local/bin/nca")
        log(m, "users:", out.strip().replace("\n", " | "))
        rc, out, err = dxs(m, "runuser -u s35user -- /opt/s35/nca --version; echo rc=$?")
        assert "rc=0" in out, (m, "the CLI copy of the ordinary users does not run", out, err)
        log(m, "CLI copy of the ordinary users:", out.strip().replace("\n", " | "))


def phase_tools():
    start_phase("tools")
    for m in L.ALL:
        pk = "python3" if m == "m1" else "strace inotify-tools python3"
        rc, out, err = dxs(m, f"export DEBIAN_FRONTEND=noninteractive; (apt-get update -qq && apt-get install -y -qq {pk}) >/tmp/apt.log 2>&1; "
                              "echo apt $?; python3 --version; (strace -V | head -1; inotifywait --help 2>&1 | head -1) 2>&1", timeout=900)
        log(m, out.strip().replace("\n", " | "))
    prep()
    rc, out, err = dxs("m1", "nca --version")
    log("version", out.strip())
    log("binary", subprocess.getoutput(f"sha256sum {os.environ.get('NCA_BIN', '')}").strip())


# ===================================================================== sockets: ownership, mode, from creation

def stat_state(m):
    rc, out, err = dxs(m, f"stat -c '%U:%G %a %F %n' {RUNDIR} {SOCK} 2>&1; ss -xlnp 2>/dev/null | grep nca.sock; true")
    lines = out.strip().splitlines()
    st = {"dir": None, "sock": None, "ss": ""}
    for l in lines:
        if l.endswith(RUNDIR) and "directory" in l:
            st["dir"] = l
        elif l.endswith(SOCK) and "socket" in l:
            st["sock"] = l
        elif "nca.sock" in l:
            st["ss"] = l
    return st


NONROOT_SH = r"""#!/bin/bash
echo "id: $(id)"
docker ps >/dev/null 2>&1; echo "docker_ps_rc: $?"
o=$(/opt/s35/nca --json status 2>&1); echo "nca_exit: $?"; echo "nca: $(echo "$o" | head -c 200 | tr '\n' ' ')"
c=$(curl -sS -m 5 --unix-socket /run/nca/nca.sock -H "X-NCA-API-Version: 3" http://localhost/v3/local/status 2>&1); echo "curl_exit: $?"; echo "curl: $(echo "$c" | head -c 200)"
echo "ls: $(ls /run/nca 2>&1 | head -1)"
echo "cat_sock: $(cat /run/nca/nca.sock 2>&1 | head -1)"
if command -v python3 >/dev/null; then echo "py: $(python3 -c "import socket;s=socket.socket(socket.AF_UNIX);s.settimeout(5);s.connect('/run/nca/nca.sock');print('CONNECTED')" 2>&1 | tail -1)"; fi
"""


def nonroot(m, user):
    """What an ordinary user (``s35user``) or a member of the docker group (``s35dock``) gets at the socket."""
    push(m, "/tmp/s35-nonroot.sh", NONROOT_SH.encode(), "0755")
    rc, out, err = dxs(m, f"runuser -u {user} -- bash /tmp/s35-nonroot.sh")
    d = {"machine": m, "user": user, "raw": out}
    for k in ("docker_ps_rc", "nca_exit", "curl_exit"):
        mm = re.search(rf"{k}: (\d+)", out)
        d[k] = int(mm.group(1)) if mm else None
    d["permission_denied_seen"] = out.count("Permission denied") + out.count("Errno 13") + out.count("PermissionError")
    d["connected"] = "CONNECTED" in out or '"initialised"' in out or '"cluster_id"' in out
    return d


def judge_nonroot(label, d):
    ok = (not d["connected"]) and d["nca_exit"] == 1 and d["curl_exit"] not in (0, None) and d["permission_denied_seen"] >= 2
    ok = ok and "permission denied on /run/nca/nca.sock" in d["raw"]
    if d["user"] == "s35dock":
        ok = ok and d["docker_ps_rc"] == 0
    result(f"{label}: {d['user']} ({'docker group' if d['user'] == 's35dock' else 'no group'}) is refused at connect",
           ok, f"nca exit {d['nca_exit']}, curl exit {d['curl_exit']}, 'Permission denied' x{d['permission_denied_seen']}, "
               f"docker ps exit {d['docker_ps_rc']}; " + " | ".join(l for l in d["raw"].splitlines() if l.startswith(("nca:", "py:", "curl", "ls:", "cat_sock")))[:420])


def parse_strace(text):
    """Events of an `strace -f -ttt` file; a call split in an unfinished and a resumed line is joined and carries the time of the
    resumed line (when the call returned; a delayed call is executed after its delay)."""
    ev, pend = [], {}
    for line in text.splitlines():
        m = re.match(r"(\d+)\s+(\d+\.\d+) (.*)$", line)
        if not m:
            continue
        pid, t, rest = m.groups()
        mu = re.match(r"(\w+)\((.*?)\s*<unfinished \.\.\.>$", rest)
        if mu:
            pend[pid] = (float(t), mu.group(1), mu.group(2))
            continue
        mr = re.match(r"<\.\.\. (\w+) resumed>(.*)\)\s+= (-?\d+|\?)(.*)$", rest)
        if mr and pid in pend:
            t0, name, a0 = pend.pop(pid)
            args, ret, tail = a0 + mr.group(2), mr.group(3), mr.group(4)
        else:
            md = re.match(r"(\w+)\((.*)\)\s+= (-?\d+|\?)(.*)$", rest)
            if not md:
                continue
            name, args, ret, tail = md.groups()
            t0 = float(t)
        ev.append({"pid": int(pid), "t": float(t), "t_enter": t0, "name": name, "args": args, "ret": None if ret == "?" else int(ret), "tail": tail.strip()})
    return ev


def analyse_start(m, label, pre, hold="none", mode="unit"):
    """Reads the files one scenario left in the container and states what holds. ``hold``: none | chmod | bind (what strace held
    back by 4 s); ``mode``: unit | hand."""
    f = lambda ext: L.fetch_text(m, f"{L.W}/{label}.{ext}")
    strace, samp, inot, post, pretxt = f("strace"), f("samp.jsonl"), f("inot.txt"), f("post.txt"), f("pre.txt")
    for ext, txt in (("strace", strace), ("samp.jsonl", samp), ("inot.txt", inot), ("post.txt", post), ("pre.txt", pretxt), ("window.txt", f("window.txt")),
                     ("stopped.txt", f("stopped.txt")), ("hand.out", f("hand.out"))):
        os.makedirs(os.path.join(L.OUT, "trace"), exist_ok=True)
        keep = txt
        if ext == "strace":
            keep = "\n".join(l for l in txt.splitlines() if re.search(r"/run/nca|nca\.sock|execve|umask|fchmod|fchown|listen|AF_UNIX|chmod", l))
        with open(os.path.join(L.OUT, "trace", f"{m}-{label}.{ext}"), "w") as fo:
            fo.write(keep)
    ev = parse_strace(strace)
    rel = [e for e in ev if "/run/nca" in e["args"] or "nca.sock" in e["args"]]
    t_exec = ev[0]["t"] if ev else None
    bind = next((e for e in rel if e["name"] == "bind" and e["ret"] == 0 and "nca.sock" in e["args"]), None)
    bind_index = None
    if bind:
        # strace counts the calls of each thread for `when=`: the number of the Unix socket's bind among the binds of its own thread
        binds = [e for e in ev if e["name"] == "bind" and e["pid"] == bind["pid"]]
        bind_index = 1 + next(i for i, e in enumerate(binds) if e is bind)
    sockid = re.search(r"socket:\[(\d+)\]", bind["args"]).group(1) if bind and re.search(r"socket:\[(\d+)\]", bind["args"]) else None
    fch = next((e for e in ev if e["name"] == "fchmod" and sockid and f"socket:[{sockid}]" in e["args"] and e["ret"] == 0 and bind and e["t"] <= bind["t"]), None)
    fch_mode = int(re.findall(r"0[0-7]{3,4}", fch["args"])[-1], 8) if fch and re.findall(r"0[0-7]{3,4}", fch["args"]) else None
    listen = next((e for e in ev if e["name"] == "listen" and bind and e["t"] >= bind["t"] and e["ret"] == 0 and sockid and f"socket:[{sockid}]" in e["args"]), None)
    chmods = [e for e in rel if e["name"] in ("chmod", "fchmodat", "fchmodat2", "fchmod") and e["ret"] == 0 and (bind and e["t"] >= bind["t"])]
    unlink = next((e for e in rel if e["name"] in ("unlink", "unlinkat") and "nca.sock" in e["args"] and e["ret"] == 0 and (not bind or e["t"] <= bind["t"])), None)
    mk = [e for e in rel if e["name"] in ("mkdir", "mkdirat")]
    um = re.search(r"Umask:\s+(\d+)", post)
    umask = int(um.group(1), 8) if um else None
    # --- the sampler: timeline of both paths
    tl = []
    for line in samp.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if "path" in j:
            tl.append(j)
    state = {}
    exposed, after_exec = [], []
    for j in tl:
        state[j["path"]] = j
        d, s = state.get(RUNDIR, {}), state.get(SOCK, {})
        if t_exec and j["t"] >= t_exec and "mode" in s and "mode" in d:
            after_exec.append((j["t"], d["mode"], d.get("uid"), s["mode"], s.get("uid")))
            if int(s["mode"], 8) & 0o077 and int(d["mode"], 8) & 0o077:
                exposed.append((j["t"], d["mode"], s["mode"]))
    socks = [j for j in tl if j["path"] == SOCK and "mode" in j and t_exec and j["t"] >= t_exec]
    first_sock = socks[0] if socks else None
    modes_seen = [(round(j["t"] - bind["t"], 4) if bind else j["t"], j["mode"], j["ino"]) for j in socks]
    dir_modes = sorted({(d[1], d[2]) for d in after_exec})
    sock_modes = sorted({d[3] for d in after_exec})
    all_sock_modes = sorted({j["mode"] for j in socks})
    tag = f"{m} {label}"
    # --- statements: the end state
    ps = stat_state(m)
    fin_dir = ps["dir"] or ""
    fin_sock = ps["sock"] or ""
    result(f"{tag}: after the start the directory is root:root mode 700", fin_dir.startswith("root:root 700 directory"), fin_dir)
    result(f"{tag}: after the start the socket is root:root mode 600", fin_sock.startswith("root:root 600 socket"), fin_sock)
    result(f"{tag}: the socket is held by the daemon process (ss)", "nca" in ps["ss"] and "LISTEN" in ps["ss"], ps["ss"][:160])
    result(f"{tag}: daemon umask read from /proc ({umask is not None and oct(umask)}); strace saw execve, fchmod, bind, listen and chmod",
           bool(ev and bind and fch and listen and chmods),
           f"{len(ev)} strace lines; fchmod {fch and fch['args'][-40:]}; bind {bind['args'][-60:] if bind else None}; chmod {[c['name'] + '(' + c['args'][-40:] + ')' for c in chmods][:2]}")
    # --- statements: created at 0600
    if bind and umask is not None:
        created = (fch_mode & ~umask) if fch_mode is not None else (0o777 & ~umask)
        gap_ms = (chmods[0]["t"] - bind["t"]) * 1000 if chmods else None
        result(f"{tag}: the mode is set on the socket before it is bound: fchmod(socket, {fch_mode and oct(fch_mode)}) returns 0 {fch and round((bind['t'] - fch['t']) * 1000, 3)} ms before "
               f"bind, so bind creates the file with {fch_mode and oct(fch_mode)} minus umask {oct(umask)} = {oct(created)}",
               fch is not None and created == 0o600, f"fchmod at {fch['t'] if fch else None}, bind at {bind['t']:.6f}, the later chmod {chmods and chmods[0]['args'][-30:]} {gap_ms and round(gap_ms, 3)} ms after bind")
    result(f"{tag}: every sample of the socket file from the daemon's exec on has mode 600 (modes seen {all_sock_modes}, {len(socks)} changes seen by the sampler, "
           f"first {first_sock and first_sock['mode']} {first_sock and round(first_sock['t'] - bind['t'], 4) if (first_sock and bind) else ''} s after bind)",
           bool(socks) and all_sock_modes == ["0o600"], f"timeline relative to bind: {modes_seen[:6]}")
    result(f"{tag}: from the daemon's exec on, no sample shows the socket with group or other bits while the directory has any group or other bit "
           f"(samples {len(after_exec)}, directory modes {dir_modes}, socket modes {sock_modes})",
           bool(after_exec) and not exposed and all(dm[1] == 0 for dm in dir_modes) and all(dm[0] == "0o700" for dm in dir_modes),
           f"exposed samples {exposed[:3]}")
    if mode == "hand":
        mkd = next((e for e in mk if e["args"].startswith('"/run/nca"') and e["ret"] == 0), None)
        result(f"{tag}: started by hand with /run/nca missing: before the start there is no directory, the daemon makes it with mkdir(\"/run/nca\", 0700) and it ends root:root 700",
               "No such file" in pretxt and mkd is not None and "0700" in mkd["args"] and fin_dir.startswith("root:root 700 directory"),
               f"pre: {pretxt.strip().splitlines()[-2:]}; mkdir {mkd and mkd['args']} = {mkd and mkd['ret']}; umask {umask is not None and oct(umask)}")
    if pre in ("stale", "mode0666"):
        before = [j for j in tl if j["path"] == SOCK and "ino" in j and (not t_exec or j["t"] < t_exec)]
        after_ino = socks[-1]["ino"] if socks else None
        result(f"{tag}: the pre-created socket file ({pre}) is removed and replaced (unlink before bind, new inode)",
               bool(unlink and bind and before and after_ino and before[0]["ino"] != after_ino),
               f"pre-start: {pretxt.strip().splitlines()[-2:]}; unlink {unlink['args'] if unlink else None}; inode {before[0]['ino'] if before else None} -> {after_ino}")
    if hold != "none":
        win = f("window.txt")
        stats = [l for l in win.splitlines() if " stat: " in l]
        parsed = []
        for l in stats:
            t = re.findall(r"(\d+) (\S+) (directory|socket)", l)
            parsed.append({"dir": t[0][:2] if len(t) > 0 else None, "sock": t[1][:2] if len(t) > 1 else None})
        later = chmods[0] if hold == "chmod" else listen
        delayed = (later["t"] - bind["t"]) if (bind and later) else None
        what = "the socket's chmod" if hold == "chmod" else "the daemon after bind (listen)"
        result(f"{tag}: strace held {what} back by {delayed and round(delayed, 2)} s (the file existed for at least 3.5 s)", bool(delayed and delayed >= 3.5),
               f"bind {bind and bind['t']}, {'chmod' if hold == 'chmod' else 'listen'} {later and later['t']}; bind was number {bind_index} of the binds of its thread")
        result(f"{tag}: during that window the socket has mode 600 and the directory 700, both root:root, in all {len(parsed)} probes (the socket existed in each)",
               len(parsed) == 3 and all(p["sock"] and p["sock"][0] == "600" and p["sock"][1] == "root:root" and p["dir"] and p["dir"][0] == "700" and p["dir"][1] == "root:root" for p in parsed),
               f"{[(p['dir'], p['sock']) for p in parsed]}")
        attempts = [l for l in win.splitlines() if l.startswith(("# s35user:", "# s35dock:"))]
        result(f"{tag}: during the window an ordinary user and a docker-group user are refused at connect in every probe ({len(attempts)} attempts, Errno 13)",
               len(attempts) == 6 and all("PermissionError" in l and "Errno 13" in l for l in attempts), f"{attempts[:2]}")
    ok = L.dxs(m, "nca --json status >/dev/null 2>&1; echo $?")[1].strip() == "0"
    result(f"{tag}: root reaches the daemon on the socket after the start (nca status exits 0)", ok, "")
    for user in ("s35user", "s35dock"):
        judge_nonroot(tag, nonroot(m, user))
    return {"bind": bind, "bind_index": bind_index, "fchmod": fch, "chmods": chmods[:2], "unlink": unlink, "mkdir": mk[:2], "umask": umask, "t_exec": t_exec,
            "modes_seen": modes_seen[:10], "inotify_tail": inot.strip().splitlines()[:25], "stopped": L.fetch_text(m, f"{L.W}/{label}.stopped.txt")}


def control_connect():
    """The control for the connect check: an ordinary user passes a 0666 socket in a 0755 directory (a listener answers) and is refused
    at 0600, so the check can tell "permission" from "no listener"."""
    push("m2", f"{L.W}/ctlsock.py", CTLSOCK.encode(), "0644")
    rc, out, err = dxs("m2", "kill $(cat /tmp/s35-ctl.pid 2>/dev/null) 2>/dev/null; rm -rf /run/nca2; mkdir -p /run/nca2 && chmod 755 /run/nca2; "
                             f"(setsid nohup python3 {L.W}/ctlsock.py </dev/null >/dev/null 2>&1 & echo $! >/tmp/s35-ctl.pid); sleep 1; "
                             "runuser -u s35user -- python3 -c \"import socket;s=socket.socket(socket.AF_UNIX);s.connect('/run/nca2/c.sock');print('CONNECTED')\" 2>&1 | tail -1; "
                             "chmod 600 /run/nca2/c.sock; "
                             "runuser -u s35user -- python3 -c \"import socket;s=socket.socket(socket.AF_UNIX);s.connect('/run/nca2/c.sock');print('CONNECTED')\" 2>&1 | tail -1; "
                             "kill $(cat /tmp/s35-ctl.pid) 2>/dev/null; rm -rf /run/nca2; true")
    lines = out.strip().splitlines()
    result("control of the connect check: an ordinary user connects to a 0666 socket in a 0755 directory and is refused at 0600",
           len(lines) == 2 and lines[0] == "CONNECTED" and "Permission" in lines[1], " | ".join(lines))


def phase_ctl():
    start_phase("ctl")
    control_connect()


def phase_socket():
    start_phase("socket")
    S = Secrets()
    prep()
    log("== before any restart: state of every machine")
    for m in L.ALL:
        st = stat_state(m)
        result(f"{m} before restart: directory root:root 700 and socket root:root 600", (st["dir"] or "").startswith("root:root 700 directory")
               and (st["sock"] or "").startswith("root:root 600 socket"), f"{st['dir']} | {st['sock']}")
        for user in ("s35user", "s35dock"):
            judge_nonroot(f"{m} before restart", nonroot(m, user))
    summary = {}
    # (label, pre-state, umask of the daemon, what strace holds back, mode)
    unit_plan = [("restart", "none", "", "none"), ("stale", "stale", "", "none"), ("mode0666", "mode0666", "", "none"),
                 ("chmod-u0022", "none", "", "chmod"), ("bind-u0022", "none", "", "bind"),
                 ("chmod-u0000", "none", "0000", "chmod"), ("bind-u0000", "none", "0000", "bind")]
    hand = {"m3": [("hand-chmod-u0022", "0022", "chmod"), ("hand-bind-u0000", "0000", "bind")],
            "m4": [("hand-chmod-u0022", "0022", "chmod"), ("hand-bind-u0000", "0000", "bind"), ("hand-bind-u0022", "0022", "bind"), ("hand-chmod-u0000", "0000", "chmod")]}
    for m in ("m2", "m3", "m4"):
        K = None
        runs = [(n, pre, um, hold, "unit") for n, pre, um, hold in unit_plan] + [(n, "none", um, hold, "hand") for n, um, hold in hand.get(m, [])]
        for name, pre, um, hold, mode in runs:
            log(f"== {m} scenario {name} (pre-state {pre}, {mode}{', umask ' + um if um else ''}, hold {hold}, K {K}), load {L.uptime()}")
            rc, out, err = L.dxs(m, f"bash {L.W}/scn.sh {name} {pre} '{um}' {hold} '{K or ''}' {mode}", timeout=900)
            log(m, name, out.strip().replace("\n", " | "), err[:200])
            log("wait for a healthy cluster", L.wait_until("cluster ok", L.cluster_ok, 240, 3))
            time.sleep(5)
            summary[f"{m}-{name}"] = analyse_start(m, name, pre, hold, mode)
            if name == "restart":
                K = summary[f"{m}-{name}"]["bind_index"]
                log(m, "the Unix socket's bind is number", K, "of the binds of its thread")
        rc, out, err = L.dxs(m, f"bash {L.W}/finish.sh", timeout=900)
        log(m, "finish:", out.strip())
        log("wait for a healthy cluster", L.wait_until("cluster ok", L.cluster_ok, 240, 3))
        time.sleep(5)
        st = stat_state(m)
        result(f"{m} after the last restart (unit as installed): directory root:root 700 and socket root:root 600",
               (st["dir"] or "").startswith("root:root 700 directory") and (st["sock"] or "").startswith("root:root 600 socket"),
               f"{st['dir']} | {st['sock']}")
        for user in ("s35user", "s35dock"):
            judge_nonroot(f"{m} after restart", nonroot(m, user))
    control_connect()
    save_json("socket-summary.json", summary)


# ===================================================================== setup

def phase_setup():
    start_phase("setup")
    S = Secrets()
    prep()
    S.put("admin", live.api_key())
    k = live.api_key()
    S.put("bad", k[:-1] + ("0" if k[-1] != "0" else "1"))  # the admin key with its last character changed: the same shape, not valid
    result(f"the route table is read from daemon/src/api/v2/mod.rs, identical to the tree of the binary (git {PRODUCT_COMMIT})",
           hashlib.sha256(open(L.SRC, "rb").read()).hexdigest() == hashlib.sha256(
               subprocess.run(["git", "-C", L.CLONE, "show", f"{PRODUCT_COMMIT}:daemon/src/api/v2/mod.rs"], capture_output=True).stdout).hexdigest(),
           f"sha256 {hashlib.sha256(open(L.SRC, 'rb').read()).hexdigest()[:12]}")
    src = src_text()
    ts, n = R.parse(src), R.template_count(src)
    reqs = all_requests()
    cnt = collections.Counter(r["kind"] for r in reqs)
    result("every .route() of the router is in the table (templates parsed = .route( calls)", len(ts) == n,
           f"{len(ts)} templates; {len(reqs)} requests: {dict(cnt)}")
    save_json("routes.json", [{k: r[k] for k in ("kind", "method", "path", "template", "verb")} for r in reqs])
    for name, args in (("infra", "token create --scope infrastructure"), ("read", "token create --scope read")):
        rc, js, err = nca_json("m1", args)
        assert rc == 0 and js and js.get("value"), (name, rc, err[:200])
        S.put(name, js["value"])
        S.put("id_" + name, js.get("id"))
        log(f"issued {name}: id {js.get('id')} scope {js.get('scope')} (value kept, length {len(js['value'])})")
    # the throwaway token a refused revoke or confirm would act on
    st, _, body = https("m2", "POST", "/v3/tokens", bearer=S.get("admin"), body=json.dumps({"scope": "read"}),
                        headers={"Idempotency-Key": "s35-tok"})
    assert st in (200, 201), (st, body[:200])
    j = json.loads(body)
    S.put("id_tok", j["id"])
    https("m2", "POST", f"/v3/tokens/{j['id']}:confirm", bearer=S.get("admin"), headers={"Idempotency-Key": "s35-tok-c"})
    rc, out, err = dxs("m1", "nca --json secret set s35sec --value-stdin", input=b"s35-original-value")
    result("secret s35sec exists", rc == 0, err[:100])
    spec = lambda kind, id_, **x: {"kind": kind, "spec": {"id": id_, "image": L.IMAGE, "command": ["sleep", "3600"],
                                                          "reserved_cpu": 0.1, "reserved_memory": 64 << 20, **x}}
    st, _, body = https("m2", "POST", "/v3/deploy", bearer=S.get("admin"), body=json.dumps({"resources": [spec("app", "s35app", port=None), spec("job", "s35job")]}),
                        headers={"Idempotency-Key": "s35-deploy"})
    result("app s35app and manual job s35job are deployed", st == 200, f"status {st} {body[:120]!r}")
    # machine ids
    st, _, body = https("m1", "GET", "/v3/machines", bearer=S.get("admin"))
    items = json.loads(body)["items"]
    S.put("id_m3", next(i["id"] for i in items if i["address"].startswith(live.ip_of("m3"))))
    # machine certificates (workers' and controller's own identity, from local.db)
    for m, tag in (("m3", "worker"), ("m1", "ctl")):
        for k in ("cert.pem", "key.pem"):
            rc, out, _ = dxs(m, f"sqlite3 /var/lib/nca/local.db \"select hex(value) from identity where key='{k}'\"")
            S.put(f"{tag}_{k.split('.')[0]}", bytes.fromhex(out.strip()).decode())
    # credentials valid on routes they may use
    for name, key, path in (("admin", S.get("admin"), "/v3/tokens"), ("infrastructure", S.get("infra"), "/v3/machines"),
                            ("read", S.get("read"), "/v3/apps")):
        stt, _, b = https("m2", "GET", path, bearer=key)
        result(f"credential {name} is valid (GET {path} on m2)", stt == 200, f"status {stt}")
    stt, _, b = https("m2", "GET", "/v3/tokens", bearer=S.get("infra"))
    result("control: the infrastructure key is refused on an admin read (GET /v3/tokens)", stt == 403, f"status {stt}")
    ctx = tls_context(S.get("worker_cert"), S.get("worker_key"))
    stt, _, b = https("m2", "GET", "/peer/v1/ping", ctx=ctx, headers=PEERVER)
    result("the worker's certificate is accepted by the peer API (GET /peer/v1/ping on m2)", stt == 200, f"status {stt}")
    ok = wait_until("app pod running", lambda: (json.loads(https("m1", "GET", "/v3/cluster/status", bearer=S.get("admin"))[2]).get("pod_count") or 0) >= 1, 240, 4)
    log("app pod running:", ok)
    time.sleep(20)
    log("cluster ok:", cluster_ok())


# ===================================================================== permitted administration

def phase_permitted():
    start_phase("permitted")
    S = Secrets()
    adm = S.get("admin")
    t0 = time.time()
    N = str(int(t0))
    S.put("t0", str(t0))
    p0 = snapshot("P0")
    reads = ["/v3/info", "/v3/cluster/status", "/v3/apps", "/v3/secrets", "/v3/tokens", "/v3/machines", "/v3/events?limit=1"]
    rows = []
    for m in L.CONTROLLERS:
        for path in reads:
            st, h, b = https(m, "GET", path, bearer=adm)
            rows.append({"via": f"tcp {m}", "method": "GET", "path": path, **L.describe(st, h, b)})
    result("admin key over TCP: 7 admin reads on each of the 3 controllers are 200", all(r["status"] == 200 for r in rows),
           f"{len(rows)} reads, statuses {summ(rows)}")
    srows = []
    for m in L.CONTROLLERS:
        out = unix(m, [{"method": "GET", "path": p} for p in reads])
        for r in out:
            srows.append({"via": f"socket {m}", **{k: r.get(k) for k in ("method", "path", "status", "request_id", "code", "message", "error")}})
    result("root on the socket (no key): the same 7 admin reads on each of the 3 controllers are 200", all(r["status"] == 200 for r in srows),
           f"{len(srows)} reads, statuses {summ(srows)}")
    # writes over TCP with the admin key on m2
    w = []
    st, h, b = https("m2", "PUT", "/v3/secrets/s35ok1", bearer=adm, body=json.dumps({"value": "s35-tcp-write"}), headers={"Idempotency-Key": f"s35-ok1-{N}"})
    w.append({"via": "tcp m2", "method": "PUT", "path": "/v3/secrets/s35ok1", **L.describe(st, h, b)})
    st, h, b = https("m2", "POST", "/v3/tokens", bearer=adm, body=json.dumps({"scope": "read"}), headers={"Idempotency-Key": f"s35-ok-tok-{N}"})
    w.append({"via": "tcp m2", "method": "POST", "path": "/v3/tokens", **L.describe(st, h, b)})
    tid = json.loads(b)["id"] if st in (200, 201) else None
    if tid:
        st, h, b = https("m2", "POST", f"/v3/tokens/{tid}:confirm", bearer=adm, headers={"Idempotency-Key": f"s35-ok-tokc-{N}"})
        w.append({"via": "tcp m2", "method": "POST", "path": "/v3/tokens/{id}:confirm", **L.describe(st, h, b)})
    result("admin key over TCP on m2: secret put, token create and confirm succeed", all(r["status"] in (200, 201) for r in w), summ(w))
    time.sleep(3)
    p1 = snapshot("P1")
    w_tcp = {m: L.changed_tables(p0, p1, m) for m in L.CONTROLLERS}
    log("tables changed by the TCP writes (m1/m2/m4):", {m: sorted(v) for m, v in w_tcp.items()})
    # writes on the socket of m4 as root
    sw = unix("m4", [{"method": "PUT", "path": "/v3/secrets/s35ok2", "body": json.dumps({"value": "s35-socket-write"}),
                      "headers": {"Idempotency-Key": f"s35-ok2-{N}"}},
                     {"method": "POST", "path": "/v3/tokens", "body": json.dumps({"scope": "read"}), "headers": {"Idempotency-Key": f"s35-ok-tok2-{N}"}}])
    tid2 = sw[1].get("id") if sw[1].get("status") in (200, 201) else None
    if tid2:
        sw += unix("m4", [{"method": "POST", "path": f"/v3/tokens/{tid2}:confirm", "headers": {"Idempotency-Key": f"s35-ok-tok2c-{N}"}}])
    result("root on the socket of m4 (a voter that is not the leader): secret put, token create and confirm succeed",
           all(r.get("status") in (200, 201) for r in sw), summ([{"status": r.get("status")} for r in sw]))
    # the same write with the worker's own socket is in phase wsock
    time.sleep(3)
    p2 = snapshot("P2")
    w_sock = {m: L.changed_tables(p1, p2, m) for m in L.CONTROLLERS}
    log("tables changed by the socket writes (m1/m2/m4):", {m: sorted(v) for m, v in w_sock.items()})
    touched = sorted(set().union(*[set(v) for v in w_tcp.values()], *[set(v) for v in w_sock.values()]))
    S.put("touched", json.dumps(touched))
    result("the state comparison sees a permitted write (positive control): the tables of the secret and the token change on every voter",
           all({"secret", "token"} <= set(w_tcp[m]) | set(w_sock[m]) for m in L.CONTROLLERS) and p1["cluster"]["revision"] is not None,
           f"changed on m1: {sorted(w_tcp['m1'])}; revision {p0['cluster'].get('revision')} -> {p1['cluster'].get('revision')} -> {p2['cluster'].get('revision')}; "
           f"raft_last m1 {p0['machines']['m1']['raft_last']} -> {p1['machines']['m1']['raft_last']} -> {p2['machines']['m1']['raft_last']}")
    # clean up what the permitted writes made
    for key in ("s35ok1", "s35ok2"):
        https("m2", "DELETE", f"/v3/secrets/{key}", bearer=adm, headers={"Idempotency-Key": f"s35-del-{key}-{N}"})
    for t in (tid, tid2):
        if t:
            https("m2", "DELETE", f"/v3/tokens/{t}", bearer=adm, headers={"Idempotency-Key": f"s35-delt-{t}-{N}"})
    save_rows("permitted", rows + srows + w + [{"via": "socket m4", **{k: r.get(k) for k in ("method", "path", "status", "request_id", "code")}} for r in sw])
    log("permitted writes at", t0)


# ===================================================================== refusal batteries

def tls_creds(S):
    return [("admin key", {"bearer": S.get("admin")}), ("no key", {}), ("infrastructure key", {"bearer": S.get("infra")}),
            ("bad key", {"bearer": S.get("bad")})]


def phase_tcp():
    """Every route the source gates as local, over TCP to each controller with an admin key, no key, an infrastructure key."""
    start_phase("tcp")
    S = Secrets()
    reqs = [r for r in all_requests() if r["kind"] == "local"]
    reqs.sort(key=local_sort_key)
    result("the local-gated routes are the 12 /v3/local/ route-methods and GET /v3/events?scope=daemon (13)", len(reqs) == 13,
           "; ".join(f"{r['method']} {r['path']}" for r in reqs))
    if os.environ.get("S35_BASELINE", "1") == "1" and not S.get("b0_done"):
        snapshot("B0")
        S.put("b0_done", "1")
        S.put("b0_at", str(time.time()))
    allrows = []
    first = [r for r in reqs if not r["path"].endswith("/leave")]
    last = [r for r in reqs if r["path"].endswith("/leave")]
    if os.environ.get("S35_SKIP_LEAVE") == "1":
        last = []  # control run on a build that drops the gate: an accepted leave would remove the machine under test
        log("S35_SKIP_LEAVE=1: POST /v3/local/leave is not sent in this run")
    for batch in (first, last):  # the leave of this machine runs last of all
        for m in L.CONTROLLERS:
            for label, kw in tls_creds(S):
                for r in batch:
                    try:
                        st, h, b = https(m, r["method"], r["path"], bearer=kw.get("bearer"), body=r["body"],
                                         headers={"Idempotency-Key": f"s35-tcp-{m}-{abs(hash((label, r['path'], r['method']))) % 10**8}"} if r["method"] != "GET" else None)
                    except Exception as e:  # noqa: BLE001
                        st, h, b = -1, {}, f"{type(e).__name__}: {e}".encode()
                    allrows.append(row_of(r, st, h, b, machine=m, credential=label))
    save_rows("tcp", allrows)
    for m in L.CONTROLLERS:
        for label, _ in tls_creds(S):
            sel = [r for r in allrows if r["machine"] == m and r["credential"] == label]
            expect_refused(f"{m} TCP, {label}: all {len(sel)} local-gated requests are refused 403 forbidden '{EXPECT_LOCAL_MSG}'", sel, msg=EXPECT_LOCAL_MSG)
    same_answers("TCP, socket-only routes: each request gets the same answer (status, code, message, size) with the admin key, no key, an infrastructure key and a key that is not valid",
                 allrows)
    # controls: the same server answers the route without the local scope, and an admin read, with the admin key
    for m in L.CONTROLLERS:
        st1, _, _ = https(m, "GET", "/v3/events?limit=1", bearer=S.get("admin"))
        st2, _, _ = https(m, "GET", "/v3/info", bearer=S.get("admin"))
        result(f"{m} control: the same admin key reads GET /v3/events (no scope=daemon) and GET /v3/info", st1 == 200 and st2 == 200, f"{st1}, {st2}")
    # nothing was written by the probes
    for m in L.CONTROLLERS:
        rc, out, _ = dxs(m, f"ls {L.W}/probe-backup.db 2>&1; nca --json local-webhook list 2>&1 | head -c 300")
        result(f"{m}: the refused POST /v3/local/backup wrote no file and the refused webhook create made no local webhook",
               "No such file" in out and "s35lw" not in out, out.strip().replace("\n", " | ")[:200])


def phase_wtls():
    """A worker's TLS port: every route of the router, with an admin key, no key and an infrastructure key."""
    start_phase("wtls")
    S = Secrets()
    reqs = all_requests()
    rows = []
    wca = worker_ca_pem("m3")
    wctx = tls_context(extra_ca=wca)
    st, h, b = https("m3", "GET", "/peer/v1/ping", ctx=tls_context(S.get("ctl_cert"), S.get("ctl_key"), extra_ca=wca), headers=PEERVER)
    result("the worker's TLS port is reachable: its certificate verifies against the worker CA, and a controller's certificate gets /peer/v1/ping", st == 200, f"status {st}")
    for label, kw in tls_creds(S):
        for r in reqs:
            st, h, b = https("m3", r["method"], r["path"], bearer=kw.get("bearer"), ctx=wctx, body=r["body"],
                             headers={"Idempotency-Key": f"s35-wtls-{abs(hash((label, r['path'], r['method']))) % 10**8}"} if r["method"] != "GET" else None)
            rows.append(row_of(r, st, h, b, machine="m3", credential=label))
        sel = [x for x in rows if x["credential"] == label]
        expect_refused(f"worker m3 TLS port 7400, {label}: all {len(sel)} routes (admin, local and join) are refused 403 forbidden", sel, msg=EXPECT_WORKER_TLS_MSG)
    save_rows("wtls", rows)
    same_answers("worker TLS port: each request gets the same answer with the admin key, no key, an infrastructure key and a key that is not valid", rows)


def phase_wsock():
    """A worker's socket: machine-local operations work, every cluster admin route is refused."""
    start_phase("wsock")
    S = Secrets()
    reqs = all_requests()
    local = sorted([r for r in reqs if r["kind"] == "local" and not r["path"].endswith("/leave")], key=local_sort_key)
    t_start = time.time()
    S.put("wsock_at", str(t_start))
    out = unix("m3", [{"method": r["method"], "path": r["path"], "body": r["body"]} for r in local])
    rows = [{**{k: o.get(k) for k in ("method", "path", "status", "request_id", "code", "message", "error")}, "template": r["template"], "verb": r["verb"]}
            for r, o in zip(local, out)]
    save_rows("wsock-local", rows)
    for r, o in zip(local, out):
        key = (r["method"], r["template"] + (f":{r['verb']}" if r["verb"] else ""))
        want = EXPECT_WORKER_LOCAL.get(key)
        result(f"worker m3 socket, machine-local {r['method']} {r['path']} is served (status in {sorted(want) if want else '?'})",
               want is not None and o.get("status") in want, f"status {o.get('status')} {o.get('code') or ''} {(o.get('message') or o.get('body') or '')[:110]!r}")
    # cluster administration: every route of the router that is not machine-local
    admin = [r for r in reqs if r["kind"] in ("admin", "join")]
    all_admin_rows = []
    for label, kw in tls_creds(S):
        out = unix("m3", [{"method": r["method"], "path": r["path"], "body": r["body"], "bearer": kw.get("bearer"),
                           "headers": {"Idempotency-Key": f"s35-ws-{i}-{label[:3]}"} if r["method"] != "GET" else {}} for i, r in enumerate(admin)])
        rows = [row_of(r, o.get("status", -1), {"x-request-id": o.get("request_id")}, (o.get("body") or "").encode(), credential=label, machine="m3",
                       note=o.get("note"), error=o.get("error")) for r, o in zip(admin, out)]
        for rr, o in zip(rows, out):
            if "code" not in rr and o.get("code"):
                rr["code"], rr["message"] = o["code"], o.get("message", "")
        save_rows(f"wsock-admin-{label.split()[0]}", rows)
        all_admin_rows += rows
        expect_refused(f"worker m3 socket, {label}: all {len(admin)} cluster admin routes (reads, writes, deploy, backup, join) are refused 403 forbidden",
                       rows, msg=EXPECT_WORKER_SOCKET_MSG)
    same_answers("worker socket: each cluster request gets the same answer with the admin key, no key, an infrastructure key and a key that is not valid", all_admin_rows)
    # the CLI on the worker
    for args, want_ok in (("status", True), ("events --daemon --limit 3", True), ("local-webhook list", True),
                          ("cluster status", False), ("secret list", False), ("machines", False), ("token list", False)):
        rc, out_, err = dxs("m3", f"nca --json {args} >/tmp/s35-cli.out 2>&1; rc=$?; head -c 400 /tmp/s35-cli.out; echo; echo exit=$rc")
        ex = int(re.search(r"exit=(\d+)", out_).group(1))
        refused = "forbidden" in out_ and "this machine is a worker" in out_
        if want_ok:
            result(f"worker m3, CLI `nca {args}` works on the socket (exit 0)", ex == 0 or (args == "status" and '"daemon": "running"' in out_),
                   f"exit {ex}; {out_.strip()[:160]!r}")
        else:
            result(f"worker m3, CLI `nca {args}` is refused (exit != 0, 'this machine is a worker')", ex != 0 and refused, f"exit {ex}; {out_.strip()[:160]!r}")


def phase_peer():
    """The peer relay path on every voter with the worker's own certificate, with and without a valid admin key."""
    start_phase("peer")
    S = Secrets()
    wctx = tls_context(S.get("worker_cert"), S.get("worker_key"))
    reqs = all_requests()
    variants = [("worker certificate, no key", {}), ("worker certificate, admin key", {"bearer": S.get("admin")}),
                ("worker certificate, admin key, local-operator marker", {"bearer": S.get("admin"), "marker": True}),
                ("worker certificate, no key, local-operator marker", {"marker": True}),
                ("worker certificate, bad key", {"bearer": S.get("bad")})]
    allrows = []
    for label, kw in variants:
        for m in L.CONTROLLERS:
            rows = []
            for i, r in enumerate(reqs):
                hd = dict(PEERVER)
                if kw.get("marker"):
                    hd.update(MARKER)
                if r["method"] != "GET":
                    hd["Idempotency-Key"] = f"s35-peer-{m}-{label[:12]}-{i}"
                st, h, b = https(m, r["method"], "/peer/v1/admin" + r["path"], bearer=kw.get("bearer"), ctx=wctx, headers=hd, body=r["body"])
                rows.append(row_of(r, st, h, b, machine=m, credential=label))
            allrows += rows
            expect_refused(f"{m} /peer/v1/admin with the {label}: all {len(rows)} routes are refused 403 forbidden '{EXPECT_PEER_MSG}'", rows, msg=EXPECT_PEER_MSG)
    save_rows("peer", allrows)
    same_answers("/peer/v1/admin with a worker certificate: each request gets the same answer with no key, the admin key, a key that is not valid and the local-operator marker",
                 allrows)
    # controls: a controller's certificate on the same path works (the path is live, the identity decides)
    cctx = tls_context(S.get("ctl_cert"), S.get("ctl_key"))
    st, h, b = https("m2", "GET", "/peer/v1/admin/v3/secrets", bearer=S.get("admin"), ctx=cctx, headers=PEERVER)
    result("control: a controller's certificate with the admin key reads /peer/v1/admin/v3/secrets on m2 (200)", st == 200, f"status {st}")
    st, h, b = https("m2", "GET", "/peer/v1/admin/v3/secrets", ctx=cctx, headers={**PEERVER, **MARKER})
    result("control: a controller's certificate with the local-operator marker and no key is the local operator (200, principal local)", st == 200, f"status {st}")
    st, h, b = https("m2", "GET", "/peer/v1/admin/v3/secrets", ctx=cctx, headers=PEERVER)
    result("control: a controller's certificate with no key and no marker is refused 401", st == 401, f"status {st}")


# ===================================================================== state before and after

def phase_idle():
    """Closes the refusal batteries: the state after them, then an idle window of the same length."""
    start_phase("idle")
    S = Secrets()
    b1 = snapshot("B1")
    b0 = json.load(open(os.path.join(L.OUT, "snap-B0.json")))
    dur = max(60.0, b1["at"] - b0["at"])
    log(f"batteries took {b1['at'] - b0['at']:.0f} s; idle window {dur:.0f} s; load {L.uptime()}")
    time.sleep(dur)
    b2 = snapshot("B2")
    adm = S.get("admin")
    touched = set(json.loads(S.get("touched", "[]")))
    for m in L.CONTROLLERS:
        c01, c12 = L.changed_tables(b0, b1, m), L.changed_tables(b1, b2, m)
        extra = sorted(set(c01) - set(c12))
        result(f"{m}: across the refusal batteries no table of state.db changed that did not also change in an idle window of the same length",
               not extra, f"changed during the batteries {sorted(c01)}; changed during {dur:.0f} s idle {sorted(c12)}; only in the batteries {extra}")
        tw = sorted((touched & set(c01)) - set(c12))
        result(f"{m}: none of the tables that the permitted writes changed ({sorted(touched)}) changed across the batteries, apart from those that also move at rest",
               not tw, f"touched by the batteries and not at rest: {tw}")
        result(f"{m}: the row counts of secret, token, machine, certificate, app_decl, job_run are the same before and after the batteries",
               all(b0['machines'][m]['tables'].get(t, [None])[0] == b1['machines'][m]['tables'].get(t, [None])[0] for t in
                   ("secret", "token", "machine", "certificate", "app_decl", "job_run", "decl")),
               ", ".join(f"{t} {b0['machines'][m]['tables'].get(t, [None])[0]}->{b1['machines'][m]['tables'].get(t, [None])[0]}" for t in
                         ("secret", "token", "machine", "certificate", "app_decl", "job_run", "decl")))
        log(m, "raft last index", b0["machines"][m]["raft_last"], b1["machines"][m]["raft_last"], b2["machines"][m]["raft_last"])
    result("the declaration revision is the same before and after the batteries", b0["cluster"].get("revision") == b1["cluster"].get("revision"),
           f"revision {b0['cluster'].get('revision')} -> {b1['cluster'].get('revision')} -> {b2['cluster'].get('revision')} (idle); "
           f"machines {b0['cluster'].get('machine_count')} -> {b1['cluster'].get('machine_count')}, apps {b0['cluster'].get('app_count')} -> {b1['cluster'].get('app_count')}")
    # the objects the probes would have made or removed
    adm = S.get("admin")
    st, _, b = https("m2", "GET", "/v3/apps/s35new", bearer=adm)
    result("the app s35new (deploy probe) does not exist", st == 404, f"status {st}")
    st, _, b = https("m2", "GET", "/v3/apps/s35app", bearer=adm)
    result("the app s35app (target of the stop, restart, remove probes) still exists", st == 200, f"status {st}")
    st, _, b = https("m2", "GET", "/v3/secrets/s35sec", bearer=adm)
    result("the secret s35sec (target of the delete probe) still exists", st == 200, f"status {st}")
    st, _, b = https("m2", "GET", "/v3/tokens", bearer=adm)
    toks = json.loads(b)["items"]
    result("the token s35tok (target of the revoke probe) is still listed",
           any(t["id"] == S.get("id_tok") for t in toks), f"{len(toks)} tokens listed")
    rc, js, err = nca_json("m1", "machines")
    result("all four machines are still active (drain and delete probes on the worker were refused)",
           rc == 0 and len(js["items"]) == 4 and all(i["state"] == "active" for i in js["items"]), ", ".join(f"{i['role']} {i['state']}" for i in js["items"]))
    for m in L.ALL:
        rc, out, _ = dxs(m, f"ls {L.W}/probe-backup.db 2>&1 | head -1")
        result(f"{m}: no backup file was written by the /v3/local/backup probes", "No such file" in out, out.strip())


def subject_of(r):
    """The subject of a request.refused line: the method and the route template (never the path sent), with the verb."""
    return f"{r['method']} {r['template'].split('?')[0]}" + (f":{r['verb']}" if r.get("verb") else "")


def load_rows(name):
    p = os.path.join(L.OUT, name + ".jsonl")
    return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


def actor_is(actor, token_id):
    return bool(token_id) and actor.startswith("token/") and (actor == f"token/{token_id}" or token_id.startswith(actor[6:]) or actor[6:].startswith(token_id))


def phase_audit():
    """The audit lines of every machine against the answers of the batteries, joined by request id and by the time window of each phase."""
    start_phase("audit")
    S = Secrets()
    win = lambda ph: json.loads(S.get(f"win_{ph}", "null")) or [float(S.get("t0", time.time() - 3600)), time.time()]
    since = float(S.get("t0", time.time() - 3600)) - 5
    lines = []
    for m in L.ALL:
        lines += L.audit_lines(m, since)
    save_json("audit-lines.json", lines)
    log("audit lines:", len(lines), dict(collections.Counter((l["machine"], l.get("action")) for l in lines)))
    by_rid = {}
    for l in lines:
        if l.get("request_id"):
            by_rid.setdefault(l["request_id"], []).append(l)
    in_window = lambda ph, m, pred=lambda l: True, pad=(1, 5): [l for l in lines if l["machine"] == m and l["t"] is not None and
                                                              win(ph)[0] - pad[0] <= l["t"] <= win(ph)[1] + pad[1] and pred(l)]
    # --- principals of the permitted writes
    sets = [l for l in lines if l.get("action") == "secret.set" and l["subject"] == "secret/s35ok1"]
    admin_id = next((l["actor"][6:] for l in sets if l["actor"].startswith("token/")), None)
    result("permitted writes are audited with the principal that made them: token/<id> of the admin key over TCP and local on the socket",
           admin_id is not None and any(l.get("action") == "secret.set" and l.get("actor") == "local" for l in lines),
           f"secret.set lines: {[(l['machine'], l['actor'][:12], l['outcome']) for l in lines if l.get('action') == 'secret.set']}")
    ids = {"admin key": admin_id, "infrastructure key": S.get("id_infra")}
    # --- socket-only routes over TCP
    tcp = load_rows("tcp")
    w = win("tcp")
    for m in L.CONTROLLERS:
        rows = [r for r in tcp if r["machine"] == m]
        for cred in ("admin key", "infrastructure key"):
            sel = [r for r in rows if r["credential"] == cred]
            good = [r for r in sel if any(l["machine"] == m and l["action"] == "request.refused" and l["outcome"] == "refused" and actor_is(l["actor"], ids[cred])
                                          and l["subject"] == subject_of(r) for l in by_rid.get(r["request_id"], []))]
            result(f"{m} TCP, socket-only routes with the {cred} (valid): each of the {len(sel)} refusals wrote one request.refused line with the id of that request, "
                   f"the actor token/<id of the {cred}> and the subject METHOD route-template",
                   len(sel) > 0 and len(good) == len(sel), f"{len(good)} of {len(sel)}; e.g. {[(l['actor'][:18], l['subject'], l.get('dropped')) for r in sel[:1] for l in by_rid.get(r['request_id'], [])]}")
        for cred in ("no key", "bad key"):
            sel = [r for r in rows if r["credential"] == cred]
            hit = [r for r in sel if r["request_id"] in by_rid]
            result(f"{m} TCP, socket-only routes with {cred}: none of the {len(sel)} refusals wrote a request.refused line", len(sel) > 0 and not hit, f"{len(hit)} of {len(sel)} have a line")
        valid = [r for r in rows if r["credential"] in ("admin key", "infrastructure key")]
        got = in_window("tcp", m, lambda l: l["action"] == "request.refused")
        result(f"{m} TCP: in the window of the battery the machine wrote exactly {len(valid)} request.refused lines (one per valid-key request, none for the others)",
               len(got) == len(valid), f"{len(got)} lines; actors {dict(collections.Counter(l['actor'][:12] for l in got))}; dropped fields {[l.get('dropped') for l in got if l.get('dropped')]}")
        nbad = len([r for r in rows if r["credential"] == "bad key"])
        af = [l for l in lines if l["machine"] == m and l.get("action") == "auth.failures" and l["t"] is not None and w[0] - 1 <= l["t"] <= w[1] + 180]
        result(f"{m} TCP: the {nbad} requests with a key that is not valid are counted: one auth.failures warning with failures={nbad} (the {len([r for r in rows if r['credential'] == 'no key'])} requests with no key are not in the count)",
               len(af) == 1 and af[0].get("failures") == str(nbad) and af[0]["level"] == "WARN",
               f"{[(l['level'], l.get('source'), l.get('failures'), (l.get('routes') or '')[:140]) for l in af]}")
    # --- the worker's own socket
    wrows = []
    for c in ("admin", "no", "infrastructure", "bad"):
        wrows += load_rows(f"wsock-admin-{c}")
    ww = win("wsock")
    wl = in_window("wsock", "m3", lambda l: l["action"] == "request.refused")
    subjects = {subject_of(r) for r in wrows}
    first = [r for r in wrows if r["credential"] == "admin key"]
    first_ok = [r for r in first if any(l["machine"] == "m3" and l["actor"] == "local" and l["outcome"] == "refused" and l["subject"] == subject_of(r)
                                        for l in by_rid.get(r["request_id"], []))]
    result(f"worker m3 socket: the first round of {len(first)} cluster requests wrote {len(first_ok)} request.refused lines with the id of the request, actor local and the route as subject",
           len(first) > 0 and len(first_ok) == len(first), f"{len(first_ok)} of {len(first)}")
    result(f"worker m3 socket: every request.refused line of the window ({len(wl)}) has actor local, outcome refused and the subject of one of the {len(subjects)} routes asked; all {len(subjects)} routes are written",
           bool(wl) and all(l["actor"] == "local" and l["outcome"] == "refused" and l["subject"] in subjects for l in wl) and {l["subject"] for l in wl} >= subjects,
           f"{len(wl)} lines, {len({l['subject'] for l in wl})} distinct subjects; actors {dict(collections.Counter(l['actor'] for l in wl))}")
    dropped = sum(int(l.get("dropped", 0)) for l in wl)
    result(f"worker m3 socket: the same refusal is written at most once a minute: the {len(wrows)} refused requests (+ 4 CLI refusals) wrote {len(wl)} lines, which together account for "
           f"{len(wl) + dropped} refusals (dropped fields sum {dropped})",
           len(wl) + dropped <= len(wrows) + 4 and len(wl) < len(wrows),
           f"lines {len(wl)}, dropped {dropped}, requests {len(wrows)}; request ids with a line: {len([r for r in wrows if r['request_id'] in by_rid])}")
    bad_ws = [r for r in wrows if r["credential"] == "bad key"]
    result("worker m3 socket: a key that is not valid is not counted (no auth.failures line on m3 in the window) and the worker answers it as it answers no key",
           not in_window("wsock", "m3", lambda l: l["action"] == "auth.failures"), f"{len(bad_ws)} requests with a bad key")
    # --- the worker's TLS port and the peer path: no line
    wt = load_rows("wtls")
    got = in_window("wtls", "m3", lambda l: l["action"] in ("request.refused", "auth.failures"))
    result(f"worker m3 TLS port: the {len(wt)} refusals (admin key, no key, infrastructure key, bad key) wrote no request.refused and no auth.failures line on m3 (none of their ids has a line)",
           len(wt) > 0 and not got and not [r for r in wt if r["request_id"] in by_rid], f"{len(got)} lines in the window; {len([r for r in wt if r['request_id'] in by_rid])} ids with a line")
    pr = load_rows("peer")
    got = [l for m in L.CONTROLLERS for l in in_window("peer", m, lambda l: l["action"] == "request.refused" or (l["action"] == "auth.failures" and "/peer/" in (l.get("routes") or "")), pad=(1, 5))]
    result(f"/peer/v1/admin with a worker certificate: the {len(pr)} refusals on the three controllers wrote no request.refused line and none of their ids has a line",
           len(pr) > 0 and not got and not [r for r in pr if r["request_id"] in by_rid], f"{len(got)} lines in the window; {len([r for r in pr if r['request_id'] in by_rid])} ids with a line")
    # --- nothing else
    result("no audit line of any other action (no backup.taken, machine.removed, certificate.added ...) was written by the probes",
           not [l for l in lines if l.get("action") in ("backup.taken", "restore-authority.issued", "machine.removed", "certificate.added",
                                                          "certificate.removed", "cluster.restored", "machine.joined")],
           f"actions {dict(collections.Counter(l.get('action') for l in lines))}")


def phase_ratelimit():
    """The same refusal is written at most once a minute, and the line after left-out refusals says how many: a valid key on a
    socket-only route over TCP (m4), and the worker's socket asked for a cluster route (m3). Each: a burst of 5, a wait of 62 s, one more."""
    start_phase("ratelimit")
    S = Secrets()
    burst = 5
    t0 = time.time()
    a_rows, b_rows = [], []
    for i in range(burst):
        st, h, b = https("m4", "GET", "/v3/local/status", bearer=S.get("read"))
        a_rows.append({**L.describe(st, h, b), "credential": "read key", "method": "GET", "path": "/v3/local/status"})
    creds = [("no key", None), ("bad key", S.get("bad")), ("admin key", S.get("admin")), ("no key", None), ("bad key", S.get("bad"))]
    for label, key in creds:
        o = unix("m3", [{"method": "GET", "path": "/v3/tokens", "bearer": key}])[0]
        b_rows.append({"status": o.get("status"), "request_id": o.get("request_id"), "code": o.get("code"), "message": o.get("message"), "credential": label,
                       "method": "GET", "path": "/v3/tokens", "size": 0})
    result("rate limit: the five refusals of the worker socket have the same answer with no key, a key that is not valid and the admin key",
           len({(r["status"], r["code"], r["message"]) for r in b_rows}) == 1, f"{[(r['credential'], r['status'], r['code']) for r in b_rows]}")
    log("burst sent; waiting 62 s")
    time.sleep(62)
    st, h, b = https("m4", "GET", "/v3/local/status", bearer=S.get("read"))
    a_last = {**L.describe(st, h, b), "credential": "read key"}
    o = unix("m3", [{"method": "GET", "path": "/v3/tokens", "bearer": S.get("bad")}])[0]
    b_last = {"status": o.get("status"), "request_id": o.get("request_id"), "credential": "bad key"}
    time.sleep(3)
    for m, rows, last, actor_ok, subject in (("m4", a_rows, a_last, lambda a: actor_is(a, S.get("id_read")), "GET /v3/local/status"),
                                              ("m3", b_rows, b_last, lambda a: a == "local", "GET /v3/tokens")):
        lines = [l for l in L.audit_lines(m, t0 - 2) if l.get("action") == "request.refused" and l["subject"] == subject and actor_ok(l["actor"])]
        lines.sort(key=lambda l: l["t"])
        rid0 = [r["request_id"] for r in rows]
        result(f"{m}: {len(rows)} identical refusals within a few seconds and one {62}+ s later wrote exactly 2 request.refused lines (actor {'token/<id of the read key>' if m == 'm4' else 'local'}, subject {subject!r})",
               len(lines) == 2, f"{len(lines)} lines at {[round(l['t'], 1) for l in lines]}; request ids {[l['request_id'] for l in lines]}; answers {summ(rows + [last])}")
        if len(lines) == 2:
            result(f"{m}: the first line is the first refusal of the burst (its request id), the second the refusal after the wait (its request id) and says dropped={len(rows) - 1}, "
                   f"the {len(rows) - 1} refusals left out between the two",
                   lines[0]["request_id"] == rid0[0] and lines[1]["request_id"] == last["request_id"] and lines[1].get("dropped") == str(len(rows) - 1),
                   f"first {lines[0]['request_id']} (burst's {rid0[0]}), dropped {lines[0].get('dropped')}; second {lines[1]['request_id']} (follow-up {last['request_id']}), dropped {lines[1].get('dropped')}; gap {lines[1]['t'] - lines[0]['t']:.1f} s")


def phase_auditctl():
    """Control for the audit statements: a 403 to a valid key on an admin route is audited with that key as the actor, so the
    absence of lines for the gated refusals of the batteries is not a broken audit log."""
    start_phase("auditctl")
    S = Secrets()
    t = time.time()
    st1, h1, b1 = https("m2", "GET", "/v3/tokens", bearer=S.get("infra"))
    st2, h2, b2 = https("m2", "POST", "/v3/tokens", bearer=S.get("read"), body=json.dumps({"scope": "read"}), headers={"Idempotency-Key": f"s35-ac-{int(t)}"})
    time.sleep(2)
    lines = [l for l in L.audit_lines("m2", t - 2) if l.get("action") == "request.refused"]
    result("control: a valid infrastructure key refused on GET /v3/tokens and a valid read key refused on POST /v3/tokens (both 403) write request.refused lines with the key as actor",
           st1 == 403 and st2 == 403 and len(lines) >= 2 and all(l["actor"].startswith("token/") for l in lines),
           f"statuses {st1}, {st2}; lines {[(l['subject'], l['actor'][:12], l['outcome']) for l in lines]}; request ids {h1.get('x-request-id')}, {h2.get('x-request-id')}")


def phase_cleanup():
    start_phase("cleanup")
    S = Secrets()
    adm = S.get("admin")
    for path in ("/v3/apps/s35app", "/v3/jobs/s35job", "/v3/secrets/s35sec", f"/v3/tokens/{S.get('id_tok')}"):
        st, _, _ = https("m2", "DELETE", path, bearer=adm, headers={"Idempotency-Key": f"s35-clean-{path[-12:]}"})
        log("delete", path.split("/")[2], st)


def phase_leave():
    """The worker's own leave on its socket (a machine-local operation), last of all."""
    start_phase("leave")
    S = Secrets()
    out = unix("m3", [{"method": "POST", "path": "/v3/local/leave", "body": "{}"}])
    result("worker m3 socket: POST /v3/local/leave (machine-local) is served 200", out[0].get("status") == 200, f"{out[0].get('status')} {out[0].get('body', '')[:140]!r}")
    ok = wait_until("worker gone", lambda: len(nca_json("m1", "machines")[1]["items"]) == 3, 240, 4)
    rc, js, _ = nca_json("m1", "machines")
    result("the worker left the cluster: 3 machines remain", ok, f"{len(js['items'])} machines")
    time.sleep(3)
    lines = L.audit_lines("m1", float(S.get("t0", time.time() - 3600)) - 5) + L.audit_lines("m2", float(S.get("t0", time.time() - 3600)) - 5) + L.audit_lines("m4", float(S.get("t0", time.time() - 3600)) - 5)
    ml = [l for l in lines if l.get("action") == "machine.left"]
    result("record: the leave is audited as machine.left with the actor local", any(l["actor"] == "local" for l in ml), f"{[(l['machine'], l['actor'], l['subject']) for l in ml]}")


PHASES = {"ctl": phase_ctl, "tools": phase_tools, "socket": phase_socket, "setup": phase_setup, "permitted": phase_permitted, "tcp": phase_tcp,
          "wtls": phase_wtls, "wsock": phase_wsock, "peer": phase_peer, "idle": phase_idle, "audit": phase_audit,
          "ratelimit": phase_ratelimit, "auditctl": phase_auditctl, "cleanup": phase_cleanup, "leave": phase_leave}

if __name__ == "__main__":
    os.makedirs(L.OUT, exist_ok=True)
    for ph in sys.argv[1:]:
        t0 = time.time()
        PHASES[ph]()
        Secrets().put(f"win_{ph}", json.dumps([t0, time.time()]))
    bad = [r for r in L.RESULTS if not r["holds"]]
    print(f"\n{len(L.RESULTS)} statements, {len(L.RESULTS) - len(bad)} hold, {len(bad)} fail")
    for r in bad:
        print("FAILS:", r["statement"], "|", r["detail"][:200])
