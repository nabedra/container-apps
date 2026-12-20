#!/usr/bin/env python3
"""EDGE-305 driver: attaches fake disks (loop devices on image files) to apps of a two-machine fixture cluster, with a
fake volume responder, and writes what it observed to OUT/facts.jsonl. It decides nothing: analyse.py reads the facts and
the execve trace. Standard library and the repository's SDK only; it never prints a key or token.

    LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 python3 -I drive.py OUT [--tag product|control]

The cluster, the images and the loop devices come from up.sh (WORK/loops.tsv, WORK/img, WORK/ref).
Apps (one persistent external volume "disk" at /data each):
  ed-blank    dev1 blank, found by its /dev/disk/by-id name         ed-xfs     dev2 xfs with known.bin
  ed-corrupt  dev3 ext4 with a destroyed group descriptor           ed-nosig   dev3b ext4 with a zeroed signature
  ed-path     dev5 blank, found by the path in the ready answer     ed-nomatch an external_id that no device names
dev4 (ext4 with data) and dev7 (blank) are exposed on both machines under names that no external_id contains.
Rounds 1 to 3: deploy (round 1) or adopt (rounds 2 and 3), answer, observe, restart both daemons while attached,
observe, remove the apps, wait for the detach, hash the images, restart both daemons while detached. Round 4 moves ed-blank
and ed-xfs to m2 (site=b). Then the retained volumes are deleted.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "../../../../.."))
sys.path.insert(0, os.path.join(REPO, "sdk/python/src"))
sys.path.insert(0, os.path.join(HERE, "../shared"))
from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402
from nabedra_container_apps.errors import ConflictError  # noqa: E402
import restore_lib  # noqa: E402

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}"))
IP = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12"}
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
ENDPOINT = f"https://{IP['m1']}:7400"
WINDOW = 90  # seconds an app that cannot start is watched after its deploy, every round
PAYLOAD = ("test -s /data/payload || { yes EDGE305 | head -c 4194304 >/data/payload.tmp; sync; mv /data/payload.tmp /data/payload; }; "
           "sha256sum /data/payload; exec sleep 3600")
READ_KNOWN = "sha256sum /data/known.bin; exec sleep 3600"

# id, image key, external_id, by-id link, device path in the ready answer, command, file the pod holds
APPS = [
    dict(id="ed-blank", img="dev1-blank", ext="edge305-blank", byid=True, path=False, cmd=PAYLOAD, file="payload", starts=True),
    dict(id="ed-xfs", img="dev2-xfs", ext="edge305-xfs", byid=True, path=False, cmd=READ_KNOWN, file="known.bin", starts=True),
    dict(id="ed-path", img="dev5-path", ext="edge305-bypath", byid=False, path=True, cmd=PAYLOAD, file="payload", starts=True),
    dict(id="ed-corrupt", img="dev3-corrupt", ext="edge305-corrupt", byid=True, path=False, cmd=PAYLOAD, file="payload", starts=False),
    dict(id="ed-nosig", img="dev3b-nosig", ext="edge305-nosig", byid=True, path=False, cmd=PAYLOAD, file="payload", starts=None),
    dict(id="ed-nomatch", img=None, ext="edge305-nomatch", byid=False, path=False, cmd=PAYLOAD, file="payload", starts=False),
]
BY_ID = {a["id"]: a for a in APPS}
BYSTANDERS = [("dev4-unrelated", "nca-fake-unrelated-data"), ("dev7-decoy", "nca-fake-unrelated-blank")]
OUT = None
LOOPS = {}
FACTS_LOCK = threading.Lock()


def now():
    return time.time()


def fact(**kw):
    kw["t"] = round(now(), 3)
    line = json.dumps(kw, sort_keys=True)
    with FACTS_LOCK:
        with open(os.path.join(OUT, "facts.jsonl"), "a") as f:
            f.write(line + "\n")
    print(time.strftime("%H:%M:%S"), line[:260], flush=True)


def run(*cmd, timeout=120, input=None):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, input=input)
    return r.returncode, r.stdout, r.stderr


def mx(m, *cmd, timeout=120):
    return run("docker", "exec", "-i", f"{PREFIX}-{m}", *cmd, timeout=timeout)


def loop_of(img):
    return LOOPS[img]


def retry(fn, seconds=150, what="call"):
    end = time.time() + seconds
    while True:
        try:
            return fn()
        except Exception as e:  # the API is down while its daemon restarts
            if time.time() > end:
                raise
            last = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(2)
            del last


# ---------------------------------------------------------------- the fake devices and the responder

def expose(machine, spec):
    """What an attach does to a machine: a device node and, for a by-id app, the /dev/disk/by-id link."""
    if spec["img"] is None:
        return
    dev = loop_of(spec["img"])
    n = dev.removeprefix("/dev/loop")
    script = f"mkdir -p /dev/disk/by-id; [ -b {dev} ] || mknod {dev} b 7 {n}"
    if spec["byid"]:
        script += f"; ln -sfn ../../loop{n} /dev/disk/by-id/nca-fake-{spec['ext']}"
    rc, _, err = mx(machine, "sh", "-ec", script)
    fact(k="expose", machine=machine, app=spec["id"], dev=dev, byid=spec["byid"], rc=rc, err=err[:100])


def release(machine, spec):
    if spec["img"] is None:
        return
    dev = loop_of(spec["img"])
    script = f"rm -f /dev/disk/by-id/nca-fake-{spec['ext']} {dev}"
    rc, _, err = mx(machine, "sh", "-ec", script)
    fact(k="release", machine=machine, app=spec["id"], dev=dev, rc=rc, err=err[:100])


def expose_bystanders(machine):
    script = "mkdir -p /dev/disk/by-id"
    for img, name in BYSTANDERS:
        dev = loop_of(img)
        n = dev.removeprefix("/dev/loop")
        script += f"; [ -b {dev} ] || mknod {dev} b 7 {n}; ln -sfn ../../loop{n} /dev/disk/by-id/{name}"
    rc, _, err = mx(machine, "sh", "-ec", script)
    fact(k="bystanders", machine=machine, devs=[loop_of(i) for i, _ in BYSTANDERS], rc=rc, err=err[:100])


def mounts_of(dev):
    """[(machine, target, fstype)] for every machine where `dev` is mounted."""
    out = []
    for m in ("m1", "m2"):
        rc, so, _ = mx(m, "findmnt", "-rn", "-o", "TARGET,FSTYPE", "-S", dev)
        for line in so.splitlines():
            if line.strip():
                t, _, f = line.partition(" ")
                out.append((m, t, f))
    return out


class Responder(threading.Thread):
    """Answers volume.create, attach, detach, resize and delete through the API: what a provider's handler does."""

    TYPES = "volume.create,volume.attach,volume.detach,volume.resize,volume.delete"

    def __init__(self, admin_key, token):
        super().__init__(daemon=True)
        self.api = restore_lib.Api(IP["m1"], admin_key)
        self.answer = Cluster(ENDPOINT, api_key=token)
        self.handled = set()
        self.stop = False
        self.errors = 0

    def machine_of(self, data):
        return "m" + str(int(data["machine_id"])) if data.get("machine_id") else "m1"

    def handle(self, ev):
        d = ev["data"]
        spec = BY_ID.get(d.get("app_id"))
        op = ev["type"].split(".", 1)[1]
        rid = d["request_id"]
        if spec is None:
            fact(k="prov", op=op, ignored=True, app=d.get("app_id"), request=rid)
            return True
        machine = self.machine_of(d)
        if op in ("create", "attach"):
            expose(machine, spec)
            kw = {"external_id": spec["ext"]}
            if spec["path"]:
                kw["device"] = loop_of(spec["img"])
            self.answer.volumes.done(rid, **kw)
            fact(k="prov", op=op, app=spec["id"], machine=machine, request=rid, volume=d["volume_id"], answer=kw,
                 event_external_id=d.get("external_id"))
        elif op == "detach":
            vid = d["volume_id"]
            deadline = time.time() + 120
            mounted = True
            while time.time() < deadline:
                rc, so, _ = mx(machine, "findmnt", "-rn", "--mountpoint", f"/var/lib/nca/volumes/_mounts/{vid}")
                if not so.strip():
                    mounted = False
                    break
                time.sleep(1)
            release(machine, spec)
            self.answer.volumes.done(rid)
            fact(k="prov", op=op, app=spec["id"], machine=machine, request=rid, volume=vid, mounted_when_asked_to_detach=mounted)
        else:  # resize or delete
            self.answer.volumes.done(rid)
            fact(k="prov", op=op, app=spec["id"], machine=machine, request=rid, volume=d["volume_id"])
        return True

    def run(self):
        while not self.stop:
            try:
                items = self.api.get("/v3/events", {"types": self.TYPES, "limit": 1000})["items"]
                for ev in items:
                    if ev["id"] in self.handled:
                        continue
                    try:
                        if self.handle(ev):
                            self.handled.add(ev["id"])
                    except ConflictError as e:  # a request that was superseded: nothing more to answer
                        self.handled.add(ev["id"])
                        fact(k="prov-conflict", event=ev["id"], type=ev["type"], error=str(e)[:160])
            except Exception as e:
                self.errors += 1
                if self.errors < 200:
                    fact(k="responder-error", error=f"{type(e).__name__}: {str(e)[:160]}")
            time.sleep(0.5)


