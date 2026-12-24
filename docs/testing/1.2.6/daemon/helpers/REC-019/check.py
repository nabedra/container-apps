#!/usr/bin/env python3
"""REC-019 on 1.2.6: a lost ingress process on machine 1 is configured again and serves.

A copy of ../../../../1.2.2-backlog/helpers/REC-019/check.py, with what 1.2.6 changes (docs/testing/1.2.6/READINGS.md,
"Older records"): the proxy is the unit ``nca-ingress@N.service`` behind ``nca-ingress-80.socket``, and its
configuration is ``table.json`` in its state directory. The probes, the calm before each fault, the bound and the
checks are those of the old file.

Watchers over the whole run
  * probes, as before.
  * table sampler: a root process on the host reads m1's table.json through /proc/<pid>/root about every 0.3 s. The
    digest leaves the table's number out, which grows with every send.
Faults on machine 1 (N is the number in /run/nca-ingress.serving)
  a     systemctl restart nca-ingress@N               (the unit is restarted)
  b     systemctl kill -s KILL nca-ingress@N          (killed)
  c     systemctl stop nca-ingress@N and remove its state directory; nothing starts it but the daemon
  d     docker restart <the machine container>        (reboot)
  acutp a, while m1 drops the voters' traffic, as before
  e     the daemon is held (SIGSTOP), the process stopped, table.json removed, the process started, the daemon
        let go: it comes back without a table
  f     as e, and for 8 s from the fault the control socket refuses: the socket is moved aside and an ordinary file
        takes its name, so every connection gets ECONNREFUSED
"Came back empty" is read from the new process's own log: it started and did not say that the last table is in use.
A send of the daemon is the process's log line "table in use".
Bound = machine_reconcile_interval + 30 s, as before.
"""
import asyncio
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "../../../../1.2.2-backlog/helpers/COR-068")))
import lib  # noqa: E402
from lib import live  # noqa: E402

MODE = os.environ.get("REC019_MODE", "product")
PLAN = os.environ.get("REC019_PLAN", "a1 a2 a3 b1 b2 b3 c1 c2 c3 acut1 e1 f1 d1 d2 d3").split()
OUT = os.environ["OUT"]
M = "m1"
CTR = live.container(M)
IPS = {m: live.ip_of(m) for m in ("m1", "m2", "m3")}
DOMAIN = {"a": "a.rec019.test", "b": "b.rec019.test"}
TARGETS = [(m, r) for m in ("m1", "m2") for r in "ab"]
PERIOD = 0.5
TIMEOUT = 5.0
CALM_S = 10.0
STATE = "/var/lib/private/nca-ingress"
TABLE = STATE + "/table.json"
RUN = "/run/nca-ingress"
SERVING = "/run/nca-ingress.serving"
BLOCKED = []

ROWS = []
SAMPLES = []
ACTIVE_RULES = []
STOP = threading.Event()
fails = []
RESULTS = {}
os.makedirs(os.path.join(OUT, "faults"), exist_ok=True)
LOGF = open(os.path.join(OUT, "run.log"), "a")


def log(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, **detail):
    log("CHECK", {"check": name, "ok": bool(ok), **detail})
    if not ok:
        fails.append(name)
    return ok


