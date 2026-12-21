#!/usr/bin/env python3
"""REC-008: a machine removed with `machines.remove(id, force=True)` cleans up and stops when it returns.

    python3 run.py OUTDIR --runs r1,r2,r3,r4,r5 [--debug-log]

Run on the WSL host after `live prepare && live enroll` (controllers m1, m2 and m4, worker m3). Standard library plus the SDK of
this clone (PYTHONPATH=sdk/python/src).

Expectations, fixed before the first run
  bound   = machine_reconcile_interval 5 s (daemon/src/lib.rs:406) + 30 s (view_poll_timeout, lib.rs:402) + stop_grace 30 s
            (lib.rs:417) = 65 s, counted from the first `gone` answer, which is the daemon's own journal line
            "this machine was removed from the cluster: removing all nca containers" (daemon/src/machine/view.rs:1712,
            written when a view poll is answered `gone`, view.rs:1890). The value is read from /etc/nca/config.json of M and
            must give 65.
  zero    = no container with label nca.alloc or nca.op in `docker ps` and in `docker ps -a`, both with exit code 0, in one
            sample (a sample is taken every second inside M), and in every sample after it until the end of the window.
  docker  = every `docker ps` and `docker ps -a` of the sampler exits 0 from the first one that answered; one that fails voids
            the run.
  closed  = no TCP listener on port 7400 in the sampler from the first sample with none until the end; a TCP connect to M:7400
            from the host, from another machine and from M itself is refused.
  later   = after a further start of the daemon and after a further start of the machine container, watched 185 s each: no
            nca container in any sample, no `create` or `start` event of one, no listener on 7400.
  plain   = the container without nca labels keeps its id and is running at the end, with no kill, stop or destroy event after
            the boot.

Runs (machine, how it comes back, cut at boot, later starts)
  r1  worker m3, machine container stopped and started (the record's)           later starts
  r2  worker m3, daemon stopped, machine removed, containers still running, daemon started
  r3  worker m3, machine container started with a voter cut at boot (cached view starts the pods), cut lifted after 40 s
  r4  controller m2 (ingress, voter), machine container stopped and started      later starts
  r5  controller m2, daemon stopped, removed, started

CHECK lines are the judgement. Never prints the API key, a token or a private key.
"""
import argparse
import gzip
import json
import os
import re
import subprocess
import sys
import time

import common
from common import live, lib, run, sh, nca, sdk, ip_of, machine_record, machines

OUT = None
LOGF = None
RESULTS = []
TL = {"runs": {}}

EXPECT_BOUND_S = 65
WATCH_AFTER_GONE_S = 20  # watched this long after the bound
CUT_HOLD_S = 40
LATER_WATCH_S = 185
SCEN = {
    "r1": dict(machine="m3", mode="A", cut=False, later=True, role="worker", ingress=False),
    "r2": dict(machine="m3", mode="B", cut=False, later=False, role="worker", ingress=False),
    "r3": dict(machine="m3", mode="A", cut=True, later=False, role="worker", ingress=False),
    "r4": dict(machine="m2", mode="A", cut=False, later=True, role="controller", ingress=True),
    "r5": dict(machine="m2", mode="B", cut=False, later=False, role="controller", ingress=True),
}
ALL_VOTERS = ["m1", "m2", "m4"]