# ---------------------------------------------------------------- observations

def blkid(dev):
    rc, so, _ = run("sudo", "blkid", "-p", "-s", "UUID", "-s", "TYPE", "-s", "LABEL", "-o", "export", dev)
    kv = dict(line.split("=", 1) for line in so.splitlines() if "=" in line)
    return {"rc": rc, "uuid": kv.get("UUID"), "type": kv.get("TYPE"), "label": kv.get("LABEL")}


def sha256_file(path, limit=None):
    h = hashlib.sha256()
    left = limit
    with open(path, "rb") as f:
        while True:
            n = 1 << 20 if left is None else min(1 << 20, left)
            if n == 0:
                break
            b = f.read(n)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h.hexdigest()


def diff_blocks(a, b, block=4096):
    """Number of differing 4 KiB blocks of two files of equal size and the first and last differing offsets (bytes)."""
    n, first, last = 0, None, None
    chunk = 1 << 20
    with open(a, "rb") as fa, open(b, "rb") as fb:
        off = 0
        while True:
            x, y = fa.read(chunk), fb.read(chunk)
            if not x and not y:
                break
            if x != y:
                for i in range(0, max(len(x), len(y)), block):
                    if x[i:i + block] != y[i:i + block]:
                        n += 1
                        first = off + i if first is None else first
                        last = off + i
            off += chunk
    return n, first, last


