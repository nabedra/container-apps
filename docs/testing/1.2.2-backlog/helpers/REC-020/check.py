#!/usr/bin/env python3
"""REC-020 on a live cluster of three machines (run.sh makes it): data in a `local` volume survives a daemon restart,
a reboot of the machine and a restart of the container engine, on its home machine.

App ``vol``: scale 2, one ``local`` volume at /data, program ``pod.py``. Slot N writes 64 MiB of seeded random data with
fsync, its SHA-256 and a one-line counter into its volume once, only when the volume is empty (and prints one WRITE line
to its log, which lives outside the volume). The plan is 9 faults, 3 operations three times each, on the home machine of
slot 0 (A) and of slot 1 (B), so that each operation hits both slots:

    daemon restart  A B A      systemctl restart nca            (inside the machine)
    machine reboot  B A B      docker restart -t 120 <machine>  (from the host: systemd shuts down and boots again)
    engine restart  A B A      systemctl restart docker         (inside the machine)

After each fault and a wait for ready, both slots are read, from the machine's disk (host side, files at the bind source)
and from inside the pod, and compared with what was read before the first fault. Environment: OUT (directory), MODE
(a label, product|mutant). Exit 0 when every condition holds.
"""

import json
import os
import subprocess
import sys
import time

from common import APP, MACHINES, app, expected_sha, lib, live, machine_facts, mid, sh_in, snapshot

OUT = os.path.abspath(os.environ["OUT"])
MODE = os.environ.get("MODE", "product")
READY_LIMIT = 300.0   # seconds a wait for ready may take before the fault counts as not recovered
CALM = 3              # consecutive 1 s samples all ready
PLAN = [("daemon", 0), ("daemon", 1), ("daemon", 0), ("reboot", 1), ("reboot", 0), ("reboot", 1), ("engine", 0), ("engine", 1), ("engine", 0)]
fails = []
snap_f = open(os.path.join(OUT, "snapshots.jsonl"), "w")
fault_f = open(os.path.join(OUT, "faults.jsonl"), "w")


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(_tag, **data):
    lib.log(_tag, data)


def reader(avoid):
    """An SDK client on a machine that is not the one being faulted."""
    for m in ("m3", "m2", "m1"):
        if m != avoid:
            return lib.cluster(m)


def placement(c):
    return {p.slot: (("m" + p.machine_id[-1]) if p.machine_id else None) for p in c.apps.pods(APP)}


def pods_ready(c):
    ps = c.apps.pods(APP)
    return len(ps) == 2 and all(p.ready and str(p.state) == "ready" for p in ps)


def machines_active(c):
    ms = c.machines.list()
    return len(ms) == 3 and all(str(m.state) == "active" for m in ms)


PROBE = r'''
cid=$(docker ps -aq --no-trunc --filter label=nca.alloc=vol/main/__SLOT__ | head -1)
echo "cstate $(docker inspect -f '{{.State.Status}} {{.State.StartedAt}}' $cid)"
echo "health $(docker exec $cid python3 -c 'import urllib.request;print(urllib.request.urlopen("http://127.0.0.1:8080/health",timeout=2).status)' 2>&1 | tail -1)"
'''


def probe(machine, slot):
    rc, out = sh_in(machine, PROBE.replace("__SLOT__", str(slot)), timeout=60)
    d = {}
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        d[k] = v
    st = d.get("cstate", "").split()
    d["status"] = st[0] if st else ""
    d["started"] = lib.epoch_of(st[1]) if len(st) > 1 and st[1][:2] == "20" else 0.0
    return d


def fault(op, machine):
    ctr = live.container(machine)
    if op == "daemon":
        rc, out = sh_in(machine, "systemctl restart nca; echo rc=$?", timeout=180)
    elif op == "engine":
        rc, out = sh_in(machine, "systemctl restart docker; echo rc=$?", timeout=240)
    else:
        r = subprocess.run(["docker", "restart", "-t", "120", ctr], capture_output=True, text=True, timeout=300)
        rc, out = r.returncode, r.stdout + r.stderr
    return rc, out.strip()[-200:]


def wait_ready(op, rep_machines, faulted_slot, t0, base):
    """Ready: pods ready for the controllers on a machine that was not faulted, all machines active, and for both slots
    the container running with a 200 from its own health path inside it; for the faulted slot of a reboot or an engine
    restart the container was also started after the fault began. CALM consecutive samples one second apart."""
    target = rep_machines[faulted_slot]
    t_start = time.time()
    ok_run, last = 0, ""
    while time.time() - t_start < READY_LIMIT:
        try:
            c = reader(target)
            good = pods_ready(c) and machines_active(c)
            why = "controllers" if not good else ""
            for slot, m in rep_machines.items():
                p = probe(m, slot)
                if p["status"] != "running" or p["health"] != "200":
                    good, why = False, f"slot{slot} {p.get('status')} {p.get('health')}"
                if slot == faulted_slot and op != "daemon" and p["started"] <= t0:
                    good, why = False, f"slot{slot} not started again"
            last = why
        except Exception as e:  # machine still down, daemon still starting
            good, last = False, f"{type(e).__name__}"
        ok_run = ok_run + 1 if good else 0
        if ok_run >= CALM:
            return time.time() - t_start
        time.sleep(1.0)
    observe("NOT_READY", last=last, op=op)
    return None


