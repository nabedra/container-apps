#!/usr/bin/env python3
"""Ordinary lifecycle and cgroup observations in the private follow-up fixture."""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import ssl
import sys
import time

from extra import fresh_machine, remove_machine
from operations import command
from probes import Lab, attempt


def uninstall(lab):
    fleet, machine = lab.fleet(), "m4"
    original = fleet.members()

    def net():
        links=json.loads(fleet.exec(machine,"ip","-j","link","show").stdout)
        return {
            "devices": sorted(link["ifname"] for link in links),
            "nft_tables": fleet.exec(machine,"nft","list","tables",check=False).stdout.splitlines(),
            "engine_networks": fleet.exec(machine,"docker","network","ls","--format","{{.Name}}").stdout.splitlines(),
        }

    ident = None
    try:
        ident = json.loads(fresh_machine(lab,machine,"172.31.234.14").stdout)["machine"]
        def network_ready():
            snapshot=net()
            return snapshot if "nca" in snapshot["engine_networks"] else None
        before = lab.wait(network_ready,"ordinary joined host network",40)
        lab.begin(member=ident,before=before,original_members=sorted(original))
        command(fleet,"m1","machine","drain",ident)
        command(fleet,"m1","machine","leave",ident)
        lab.wait(lambda: machine not in fleet.members(),"member removed",30)
        fleet.exec(machine,"nca","uninstall")
        after = net()
        lab.observe(post_uninstall=after)
        assert not any(name.startswith("nca") for name in after["devices"] + after["engine_networks"])
        assert not any(" nca" in name for name in after["nft_tables"])
        return ("The enrolled scratch host left and uninstall removed its product network, devices and nftables. "
                "The ingress-enabled peer-route and skipped-uninstall control remain open."),"partial_pass"
    finally:
        if ident and machine in fleet.members():
            command(fleet,"m1","machine","leave",ident,check=False)
        remove_machine(fleet,machine)


def http_status(host, domain):
    conn=http.client.HTTPConnection(host,80,timeout=2)
    try:
        conn.request("GET","/",headers={"Host":domain})
        response=conn.getresponse()
        response.read()
        return response.status
    except OSError:
        return None
    finally:
        conn.close()


def app_delete(lab):
    fleet, app, domain = lab.fleet(), "fu-clean-app", "cleanup-followup.live.test"
    web = lab.pod(image=lab.nginx, command=["nginx","-g","daemon off;"], ports=[80], grace_period="5s",
                  readiness={"type":"http","port":80,"path":"/","interval":"1s"},
                  mounts=[{"volume":"data","path":"/data"}])
    lab.app(fleet,app,[web],volumes=[{"name":"data","type":"persistent","scope":"pod","retain":False}],
            routes=[{"name":"web","domain":domain,"target":"web:80","https":False}])
    try:
        row=lab.ready(fleet,app,1)[0]
        machine,cid=lab.containers(fleet,app)[row["id"]]
        host=lab.wait(lambda: next((host for host in fleet.hosts.values()
                                   if http_status(host,domain)==200),None),"route returns 200",40)
        mount=json.loads(fleet.exec(machine,"docker","inspect",cid,"--format","{{json .Mounts}}").stdout)
        source=next(entry["Source"] for entry in mount if entry["Destination"]=="/data")
        assert source.startswith("/var/lib/nca/")
        assert fleet.exec(machine,"test","-d",source).returncode==0
        lab.begin(route=domain,http_status=200,instance=row["id"],machine=machine,mount=source)
        fleet.driver.delete(app)
        start=time.monotonic()
        gone_route=gone_volume=gone_container=None
        for _ in range(66):
            elapsed=time.monotonic()-start
            status=http_status(host,domain)
            if status is not None and status!=200 and gone_route is None:
                gone_route=elapsed
            if fleet.exec(machine,"test","-d",source,check=False).returncode!=0 and gone_volume is None:
                gone_volume=elapsed
            if not lab.containers(fleet,app) and gone_container is None:
                gone_container=elapsed
            lab.observe(after_ack_s=elapsed,route_status=status,container_removed=gone_container,volume_removed=gone_volume)
            if None not in (gone_route,gone_volume,gone_container) or elapsed>65:
                break
            time.sleep(1)
        assert gone_route is not None and gone_route<=5
        assert gone_volume is not None and gone_volume<=65 and gone_container is not None
        return ("An actual app delete removed its serving route within 5 s and its runtime container plus non-retained "
                "data within 65 s. The multi-machine DNS, overlay, firewall and negative matrix remains open."),"partial_pass"
    finally:
        lab.remove(fleet,app)