def mx(script, timeout=60, check_rc=False):
    r = subprocess.run(["docker", "exec", "-i", CTR, "sh"], input=script, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


# ---- probes ----------------------------------------------------------------------------------------------------------

async def fetch(ip, host):
    reader, writer = await asyncio.open_connection(ip, 80)
    try:
        writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nUser-Agent: rec019-probe\r\n\r\n".encode())
        await writer.drain()
        data = await reader.read()
    finally:
        writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if len(status) < 2:
        raise ValueError("no status line: %r" % head[:40])
    return int(status[1]), body.decode("latin-1").strip()


async def one(m, r, tsched):
    t = time.time()
    row = {"t": round(t, 3), "m": m, "r": r}
    try:
        code, body = await asyncio.wait_for(fetch(IPS[m], DOMAIN[r]), TIMEOUT)
        row["code"] = code
        row["body"] = body[:60]
    except asyncio.TimeoutError:
        row["err"] = "timeout"
    except Exception as e:  # refused, reset, no route ...
        row["err"] = (type(e).__name__ + ": " + str(e))[:80]
    row["ms"] = round((time.time() - t) * 1000)
    ROWS.append(row)


async def probe_main(t0):
    tasks = set()

    async def loop(m, r, offset):
        k = 0
        while not STOP.is_set():
            ts = t0 + offset + k * PERIOD
            d = ts - time.time()
            if d > 0:
                await asyncio.sleep(d)
            t = asyncio.create_task(one(m, r, ts))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            k += 1

    await asyncio.gather(*(loop(m, r, 0.125 * i) for i, (m, r) in enumerate(TARGETS)))
    while tasks:
        await asyncio.sleep(0.2)


def ok_row(row):
    return 200 <= row.get("code", 0) < 300 and row.get("body", "").startswith("route-%s " % row["r"])


def end_of(row):
    return row["t"] + row["ms"] / 1000.0


# ---- the table of the ingress, read from the host ------------------------------------------------------------------------

def canon(table):
    """What the ingress was told, without the number of the send and without the order of the pods."""
    routes = sorted((r["domain"], r["path"], bool(r["https"]), r["app"], sorted(r.get("pods", []))) for r in table["routes"])
    return {"routes": routes, "domains": table.get("domains", {})}


def digest(table):
    import hashlib
    return hashlib.md5(json.dumps(canon(table), sort_keys=True).encode()).hexdigest()[:12]


def read_table():
    """(status, bytes, table or None): "200" read, "absent" no file, "000" the machine is down."""
    pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", CTR], capture_output=True, text=True).stdout.strip()
    if pid in ("", "0"):
        return "000", 0, None
    r = subprocess.run(["sudo", "-n", "cat", f"/proc/{pid}/root{TABLE}"], capture_output=True)
    if r.returncode != 0:
        return "absent", 0, None
    try:
        return "200", len(r.stdout), json.loads(r.stdout)
    except ValueError:
        return "torn", len(r.stdout), None


def sampler_main():
    while not STOP.is_set():
        t = time.time()
        code, size, table = read_table()
        SAMPLES.append((t, code, size, digest(table) if table else "-"))
        time.sleep(0.3)


# ---- state of the proxy containers, the daemon, the pods ---------------------------------------------------------------------

def snap():
    """The ingress process, its table and the daemon of m1, as one dict."""
    script = (
        f'n=$(cat {SERVING} 2>/dev/null); echo "serving ${{n:-none}}"\n'
        'echo "process $(systemctl show nca-ingress@$n -p ActiveState -p MainPID -p NRestarts 2>/dev/null | tr \'\\n\' \' \')"\n'
        'echo "processes $(systemctl list-units --no-legend --plain \'nca-ingress@*\' 2>/dev/null | awk \'{print $1\":\"$3}\' | tr \'\\n\' \' \')"\n'
        'echo "caddy_containers $(docker ps -a --format \'{{.Names}}\' | grep -c caddy)"\n'
        f'echo "table $(stat -c "%s %Y" {TABLE} 2>/dev/null || echo absent)"\n'
        'echo "daemon $(systemctl show nca -p MainPID --value) $(systemctl show nca -p ActiveEnterTimestamp --value --timestamp=us+utc)"\n'
        'echo "iptables_rules $(iptables -S 2>/dev/null | grep -c -- "-j \\(DROP\\|REJECT\\)")"\n')
    rc, out, err = mx(script, 30)
    d = {}
    for ln in out.splitlines():
        p = ln.split(None, 1)
        if len(p) == 2:
            d[p[0]] = p[1]
        elif p:
            d[p[0]] = ""
    return d


def parse_systemd_ts(text):
    # "Tue 2026-12-15 20:55:10.123456 UTC"
    m = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)", text or "")
    if not m:
        return None
    s = m.group(1)
    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in s else "%Y-%m-%d %H:%M:%S"
    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp()


def pods_now():
    c = lib.cluster("m2")
    out = {}
    for app in ("ra", "rb"):
        out[app] = {str(p.slot): {"machine": "m" + p.machine_id[-1], "state": str(p.state), "ready": p.ready, "address": list(p.addresses)[0] if p.addresses else None}
                    for p in c.apps.pods(app)}
    return out


