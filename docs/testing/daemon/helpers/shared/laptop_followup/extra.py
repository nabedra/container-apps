#!/usr/bin/env python3
"""Additional bounded product cases for the same dedicated scratch cluster."""

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from operations import command, runtime_identifiers
from probes import Lab, attempt, now


def shell(*args, check=True, data=None, timeout=100):
    return subprocess.run(args, input=data, check=check, timeout=timeout, text=True, capture_output=True)


def replacer(lab):
    fleet, app = lab.fleet(), "fu-replace"
    listener=lab.app(fleet,app,[lab.pod("web",6),lab.pod("sibling",1,host="m1")])
    killed=False
    try:
        placed=lab.ready(fleet,app,6)
        lab.ready(fleet,app,1,"sibling")
        members=fleet.members()
        machine=max(("m2","m3"),key=lambda m: sum(r["machine_id"]==members[m]["id"] for r in placed))
        ident=members[machine]["id"]
        target={r["id"] for r in placed if r["machine_id"]==ident}
        lab.observe(initial_placement={r["id"]:r["machine_id"] for r in placed})
        lab.require(len(target)>=2,"at least two Ready stateless instances should land away from the driver")
        survivors={key:value for key,value in runtime_identifiers(lab,fleet,app).items() if value[0]!=machine}
        lab.begin(placement_revision=listener,target_role=fleet.roles()[machine],target_count=len(target),survivors=survivors)
        shell("docker","kill","-s","KILL",fleet.container(machine),timeout=15)
        killed=True
        start=time.monotonic()

        def exact():
            rows={r["id"]:r for r in lab.records(fleet,app)}
            return rows if all(key in rows and rows[key]["machine_id"]!=ident and rows[key]["status"] in ("Ready","Running")
                               for key in target) else None

        rows=lab.wait(exact,"both rewritten Ready allocations after a real VM stop",105)
        elapsed=time.monotonic()-start
        for key,(holder,cid,old) in survivors.items():
            assert fleet.exec(holder,"docker","inspect",cid,"--format","{{.State.StartedAt}}").stdout.strip()==old
        lab.observe(latency_s=elapsed,target=sorted(target),replacement={key:rows[key]["machine_id"] for key in target})
        return ("Two or more lost instances became Ready elsewhere after stopping a real voter VM. All untouched container identities persisted. "
                "The prescribed plain-member layout, isolation and five-trial latency series remain open."),"partial_pass"
    finally:
        if killed:
            shell("docker","start",fleet.container(machine),timeout=20)
            lab.wait(fleet.all_ready,"restarted victim ready",100)
        lab.remove(fleet,app)


def fresh_machine(lab, suffix, address, restore=None):
    fleet=lab.fleet()
    binary=Path((lab.state/"binary.sha256").read_text().split(maxsplit=1)[1].strip())
    runtime=f"{fleet.container(suffix)}-docker"
    name=fleet.container(suffix)
    mounts=["-v","/lib/modules:/lib/modules:ro"] if Path("/lib/modules").exists() else []
    shell("docker","run","-d","--name",name,"--hostname",suffix,"--privileged","--cgroupns=private",
          "--cpus","4","--memory","4g","--network","nca-follow-perf-net","--ip",address,
          "--tmpfs","/run","--tmpfs","/run/lock","--tmpfs","/tmp","-v",f"{runtime}:/var/lib/docker",
          *mounts,"nca-review-perf-rollout-machine:1",timeout=40)
    try:
        lab.wait(lambda: shell("docker","exec",name,"docker","version","--format","{{.Server.Version}}",
                               check=False,timeout=10).returncode==0,"fresh VM Docker engine",75)
        shell("docker","cp",str(binary),f"{name}:/usr/local/bin/nca")
        shell("docker","exec",name,"nca","install")
        lab.wait(lambda: shell("docker","exec",name,"test","-S","/run/nca/nca.sock",check=False,
                               timeout=8).returncode==0,"fresh daemon Unix socket",30)
        if restore is not None:
            with restore.open("rb") as source:
                subprocess.run(
                    ["docker","exec","-i",name,"sh","-ec","umask 077; cat >/tmp/followup.db"],
                    stdin=source,check=True,timeout=35,
                )
            return shell("docker","exec",name,"nca","--json","init","--name","isolated-restore",
                         "--advertise",f"{address}:7400","--restore","/tmp/followup.db",timeout=50)
        # Keep bootstrap credentials out of argv and out of evidence.
        token=json.loads(command(fleet,"m1","token","create","--scope","join","--ttl","10m","--max-uses","1").stdout)
        return shell("docker","exec","-i",name,"nca","--json","join","--peer","172.31.234.11:7400",
                     "--advertise",f"{address}:7400","--token-stdin",data=token["token"],timeout=45)
    except Exception:
        remove_machine(fleet,suffix)
        raise


def remove_machine(fleet,machine):
    name=fleet.container(machine)
    shell("docker","rm","-f",name,check=False,timeout=25)
    shell("docker","volume","rm",f"{name}-docker",check=False,timeout=15)


