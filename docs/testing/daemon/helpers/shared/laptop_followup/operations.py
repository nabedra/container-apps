#!/usr/bin/env python3
"""Live recovery and resource checks in an owner-isolated three-VM scratch fleet."""

import argparse
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time

from probes import Lab, attempt, now


def command(fleet, machine, *args, check=True):
    return fleet.exec(machine, "nca", "--json", *args, check=check)


def runtime_identifiers(lab, fleet, app):
    return {key: (machine, cid, fleet.exec(machine, "docker", "inspect", cid,
                                         "--format", "{{.State.StartedAt}}").stdout.strip())
            for key, (machine, cid) in lab.containers(fleet, app).items()}


def reinstall(lab):
    app, fleet = "fu-reinstall", lab.fleet()
    lab.app(fleet, app, [lab.pod(replicas=3)])
    try:
        lab.ready(fleet, app, 3)
        baseline = runtime_identifiers(lab, fleet, app)
        original = {name: (row["id"], row["block"]) for name, row in fleet.members().items()}
        revision = fleet.driver.request("GET", "/v1/status")["revision"]
        lab.begin(replica_identity=baseline, roster=original, revision=revision)
        for machine in fleet.hosts:
            fleet.exec(machine, "nca", "install")
            fleet.exec(machine, "systemctl", "restart", "nca.service")
            fleet.driver.conn.close()
            lab.wait(fleet.all_ready, "healthy fleet after reinstall", 45)
        assert baseline == runtime_identifiers(lab, fleet, app)
        assert original == {name: (row["id"], row["block"]) for name, row in fleet.members().items()}
        assert fleet.driver.request("GET", "/v1/status")["revision"] == revision
        lab.observe(same_container_start_time=True, same_machine_identity=True, same_revision=True)
        return ("Same-version reinstall and restart on three real systemd machines preserved the three running Docker IDs, "
                "start timestamps, roster and blueprint revision. The patch-build, larger and control cohorts remain open."), "partial_pass"
    finally:
        lab.remove(fleet, app)


def drain(lab):
    app, fleet, machine = "fu-drain", lab.fleet(), "m2"
    lab.app(fleet, app, [lab.pod(replicas=3, lifecycle={"grace_period": "10s", "drain_timeout": "15s"})])
    ident = fleet.members()[machine]["id"]
    issued = False
    try:
        initial = lab.ready(fleet, app, 3)
        assert any(row["machine_id"] == ident for row in initial)
        untouched = {k:v for k,v in runtime_identifiers(lab, fleet, app).items() if v[0] != machine}
        lab.begin(worker=ident, initial=[(r["id"],r["machine_id"]) for r in initial])
        command(fleet, "m1", "machine", "drain", ident)
        issued = True
        fleet.exec(machine, "systemctl", "restart", "nca.service")

        def converged():
            rows = lab.records(fleet, app)
            return rows if len(rows) == 3 and all(r["machine_id"] != ident and r["status"] in ("Ready", "Running") for r in rows) else None

        rows = lab.wait(converged, "three Ready elsewhere after resumed drain", 105)
        final = runtime_identifiers(lab, fleet, app)
        assert all(final.get(k) == v for k,v in untouched.items())
        state = fleet.members()[machine]["state"]
        assert state.lower() == "draining" and all(v[0] != machine for v in final.values())
        lab.observe(final=[(r["id"],r["machine_id"]) for r in rows], state=state, unchanged=untouched)
        return ("Daemon restart during one stateless drain left its intent committed, displaced pod Ready on a different "
                "machine and the untouched Docker identities intact. Shared stateful volumes and seeded interruptions remain open."), "partial_pass"
    finally:
        if issued:
            command(fleet, "m1", "machine", "uncordon", ident, check=False)
        lab.remove(fleet, app)