def memory_limit(lab):
    fleet, app, machine = lab.fleet(), "fu-memory", "m2"
    lab.require((lab.state/"python-image").exists(),"local Python fixture digest has not been warmed")
    image = (lab.state/"python-image").read_text().strip()
    script = (
        "import pathlib,time\n"
        "while not pathlib.Path('/tmp/run').exists(): time.sleep(.1)\n"
        "blocks=[]\n"
        "for _ in range(6):\n"
        " block=bytearray(16*1024*1024)\n"
        " block[::4096]=b'x'*(len(block)//4096)\n"
        " blocks.append(block)\n"
        " time.sleep(1)"
    )
    resources={"cpu": .20, "memory":"64Mi"}
    subject=lab.pod("subject",host=machine,image=image,command=["python","-c",script],resources=resources)
    sibling=lab.pod("idle",host=machine,resources=resources)
    lab.app(fleet,app,[subject,sibling])
    try:
        row=lab.ready(fleet,app,1,"subject")[0]
        idle=lab.ready(fleet,app,1,"idle")[0]
        runtime=lab.containers(fleet,app)
        cid=runtime[row["id"]][1]
        sibling_cid=runtime[idle["id"]][1]
        pid=fleet.exec(machine,"systemctl","show","-p","MainPID","--value","nca.service").stdout.strip()
        configured=int(fleet.exec(machine,"docker","inspect",cid,"--format","{{.HostConfig.Memory}}").stdout)
        assert configured==64*1024**2
        lab.begin(alloc=row["id"],container=cid,memory_bytes=configured,allocation_step_bytes=16*1024**2,
                  max_steps=6,idle_container=sibling_cid)
        start=int(time.time())
        lab.exec_on(fleet,row,"touch","/tmp/run")
        time.sleep(7)
        raw=fleet.exec(machine,"docker","events","--filter",f"container={cid}","--since",str(start),
                       "--until",str(int(time.time())),"--format","{{json .}}").stdout.splitlines()
        lifecycle=[(r["Action"],r["Actor"]["Attributes"].get("exitCode"),r["timeNano"])
                   for r in map(json.loads,raw)]
        after=fleet.exec(machine,"systemctl","show","-p","MainPID","--value","nca.service").stdout.strip()
        idle_running=fleet.exec(machine,"docker","inspect",sibling_cid,"--format","{{.State.Running}} {{.RestartCount}}").stdout.strip()
        lab.observe(container_events=lifecycle,daemon_pid_unchanged=after==pid,idle_state=idle_running)
        assert any(action=="oom" for action,_,_ in lifecycle)
        assert any(action=="die" and status=="137" for action,status,_ in lifecycle)
        assert after==pid and idle_running=="true 0"
        return ("A real 64 MiB container emitted kernel OOM and Docker exit 137. The idle peer and daemon survived "
                "with unchanged identities. Job/event liveness, peak sampling and modified control remain open."),"partial_pass"
    finally:
        lab.remove(fleet,app)


def retained(lab):
    fleet, stem = lab.fleet(), "fu-retained"
    originals={}
    try:
        for index,machine in enumerate(("m2","m3")):
            app=f"{stem}-{index}"
            pod=lab.pod(host=machine,mounts=[{"volume":"data","path":"/data"}])
            lab.app(fleet,app,[pod],volumes=[{"name":"data","type":"persistent","scope":"pod","retain":True}])
            row=lab.ready(fleet,app,1)[0]
            cid=lab.containers(fleet,app)[row["id"]][1]
            lab.exec_on(fleet,row,"dd","if=/dev/zero","of=/data/proof","bs=1024","count=1024")
            mounts=json.loads(fleet.exec(machine,"docker","inspect",cid,"--format","{{json .Mounts}}").stdout)
            source=next(m["Source"] for m in mounts if m["Destination"]=="/data")
            assert source.startswith("/var/lib/nca/")
            digest=fleet.exec(machine,"sha256sum",source+"/proof").stdout.split()[0]
            assert digest==hashlib.sha256(bytes(1024**2)).hexdigest()
            originals[app]=(machine,source,digest)
        lab.begin(two_retained_volumes=originals)
        for app in originals:
            fleet.driver.delete(app)
        lab.wait(lambda: all(not lab.containers(fleet,app) for app in originals),"released workload containers",45)
        for app,(machine,source,digest) in originals.items():
            rows=json.loads(command(fleet,"m1","volumes","list","--app",app).stdout)
            data=fleet.exec(machine,"sha256sum",source+"/proof",check=False).stdout
            lab.observe(app=app,home=machine,volumes=rows,payload_matches=data.startswith(digest))
            assert "data" in json.dumps(rows) and data.startswith(digest)
        first=list(originals)[0]
        command(fleet,"m1","volumes","delete",first+"/data")
        machine,source,_=originals[first]
        lab.wait(lambda: fleet.exec(machine,"test","-f",source+"/proof",check=False).returncode!=0,
                 "explicitly deleted data gone",40)
        second=list(originals)[1]
        other,source,digest=originals[second]
        assert fleet.exec(other,"sha256sum",source+"/proof").stdout.startswith(digest)
        lab.observe(first_removed=first,second_data_still_retained=second)
        return ("Both mounted 1 MiB volumes stayed listed after app deletion. Explicit deletion removed one file "
                "and the other remained byte-identical. The prescribed two-minute restart/leader matrix remains open."),"partial_pass"
    finally:
        for index in range(2):
            app=f"{stem}-{index}"
            lab.remove(fleet,app)
            command(fleet,"m1","volumes","delete",app+"/data",check=False)