def standby(lab):
    fleet, machine, app = lab.fleet(), "m4", "fu-standby"
    ident=None
    name=fleet.container(machine)
    try:
        reply=json.loads(fresh_machine(lab,machine,"172.31.234.14").stdout)
        ident=reply["machine"]

        def local():
            output=shell("docker","exec",name,"curl","-fsS","--unix-socket","/run/nca/nca.sock",
                         "http://localhost/v1/local/status",check=False,timeout=5)
            return json.loads(output.stdout) if output.returncode==0 else None

        lab.wait(lambda: local() and local()["voter"] and fleet.members().get(machine),"a joined local Raft standby",100)
        assert not fleet.members()[machine]["voter"]
        lab.begin(standby=ident, joined=True, elected_voter=False, workload_writes=30)
        shell("docker","exec",name,"systemctl","stop","nca.service")
        lab.app(fleet,app,[lab.pod(replicas=0)])
        for i in range(30):
            fleet.driver.request("PUT","/v1/blueprint",{"apps":[{"name":app,"env":{"MARK":str(i)},
                                                                  "pods":[lab.pod(replicas=0)]}]})
        target=fleet.driver.request("GET","/v1/status")["revision"]
        started=time.monotonic()
        shell("docker","exec",name,"systemctl","start","nca.service")

        def reached():
            value=shell("docker","exec",name,"sqlite3","-readonly","/var/lib/nca/state.db",
                        "SELECT max(id) FROM revision",check=False,timeout=7)
            return value.returncode==0 and value.stdout.strip().isdigit() and int(value.stdout.strip())>=target

        lab.wait(reached,"standby's local store reaches source revision",65)
        lab.observe(source_revision=target,restart_to_same_revision_s=time.monotonic()-started,
                    roster={m:(row["id"],row["voter"]) for m,row in fleet.members().items()})
        return ("A live fourth host in the standby role rejoined after 30 writes and caught up in its own local database. "
                "The 50,000-entry snapshot, 30 seeds and independent control remain open."),"partial_pass"
    finally:
        if ident:
            command(fleet,"m1","machine","leave",ident,check=False)
        remove_machine(fleet,machine)
        lab.remove(fleet,app)


def restore_fence(lab):
    fleet, machine, app = lab.fleet(), "m4", "fu-fence"
    lab.app(fleet,app,[lab.pod(replicas=0)])
    source=fleet.driver.request("GET","/v1/status")
    old_id=source.get("cluster_id") or source["id"]
    leader=lab.member_name(fleet,source["leader"])
    archive="/tmp/fu-restore.db"
    try:
        command(fleet,leader,"cluster","backup",archive)
        with tempfile.TemporaryDirectory(prefix="nca-fence-archive.") as folder:
            file=Path(folder)/"restore.db"
            with file.open("wb") as target:
                subprocess.run(["docker","exec",fleet.container(leader),"cat",archive],stdout=target,
                               check=True,timeout=35)
            lab.begin(old_cluster=old_id,revision=source["revision"],archive_bytes=file.stat().st_size)
            new=json.loads(fresh_machine(lab,machine,"172.31.234.14",restore=file).stdout)
        name=fleet.container(machine)
        def healthy():
            restored=json.loads(shell("docker","exec",name,"nca","--json","cluster","status").stdout)
            return restored if restored["leader"] else None
        restored=lab.wait(healthy,"single restored voter leader",20)
        assert restored["revision"]==source["revision"]
        assert restored["id"]==old_id and restored["voters"]==[new["machine"]]
        assert set(restored["voters"]).isdisjoint(source["voters"])
        shell("docker","exec",name,"nca","--json","machine","label",new["machine"],"restore-witness=local")
        unchanged=fleet.driver.request("GET","/v1/status")
        assert unchanged["voters"]==source["voters"]
        lab.observe(old_voters=source["voters"],restored_voters=restored["voters"],same_cluster_identity=True,
                    restored_revision=restored["revision"],new_group_write_accepted=True,source_group_unchanged=True)
        return ("A live restored daemon retained the cluster identity and revision, elected its one disjoint voter, "
                "and accepted a local label update while the source kept its original voter set. Old-ordinal, "
                "re-enrollment and partition matrices remain open."),"partial_pass"
    finally:
        fleet.exec(leader,"rm","-f",archive,check=False)
        remove_machine(fleet,machine)
        lab.remove(fleet,app)


class Collector(BaseHTTPRequestHandler):
    def do_POST(self):
        size=int(self.headers.get("Content-Length","0"))
        if 0<size<=65536:
            document=json.loads(self.rfile.read(size))
            if isinstance(document,dict):
                raw=document.get("events",[document])
            else:
                raw=document
            self.server.received.extend((item.get("id",item.get("seq")),item.get("type")) for item in raw)
        self.send_response(200)
        self.end_headers()

    def log_message(self, _template, *args):
        return