def runtime_restart(lab, host_boot=False):
    name = "fu-boot" if host_boot else "fu-runtime"
    fleet, machine = lab.fleet(), "m3"
    lab.app(fleet, name, [lab.pod(replicas=3, host=machine)])
    try:
        rows = lab.ready(fleet, name, 3)
        before = runtime_identifiers(lab, fleet, name)
        before_pid = fleet.exec(machine, "systemctl", "show", "-p", "MainPID", "--value", "nca.service").stdout.strip()
        lab.begin(machine=machine, allocations=before, initial_pid=before_pid)
        started = time.monotonic()
        if host_boot:
            subprocess.run(["docker", "restart", "-t", "5", fleet.container(machine)], check=True,
                           stdout=subprocess.DEVNULL, timeout=30)
            lab.wait(fleet.all_ready, "rebooted machine reachable", 85)
        else:
            fleet.exec(machine, "systemctl", "restart", "docker.service")
            after_pid = fleet.exec(machine, "systemctl", "show", "-p", "MainPID", "--value", "nca.service").stdout.strip()
            assert before_pid == after_pid and int(after_pid) > 0
        lab.wait(lambda: len(lab.containers(fleet,name)) == 3, "three workload containers after restart", 75)
        final = lab.ready(fleet, name, 3)
        assert {r["id"] for r in rows} == {r["id"] for r in final}
        assert len(runtime_identifiers(lab, fleet, name)) == 3
        lab.observe(ready_count=3, elapsed_s=time.monotonic()-started, runtime=runtime_identifiers(lab, fleet, name))
        scope = "reachable voter VM reboot" if host_boot else "nested Docker engine restart with the daemon PID unchanged"
        return (f"Three stateless allocations were Ready again after one {scope}. The exact five-role, stateful or down-window "
                "cohorts and the independent control remain open."), "partial_pass"
    finally:
        lab.remove(fleet, name)


def persistent(lab, boot_fence=False):
    name = "fu-stateful-fence" if boot_fence else "fu-volume"
    fleet, machine = lab.fleet(), "m3"
    data = b"followup-stable-payload\n" * 1024
    digest = hashlib.sha256(data).hexdigest()
    pod = lab.pod(host=machine, mounts=[{"volume":"data", "path":"/data"}])
    lab.app(fleet, name, [pod], volumes=[{"name":"data", "type":"persistent", "scope":"pod", "retain":False}])
    try:
        row = lab.ready(fleet, name, 1)[0]
        _, cid = lab.containers(fleet, name)[row["id"]]
        fleet.exec(machine,"docker","exec","-i",cid,"sh","-ec","cat >/data/identity; sync",data=data.decode())
        assert lab.exec_on(fleet,row,"sha256sum","/data/identity").split()[0] == digest
        lab.begin(placement=row["machine_id"], allocation=row["id"], payload_sha256=digest, payload_bytes=len(data))
        if boot_fence:
            fleet.exec(machine,"systemctl","stop","nca.service")
            fleet.exec(machine,"docker","stop","-t","3",cid)
            fleet.exec(machine,"systemctl","start","nca.service")
        else:
            fleet.exec(machine, "systemctl", "restart", "nca.service")
            command(fleet,"m1","pod","restart",f"{name}/web")
        lab.wait(lambda: lab.exec_on(fleet,row,"sha256sum","/data/identity").split()[0] == digest,
                 "original persistent-volume checksum", 75)
        after = lab.ready(fleet,name,1)[0]
        assert after["machine_id"] == row["machine_id"] and after["id"] == row["id"]
        lab.observe(payload_sha256=digest, same_machine=True, one_running=True, runtime=runtime_identifiers(lab,fleet,name))
        operation = ("starting the daemon with its previous Docker process stopped." if boot_fence else
                     "a daemon restart and ordinary pod restart.")
        suffix = ("Quorum was available. No-quorum and force-removal variants remain open." if boot_fence else
                  "The two-ordinal repeat, additional runtime operations, hostpath and altered control remain open.")
        return (f"The single stateful ordinal recovered with the same home machine and exact byte checksum after {operation} {suffix}",
                "partial_pass")
    finally:
        fleet.exec(machine,"systemctl","start","nca.service",check=False)
        lab.remove(fleet,name)


def stale(lab):
    app, fleet, machine = "fu-stale", lab.fleet(), "m3"
    lab.app(fleet, app, [lab.pod(replicas=2)])
    isolated = False
    try:
        initial = lab.ready(fleet, app, 2)
        actual_machine = lab.member_name(fleet, initial[-1]["machine_id"])
        if actual_machine == "m1":
            actual_machine = next((lab.member_name(fleet,r["machine_id"]) for r in initial
                                   if lab.member_name(fleet,r["machine_id"]) != "m1"), None)
        machine = lab.require(actual_machine, "need one workload on a non-client VM")
        baseline = runtime_identifiers(lab,fleet,app)
        targeted = {k:v for k,v in baseline.items() if v[0]==machine}
        lab.begin(stopped_daemon=machine, container_ids=targeted)
        fleet.exec(machine,"systemctl","stop","nca.service")
        isolated = True
        assert all(lab.containers(fleet,app).get(k)==v[:2] for k,v in targeted.items())
        fleet.driver.delete(app)
        assert all(lab.containers(fleet,app).get(k)==v[:2] for k,v in targeted.items())
        started = time.monotonic()
        fleet.exec(machine,"systemctl","start","nca.service")
        isolated = False
        lab.wait(lambda: all(k not in lab.containers(fleet,app) for k in targeted), "stale copy removed after reconnect", 85)
        lab.observe(copies_removed=len(targeted), reconnect_to_cleanup_s=time.monotonic()-started)
        return ("An old Docker allocation remained while its own daemon was disconnected, then disappeared after its daemon "
                "rejoined with the changed desired state. The independent DNS/ingress and still-current control remain open."), "partial_pass"
    finally:
        if isolated:
            fleet.exec(machine,"systemctl","start","nca.service",check=False)
        lab.remove(fleet,app)