def evaluate(tag, slot, snap, base, mapping_ok, place):
    s = str(slot)
    own = sorted([f"slot-{s}.bin", f"slot-{s}.sha256", "writes", "boots"])
    own_ls = " ".join(own) + " "
    sha = base["sha"]
    check(f"{tag} slot{slot}: one container of the slot", snap.get("cid_count") == "1", cid_count=snap.get("cid_count"))
    check(f"{tag} slot{slot}: sha256 of the 64 MiB file on the machine's disk equals the one written", snap.get("host_sha") == sha, got=snap.get("host_sha"), want=sha)
    check(f"{tag} slot{slot}: sha256 inside the pod equals the one written", snap.get("pod_sha") == sha, got=snap.get("pod_sha"))
    want_file = f"{sha}  slot-{s}.bin|"
    check(f"{tag} slot{slot}: the checksum file reads the same on disk and in the pod", snap.get("host_shafile") == want_file and snap.get("pod_shafile") == want_file,
          host=snap.get("host_shafile"), pod=snap.get("pod_shafile"))
    check(f"{tag} slot{slot}: the slot sees only its own file, on disk and in the pod", snap.get("host_ls") == own_ls and snap.get("pod_ls") == own_ls,
          host=snap.get("host_ls"), pod=snap.get("pod_ls"))
    check(f"{tag} slot{slot}: same slot to machine mapping", mapping_ok, now=place, base=base["place"])
    check(f"{tag} slot{slot}: same bind source path", snap.get("src") == base["src"] and f"/{APP}/data/main/{s}." in snap.get("src", ""), now=snap.get("src"), base=base["src"])
    check(f"{tag} slot{slot}: volume directory same inode and same device as before the first fault", snap.get("host_stat") == base["host_stat"],
          now=snap.get("host_stat"), base=base["host_stat"])
    check(f"{tag} slot{slot}: the pod sees the directory with the host's inode and device", snap.get("pod_stat") == snap.get("host_stat"), pod=snap.get("pod_stat"), host=snap.get("host_stat"))
    check(f"{tag} slot{slot}: write counter is 1 (file in the volume and WRITE lines in the container log)", snap.get("host_writes_lines") == "1" and snap.get("log_write") == "1",
          file=snap.get("host_writes_lines"), log=snap.get("log_write"))