REF_HASH = {}


def ref_hashes(img, ref):
    if img not in REF_HASH:
        REF_HASH[img] = (sha256_file(ref), sha256_file(ref, 64 << 20))
    return REF_HASH[img]


def observe_images(rnd, stage):
    """Hash every image that is not mounted anywhere (a mounted one is skipped and says so)."""
    for img in ("dev1-blank", "dev2-xfs", "dev3-corrupt", "dev3b-nosig", "dev4-unrelated", "dev5-path", "dev7-decoy"):
        path = os.path.join(WORK, "img", img + ".img")
        ref = os.path.join(WORK, "ref", img + ".img")
        mounted = mounts_of(loop_of(img))
        if mounted:
            fact(k="img", round=rnd, stage=stage, img=img, mounted=mounted)
            continue
        run("sync")
        nblocks, first, last = diff_blocks(ref, path)
        ref_sha, ref_first64 = ref_hashes(img, ref)
        fact(k="img", round=rnd, stage=stage, img=img, mounted=[], sha=sha256_file(path), first64=sha256_file(path, 64 << 20),
             ref_sha=ref_sha, ref_first64=ref_first64, diff_blocks=nblocks, diff_first=first,
             diff_last=last, blkid=blkid(loop_of(img)))


def pod_of(c, app):
    pods = retry(lambda: c.apps.pods(app), 60)
    return pods[0] if pods else None


def pod_fact(p):
    if p is None:
        return None
    return {"state": p.state, "ready": p.ready, "machine": p.machine_id, "message": p.message, "id": p.id}