def ingress(lab):
    fleet, app = lab.fleet(), "fu-caddy"
    domain = "followup-route.live.test"
    pod = lab.pod(image=lab.nginx, command=["nginx","-g","daemon off;"], ports=[80],
                  readiness={"type":"http","port":80,"path":"/","interval":"1s"})
    lab.app(fleet,app,[pod],routes=[{"name":"web","domain":domain,"target":"web:80","https":False}])

    def http_answers():
        for endpoint in fleet.hosts.values():
            conn = http.client.HTTPConnection(endpoint, 80, timeout=2)
            try:
                conn.request("GET","/",headers={"Host":domain})
                response=conn.getresponse()
                body=response.read()
                if response.status==200:
                    return endpoint, hashlib.sha256(body).hexdigest()
            except OSError:
                pass
            finally:
                conn.close()
        return None

    try:
        lab.ready(fleet,app,1)
        before=lab.wait(http_answers,"ordinary ingress returns 200",40)
        machine=next(m for m,endpoint in fleet.hosts.items() if endpoint==before[0])
        old=fleet.exec(machine,"docker","inspect","--format","{{.Id}}","nca-caddy").stdout.strip()
        lab.begin(proxy=machine, previous_container=old, response_sha256=before[1])
        fleet.exec(machine,"docker","rm","-f","nca-caddy")
        started=time.monotonic()
        after=lab.wait(http_answers,"HTTP restored after removing proxy",75)
        assert before == after
        new=fleet.exec(machine,"docker","inspect","--format","{{.Id}}","nca-caddy").stdout.strip()
        assert new and new != old
        lab.observe(proxy_recreated=True, container=new, elapsed_s=time.monotonic()-started)
        return ("Ordinary product route returned the same 200 body through a new Caddy container after explicit removal. "
                "Offline, failed configuration post, and every ingress-peer case remain open."), "partial_pass"
    finally:
        lab.remove(fleet,app)


def churn(lab):
    from perf_cluster import process_sample
    fleet, app=lab.fleet(),"fu-churn"
    def sample():
        return {m:{"rss_usage":process_sample(fleet,m),"state_bytes":int(fleet.exec(m,"stat","-c","%s","/var/lib/nca/state.db").stdout)}
                for m in fleet.hosts}
    initial=sample()
    for cycle in range(2):
        lab.app(fleet,app,[lab.pod("one",2),lab.pod("two",2)],jobs=[{"name":"unit","image":lab.busybox,
                                                              "command":["sh","-c","exit 0"]}])
        try:
            original=[*lab.ready(fleet,app,2,"one"),*lab.ready(fleet,app,2,"two")]
            if cycle==0:
                lab.begin(repetitions=2, first_hosts=sorted({r["machine_id"] for r in original}), initial=initial)
            for pod in ("one","two"):
                fleet.driver.request("POST",f"/v1/apps/{app}/pods/{pod}:scale",{"replicas":4})
                lab.ready(fleet,app,4,pod)
            for pod in ("one","two"):
                fleet.driver.request("POST",f"/v1/apps/{app}/pods/{pod}:restart",{})
            run=fleet.driver.request("POST",f"/v1/apps/{app}/jobs",{"name":"unit","image":lab.busybox,
                                                                     "command":["sh","-c","exit 0"]})
            lab.observe(cycle=cycle,run_submitted=run.get("id",run.get("run")))
        finally:
            clean=lab.remove(fleet,app)
        lab.observe(cycle=cycle,native_runtime_cleanup=clean,after=sample())
    return ("Two small real workload churn cycles performed applies and scales, and captured daemon RSS and state-file sizes. "
            "The required 40-cycle soak and whole resource/control matrix remain open."), "partial_pass"


