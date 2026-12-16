#!/usr/bin/env python3
"""REC-019 on a live cluster of three machines: a lost ingress proxy on machine 1 is reconfigured and serves again.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX, OUT set; REC019_MODE=product|mutant;
REC019_PLAN = the faults, in order). Needs ../COR-068/lib.py and the cluster of up.sh + setup.py.

Watchers over the whole run
  * probes: every 0.5 s per route (a, b) and per ingress machine (m1, m2), from the host (outside the machines), a GET of
    ``/`` on port 80 with the route's Host header, one fixed timeout of 5 s. A probe counts as answered when the status is
    2xx and the body starts with ``route-<letter> `` (the backend of that route). Every probe is kept in requests.jsonl.
  * admin sampler (REC019_SAMPLER=nsenter, the default: a host process in m1's network namespace, so nothing runs in the
    machine's cgroup; =exec: a loop started with docker exec inside m1, which is what the first run used and which, started
    right after a reboot of the machine container, lands in the root cgroup before systemd has moved itself and then keeps the
    inner Docker from creating containers). Every 0.4 s, ``curl http://127.0.0.1:2019/config/`` (the proxy's own admin endpoint): status
    code, size and md5 of the body. The full configuration seen before the first fault is the reference.
Faults on machine 1 (the proxy container is ``nca-caddy``, Caddy; ``nca-caddy-dns`` is its resolver and is not touched):
  a   docker restart nca-caddy                      b   docker kill nca-caddy
  c   docker rm -f nca-caddy                        d   docker restart <the machine container>  (reboot)
  acut  a, while m1 drops every packet to and from m2 and m3 (iptables in m1's own network namespace; the host's probe
        path is untouched). The pods on m2 and m3 are cut off too.
  acutp a, while m1 drops only the voters' traffic (TCP and UDP port 7400 to and from m2 and m3: Raft, the admin and peer API,
        SWIM); the overlay (UDP 51820) and the host's probe path stay open, so the pods on m2 and m3 stay reachable
  e   the autosaved configuration file is deleted, then docker restart nca-caddy: the container comes back empty
  f   as e, with the admin port refusing connections for 8 s (the daemon's posts fail)
Each fault starts only after both routes answered through both machines in every probe of the last 10 s.
Bound = machine_reconcile_interval (read from /etc/nca/config.json) + 30 s, counted from the moment the fault command is
issued; for d from the moment the unit ``nca`` is active again (ActiveEnterTimestamp), and the total from the fault is
reported too.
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
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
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
AUTOSAVE = "/var/lib/nca/caddy/config/caddy/autosave.json"
ADMIN_RULE = "INPUT -i lo -p tcp --dport 2019 -j REJECT --reject-with tcp-reset"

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


# ---- the admin endpoint of the proxy, read inside m1 ---------------------------------------------------------------------

SAMPLER_SH = (r"""while :; do t=$(date +%s.%N); code=$(curl -s -m 1 -o /tmp/rec019.cfg -w '%{http_code}' http://127.0.0.1:2019/config/ 2>/dev/null); """
              r"""echo "$t $code $(cat /tmp/rec019.cfg 2>/dev/null | wc -c) $(cat /tmp/rec019.cfg 2>/dev/null | md5sum | cut -c1-12)"; rm -f /tmp/rec019.cfg; sleep 0.4; done""")


def sampler_nsenter():
    while not STOP.is_set():
        t = time.time()
        pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", CTR], capture_output=True, text=True).stdout.strip()
        if pid in ("", "0"):
            SAMPLES.append((t, "000", 0, "down"))
        else:
            r = subprocess.run(["sudo", "-n", "nsenter", "-t", pid, "-n", "curl", "-s", "-m", "1", "-w", "\n__%{http_code}", "http://127.0.0.1:2019/config/"],
                               capture_output=True)
            out = r.stdout
            i = out.rfind(b"\n__")
            body, code = (out[:i], out[i + 3:].decode()) if i >= 0 else (b"", "000")
            import hashlib
            SAMPLES.append((t, code, len(body), hashlib.md5(body).hexdigest()[:12]))
        time.sleep(0.3)


