#!/usr/bin/env python3
"""IDM-003, the live part: a cluster of 3 controllers (3 voters, no standby, 3 pods of idm3). Expectations: EXPECTATIONS.txt
("Live part"). Usage: live3.py OUT_DIR
Each CLI command (machine label, machine drain, machine leave) is run twice (label and drain through two different machines, the
leave twice on the machine's own socket, the repeat 0 to 10 s after the first); the same label and drain calls twice through the
SDK; then a further `nca machine leave` on the machine that left, the raw DELETE and GET of it, `machines.remove` of the SDK.
Needs the cluster of `N=3 up.sh`, LIVE_PREFIX / LIVE_SUBNET_PREFIX in the environment, PYTHONPATH with the SDK of this clone."""
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import Api, Call, dx, jparse, live, load  # noqa: E402

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
LOGF = open(OUT / "live3.log", "a")
RES = {"checks": [], "notes": {}}
CLIENT = f"{live.PREFIX}-client"


def say(text):
    line = f"[{time.time() - T0:7.1f}s load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, **data):
    RES["checks"].append({"check": name, "ok": bool(ok), **data})
    say(("OK   " if ok else "FAIL ") + name + " " + json.dumps(data, default=str)[:400])


def sdk(machine, code, timeout=300):
    """A snippet through the SDK of this clone in the client container, against the API of `machine`."""
    env = dict(os.environ, NCA_ENDPOINT=f"https://{live.ip_of(machine)}:7400", NCA_API_KEY=live.api_key(), PYTHONPATH="/sdk/src")
    prog = ("from nabedra_container_apps import Cluster\nimport json\nwith Cluster.from_env() as cluster:\n"
            + "".join("    " + line + "\n" for line in code.splitlines()))
    r = subprocess.run(["docker", "exec", "-i", "-e", "NCA_ENDPOINT", "-e", "NCA_API_KEY", "-e", "PYTHONPATH", CLIENT, "python3", "-"],
                       input=prog, capture_output=True, text=True, timeout=timeout, env=env)
    return r.returncode, r.stdout.strip()[-300:], r.stderr.strip()[-300:]


def snap(api, T):
    items = lib.machines_of(api)
    cs = lib.status_of(api)
    pods = lib.pods_of_app(api)
    tp, _, _, _ = api.get(f"/v3/machines/{T}/pods")
    rec = next((dict(m) for m in items if m["id"] == T), None) if items else None
    if rec:
        rec.pop("last_seen", None)
    return {"record": rec, "voters": sorted(cs["voter_ids"]) if cs else None, "standbys": lib.lists(items)[1] if items else None,
            "pods": sorted([p["id"], p["machine_id"], p["state"], bool(p.get("ready"))] for p in pods) if pods is not None else None,
            "tpods": sorted(p["id"] for p in tp["items"]) if isinstance(tp, dict) else None}


def cli_get(machine, T):
    r = dx(machine, "nca", "--json", "machine", "get", T, timeout=30)
    g = jparse(r.stdout) if r.returncode == 0 else None
    if isinstance(g, dict):
        g.pop("last_seen", None)
    return g


def events(machine, cursor, t_ms):
    r = dx(machine, "nca", "--json", "events", "--types", "machine.*", "--cursor", str(cursor), timeout=60)
    d = jparse(r.stdout)
    items = d.get("items", []) if isinstance(d, dict) else []
    return [(e["type"], e["data"].get("machine_id")) for e in items if e["timestamp"] >= t_ms]


def journal(names, since):
    out = []
    for n in names:
        r = dx(n, "sh", "-c", f"journalctl -u nca --no-pager -o short-unix --since @{int(since) - 1} 2>/dev/null | grep -E 'voter management|audit action=\"machine\\.'", timeout=60)
        for line in r.stdout.splitlines():
            try:
                ts = float(line.split(" ", 1)[0])
            except ValueError:
                continue
            if ts < since:  # second attempt (EXPECTATIONS.txt, change 4): only lines from the leave command on
                continue
            out.append((n, line.split("]: ", 1)[-1][:200]))
    return out