def limited_cpu(lab):
    fleet,app=lab.fleet(),"fu-cpu"
    spin=["sh","-ec","for worker in 1 2 3 4; do yes >/dev/null & done; wait"]
    a=lab.pod("a",host="m2",command=spin,resources={"requests":{"cpu":.25,"memory":"32Mi"},
                                                 "limits":{"cpu":.5,"memory":"32Mi"}})
    b=lab.pod("b",host="m2",command=spin,resources={"cpu":1.,"memory":"32Mi"})
    lab.app(fleet,app,[a,b])
    try:
        rows=[lab.ready(fleet,app,1,name)[0] for name in ("a","b")]
        lab.begin(observed_quotas=[lab.exec_on(fleet,row,"cat","/sys/fs/cgroup/cpu.max") for row in rows])
        def sample(row):
            stat=dict(line.split() for line in lab.exec_on(fleet,row,"cat","/sys/fs/cgroup/cpu.stat").splitlines())
            return (time.monotonic(),int(stat["usage_usec"]),int(stat["nr_throttled"]))
        previous=[sample(row) for row in rows]
        for window in range(2):
            time.sleep(10)
            current=[sample(row) for row in rows]
            cores=[(u-pu)/(t-pt)/1e6 for (t,u,count),(pt,pu,old_count) in zip(current,previous)]
            throttled=[count-old_count for (t,u,count),(pt,pu,old_count) in zip(current,previous)]
            lab.observe(window=window,used_cores=cores,throttled_periods=throttled)
            assert .4 <= cores[0] <= .525 and .8 <= cores[1] <= 1.05 and throttled[0]>0
            previous=current
        return ("Both actual cgroups respected their 0.5/1.0-core limits in two independent ten-second windows. "
                "The 60-second run and no-limit control remain open."), "partial_pass"
    finally:
        lab.remove(fleet,app)


def log_cap(lab):
    fleet, app=lab.fleet(),"fu-log-cap"
    command_line=["sh","-ec","yes ordinary-followup-line | head -c 62914560; echo followup-terminal-line; sleep 600"]
    lab.app(fleet,app,[lab.pod(host="m3",command=command_line)])
    try:
        row=lab.ready(fleet,app,1)[0]
        machine,cid=lab.containers(fleet,app)[row["id"]]
        inspection=fleet.exec(machine,"docker","inspect",cid,"--format", "{{json .HostConfig.LogConfig}} {{.LogPath}}").stdout.strip()
        details, _, log=inspection.partition("} ")
        config=json.loads(details+"}")
        lab.begin(log_policy=config,container=cid)

        def written():
            result=fleet.exec(machine,"docker","logs","--tail","1",cid,check=False)
            return "followup-terminal-line" in result.stdout

        lab.wait(written,"terminal marker after 60 MiB of ordinary log output",35)
        sizes=fleet.exec(machine,"sh","-c",'for log in "$1" "$1".*; do test ! -f "$log" || stat -c %s "$log"; done',"sh",log).stdout.splitlines()
        lengths=list(map(int,sizes))
        lab.observe(written_input_bytes=62_914_560,allocated_log_bytes=lengths,terminal_marker=True)
        assert lengths and sum(lengths)<=55*1024**2
        return ("A live container emitted over 60 MiB and retained its last marker while the aggregate Docker log stayed below 55 MiB. "
                "The 1 GiB population, CLI/delete checks and unbounded control remain open."), "partial_pass"
    finally:
        lab.remove(fleet,app)


CASES = [
    ("REC-002","same-version real systemd reinstall","Docker identities and committed roster/revision persist",reinstall),
    ("REC-009","stateless drain across local daemon restart","Drain remains Draining, moves only targeted instance",drain),
    ("REC-013","three real stateless allocations across nested Docker restart","Each allocation returns once while daemon PID is stable",runtime_restart),
    ("REC-015","three real stateless allocations across reachable voter VM reboot","Each allocation returns Ready after host reboot",lambda lab: runtime_restart(lab, True)),
    ("REC-016","stateful cold daemon start with quorum available","One persistent ordinal with its original checksum and home",lambda lab: persistent(lab, True)),
    ("REC-018","stale container cleanup across own daemon reconnection","Old live Docker ID disappears when released view is received",stale),
    ("REC-019","regeneration after removing the live Caddy container","Same HTTP200 body from a new proxy container",ingress),
    ("REC-020","stateful checksum across daemon and ordinary pod restart","Same data and ordinal on same machine",persistent),
    ("RES-001","small two-cycle live workload churn","Real applies, scales, restart requests and paired resource collection",churn),
    ("RES-013","bounded CPU load on exact two container limits","Window usage and throttling counters satisfy limit tolerances",limited_cpu),
    ("RES-015","60 MiB ordinary live container log","Last marker remains and aggregate Docker storage is within 55 MiB",log_cap),
]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state",type=Path)
    parser.add_argument("--ids",nargs="*")
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[6]
    sys.path.insert(0,str(root/"scripts/live"))
    evidence=root/"docs/testing/daemon/evidence/laptop-followup"
    lab=Lab(args.state,evidence)
    for record,scenario,oracle,callback in CASES:
        if not args.ids or record in args.ids:
            attempt(lab,record,scenario,oracle,callback,evidence/"perf-scale.jsonl")


if __name__=="__main__":
    main()