def machines_active():
    items = live.cli("m2", "machines")["items"]
    return all(m["state"] == "active" for m in items) and len(items) == 3


def recent_ok(window_s, min_rows):
    """Per target: the probes sent in [now-window_s-T, now-T] (T = the probe timeout plus 0.5 s, so every one of them has
    completed); True when each target has min_rows of them, all answered, and no probe sent since has failed."""
    now = time.time()
    lag = TIMEOUT + 0.5
    res = {}
    good = True
    for tgt in TARGETS:
        rows = [x for x in ROWS if (x["m"], x["r"]) == tgt and now - window_s - lag <= x["t"] <= now - lag]
        newer = [x for x in ROWS if (x["m"], x["r"]) == tgt and x["t"] > now - lag]
        res["%s/%s" % tgt] = (len(rows), sum(1 for x in rows if ok_row(x)), sum(1 for x in newer if not ok_row(x)))
        good = good and len(rows) >= min_rows and res["%s/%s" % tgt][1] == len(rows) and res["%s/%s" % tgt][2] == 0
    return good, res


def wait_calm(label, max_wait=180):
    t0 = time.time()
    while time.time() - t0 < max_wait:
        good, res = recent_ok(CALM_S, int(CALM_S / PERIOD) - 3)
        try:
            act = machines_active()
        except Exception:
            act = False
        s = SAMPLES[-3:]
        cfg_ok = len(s) == 3 and all(x[1] == "200" and x[3] == H0["md5"] for x in s) if H0 else True
        if good and act and cfg_ok:
            return True, round(time.time() - t0, 1), res
        time.sleep(1)
    return False, round(time.time() - t0, 1), res


# ---- one fault ------------------------------------------------------------------------------------------------------------

def ingress_log(since):
    """The ingress processes' own log lines after ``since``."""
    rc, out, err = mx(f"journalctl -u 'nca-ingress@*' -o json --since @{int(since) - 1} --no-pager\n", 60)
    rows = []
    for ln in out.splitlines():
        try:
            j = json.loads(ln)
            ts = int(j["__REALTIME_TIMESTAMP"]) / 1e6
        except (ValueError, KeyError):
            continue
        msg = j.get("MESSAGE")
        if ts >= since and isinstance(msg, str):
            rows.append({"ts": round(ts, 3), "unit": j.get("_SYSTEMD_UNIT"), "msg": re.sub(r"\x1b\[[0-9;]*m", "", msg)[:220]})
    return rows


def daemon_journal(since, until):
    rc, out, err = mx(f"journalctl -u nca --since @{int(since) - 1} --until @{int(until) + 1} --no-pager -o short-iso 2>&1 | grep -iE 'ingress|proxy|daemon started|starting|stopping' | cut -c1-260 | head -40\n", 60)
    return out.splitlines()


def sh_fault(script, timeout=60):
    t = time.time()
    rc, out, err = mx(script, timeout)
    return {"t_issue": t, "t_return": time.time(), "rc": rc, "out": (out + err).strip()[:300]}


def apply_cut(voters_only=False):
    rules = []
    for ip in (IPS["m2"], IPS["m3"]):
        if voters_only:
            for proto in ("tcp", "udp"):
                rules += [f"INPUT -s {ip} -p {proto} -m multiport --ports 7400 -j DROP", f"OUTPUT -d {ip} -p {proto} -m multiport --ports 7400 -j DROP"]
        else:
            rules += [f"INPUT -s {ip} -j DROP", f"OUTPUT -d {ip} -j DROP"]
    rc, out, err = mx("".join(f"iptables -I {r}\n" for r in rules), 30)
    return rules, rc, (out + err).strip()


def remove_rules(rules):
    rc, out, err = mx("".join(f"iptables -D {r}\n" for r in rules), 30)
    return rc, (out + err).strip()


def prove_cut(pod_addresses=()):
    script = ""
    for m in ("m2", "m3"):
        script += f'echo "curl {m} $(curl -sk -m 2 -o /dev/null -w "%{{http_code}}" https://{IPS[m]}:7400/ ; echo " rc=$?")"\n'
    for a in pod_addresses:
        script += f'echo "pod {a} $(curl -s -m 2 -o /dev/null -w "%{{http_code}}" http://{a}:8080/ ; echo " rc=$?")"\n'
    script += 'echo "status $(nca --json status 2>&1 | head -c 600)"\n'
    rc, out, err = mx(script, 60)
    return out.strip()