def main():
    os.makedirs(OUT, exist_ok=True)
    observe("START", mode=MODE, uptime=" ".join(lib.loadavg()))
    # the machines' disks: what keeps /var/lib/nca and /var/lib/docker through a container restart
    for m in MACHINES:
        mounts = json.loads(subprocess.run(["docker", "inspect", "-f", "{{json .Mounts}}", live.container(m)], capture_output=True, text=True).stdout)
        keep = {x["Destination"]: (x["Type"], x["Name"], x["Source"]) for x in mounts if x["Destination"] in ("/var/lib/nca", "/var/lib/docker")}
        rc, fm = sh_in(m, "findmnt -n -o TARGET,SOURCE,FSTYPE /var/lib/nca /var/lib/docker /etc/nca 2>&1; echo ---; findmnt -n -o TARGET,FSTYPE /run /tmp 2>&1; echo ---; df -h /var/lib/nca | tail -1")
        observe("DISK", machine=m, mounts=keep, findmnt=fm.replace("\n", " | "))
        check(f"{m}: /var/lib/nca and /var/lib/docker are Docker named volumes of the machine container",
              keep.get("/var/lib/nca", ("",))[0] == "volume" and keep.get("/var/lib/docker", ("",))[0] == "volume", mounts=keep)
    c = lib.cluster("m3")
    st = c.status()
    observe("CLUSTER", machines=st.machine_count, voters=len(st.voter_ids))
    exp = {0: expected_sha(0), 1: expected_sha(1)}
    observe("EXPECTED", sha0=exp[0], sha1=exp[1])
    c.deploy(app()).wait_ready(timeout="300s")
    time.sleep(5)
    place = placement(c)
    observe("PLACEMENT", placement=place)
    check("baseline: slot 0 and slot 1 are on two different machines", len(set(place.values())) == 2 and None not in place.values(), place=place)
    base = {}
    for slot in (0, 1):
        sn = snapshot(place[slot], slot)
        base[slot] = {"sha": sn.get("host_sha"), "src": sn.get("src"), "host_stat": sn.get("host_stat"), "place": place[slot], "cid": sn.get("cid"), "log_boot": int(sn.get("log_boot", 0) or 0)}
        snap_f.write(json.dumps({"fault": 0, "slot": slot, "machine": place[slot], "snap": sn}) + "\n")
        observe("BASELINE", slot=slot, machine=place[slot], **{k: v for k, v in sn.items() if k not in ("log_write_lines",)})
        check(f"baseline slot{slot}: file on disk and in the pod equal the data the seed gives", sn.get("host_sha") == exp[slot] and sn.get("pod_sha") == exp[slot], got=sn.get("host_sha"), want=exp[slot])
        check(f"baseline slot{slot}: written once, started once", sn.get("log_write") == "1" and sn.get("log_boot") == "1" and sn.get("host_writes_lines") == "1", log_write=sn.get("log_write"), log_boot=sn.get("log_boot"))
    for m in MACHINES:
        sh_in(m, "touch /run/rec020-marker")
    facts = {m: machine_facts(m) for m in MACHINES}
    observe("MACHINE_FACTS", facts=facts)
    prev_boot = {s: base[s]["log_boot"] for s in (0, 1)}
    prev_cid = {s: base[s]["cid"] for s in (0, 1)}
    prev_started = {s: probe(place[s], s)["started"] for s in (0, 1)}
    count = {"daemon": 0, "reboot": 0, "engine": 0}
    for n, (op, slot) in enumerate(PLAN, 1):
        count[op] += 1
        tag = f"F{n} {op}#{count[op]} on {place[slot]} (home of slot {slot})"
        target = place[slot]
        if not pods_ready(reader(target)):
            observe("PRECONDITION", ok=False, tag=tag)
        before = machine_facts(target)
        t0 = time.time()
        rc, out = fault(op, target)
        t_ret = time.time()
        observe("FAULT", tag=tag, rc=rc, out=out, command_s=round(t_ret - t0, 1), uptime=" ".join(lib.loadavg()), before=before)
        ready_s = wait_ready(op, place, slot, t0, base)
        check(f"{tag}: both pods ready again within {int(READY_LIMIT)} s", ready_s is not None, ready_s=None if ready_s is None else round(ready_s, 1))
        time.sleep(3)
        try:
            after = machine_facts(target)
        except Exception as e:
            after = {"error": str(e)}
        fl = {"n": n, "op": op, "rep": count[op], "machine": target, "slot": slot, "t0": t0, "command_s": round(t_ret - t0, 1), "ready_s": None if ready_s is None else round(ready_s, 1),
              "before": before, "after": after, "load": lib.loadavg()}
        fault_f.write(json.dumps(fl) + "\n")
        fault_f.flush()
        if op == "reboot":
            check(f"{tag}: the machine rebooted (PID 1 started again, the marker in tmpfs /run is gone)", after.get("pid1_start") not in (None, "", before.get("pid1_start")) and before.get("marker") == "yes" and after.get("marker") == "no",
                  before={k: before.get(k) for k in ("pid1_start", "marker")}, after={k: after.get(k) for k in ("pid1_start", "marker")})
            sh_in(target, "touch /run/rec020-marker")
        else:
            key = {"daemon": "nca_pid", "engine": "docker_pid"}[op]
            check(f"{tag}: the operation took effect ({key} changed)", after.get(key) not in (None, "", before.get(key)), before=before.get(key), after=after.get(key))
        try:
            c2 = reader(target)
            now_place = placement(c2)
        except Exception as e:
            now_place = {"error": str(e)}
        for s in (0, 1):
            sn = snapshot(place[s], s)
            snap_f.write(json.dumps({"fault": n, "slot": s, "machine": place[s], "snap": sn}) + "\n")
            snap_f.flush()
            observe("SNAPSHOT", tag=tag, slot=s, **{k: v for k, v in sn.items() if k not in ("log_write_lines",)})
            evaluate(tag, s, sn, base[s], now_place.get(s) == place[s], now_place.get(s))
            boots = int(sn.get("log_boot", 0) or 0)
            if s == slot and op != "daemon":
                check(f"{tag} slot{s}: the pod started again on its volume", boots > prev_boot[s], boots_before=prev_boot[s], boots_now=boots)
            observe("DELTA", tag=tag, slot=s, boots_added=boots - prev_boot[s], container_changed=sn.get("cid") != prev_cid[s])
            prev_boot[s], prev_cid[s] = boots, sn.get("cid")
        time.sleep(2)
    end = {"fails": len(fails), "failed": fails}
    observe("END", **end)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