def say(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(ph, name, ok, **detail):
    d = {"run": ph, "check": name, "ok": bool(ok)}
    d.update(detail)
    RESULTS.append(d)
    say("CHECK", d)
    return bool(ok)


def save(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def savegz(name, text):
    with gzip.open(os.path.join(OUT, name), "wt") as f:
        f.write(text)


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().strip()


def redact(text):
    return re.sub(r"[A-Za-z0-9_\-\.=+/]{40,}", "<redacted>", text or "")[:300]


# ------------------------------------------------------------------------------------------------ inventory

INV = {
    "docker_ps_a": "docker ps -a --no-trunc --format '{{.ID}} {{.Names}} {{.State}} {{.Image}}'",
    "nca_labels_of_containers": "for i in $(docker ps -aq --no-trunc); do echo \"$i $(docker inspect -f '{{.Name}}' $i) $(docker inspect -f '{{range $k,$v := .Config.Labels}}{{if or (eq $k \"nca.alloc\") (eq $k \"nca.op\") (eq $k \"rec008.plain\")}}{{$k}}={{$v}} {{end}}{{end}}' $i)\"; done",
    "docker_networks": "docker network ls --format '{{.Name}} {{.Driver}}' | sort",
    "docker_volumes": "docker volume ls --format '{{.Name}} {{.Driver}}' | sort",
    "docker_images": "docker images --format '{{.Repository}}:{{.Tag}}' | sort",
    "links": "ip -br link | awk '{print $1, $2}'",
    "wireguard": "ip -d link show nca-wg 2>&1 | head -3; wg show 2>&1 | head -3",
    "nft_tables": "nft list tables 2>&1 | sort",
    "nft_inet_nca": "nft list table inet nca 2>&1 | head -40",
    "nft_inet_nca_overlay_auth": "nft list table inet nca_overlay_auth 2>&1 | head -40",
    "iptables_nca_lines": "iptables-save 2>&1 | grep -i -E 'nca|51820|7400' | head -20",
    "data_dir": "ls -A /var/lib/nca; echo --; ls -A /var/lib/nca/tls 2>&1",
    "listeners": "ss -Hltnu | awk '{print $1, $5}' | sort",
    "overlay_routes": "ip route | grep -E 'nca|100\\.64|10\\.' | head",
}


def inventory(m):
    out = {}
    for k, cmd in INV.items():
        out[k] = sh(m, cmd, timeout=60)["out"]
    return out


def inventory_diff(a, b):
    d = {}
    for k in a:
        if a[k] != b[k]:
            la, lb = set(a[k].splitlines()), set(b[k].splitlines())
            d[k] = {"removed": sorted(la - lb)[:12], "added": sorted(lb - la)[:12]}
    return d


# ------------------------------------------------------------------------------------------------ pulling and judging

def pull_logs(m, tag):
    s = common.pull(m, f"{common.LOGDIR}/samples.txt")
    e = common.pull(m, f"{common.LOGDIR}/events.jsonl")
    j = common.pull(m, f"{common.LOGDIR}/nca.log")
    cl = common.pull(m, f"{common.LOGDIR}/cut.log")
    savegz(f"{tag}-samples.txt.gz", s)
    savegz(f"{tag}-events.jsonl.gz", e)
    savegz(f"{tag}-nca-journal.txt.gz", j)
    return common.parse_samples(s), common.parse_events(e), common.parse_journal(j), cl.splitlines()


def gone_lines(journal, t_from=0):
    """Journal lines that mention the removal: the first one is the first `gone` the daemon acted on."""
    return [(t, ident, msg) for (t, ident, msg) in journal if t >= t_from and re.search(r"removed from the cluster|\bgone\b", msg)]


def find_gone(m, t_from):
    """The first journal line at or after t_from that says the machine was removed. The journal file of a machine whose
    container was stopped and started also holds the lines of the boot before, so every match is read, not the first."""
    r = sh(m, f"grep -E 'removed from the cluster|[^a-z]gone[^a-z]' {common.LOGDIR}/nca.log", timeout=30)
    for line in r["out"].splitlines():
        mm = re.match(r"(\d+\.\d+) ", line)
        if mm and float(mm.group(1)) >= t_from - 1:
            return float(mm.group(1)), line[:240]
    return None, None


def window(samples, t0, t1):
    return [s for s in samples if t0 <= s["t"] <= t1]


def judge_docker_rc(ph, label, win):
    """Every `docker ps` exit code, from the first sample where docker answered."""
    first = next((i for i, s in enumerate(win) if s["rc_r"] == 0 and s["rc_a"] == 0), None)
    before = win[:first] if first is not None else win
    after = win[first:] if first is not None else []
    bad = [(round(s["t"], 2), s["rc_r"], s["rc_a"]) for s in after if s["rc_r"] != 0 or s["rc_a"] != 0]
    return check(ph, f"{label}: every `docker ps` and `docker ps -a` exits 0 from the first answer on", first is not None and not bad,
                 samples=len(win), samples_before_first_answer=len(before), nonzero_after=bad[:10], nonzero_count=len(bad),
                 max_gap_s=round(max([b["t"] - a["t"] for a, b in zip(win, win[1:])] or [0]), 2))


def judge_zero(ph, label, win, t_ref, bound):
    """From t_ref: the first sample with zero nca containers (ps and ps -a, rc 0) and whether it stays zero."""
    after = [s for s in win if s["t"] >= t_ref]
    first = next((s for s in after if s["rc_r"] == 0 and s["rc_a"] == 0 and not common.nca_ids(s, "all")), None)
    stays = first is not None and all(not common.nca_ids(s, "all") and s["rc_r"] == 0 and s["rc_a"] == 0 for s in after if s["t"] >= first["t"])
    delta = None if first is None else round(first["t"] - t_ref, 2)
    seen = {}
    for s in win:
        for i in common.nca_ids(s, "all"):
            seen[s["all"][i]["name"]] = i[:12]
    at = {}
    for off in (0, 2, 5, 10, 20, 30, 65):
        smp = next((s for s in after if s["t"] >= t_ref + off), None)
        if smp:
            at[f"+{off}s"] = {"running": [smp["run"][i]["name"] for i in common.nca_ids(smp, "run")], "all": [smp["all"][i]["name"] + ":" + smp["all"][i]["state"] for i in common.nca_ids(smp, "all")]}
    ok = check(ph, f"{label}: zero nca containers within {bound} s of the first `gone`, by a `docker ps` that exits 0, and stays zero", delta is not None and delta <= bound and stays,
               first_zero_after_s=delta, stays_zero=stays, bound_s=bound, containers_seen=seen, by_offset=at,
               samples_after=len(after), last_sample_nca=[s["all"][i]["name"] for s in after[-1:] for i in common.nca_ids(s, "all")])
    return ok, delta


def exit_table(events, t0, t1, t_gone):
    rows = []
    for e in events:
        if t0 <= e["t"] <= t1 and e["nca"] and e["action"] in ("kill", "die", "stop", "destroy", "start", "create", "restart"):
            rows.append({"t_from_gone": None if t_gone is None else round(e["t"] - t_gone, 2), "action": e["action"], "name": e["name"], "exit": e["exit"], "signal": e["signal"]})
    return rows


def judge_plain(ph, label, win, events, t_boot, t_end, plain_id):
    last = win[-1] if win else None
    present = bool(last) and any(i == plain_id and v["state"] == "running" for i, v in last["all"].items())
    bad = [(round(e["t"] - t_boot, 2), e["action"]) for e in events if e["name"] == common.PLAIN and t_boot <= e["t"] <= t_end and e["action"] in ("kill", "stop", "destroy")]
    evs = [(round(e["t"] - t_boot, 2), e["action"]) for e in events if e["name"] == common.PLAIN and t_boot <= e["t"] <= t_end]
    return check(ph, f"{label}: the container without nca labels is untouched (same id, running, no kill, stop or destroy event)", present and not bad,
                 id=plain_id[:12], running_at_end=present, kill_stop_destroy_events=bad, all_events=evs)


def judge_port(ph, label, win, t_ref):
    after = [s for s in win if s["t"] >= t_ref]
    first0 = next((s for s in after if s["p7400"] == 0), None)
    stays = first0 is not None and all(s["p7400"] == 0 for s in after if s["t"] >= first0["t"])
    before = [s["p7400"] for s in win if s["t"] < t_ref and s["p7400"] is not None]
    return check(ph, f"{label}: port 7400 has no TCP listener from {None if first0 is None else round(first0['t'] - t_ref, 2)} s after the first `gone`, and stays closed", first0 is not None and stays,
                 first_closed_after_s=None if first0 is None else round(first0["t"] - t_ref, 2), stays_closed=stays, listeners_before=sorted(set(before)))


# ------------------------------------------------------------------------------------------------ probes

def tcp_probes(m):
    ip = ip_of(m)
    res = {}
    h = subprocess.run(["curl", "-sk", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip}:7400/"], capture_output=True, text=True)
    res["host_curl_rc"] = h.returncode
    h = subprocess.run(["bash", "-c", f"exec 3<>/dev/tcp/{ip}/7400"], capture_output=True, text=True)
    res["host_devtcp"] = {"rc": h.returncode, "err": h.stderr.strip()[:120]}
    other = "m1" if m != "m1" else "m4"
    r = run(other, "curl", "-sk", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip}:7400/")
    res[f"{other}_curl_rc"] = r["rc"]
    r = run(other, "bash", "-c", f"exec 3<>/dev/tcp/{ip}/7400", timeout=20)
    res[f"{other}_devtcp"] = {"rc": r["rc"], "err": r["err"][:120]}
    r = run(m, "curl", "-sk", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", f"https://127.0.0.1:7400/")
    res["inside_loopback_curl_rc"] = r["rc"]
    r = run(m, "curl", "-sk", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip}:7400/")
    res["inside_own_ip_curl_rc"] = r["rc"]
    r = run(m, "bash", "-c", f"exec 3<>/dev/tcp/{ip}/7400", timeout=20)
    res["inside_devtcp"] = {"rc": r["rc"], "err": r["err"][:120]}
    res["ss_listen_7400"] = sh(m, "ss -Hltn 'sport = :7400'", timeout=20)["out"]
    res["ss_listen_udp_7400"] = sh(m, "ss -Hlun 'sport = :7400'", timeout=20)["out"]
    return res


def local_probes(m):
    res = {}
    r = run(m, "nca", "status")
    res["nca_status_rc"] = r["rc"]
    res["nca_status_text"] = r["out"][:900]
    res["nca_status_err"] = r["err"][:300]
    r = nca(m, "status")
    res["nca_status_json"] = r["json"] if r["json"] is not None else r["out"][:600]
    for p in ("/v3/local/status", "/v3/machines", "/v3/cluster/status"):
        r = run(m, "curl", "-s", "-m", "6", "--unix-socket", "/run/nca/nca.sock", "-w", " [%{http_code}]", f"http://localhost{p}")
        res[f"socket {p}"] = (r["out"] or r["err"])[:300]
    res["local_db"] = sh(m, "sqlite3 -readonly /var/lib/nca/local.db \"select 'view', count(*) from view; select 'view_endpoint', count(*) from view_endpoint; "
                            "select 'worker_secret_cache', count(*) from worker_secret_cache; select 'identity_keys', group_concat(key) from identity; "
                            "select 'left', cast(value as text) from identity where key='left';\" 2>&1; "
                            "echo ---; sqlite3 -readonly /var/lib/nca/local.db '.tables' 2>&1 | head -5", timeout=30)["out"][:900]
    return res


def cluster_view(tag):
    ms = machines()
    st = nca("m1", "cluster", "status")["json"] or {}
    return {"tag": tag, "machines": [{"id": r["id"], "addr": r["address"], "role": r["role"], "state": r["state"]} for r in ms],
            "voter_ids": st.get("voter_ids"), "quorum_available": st.get("quorum_available"), "leader": st.get("leader_id")}


# ------------------------------------------------------------------------------------------------ the runs

def rejoin(m, role, ingress, via="m1"):
    inv = nca(via, "machine", "invite", "--role", role)
    value = (inv["json"] or {}).get("value")
    if not value:
        return {"invite_rc": inv["rc"], "invite_err": redact(inv["err"]), "joined": False}
    args = ["nca", "join", "--peer", f"{ip_of(via)}:7400", "--token-stdin", "--advertise", f"{ip_of(m)}:7400"] + (["--ingress"] if ingress else [])
    t0 = time.time()
    r = run(m, *args, timeout=240, input=value + "\n")
    out = {"invite_rc": inv["rc"], "join_rc": r["rc"], "join_seconds": round(time.time() - t0, 1), "join_err": redact(r["err"]),
           "join_out_len": len(r["out"])}
    try:
        out["join_out_keys"] = sorted(json.loads(r["out"]).keys())
    except Exception:  # noqa: BLE001
        out["join_out_text"] = redact(r["out"])
    active = None
    t1 = time.time()
    while time.time() - t1 < 180:
        rec = machine_record(m)
        if rec and rec["state"] == "active":
            active = {"id": rec["id"], "role": rec["role"], "seconds": round(time.time() - t1, 1)}
            break
        time.sleep(2)
    out["active"] = active
    out["joined"] = active is not None
    out["status_after"] = nca(m, "status")["json"]
    return out


def wait_cluster_ready(m, timeout=240):
    """All machines active, three voters (a rejoined controller has been promoted), the machine under test among them."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            ms = machines()
            st = nca("m1", "cluster", "status")["json"] or {}
            rec = machine_record(m)
            if rec and all(x["state"] == "active" for x in ms) and len(ms) == 4 and len(st.get("voter_ids", [])) == 3 and st.get("quorum_available"):
                return {"after_s": round(time.time() - t0, 1), "machines": len(ms)}
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return None


def scenario(name, sc, control, debug_log):
    m, mode, cut, later = sc["machine"], sc["mode"], sc["cut"], sc["later"]
    voters = [v for v in ALL_VOTERS if v != m]
    ph = name
    tl = TL["runs"].setdefault(name, {"machine": m, "mode": mode, "cut": cut, "later": later})
    tl["load_start"] = loadavg()
    say("RUN_START", {"run": name, "machine": m, "mode": mode, "cut": cut, "later": later, "load": loadavg()})
    c = sdk()
    ready = wait_cluster_ready(m)
    check(ph, "before the run: four machines active, three voters, quorum", ready is not None, waited=ready)
    if ready is None:
        return
    rec = machine_record(m)
    mid = rec["id"]
    role = rec["role"]
    ingress = bool(rec.get("ingress"))
    tl["id_before"] = mid
    # --- bound from the configuration of M, fixed before the run
    cfg = json.loads(live.mx(m, "cat", "/etc/nca/config.json"))
    bound = cfg["machine_reconcile_interval"]["secs"] + cfg["view_poll_timeout"]["secs"] + cfg["stop_grace"]["secs"]
    check(ph, "bound from the configuration of M is 65 s (5 + 30 + 30)", bound == EXPECT_BOUND_S, machine_reconcile_interval_s=cfg["machine_reconcile_interval"]["secs"],
          view_poll_timeout_s=cfg["view_poll_timeout"]["secs"], stop_grace_s=cfg["stop_grace"]["secs"], bound_s=bound)
    # --- prepare
    r = nca("m1", "machine", "label", mid, f"rec008={name}")
    if r["rc"]:
        check(ph, "label M", False, err=redact(r["err"]))
        return
    if not common.units_installed(m):
        common.install_units(m, voters if m == "m3" else [v for v in ALL_VOTERS if v != m])
    if debug_log:
        sh(m, "mkdir -p /etc/systemd/system/nca.service.d && printf '[Service]\\nEnvironment=NCA_LOG=debug\\n' > /etc/systemd/system/nca.service.d/debug.conf && systemctl daemon-reload && systemctl restart nca", timeout=60)
        time.sleep(8)
    sh(m, f"rm -f {common.FLAG}")
    t = time.time()
    c.deploy(*common.apps(name)).wait_ready(timeout="400s")
    say("DEPLOYED", {"seconds": round(time.time() - t, 1)})
    plain_id = common.plain_create(m)
    ident = common.save_identity(m)
    say("IDENTITY", {"rc": ident["rc"], "text": ident["out"][:200]})
    good = 0
    snap = None
    for _ in range(100):
        try:
            snap = common.pods(c)
            ps = run(m, "docker", "ps", "--format", "{{.Names}}")
            names = ps["out"].split()
            if common.ready_on(snap, mid) and sum(n.startswith("nca-term-") for n in names) == 2 and sum(n.startswith("nca-stubborn-") for n in names) == 1:
                good += 1
                if good >= 3:
                    break
            else:
                good = 0
        except Exception:  # noqa: BLE001
            good = 0
        time.sleep(2)
    common.clear_logs(m)
    time.sleep(2)
    inv_before = inventory(m)
    save(f"{ph}-inventory-before.json", inv_before)
    pre_ps = run(m, "docker", "ps", "--format", "{{.Names}} {{.Status}}")
    pre_ids = run(m, "docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}")
    term_ready = [r_ for r_ in snap[common.TERM_APP] if r_["ready"] and r_["machine_id"] == mid]
    check(ph, "before the fault: at least 2 ready pods (no persistent volume, exit on SIGTERM) of `term` on M, `stubborn` ready, and listed by `docker ps` (exit 0)",
          good >= 3 and pre_ps["rc"] == 0 and len(term_ready) >= 2,
          docker_ps_rc=pre_ps["rc"], docker_ps=pre_ps["out"].splitlines(), term_ready=len(term_ready), plain_id=plain_id[:12], machine_role=role, ingress=ingress)
    # positive control for the peer calls: M's certificate is accepted by a voter while M is a member
    base_rows, _ = common.peer_matrix(m, mid, voters[:1], cfg_version())
    save(f"{ph}-peer-calls-before-removal.json", base_rows)
    check(ph, "before the removal no peer call is answered `gone` (410)", all(r_.get("status") != 410 for r_ in base_rows) and any(r_.get("status") == 200 for r_ in base_rows),
          statuses=sorted({r_.get("status") for r_ in base_rows if r_.get("status") is not None}))
    # --- the fault
    if mode == "A":
        if cut:
            sh(m, "/usr/local/bin/rec008-cut.sh arm")
        t_fault0 = time.time()
        subprocess.run(["docker", "stop", "-t", "120", live.container(m)], check=True, capture_output=True)
        say("MACHINE_DOWN", {"stop_took_s": round(time.time() - t_fault0, 1)})
    else:
        t_fault0 = time.time()
        r = run(m, "systemctl", "stop", "nca", timeout=120)
        post_ps = run(m, "docker", "ps", "--format", "{{.Names}} {{.Status}}")
        say("DAEMON_DOWN", {"rc": r["rc"], "stop_took_s": round(time.time() - t_fault0, 1), "docker_ps_rc": post_ps["rc"], "docker_ps": post_ps["out"].splitlines()})
        check(ph, "after the daemon stops its containers are still running", post_ps["rc"] == 0 and len(post_ps["out"].splitlines()) >= 3, docker_ps=post_ps["out"].splitlines())
    t_unreach = None
    for _ in range(180):
        recs = {r_["id"]: r_["state"] for r_ in machines()}
        if recs.get(mid) not in (None, "active"):
            t_unreach = (round(time.time() - t_fault0, 1), recs.get(mid))
            break
        time.sleep(1)
    say("UNREACHABLE", {"after_s": t_unreach})
    err = None
    t_rm0 = time.time()
    try:
        sdk(timeout="120s").machines.remove(mid, force=True)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"[:400]
    t_rm1 = time.time()
    view_after = cluster_view("after_removal")
    gone_from_list = all(r_["id"] != mid for r_ in view_after["machines"])
    check(ph, "machines.remove(M, force=True) is accepted and M leaves the machine list", err is None and gone_from_list, error=err, took_s=round(t_rm1 - t_rm0, 2), unreachable_after=t_unreach)
    w = nca("m1", "machine", "label", "0000000000000001", f"rec008-q={name}")
    st = nca("m1", "cluster", "status")["json"] or {}
    check(ph, "after the removal the voters have a quorum: cluster status says so and a write is committed", st.get("quorum_available") is True and w["rc"] == 0,
          quorum_available=st.get("quorum_available"), voter_ids=st.get("voter_ids"), leader=st.get("leader_id"), write_rc=w["rc"], write_err=redact(w["err"]), machines=len(view_after["machines"]))
    save(f"{ph}-cluster-after-removal.json", view_after)
    # --- the way back
    peer_rows = None
    if mode == "B":
        peer_rows, _ = common.peer_matrix(m, mid, voters, cfg_version())
        save(f"{ph}-peer-calls-after-removal.json", peer_rows)
        gone_check(ph, "daemon stopped, before its start", peer_rows, role)
    t_cmd0 = time.time()
    if mode == "A":
        subprocess.run(["docker", "start", live.container(m)], check=True, capture_output=True)
        t_boot = time.time()
        common.wait_docker(m)
        say("MACHINE_UP", {"docker_after_s": round(time.time() - t_boot, 1)})
    else:
        r = run(m, "systemctl", "start", "nca", timeout=120)
        t_boot = time.time()
        say("DAEMON_START", {"rc": r["rc"]})
    proofs = []
    lifted = None
    t_gone = None
    gone_line = None
    deadline = t_cmd0 + CUT_HOLD_S * 2 + 480
    while True:
        now = time.time()
        if cut and lifted is None and now >= t_boot + CUT_HOLD_S:
            curl = {v: run(m, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{ip_of(v)}:7400/")["rc"] for v in voters}
            drops = sh(m, "iptables -nvxL INPUT; iptables -nvxL OUTPUT | head -12")["out"]
            stt = nca(m, "status")["json"]
            proofs.append({"at_s": round(now - t_boot, 1), "curl_rc": curl, "status": (stt or {}).get("local")})
            say("CUT_PROOF", proofs[-1])
            lift = sh(m, "/usr/local/bin/rec008-cut.sh lift")
            lifted = time.time()
            say("CUT_LIFTED", {"out": lift["out"], "at_s": round(lifted - t_boot, 1)})
        if t_gone is None:
            tg, line = find_gone(m, t_cmd0)
            if tg:
                t_gone, gone_line = tg, line
                say("GONE_SEEN", {"t_from_boot_s": round(t_gone - t_boot, 2), "line": line})
        if t_gone is not None and now >= t_gone + bound + WATCH_AFTER_GONE_S:
            break
        if cut and lifted is None and t_gone is not None:
            break
        if now > deadline:
            break
        time.sleep(1.5)
    t_end = time.time()
    if cut and proofs:
        pc = proofs[0]
        check(ph, "the cut held until the lift: a TCP connect from M to each voter timed out (curl 28), so no voter answered before the lift", all(v == 28 for v in pc["curl_rc"].values()), proof=pc)
    # --- judge
    samples, events, journal, cutlog = pull_logs(m, ph)
    win = window(samples, t_boot - 2, t_end)
    sstart = next((t for (t, ident, msg) in journal if t >= t_cmd0 - 1 and re.search(r"Started nca.service|daemon started|Started Nabedra", msg)), None)
    if t_gone is None and control:
        # the mutant never fences: count from the first `gone` the daemon logs at debug level, else from the start of the daemon
        g = gone_lines(journal, t_cmd0 - 1)
        t_ref = g[0][0] if g else (sstart or t_boot)
        say("CONTROL_REF", {"first_gone_line": g[0] if g else None, "start": sstart})
    else:
        t_ref = t_gone
    tl.update({"t_fault0": t_fault0, "t_boot_cmd": t_boot, "t_gone": t_gone, "t_ref": t_ref, "t_end": t_end, "daemon_start_journal": sstart, "gone_line": gone_line,
               "lifted": lifted, "unreachable": t_unreach, "t_remove": [t_rm0, t_rm1], "bound": bound, "load_end_watch": loadavg()})
    glines = gone_lines(journal, t_cmd0 - 1)
    check(ph, "the first `gone` is in the machine's journal", t_gone is not None or (control and bool(glines)), first_gone_line=gone_line,
          first_gone_after_boot_cmd_s=None if not t_gone else round(t_gone - t_boot, 2), all_gone_lines=[(round(t - t_boot, 2), msg[:140]) for (t, _, msg) in glines[:6]],
          journal_lines=len(journal))
    if t_ref is None:
        check(ph, "the run reached a first `gone`", False)
    else:
        if cut:
            ncas = [e for e in events if e["nca"] and e["action"] == "start" and t_boot <= e["t"] <= (lifted or t_end)]
            run_during = [s for s in win if s["t"] < (lifted or t_end) and len(common.nca_ids(s, "run")) >= 3]
            check(ph, "boot cut off from every voter: the stateless pods are started from the cached view before any contact", len(ncas) >= 3 and len(run_during) > 0,
                  start_events_before_lift=[(round(e["t"] - t_boot, 2), e["name"]) for e in ncas], samples_with_3_or_more_nca_running_before_lift=len(run_during),
                  first_start_s=None if not ncas else round(ncas[0]["t"] - t_boot, 2), lifted_at_s=None if lifted is None else round(lifted - t_boot, 1))
        judge_docker_rc(ph, "from the boot to the end", win)
        ok, delta = judge_zero(ph, "after the first `gone`", win, t_ref, bound)
        judge_port(ph, "port 7400 (sampler, TCP listeners)", win, t_ref)
        tbl = exit_table(events, t_boot - 1, t_end, t_ref)
        save(f"{ph}-container-events.json", tbl)
        stub = [r_ for r_ in tbl if r_["name"].startswith("nca-stubborn-")]
        term = [r_ for r_ in tbl if r_["name"].startswith("nca-term-")]
        say("EXIT_CODES", {"stubborn": stub, "term": term})
        judge_plain(ph, "after the first `gone`", win, events, t_boot, t_end, plain_id)
        if tl.get("stub_killed") is None:
            tl["stub_events"] = stub
            tl["term_events"] = term
    # --- the state afterwards
    time.sleep(3)
    tcp = tcp_probes(m)
    loc = local_probes(m)
    save(f"{ph}-after-tcp.json", tcp)
    save(f"{ph}-after-local.json", loc)
    refused = (tcp["host_curl_rc"] == 7 and tcp["host_devtcp"]["rc"] != 0 and tcp.get("m1_curl_rc", tcp.get("m4_curl_rc")) == 7
               and tcp["inside_loopback_curl_rc"] == 7 and tcp["inside_own_ip_curl_rc"] == 7 and tcp["inside_devtcp"]["rc"] != 0 and not tcp["ss_listen_7400"])
    check(ph, "port 7400 refuses a TCP connect from the host, from another machine and from M itself, and nothing listens on it", refused, **{k: v for k, v in tcp.items()})
    check(ph, "the local socket still answers and says the machine is not in a cluster (`initialised` false)",
          '"initialised":false' in loc["socket /v3/local/status"].replace(" ", ""), socket_status=loc["socket /v3/local/status"], nca_status_text=loc["nca_status_text"], local_db=loc["local_db"])
    inv_after = inventory(m)
    save(f"{ph}-inventory-after.json", inv_after)
    save(f"{ph}-inventory-diff.json", inventory_diff(inv_before, inv_after))
    say("INVENTORY_DIFF", inventory_diff(inv_before, inv_after))
    if mode == "A":
        peer_rows, _ = common.peer_matrix(m, mid, voters, cfg_version())
        save(f"{ph}-peer-calls-after-removal.json", peer_rows)
        gone_check(ph, "after the machine came back", peer_rows, role)
    if not control:
        # the daemon's journal: what it did, by line
        tl["journal_tail"] = [(round(t - t_boot, 2), msg[:150]) for (t, _, msg) in journal if t >= t_cmd0 - 1][:40]
    # --- later starts
    if later and not control and t_ref is not None:
        later_start(ph, m, "daemon", plain_id)
        later_start(ph, m, "machine", plain_id)
    # --- joining again
    if not control:
        rj = rejoin(m, role, ingress)
        say("REJOIN", rj)
        tl["rejoin"] = rj
        save(f"{ph}-rejoin.json", rj)
    tl["load_end"] = loadavg()
    save("timeline.json", TL)
    say("RUN_END", {"run": name, "load": loadavg()})


def cfg_version():
    return "1.2.2"


def gone_check(ph, label, rows, role):
    """Every peer route, every voter, answered 410 `gone`. A worker's certificate cannot reach the routes that need a control-plane
    identity: those answer 403 before the membership check (daemon/src/api/peer.rs:109-128), which is what a member gets too."""
    by_status = {}
    for r_ in rows:
        by_status.setdefault(r_.get("status"), []).append(f"{r_.get('method')} {r_.get('path', '').split('?')[0]}")
    n410 = len(by_status.get(410, []))
    others = {k: v for k, v in by_status.items() if k != 410}
    if role == "worker":
        allowed = {403}
    else:
        allowed = set()
    unexpected = {k: v for k, v in others.items() if k not in allowed}
    check(ph, f"peer calls with the machine's own certificate, {label}: every one a worker may make is answered `gone` (410) by every voter", n410 > 0 and not unexpected,
          answered_410=n410, answered_403=len(by_status.get(403, [])), unexpected=unexpected, voters=sorted({r_.get("voter") for r_ in rows}),
          body_sample=next((r_["body"] for r_ in rows if r_.get("status") == 410), None))


def later_start(ph, m, kind, plain_id):
    t0 = time.time()
    if kind == "daemon":
        r = run(m, "systemctl", "restart", "nca", timeout=120)
        say("LATER_DAEMON_START", {"rc": r["rc"]})
        t_start = t0
    else:
        subprocess.run(["docker", "stop", "-t", "120", live.container(m)], check=True, capture_output=True)
        subprocess.run(["docker", "start", live.container(m)], check=True, capture_output=True)
        t_start = time.time()
        common.wait_docker(m)
        say("LATER_MACHINE_START", {"docker_after_s": round(time.time() - t_start, 1)})
    while time.time() < t_start + LATER_WATCH_S:
        time.sleep(1)
    t_end = time.time()
    samples, events, journal, _ = pull_logs(m, f"{ph}-later-{kind}")
    win = window(samples, t_start, t_end)
    nonca = [s for s in win if common.nca_ids(s, "all")]
    started = [(round(e["t"] - t_start, 1), e["action"], e["name"]) for e in events if e["nca"] and e["action"] in ("create", "start") and t_start <= e["t"] <= t_end]
    open_ = [s["t"] for s in win if s["p7400"]]
    judge_docker_rc(ph, f"later {kind} start", win)
    loc = local_probes(m)
    check(ph, f"a further start of the {'daemon' if kind == 'daemon' else 'machine container'} runs no workload for {LATER_WATCH_S} s: no nca container in any sample, no create or start event of one, nothing on 7400",
          not nonca and not started and not open_ and (t_end - t_start) >= 180, watched_s=round(t_end - t_start, 1), samples=len(win), samples_with_nca_container=len(nonca),
          nca_create_start_events=started, samples_with_listener_7400=len(open_), nca_status_text=loc["nca_status_text"][:300],
          journal_tail=[msg[:140] for (tj, _id, msg) in journal if tj >= t_start][-4:])
    judge_plain(ph, f"later {kind} start", win, events, t_start, t_end, plain_id)


def resume_later(name, sc):
    """Only after a run stopped between its first part and the later starts (a fault of the harness in the judgement of the
    first later start): the later starts and the way back in again, from the state the machine is in (it has left the cluster)."""
    m = sc["machine"]
    tl = TL["runs"].setdefault(name + "-resumed", {"machine": m})
    plain_id = run(m, "docker", "inspect", "-f", "{{.Id}}", common.PLAIN)["out"]
    say("RESUME", {"run": name, "machine": m, "plain": plain_id[:12], "load": loadavg()})
    later_start(name, m, "daemon", plain_id)
    later_start(name, m, "machine", plain_id)
    rj = rejoin(m, sc["role"], sc["ingress"])
    say("REJOIN", rj)
    tl["rejoin"] = rj
    save(f"{name}-rejoin.json", rj)


def main():
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--runs", default="r1,r2,r3,r4,r5")
    ap.add_argument("--control", action="store_true", help="negative control: the daemon ignores `gone`; no later starts, no rejoin")
    ap.add_argument("--resume-later", action="store_true", help="only the later starts and the rejoin of the first run named")
    ap.add_argument("--debug-log", action="store_true", help="NCA_LOG=debug on M's daemon (the control, to see the `gone` it ignores)")
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    say("START", {"runs": a.runs, "control": a.control, "load": loadavg()})
    for name in a.runs.split(","):
        try:
            if a.resume_later:
                resume_later(name, SCEN[name])
                continue
            scenario(name, SCEN[name], a.control, a.debug_log)
        except Exception as e:  # noqa: BLE001
            import traceback
            say("RUN_ERROR", {"run": name, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1800:]})
            check(name, "the run reached its end", False, error=str(e)[:300])
            break
    save("results.json", RESULTS)
    save("timeline.json", TL)
    bad = [r_ for r_ in RESULTS if not r_["ok"]]
    say("END", {"checks": len(RESULTS), "false": len(bad), "false_checks": [(r_["run"], r_["check"][:100]) for r_ in bad]})
    return 0


if __name__ == "__main__":
    sys.exit(main())