def put_back(n):
    """Gives the control socket of process `n` its name again. The daemon ends a process that does not answer, and
    the one systemd starts in its place makes a socket of its own: that one stays."""
    return f"if [ -S {RUN}/{n}.sock ]; then rm -f {RUN}/{n}.hold; else mv -f {RUN}/{n}.hold {RUN}/{n}.sock; fi"


def run_fault(name):
    kind = re.sub(r"\d+$", "", name)
    res = {"name": name, "kind": kind, "uptime_before": " ".join(lib.loadavg())}
    calm, waited, per = wait_calm(name, 60 if MODE == "mutant" else 180)
    if not calm and MODE == "mutant":
        # The variant never posts again after a lost container; the daemon is restarted so the next fault starts from a serving proxy.
        rc, out, err = mx("systemctl restart nca\n", 60)
        log("REPAIR", {"before_fault": name, "waited_s": waited, "systemctl_restart_nca_rc": rc, "last_probes": per})
        calm, waited2, per = wait_calm(name, 180)
        waited = round(waited + waited2, 1)
    res["calm"] = {"ok": calm, "waited_s": waited, "last_probes": per}
    check(f"{name}: both routes answered through both machines in every probe of the last {int(CALM_S)} s (before the fault)", calm, waited_s=waited, rows_and_answered=per)
    if not calm:
        RESULTS[name] = res
        return
    res["before"] = snap()
    res["pods_before"] = pods_now()
    pre_samples = [s for s in SAMPLES if s[0] > time.time() - 4]
    res["admin_before"] = sorted({(s[1], s[2], s[3]) for s in pre_samples})
    tail = 10.0
    rules = None
    t_cut = None
    if kind in ("acut", "acutp"):
        rules, rc, o = apply_cut(voters_only=(kind == "acutp"))
        ACTIVE_RULES.extend(rules)
        t_cut = time.time()
        res["cut_rules"] = rules
        time.sleep(5)
        remote_pods = sorted({v["address"] for app in res["pods_before"].values() for v in app.values() if v["machine"] != M and v.get("address")})
        res["cut_proof_before"] = prove_cut(remote_pods)
        log("CUT", {"rules": rules, "rc": rc, "proof": res["cut_proof_before"]})
        tail = 5.0
    # --- the fault
    n = mx(f"cat {SERVING}\n", 15)[1].strip()
    unit = f"nca-ingress@{n}.service"
    res["unit"] = unit
    hold = "kill -STOP $(systemctl show nca -p MainPID --value)"
    empty = f"systemctl stop {unit} && rm -f {TABLE} && systemctl start {unit}"
    let_go = "kill -CONT $(systemctl show nca -p MainPID --value)"
    if kind in ("a", "acut", "acutp"):
        f = sh_fault(f"systemctl restart {unit}\n")
    elif kind == "b":
        f = sh_fault(f"systemctl kill -s KILL {unit}\n")
    elif kind == "c":
        f = sh_fault(f"systemctl stop {unit} && rm -rf {STATE}\n")
    elif kind == "e":
        f = sh_fault(f"{hold}; {empty}; rc=$?; {let_go}; exit $rc\n")
    elif kind == "f":
        BLOCKED.append(n)
        aside = f"mv {RUN}/{n}.sock {RUN}/{n}.hold && : > {RUN}/{n}.sock"
        f = sh_fault(f"{hold}; {empty} && {aside}; rc=$?; {let_go}; exit $rc\n")
        time.sleep(max(0, f["t_issue"] + 8 - time.time()))
        res["unblock"] = sh_fault(put_back(n) + "\n")
        BLOCKED.remove(n)
        res["blocked_s"] = round(res["unblock"]["t_issue"] - f["t_issue"], 2)
    elif kind == "n":  # no fault: the watchers and the analysis on a quiet minute
        f = sh_fault("true\n")
    elif kind == "d":
        t = time.time()
        r = subprocess.run(["docker", "restart", CTR], capture_output=True, text=True, timeout=180)
        f = {"t_issue": t, "t_return": time.time(), "rc": r.returncode, "out": (r.stdout + r.stderr).strip()[:200]}
    else:
        raise SystemExit("unknown fault " + name)
    t_issue = f["t_issue"]
    res["fault"] = f
    t_ref = t_issue
    if kind == "d":
        # Nothing is run inside the machine until the window is over (a process started there during the boot lands in the
        # root cgroup). The daemon is seen from the host: the first answer of its admin port. The exact moment it runs
        # (ActiveEnterTimestamp of the unit) is read after the window and becomes the reference.
        tail = 20.0
        deadline = time.time() + 180
        t_seen = None
        while time.time() < deadline:
            r = subprocess.run(["curl", "-sk", "-m", "1", "-o", "/dev/null", "-w", "%{http_code}", f"https://{IPS[M]}:7400/"], capture_output=True, text=True)
            if r.stdout.strip() not in ("", "000"):
                t_seen = time.time()
                break
            time.sleep(0.2)
        if t_seen is None:
            check(f"{name}: the daemon of m1 runs again", False)
            RESULTS[name] = res
            return
        res["daemon_answers_at"] = t_seen
        t_ref = t_seen
        log("DAEMON", {"fault": name, "admin_port_answers_after_s": round(t_seen - t_issue, 2)})
    t_end = t_ref + BOUND + tail
    while time.time() < t_end + 0.5:
        time.sleep(0.5)
    if rules:
        res["cut_proof_after"] = prove_cut(remote_pods)
        rc, o = remove_rules(rules)
        for r_ in rules:
            ACTIVE_RULES.remove(r_)
        res["cut_removed"] = {"rc": rc, "out": o, "held_s": round(time.time() - t_cut, 1)}
        log("CUT_END", res["cut_removed"])
    time.sleep(TIMEOUT + 1.0)  # probes in flight
    if kind == "d":
        r = subprocess.run(["docker", "exec", CTR, "systemctl", "show", "nca", "-p", "ActiveState", "-p", "ActiveEnterTimestamp", "--timestamp=us+utc"],
                           capture_output=True, text=True, timeout=30)
        t_daemon = parse_systemd_ts(r.stdout.split("ActiveEnterTimestamp=")[-1])
        res["daemon_active_enter"] = t_daemon
        res["daemon_unit"] = r.stdout.strip()
        if t_daemon:
            res["daemon_active_before_answer_s"] = round(res["daemon_answers_at"] - t_daemon, 2)
            t_ref = t_daemon
            log("DAEMON", {"fault": name, "unit_active_after_fault_s": round(t_daemon - t_issue, 2), "answers_after_unit_s": res["daemon_active_before_answer_s"]})
    res["after"] = snap()
    # --- the probes
    sel = [x for x in ROWS if t_issue - 0.0 <= x["t"] <= t_end]
    recov = {}
    for r in "ab":
        seq = sorted([x for x in sel if x["m"] == "m1" and x["r"] == r], key=lambda x: x["t"])
        bad = [x for x in seq if not ok_row(x)]
        if not bad:
            recov[r] = {"failed_probes": 0, "first_failure_s": None, "recovered_after_s": 0.0, "total_from_fault_s": 0.0, "probes": len(seq)}
            continue
        last_bad = bad[-1]
        after_ok = [x for x in seq if x["t"] > last_bad["t"] and ok_row(x)]
        rec = {"failed_probes": len(bad), "first_failure_s": round(bad[0]["t"] - t_ref, 2), "probes": len(seq),
               "failure_kinds": sorted({(x.get("err") or str(x.get("code")) + ":" + x.get("body", "")[:20]) for x in bad})}
        if after_ok:
            t_rec = end_of(after_ok[0])
            rec["recovered_after_s"] = round(t_rec - t_ref, 2)
            rec["total_from_fault_s"] = round(t_rec - t_issue, 2)
        else:
            rec["recovered_after_s"] = None
            rec["total_from_fault_s"] = None
        recov[r] = rec
    res["m1_routes"] = recov
    for r in "ab":
        rr = recov[r]
        check(f"{name}: route {r} answers through m1 again within {BOUND:.0f} s of {'the daemon running again' if kind == 'd' else 'the fault'} and stays answered to the end of the window",
              rr["recovered_after_s"] is not None and rr["recovered_after_s"] <= BOUND, bound_s=BOUND, **rr)
    slots_after = {}
    for r in "ab":
        lastrows = [x for x in sel if x["m"] == "m1" and x["r"] == r and x["t"] >= t_end - tail - 5 and ok_row(x)]
        c = {}
        for x in lastrows:
            c[x["body"]] = c.get(x["body"], 0) + 1
        slots_after[r] = c
    res["m1_backends_last_window"] = slots_after
    m2rows = [x for x in sel if x["m"] == "m2"]
    m2bad = [x for x in m2rows if not ok_row(x)]
    res["m2_window"] = {"probes": len(m2rows), "failed": [{k: x.get(k) for k in ("t", "r", "code", "body", "err", "ms")} for x in m2bad]}
    check(f"{name}: every probe through m2 answered during the window", not m2bad, probes=len(m2rows), failed=len(m2bad))
    # --- the admin endpoint
    ss = [s for s in SAMPLES if t_issue - 0.5 <= s[0] <= t_end]
    states = {}
    for s in ss:
        k = "%s/%d/%s" % (s[1], s[2], "full" if s[3] == H0["md5"] else s[3])
        states[k] = states.get(k, 0) + 1
    res["admin_states"] = states
    bad = [s for s in ss if not (s[1] == "200" and s[3] == H0["md5"])]
    if bad:
        later = [s for s in ss if s[0] > bad[-1][0] and s[1] == "200" and s[3] == H0["md5"]]
        t_cfg = later[0][0] if later else None
        res["admin_back_after_s"] = None if t_cfg is None else round(t_cfg - t_ref, 2)
        res["admin_first_deviation_s"] = round(bad[0][0] - t_ref, 2)
    else:
        res["admin_back_after_s"] = 0.0
        res["admin_first_deviation_s"] = None
    lines_ = ingress_log(t_issue - 0.5)
    started = [x for x in lines_ if "nca ingress started" in x["msg"]]
    restored = [x for x in lines_ if "the last table is in use" in x["msg"]]
    empty_seen = bool(started) and not [x for x in restored if x["ts"] <= started[0]["ts"]]
    res["samples_without_a_table"] = sum(1 for s in ss if s[1] == "absent")
    unreachable_seen = any(s[1] != "200" for s in ss)
    res["admin_empty_seen"] = empty_seen
    res["admin_unreachable_seen"] = unreachable_seen
    code, size, full = read_table()
    same = full is not None and canon(full) == canon(BASE)
    hosts = sorted({r["domain"] for r in (full or {}).get("routes", [])})
    res["full_config_after"] = {"equals_reference": same, "route_hosts": hosts, "routes": len((full or {}).get("routes", [])),
                                "number": (full or {}).get("number")}
    check(f"{name}: the ingress holds the full route table within {BOUND:.0f} s and from then on to the end of the window",
          res["admin_back_after_s"] is not None and res["admin_back_after_s"] <= BOUND and same, bound_s=BOUND, back_after_s=res["admin_back_after_s"],
          equals_reference_at_end=same, route_hosts=hosts, states=states)
    if kind in ("e", "f"):
        check(f"{name}: the container did come back empty (the new process started without a table)", empty_seen, states=states)
    # --- the proxy's own log and the daemon's
    res["ingress_log"] = lines_[:60]
    posts = [x for x in lines_ if "table in use" in x["msg"] and "last table" not in x["msg"] and x["ts"] >= t_issue]
    res["posts_after_fault"] = [round(x["ts"] - t_ref, 2) for x in posts][:8]
    res["posts_count"] = len(posts)
    res["daemon_journal"] = daemon_journal(t_issue, t_end)
    res["uptime_after"] = " ".join(lib.loadavg())
    res["t_issue"], res["t_ref"], res["t_end"] = t_issue, t_ref, t_end
    with open(os.path.join(OUT, "faults", name + ".json"), "w") as fh:
        json.dump(res, fh, indent=1, sort_keys=True, default=str)
    RESULTS[name] = res
    log("FAULT", {k: res.get(k) for k in ("name", "m1_routes", "admin_back_after_s", "admin_empty_seen", "posts_count", "posts_after_fault", "before", "after")})