def observe_apps(c, rnd, stage, apps):
    for spec in apps:
        a = spec["id"]
        p = pod_of(c, a)
        vols = retry(lambda: c.volumes.list(app_id=a), 60)
        v = vols[0] if vols else None
        rec = dict(k="app", round=rnd, stage=stage, app=a, pod=pod_fact(p),
                   volume=None if v is None else {"id": v.id, "state": v.state, "message": v.message,
                                                  "machine": v.machine_id, "external_id": v.external_id})
        if spec["img"]:
            dev = loop_of(spec["img"])
            rec["blkid"] = blkid(dev)
            m = mounts_of(dev)
            rec["mounts"] = m
            if m:
                machine, target, fstype = m[0]
                rc, so, _ = mx(machine, "sha256sum", f"{target}/{spec['file']}")
                rec["mount_file_sha"] = so.split()[0] if rc == 0 and so.split() else None
                rc, cid, _ = mx(machine, "docker", "ps", "-q", "--filter", f"label=nca.alloc={a}/main/0")
                cid = cid.split()[0] if cid.split() else None
                if cid:
                    rc, so, _ = mx(machine, "docker", "exec", cid, "sha256sum", f"/data/{spec['file']}")
                    rec["pod_file_sha"] = so.split()[0] if rc == 0 and so.split() else None
        fact(**rec)


def wait_api(c, seconds=150):
    def ok():
        ms = c.machines.list()
        return len(ms) == 2 and all(m.state == "active" for m in ms)
    end = time.time() + seconds
    while time.time() < end:
        try:
            if ok():
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def restart_daemons(c, rnd, stage):
    for m in ("m2", "m1"):
        t0 = now()
        rc, _, err = mx(m, "systemctl", "restart", "nca", timeout=150)
        end = time.time() + 90
        while time.time() < end and mx(m, "test", "-S", "/run/nca/nca.sock")[0] != 0:
            time.sleep(1)
        fact(k="restart", round=rnd, stage=stage, machine=m, rc=rc, seconds=round(now() - t0, 1), err=err[:100])
    fact(k="api-after-restart", round=rnd, stage=stage, ok=wait_api(c))


def make_app(spec, site):
    return App(spec["id"], image=IMAGE, port=None, command=["sh", "-ec", spec["cmd"]], reserved_cpu=0.1,
               reserved_memory="32Mi", stop_timeout="1s", requires={"site": site},
               volumes={"/data": Volume("disk", type="persistent", size="100Mi")})


def deploy(c, spec, site, adopt_id):
    app = make_app(spec, site)
    if adopt_id is None:
        retry(lambda: c.deploy(app), 60)
    else:
        preview = retry(lambda: c.deploy(app, dry_run=True, adopt=[adopt_id]), 60)
        retry(lambda: c.deploy(preview), 60)
    fact(k="deploy", app=spec["id"], site=site, adopt=adopt_id)


def settle(c, rnd, apps, t_deploy):
    """Wait until every app that can start has a ready pod (at most 240 s), then until WINDOW s have passed since the
    deploy; the pod of every app is sampled each 5 s and a change is written down."""
    last = {}
    end = time.time() + 240
    while True:
        done = True
        for spec in apps:
            p = pod_of(c, spec["id"])
            snap = pod_fact(p)
            key = json.dumps(snap, sort_keys=True)
            if last.get(spec["id"]) != key:
                last[spec["id"]] = key
                fact(k="pod", round=rnd, app=spec["id"], after=round(now() - t_deploy, 1), **(snap or {"state": None}))
            if spec["starts"] is not False and spec["id"] != "ed-nosig" and not (p and p.ready):
                done = False
        if (done or time.time() > end) and now() - t_deploy >= WINDOW:
            break
        time.sleep(5)