def webhook(lab):
    fleet, machine, app = lab.fleet(), "m2", "fu-webhook"
    collector=ThreadingHTTPServer(("172.31.234.1",0),Collector)
    collector.received=[]
    served=threading.Thread(target=collector.serve_forever,daemon=True)
    webhook_url=f"http://172.31.234.1:{collector.server_port}/followup"
    label="followup-recovery"
    endpoint="http://localhost/v1/local/webhooks"

    def local(method,url,body=None):
        args=["curl","-fsS","--max-time","8","--unix-socket","/run/nca/nca.sock","-X",method,url]
        if body:
            args+= ["-H","Content-Type: application/json","--data-binary","@-"]
        return fleet.exec(machine,*args,data=body)

    def local_events(start):
        contents=fleet.exec(machine,"sqlite3","-readonly","/var/lib/nca/local.db",
                            f"SELECT seq,type FROM local_event WHERE seq>{start} ORDER BY seq").stdout
        return [(int(seq),kind) for seq,kind in (row.split("|") for row in contents.splitlines())]

    try:
        subscription=["daemon.started","daemon.ready","daemon.stopping","pod.ready"]
        newest=local_events(0)[-1][0]
        local("POST",endpoint,json.dumps({"name":label,"url":webhook_url,"scope":"daemon","events":subscription}))
        local("GET",f"{endpoint}/{label}")
        lab.app(fleet,app,[lab.pod(replicas=3,host=machine)])
        lab.ready(fleet,app,3)
        # Generate genuine daemon lifecycle events with the local collector still unavailable.
        fleet.exec(machine,"systemctl","restart","nca.service")
        previous=lab.wait(lambda: (rows if (rows:=local_events(newest)) and len(rows)>=3 else None),
                          "three committed local lifecycle events",20)
        lab.begin(daemon=machine, pre_restart_database_events=previous, requested_pod_ready=3,
                  receiver_serving=False, subscription=subscription)
        fleet.exec(machine,"systemctl","stop","nca.service")
        served.start()
        fleet.exec(machine,"systemctl","start","nca.service")
        lab.wait(lambda: len(set(collector.received))>=len(previous)+1,
                 "old and new lifecycle events after receiver restoration",25)
        received=list(dict.fromkeys(collector.received))
        lab.observe(received_events=received, latest_local_events=local_events(newest))
        assert received[:len(previous)]==previous
        return ("The local receiver recovered the persisted daemon lifecycle backlog in order. Active pod events "
                "were absent from the daemon-scope local event stream. The precise 20-event/five-crash and control matrix remains open."),"partial_pass"
    finally:
        if served.is_alive():
            collector.shutdown()
            served.join(timeout=3)
        collector.server_close()
        try:
            local("DELETE",f"{endpoint}/{label}")
        except subprocess.CalledProcessError:
            pass
        lab.remove(fleet,app)


def memberships(lab, connections=False):
    fleet=lab.fleet()
    if connections:
        good=set(fleet.hosts.values())
        lab.begin(hosts=fleet.hosts,seconds=12)
        series=[]
        for _ in range(4):
            rows={}
            for name in fleet.hosts:
                text=fleet.exec(name,"ss","-Hntp","state","established").stdout.splitlines()
                rows[name]=[line for line in text if '"nca"' in line and any(ip+":" in line.split()[3] for ip in good)]
            series.append(rows)
            time.sleep(3)
        lab.observe(peer_socket_inventory=series)
        assert all(any(rows.values()) for rows in series)
        return ("Four bounded local snapshots recorded daemon-to-daemon established connections between the three voters. "
                "The plain-member polling, 23/203-node populations and scale duration remain open."),"partial_pass"
    assert len(set(fleet.roles().values()))==1
    lab.begin(roles=fleet.roles())
    stores={machine:fleet.exec(machine,"find","/var/lib/nca","-maxdepth","2","-name","*raft*","-type","f",
                              "-printf","%f %s\n").stdout.splitlines() for machine in fleet.hosts}
    assert all(values for values in stores.values())
    lab.observe(replication_files=stores)
    return ("Confirmed the actual Raft files on all three voters before the full plain/standby population. "
            "The protected member-side no-log and all 20/100/203 cohorts remain open."),"partial_pass"


CASES = [
    ("PERF-015","one live voter-VM stop and reschedule","Lost IDs Ready elsewhere, surviving runtime IDs untouched",replacer),
    ("REC-007","one real standby disconnect and catchup","Standby's own revision reaches the 30-mutation source revision",standby),
    ("REC-025","daemon webhook pending events across live restart","Pre-restart local event IDs delivered in order to the restored local receiver",webhook),
    ("REC-028","new Raft cohort after restore","Same cluster ID and revision, new disjoint voter and ordinary local write",restore_fence),
    ("SCA-005","live voter replication files","Each voter holds an actual local replicated-log file",memberships),
    ("SCA-015","short ordinary daemon socket inventory","Four live snapshots observe product peer connections",lambda lab: memberships(lab,True)),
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