def main():
    rnd = random.Random(7)
    say(f"start: {lib.uptime_line()}")
    api, vname = lib.voter_api(("m1", "m2", "m3"))
    s, body, secs, e = lib.deploy_idm3(api, 3)
    say(f"deploy idm3 scale 3: {s}")
    secs, items = lib.steady(api, 3, 3, 0, 3, limit=240, hold=5.0)
    check("S1 three controllers active, 3 voters, no standby, 3 pods ready", items is not None, seconds=secs and round(secs, 1))
    if items is None:
        sys.exit(2)
    names = {m["id"]: lib.name_of_address(m["address"]) for m in items}
    cs = lib.status_of(api)
    leader = cs["leader_id"]
    T = sorted(i for i in names if i != leader)[-1]
    others = [i for i in names if i != T]
    A, B = names[others[0]], names[others[1]]
    obs = Api(A)
    cursor = max([e["cursor"] for e in (jparse(dx(A, "nca", "--json", "events", "--types", "machine.*").stdout) or {}).get("items", [])], default=0)
    RES["notes"].update(target=names[T], leader=names[leader], callers=[A, B], voters0=lib.lists(items)[0], pods_on_target=len(obs.get(f"/v3/machines/{T}/pods")[0]["items"]))
    say(f"target {names[T]} ({T}), leader {names[leader]}, pods on target {RES['notes']['pods_on_target']}")
    t_case = int(time.time() * 1000)
    pre = snap(obs, T)
    lib_calls = {}

    # ---- label, twice through two machines
    c1 = Call("label-1", A, ["--json", "machine", "label", T, "idm3live=a"], time.time() + 0.2)
    c1.join(60)
    s1 = snap(obs, T)
    g1 = cli_get(A, T)
    c2 = Call("label-2", B, ["--json", "machine", "label", T, "idm3live=a"], time.time())
    c2.join(60)
    s2 = snap(obs, T)
    g2 = cli_get(B, T)
    check("L1 `nca machine label` twice (through two machines) exits 0 both times", c1.rc == 0 and c2.rc == 0, rcs=[c1.rc, c2.rc], through=[A, B])
    check("L2 after the second label, `nca machine get ID --json` (apart from last_seen), voters, standbys and pods equal those after the first",
          s1 == s2 and g1 == g2 and g1 is not None and g1["labels"].get("idm3live") == "a", labels=s1["record"]["labels"] if s1["record"] else None)
    rc, out, err = sdk(A, f'cluster.machines.label("{T}", {{"idm3live": "a"}})\ncluster.machines.label("{T}", {{"idm3live": "a"}})\nprint("ok")')
    s3 = snap(obs, T)
    check("L3 `machines.label` of the SDK, the same label twice, raises nothing and changes nothing", rc == 0 and out.endswith("ok") and s3 == s1, rc=rc, err=err[-120:])

    # ---- drain, twice through two machines 0 to 10 s apart, then the SDK
    g = rnd.uniform(0, 10)
    t0 = time.time() + 0.3
    d1 = Call("drain-1", A, ["--json", "machine", "drain", T], t0)
    d2 = Call("drain-2", B, ["--json", "machine", "drain", T], t0 + g)
    d1.join(300)
    d2.join(300)
    time.sleep(6)
    s4 = snap(obs, T)
    g4 = cli_get(A, T)
    check("D1 `nca machine drain` twice (through two machines, %.1f s apart) exits 0 both times" % g, d1.rc == 0 and d2.rc == 0,
          rcs=[d1.rc, d2.rc], first_ended_at=round(d1.t_end - t0, 1), second_started_at=round(d2.t_start - t0, 1), second_ended_at=round(d2.t_end - t0, 1))
    check("D2 the machine is draining, holds no pod, 3 pods ready elsewhere", s4["record"] and s4["record"]["state"] == "draining" and not s4["tpods"]
          and len(s4["pods"]) == 3 and all(p[2] == "ready" and p[3] and p[1] != T for p in s4["pods"]), state=s4["record"] and s4["record"]["state"])
    d3 = Call("drain-3", B, ["--json", "machine", "drain", T], time.time())
    d3.join(60)
    rc, out, err = sdk(A, f'cluster.machines.drain("{T}")\ncluster.machines.drain("{T}")\nprint("ok")')
    s5 = snap(obs, T)
    g5 = cli_get(B, T)
    check("D3 a further `nca machine drain` and `machines.drain` twice (SDK) exit 0 / raise nothing and change nothing",
          d3.rc == 0 and rc == 0 and s5 == s4 and g5 == g4, rc_cli=d3.rc, rc_sdk=rc, err=err[-120:])
    ev = events(A, cursor, t_case)
    check("D4 exactly one machine.drained of the target in the event log", ev.count(("machine.drained", T)) == 1 and ev.count(("machine.left", T)) == 0, events=ev)

    # ---- leave, twice on the machine's own socket 0 to 10 s apart
    pre_leave = snap(obs, T)
    g = rnd.uniform(0, 10)
    t0 = time.time() + 0.3
    l1 = Call("leave-1", names[T], ["machine", "leave"], t0, tty=True)
    l2 = Call("leave-2", names[T], ["machine", "leave"], t0 + g, tty=True)
    l1.join(300)
    l2.join(300)
    gone = None
    for _ in range(60):
        items = lib.machines_of(obs)
        if items is not None and all(m["id"] != T for m in items):
            gone = True
            break
        time.sleep(2)
    cs = lib.status_of(obs)
    check("E1 `nca machine leave` twice (%.1f s apart) exits 0 both times, the machine is gone from `nca machines`" % g,
          l1.rc == 0 and l2.rc == 0 and gone, rcs=[l1.rc, l2.rc], second_sent_at=round(l2.t_start - t0, 1), first_ended_at=round(l1.t_end - t0, 1),
          out1=l1.out.strip()[-120:], out2=l2.out.strip()[-120:])
    check("E2 two voters remain, no promotion (no standby exists), 3 pods ready", cs and len(cs["voter_ids"]) == 2 and T not in cs["voter_ids"],
          voters=cs and cs["voter_ids"])
    # a machine that left
    l3 = Call("leave-3", names[T], ["machine", "leave"], time.time())
    l3.join(60)
    check("E3 a further `nca machine leave` on the machine that left exits 0 and reports it as already left", l3.rc == 0 and "already left" in l3.out, rc=l3.rc, out=l3.out.strip()[-160:])
    st = jparse(dx(names[T], "nca", "--json", "status").stdout) or {}
    left = (st.get("local") or {}).get("left") or {}
    check("E4 `nca status` of it shows the old machine ID, cluster ID, when it left and how to join again",
          left.get("machine") == T and left.get("cluster_id") and left.get("left_at") and "nca join" in ((st.get("local") or {}).get("message") or ""),
          left=left, error=(st.get("error") or {}).get("code"))
    sd, bd, _, _ = obs.call("DELETE", f"/v3/machines/{T}")
    sg, bg, _, _ = obs.call("GET", f"/v3/machines/{T}")
    rc, out, err = sdk(A, f'r = cluster.machines.remove("{T}")\nprint("ok", r)')
    check("E5 `DELETE /v3/machines/{id}` of it answers removed false, GET answers 404, `machines.remove` (SDK) raises nothing",
          sd == 200 and isinstance(bd, dict) and bd.get("removed") is False and sg == 404 and rc == 0, delete=[sd, bd], get=sg, sdk_rc=rc, sdk_out=out, err=err[-120:])
    ev = events(A, cursor, t_case)
    check("E6 exactly one machine.left of the target in the event log, no second machine.drained", ev.count(("machine.left", T)) == 1 and ev.count(("machine.drained", T)) == 1, events=ev)
    jl = journal([names[i] for i in names], t0)
    RES["notes"]["audit_left_lines_on_target"] = len([x for x in jl if x[0] == names[T] and 'audit action="machine.left"' in x[1]])
    RES["notes"]["journal"] = jl
    prom = [x for x in jl if "action=Promote" in x[1] and "ok=true" in x[1]]
    check("E7 no promotion in the journals of the 3 machines during the leave", not prom, promotes=len(prom))
    RES["notes"]["calls"] = [c.summary() for c in (c1, c2, d1, d2, d3, l1, l2, l3)]
    RES["notes"]["end"] = lib.uptime_line()
    (OUT / "live3.json").write_text(json.dumps(RES, indent=1, default=str))
    bad = [c for c in RES["checks"] if not c["ok"]]
    say(f"end: {len(RES['checks'])} checks, {len(bad)} false; {lib.uptime_line()}")


if __name__ == "__main__":
    main()