def main():
    global BOUND, H0, BASE
    cfg = lib.read_config(M)["machine_reconcile_interval"]
    interval = cfg["secs"] + cfg["nanos"] / 1e9
    BOUND = interval + 30
    H0 = None
    BASE = None
    log("START", {"mode": MODE, "plan": PLAN, "interval_s": interval, "bound_s": BOUND, "probe_period_s": PERIOD, "probe_timeout_s": TIMEOUT,
                  "uptime": " ".join(lib.loadavg()), "binary_sha256": subprocess.run(["docker", "exec", CTR, "sha256sum", "/usr/local/bin/nca"], capture_output=True, text=True).stdout.split()[0]})
    t0 = time.time() + 1
    pt = threading.Thread(target=lambda: asyncio.run(probe_main(t0)), daemon=True)
    pt.start()
    st = threading.Thread(target=sampler_main, daemon=True)
    st.start()
    time.sleep(12)
    H0 = {"md5": None}
    last = [s for s in SAMPLES if s[1] == "200"][-5:]
    md5s = {s[3] for s in last}
    H0["md5"] = last[-1][3] if last else None
    code, size, BASE = read_table()
    with open(os.path.join(OUT, "reference-config.json"), "w") as fh:
        json.dump(BASE, fh, indent=1, sort_keys=True)
    hosts = sorted({r["domain"] for r in (BASE or {}).get("routes", [])})
    check("reference: the ingress holds a table with both routes before the first fault", bool(last) and len(md5s) == 1 and hosts == sorted(DOMAIN.values()),
          md5=H0["md5"], bytes=size, samples_used=len(last), route_hosts=hosts, caddy_containers=snap().get("caddy_containers"))
    ps = {}
    for name in PLAN:
        try:
            run_fault(name)
        except Exception as e:  # keep the run going; the fault counts as failed
            import traceback
            log("ERROR", {"fault": name, "error": traceback.format_exc()[-800:]})
            fails.append(f"{name}: the fault ran to its end")
    STOP.set()
    time.sleep(TIMEOUT + 2)
    # --- the whole run, machine 2
    m2rows = [x for x in ROWS if x["m"] == "m2" and x["t"] >= t0 + 12]
    m2bad = [x for x in m2rows if not ok_row(x)]
    check("through machine 2: every probe of the whole run answered (100 % 2xx with the right body)", not m2bad, probes=len(m2rows), failed=len(m2bad),
          failures=[{k: x.get(k) for k in ("t", "r", "code", "body", "err", "ms")} for x in m2bad][:40])
    m1rows = [x for x in ROWS if x["m"] == "m1" and x["t"] >= t0 + 12]
    log("TOTALS", {"probes": len(ROWS), "m1": len(m1rows), "m1_answered": sum(1 for x in m1rows if ok_row(x)), "m2": len(m2rows), "m2_answered": len(m2rows) - len(m2bad),
                   "samples": len(SAMPLES), "uptime_end": " ".join(lib.loadavg())})
    with gzip.open(os.path.join(OUT, "requests.jsonl.gz"), "wt") as fh:
        for x in sorted(ROWS, key=lambda x: x["t"]):
            fh.write(json.dumps(x, sort_keys=True) + "\n")
    with gzip.open(os.path.join(OUT, "table-samples.txt.gz"), "wt") as fh:
        for s in SAMPLES:
            fh.write("%.3f %s %d %s\n" % s)
    summary = {n: {"m1_routes": r.get("m1_routes"), "admin_back_after_s": r.get("admin_back_after_s"), "posts_count": r.get("posts_count")} for n, r in RESULTS.items()}
    with open(os.path.join(OUT, "summary.json"), "w") as fh:
        json.dump({"bound_s": BOUND, "mode": MODE, "failed_checks": fails, "faults": summary}, fh, indent=1, sort_keys=True)
    log("END", {"failed_checks": len(fails), "names": fails})
    sys.exit(1 if fails else 0)


try:
    main()
finally:
    STOP.set()
    # a socket left aside and rules left by an interrupted fault
    for n_ in list(BLOCKED):
        subprocess.run(["docker", "exec", CTR, "sh", "-c", put_back(n_)], capture_output=True)
    for r_ in list(ACTIVE_RULES):
        subprocess.run(["docker", "exec", CTR, "sh", "-c", "iptables -D " + r_], capture_output=True)