def sampler_main():
    if os.environ.get("REC019_SAMPLER", "nsenter") == "nsenter":
        return sampler_nsenter()
    while not STOP.is_set():
        p = subprocess.Popen(["docker", "exec", "-i", CTR, "sh", "-c", SAMPLER_SH], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for line in p.stdout:
            parts = line.split()
            if len(parts) == 4:
                SAMPLES.append((float(parts[0]), parts[1], int(parts[2]), parts[3]))
            if STOP.is_set():
                break
        p.terminate()
        time.sleep(0.2)


# ---- state of the proxy containers, the daemon, the pods ---------------------------------------------------------------------

def snap():
    """Containers of the proxy, the autosave file and the daemon of m1, as one dict."""
    script = (
        'for n in nca-caddy nca-caddy-dns; do docker inspect $n --format "$n {{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.HostConfig.RestartPolicy.Name}}" 2>/dev/null || echo "$n absent"; done\n'
        f'echo "autosave $(stat -c "%s %Y" {AUTOSAVE} 2>/dev/null || echo absent) $(md5sum <{AUTOSAVE} 2>/dev/null | cut -c1-12)"\n'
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

def caddy_log(since):
    """The proxy's own log lines after ``since`` that are not the sampler's GETs, as short dicts."""
    r = subprocess.run(["docker", "exec", CTR, "docker", "logs", "--since", str(int(since) - 1), "nca-caddy"], capture_output=True, text=True, timeout=60)
    out = []
    for ln in (r.stdout + r.stderr).splitlines():
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if j.get("ts", 0) < since:
            continue
        if j.get("msg") == "received request" and j.get("method") != "POST":
            continue
        out.append({"ts": round(j["ts"], 3), "level": j.get("level"), "logger": j.get("logger"), "msg": j.get("msg"),
                    "method": j.get("method"), "uri": j.get("uri"), "error": str(j.get("error", ""))[:120] or None})
    return out


def daemon_journal(since, until):
    rc, out, err = mx(f"journalctl -u nca --since @{int(since) - 1} --until @{int(until) + 1} --no-pager -o short-iso 2>&1 | grep -iE 'proxy|caddy|resolver|daemon started|starting|stopping' | cut -c1-260 | head -40\n", 60)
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
    if kind in ("a", "acut", "acutp"):
        f = sh_fault("docker restart nca-caddy\n")
    elif kind == "b":
        f = sh_fault("docker kill nca-caddy\n")
    elif kind == "c":
        f = sh_fault("docker rm -f nca-caddy\n")
    elif kind == "e":
        f = sh_fault(f"rm -f {AUTOSAVE}; docker restart nca-caddy\n")
    elif kind == "f":
        ACTIVE_RULES.append(ADMIN_RULE)
        f = sh_fault(f"iptables -I {ADMIN_RULE}; rm -f {AUTOSAVE}; docker restart nca-caddy\n")
        time.sleep(max(0, f["t_issue"] + 8 - time.time()))
        res["unblock"] = sh_fault(f"iptables -D {ADMIN_RULE}\n")
        ACTIVE_RULES.remove(ADMIN_RULE)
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
    empty_seen = any(s[1] == "200" and s[2] <= 8 for s in ss)
    unreachable_seen = any(s[1] != "200" for s in ss)
    res["admin_empty_seen"] = empty_seen
    res["admin_unreachable_seen"] = unreachable_seen
    full = None
    try:
        rc, out, err = mx("curl -s -m 5 http://127.0.0.1:2019/config/\n", 20)
        full = json.loads(out)
    except Exception as e:
        res["full_config_error"] = str(e)[:100]
    same = full == BASE
    srv = (full or {}).get("apps", {}).get("http", {}).get("servers", {}) if full else {}
    hosts = sorted({h for s in srv.values() for rt in s.get("routes", []) for mm in rt.get("match", []) for h in mm.get("host", [])})
    res["full_config_after"] = {"equals_reference": same, "servers": sorted(srv), "route_hosts": hosts,
                                "routes_per_server": {k: len(v.get("routes", [])) for k, v in srv.items()}}
    check(f"{name}: the proxy's admin endpoint shows the full route configuration within {BOUND:.0f} s and from then on to the end of the window",
          res["admin_back_after_s"] is not None and res["admin_back_after_s"] <= BOUND and same, bound_s=BOUND, back_after_s=res["admin_back_after_s"],
          equals_reference_at_end=same, route_hosts=hosts, states=states)
    if kind in ("e", "f"):
        check(f"{name}: the container did come back empty (admin endpoint listed the configuration as null at least once)", empty_seen, states=states)
    # --- the proxy's own log and the daemon's
    res["caddy_log"] = caddy_log(t_issue - 0.5)[:60]
    posts = [x for x in res["caddy_log"] if x["method"] == "POST" and x["ts"] >= t_issue]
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
    ok = bool(last) and len(md5s) == 1 and last[-1][2] > 1000
    H0["md5"] = last[-1][3] if last else None
    rc, out, err = mx("curl -s -m 5 http://127.0.0.1:2019/config/\n", 20)
    BASE = json.loads(out)
    with open(os.path.join(OUT, "reference-config.json"), "w") as fh:
        json.dump(BASE, fh, indent=1, sort_keys=True)
    srv = BASE["apps"]["http"]["servers"]
    check("reference: the proxy's admin endpoint lists the route configuration (servers, routes, both route hosts) before the first fault", ok and bool(srv),
          md5=H0["md5"], bytes=last[-1][2] if last else None, samples_used=len(last), servers=sorted(srv), routes_per_server={k: len(v["routes"]) for k, v in srv.items()},
          hosts=sorted({h for s in srv.values() for rt in s["routes"] for mm in rt.get("match", []) for h in mm.get("host", [])}))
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
    mx("pkill -f '[r]ec019.cfg'; true\n", 15)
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
    with gzip.open(os.path.join(OUT, "admin-samples.txt.gz"), "wt") as fh:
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
    # rules left by an interrupted fault
    for r_ in list(ACTIVE_RULES):
        subprocess.run(["docker", "exec", CTR, "sh", "-c", "iptables -D " + r_], capture_output=True)