def remove_and_wait(c, rnd, apps):
    for spec in apps:
        retry(lambda: c.apps.remove(spec["id"]), 60)
        fact(k="remove", round=rnd, app=spec["id"])
    end = time.time() + 240
    while time.time() < end:
        states = {}
        for spec in apps:
            vols = retry(lambda: c.volumes.list(app_id=spec["id"]), 60)
            states[spec["id"]] = [v.state for v in vols]
        if all(s == ["retained"] for s in states.values()):
            fact(k="retained", round=rnd, states=states)
            return True
        time.sleep(3)
    fact(k="not-retained", round=rnd, states=states)
    return False


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tag", default="product")
    ap.add_argument("--only", help="comma list of app ids (harness trials only; the check runs them all)")
    ap.add_argument("--rounds", type=int, default=3, help="harness trials only; the check runs 3 and the move")
    args = ap.parse_args()
    apps = [a for a in APPS if not args.only or a["id"] in args.only.split(",")]
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    for line in open(os.path.join(WORK, "loops.tsv")):
        name, dev = line.split()
        LOOPS[name] = dev
    key = open(os.path.join(WORK, "api_key")).read().strip()
    c = Cluster(ENDPOINT, api_key=key)
    fact(k="start", tag=args.tag, loops=LOOPS, uptime=open("/proc/loadavg").read().strip())
    token = c.tokens.create(scope="infrastructure", expires_in="3h")
    responder = Responder(key, token.value)
    responder.start()
    ms = {m.id: m for m in c.machines.list()}
    c.machines.label("0000000000000001", {"site": "a"})
    fact(k="machines", machines={i: {"role": m.role, "labels": m.labels} for i, m in ms.items()})
    for m in ("m1", "m2"):
        expose_bystanders(m)
    responder_job = Job("edge305-responder", image=IMAGE, on=[f"volume.{o}" for o in ("create", "attach", "detach", "resize", "delete")],
                        infrastructure=True, command=["sh", "-ec", 'echo "$NCA_EVENT"; sleep 1'], reserved_cpu=0.1,
                        reserved_memory="32Mi", stop_timeout="1s", timeout="15s")
    retry(lambda: c.deploy(responder_job), 60)
    fact(k="responder-job-deployed")
    observe_images(0, "before")
    vids = {}
    for rnd in range(1, args.rounds + 1):
        fact(k="round", round=rnd, uptime=open("/proc/loadavg").read().strip())
        t0 = now()
        for spec in apps:
            deploy(c, spec, "a", vids.get(spec["id"]))
        settle(c, rnd, apps, t0)
        observe_apps(c, rnd, "attached", apps)
        for spec in apps:
            v = retry(lambda: c.volumes.list(app_id=spec["id"]), 60)
            vids[spec["id"]] = v[0].id if v else None
        restart_daemons(c, rnd, "attached")
        time.sleep(15)
        observe_apps(c, rnd, "attached-after-restart", apps)
        ok = remove_and_wait(c, rnd, apps)
        observe_images(rnd, "detached")
        restart_daemons(c, rnd, "detached")
        time.sleep(5)
        observe_images(rnd, "detached-after-restart")
        if not ok:
            fact(k="abort", round=rnd, why="volumes not retained")
            break
    else:
        moved = [a for a in apps if a["id"] in ("ed-blank", "ed-xfs")]
        fact(k="round", round=4, move=True, uptime=open("/proc/loadavg").read().strip())
        t0 = now()
        for spec in moved:
            deploy(c, spec, "b", vids[spec["id"]])
        settle(c, 4, moved, t0)
        observe_apps(c, 4, "moved", moved)
        remove_and_wait(c, 4, moved)
        observe_images(4, "detached")
    # dispose of the retained volumes (the answers of delete) and of the responder job
    for spec in apps:
        for v in retry(lambda: c.volumes.list(app_id=spec["id"]), 60):
            try:
                retry(lambda: c.volumes.remove(v.id), 60)
                fact(k="dispose", app=spec["id"], volume=v.id)
            except Exception as e:
                fact(k="dispose-failed", app=spec["id"], error=str(e)[:150])
    end = time.time() + 120
    while time.time() < end and any(retry(lambda: c.volumes.list(app_id=s["id"]), 60) for s in apps):
        time.sleep(3)
    fact(k="volumes-left", left=[v.id for s in apps for v in retry(lambda: c.volumes.list(app_id=s["id"]), 60)])
    observe_images(9, "final")
    try:
        c.jobs.remove("edge305-responder")
    except Exception as e:
        fact(k="job-remove-failed", error=str(e)[:150])
    responder.stop = True
    time.sleep(1)
    try:
        c.tokens.revoke(token.id)
    except Exception:
        pass
    fact(k="end", uptime=open("/proc/loadavg").read().strip())


if __name__ == "__main__":
    main()