def job_logs(lab, cleanup_case=False):
    os.environ["NCA_PERF_BATCH_IMAGE"]=lab.busybox
    import perf_batch
    fleet, app = lab.fleet(), ("fu-collect-job" if cleanup_case else "fu-job-tail")
    marker = "followup-terminal-marker"
    job = {"name":"write","image":lab.busybox,"command":["sh","-ec",
           f"yes followup-numbered-segment | head -c 3145728; echo; echo {marker}"]}
    perf_batch.APP=app
    watch = perf_batch.RuntimeWatch(fleet)
    try:
        lab.app(fleet,app,jobs=[job])
        runs=[fleet.driver.request("POST",f"/v1/apps/{app}/jobs",job)["id"] for _ in range(3 if cleanup_case else 1)]
        lab.begin(runs=runs,produced_bytes_per_run=3145728,terminal_marker=marker)
        current=lab.wait(lambda: watch.complete({key:0 for key in runs}),"all log jobs run and exit",28)
        hosts={key:current[key][1] for key in runs}

        def stopped():
            return {machine:fleet.exec(machine,"docker","ps","-a","--filter","label=nca.alloc",
                                       "--format",'{{.Label "nca.alloc"}}').stdout.splitlines()
                    for machine in fleet.hosts}

        lab.wait(lambda: not any(item.startswith(app+"/") for rows in stopped().values() for item in rows),
                 "no stopped native job containers left",35)
        for key in runs:
            holder=hosts[key]
            reader=next(m for m in fleet.hosts if m!=holder)
            client=http.client.HTTPSConnection(fleet.hosts[reader],7400,
                context=ssl.create_default_context(cafile=lab.ca),timeout=10)
            try:
                client.request("GET",f"/v1/apps/{app}/jobs/{key}/logs",
                               headers={"Authorization":"Bearer "+os.environ["NCA_PERF_ADMIN"]})
                response=client.getresponse()
                content=response.read(1100000)
            finally:
                client.close()
            lab.observe(run=key,holder=holder,queried_voter=reader,status=response.status,bytes=len(content),
                        recorded_sha256=hashlib.sha256(content).hexdigest(),
                        last=content[-100:].decode("utf-8","replace"))
            assert response.status==200 and abs(len(content)-1024**2)<=72
            assert content.decode().splitlines()[-1]==marker
        if cleanup_case:
            return ("Three native job containers were collected after successful exit while their retained logs stayed "
                    "readable. The image-retention and 30-rollout matrix remains open."),"partial_pass"
        return ("A completed 3 MiB job returned a 1 MiB terminal-marker tail from a different voter after Docker "
                "container removal. The 300-attempt count, age pruning and disabled control remain open."),"partial_pass"
    finally:
        watch.close()
        lab.remove(fleet,app)


CASES = [
    ("RES-004","ordinary enrolled machine uninstall","Product network, devices and nftables cleaned on exited member",uninstall),
    ("RES-007","ordinary route and non-retained app deletion","Route, runtime container and mounted data are removed within bounds",app_delete),
    ("RES-012","one lab-capped ordinary allocation workload","64 MiB cgroup produces OOM and exit 137 while colocated idle work survives",memory_limit),
    ("RES-014","three exited jobs stay readable after ordinary cleanup","Native containers disappear; all terminal log markers remain",lambda lab: job_logs(lab,True)),
    ("RES-018","two durable retained files across app removal","Both volumes are listed, and explicit deletion removes only the named volume",retained),
    ("RES-019","one live 3 MiB job's retained log through another voter","One MiB text tail includes terminal marker after container removal",job_logs),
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
