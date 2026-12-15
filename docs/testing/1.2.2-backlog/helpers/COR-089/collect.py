#!/usr/bin/env python3
"""COR-089 on a live cluster, collection step: volumes appear at their declared path.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live``, with a ``cor089-nfs`` container
(NFS server, see run.sh). For each volume type (ephemeral, local, persistent, shared) it deploys an app
of 2 pods from an image that holds ``/data/image-file``, with the volume declared at ``/data``; each pod
writes ``/data/sub/f`` (``g`` in slot 1 of a shared volume) and a random file. Then, per pod, through
``docker exec`` on the machine, it records what the pod sees, what the volume's host directory (or the NFS
export) holds, the container's ``docker diff`` before and after, and the result of create, modify, append,
delete, rename and chmod, each read back on the host side. A second set of apps (scale 1) runs from an
image whose default user is 1000 and records what happens. Nothing is judged here; ``analyze.py`` reads
raw.json.

``persistent`` and ``shared`` need a volume handler: a job subscribed to the volume events with
``infrastructure=True`` is deployed, and this script answers the operations with an infrastructure token
(``volumes.done``): a shared volume gets a directory of the NFS server's export, a persistent volume an
ext4 image attached as a loop device on the machine that the daemon names.

Usage: collect.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Environment: COR089_LABEL (text kept in raw.json), COR089_TYPES (default all four).
The admin key is read by live.py and never printed.
"""
import datetime
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("COR089_LABEL", "product")
TYPES = os.environ.get("COR089_TYPES", "ephemeral,local,persistent,shared").split(",")
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG = {"root": f"{REGISTRY}/live/cor089:root", "nonroot": f"{REGISTRY}/live/cor089:nonroot"}
NFS_CTR = f"{live.PREFIX}-nfs"
NFS_IP = f"{live.SUBNET}.40"
SIZE = 1048576
RAW = {"label": LABEL, "events": [], "cases": [], "handler": [], "meta": {}}
T0 = time.monotonic()
SHORT = {"ephemeral": "eph", "local": "loc", "persistent": "per", "shared": "shr"}


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def event(name, **data):
    RAW["events"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:300]}")


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


# ── command runners: each returns (rc, stdout bytes, stderr text) ───────────────────────────────
def run(argv, timeout=90):
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, b"", "timeout"
    return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()


def mx(m, *cmd, timeout=90):
    return run(["docker", "exec", live.container(m), *cmd], timeout)


def inner(m, *cmd, timeout=90):
    return mx(m, "docker", *cmd, timeout=timeout)


def nfsx(*cmd, timeout=90):
    return run(["docker", "exec", NFS_CTR, *cmd], timeout)


def text(res):
    return res[1].decode(errors="replace")


def sha(data):
    return hashlib.sha256(data).hexdigest()


PROBE = ('for p in "$@"; do if [ -e "$p" ]; then t=f; [ -d "$p" ] && t=d; s=-; '
         '[ $t = f ] && s=$(sha256sum < "$p" | cut -c1-64); '
         'echo "$p|present|$t|$(stat -c \'%s|%a|%u\' "$p")|$s"; else echo "$p|absent"; fi; done')


def probe(runner, paths):
    """State of each path as seen by ``runner(argv)``: present/absent, type, size, octal mode, uid, sha256."""
    rc, out, err = runner(["sh", "-c", PROBE, "sh", *paths])
    result = {}
    for line in out.decode(errors="replace").splitlines():
        f = line.split("|")
        if len(f) >= 2 and f[1] == "absent":
            result[f[0]] = {"present": False}
        elif len(f) == 7:
            result[f[0]] = {"present": True, "type": f[2], "size": int(f[3]), "mode": f[4], "uid": f[5], "sha": f[6]}
    return {"rc": rc, "err": err, "paths": result}


def listing(runner, d):
    rc, out, err = runner(["ls", "-A", d])
    return {"rc": rc, "names": sorted(out.decode(errors="replace").split()), "err": err}


# ── the handler ────────────────────────────────────────────────────────────────────────────────
class Handler(threading.Thread):
    """Answers the volume operations of this check's apps: NFS directories for shared volumes, loop devices for persistent ones."""

    def __init__(self, infra):
        super().__init__(daemon=True)
        self.infra = infra
        self.stop = threading.Event()
        self.answered = set()
        self.export = {}  # app -> (volume id, export dir in the NFS server)
        self.device = {}  # volume id -> (machine, image path, loop device)
        self.images = {}  # volume id -> (machine, image path) of a detached volume

    def log(self, **kw):
        RAW["handler"].append({"t": round(time.monotonic() - T0, 1), **kw})

    def block_device(self, vid, machine):
        img = f"/var/lib/nca/cor089-{vid}.img"
        if vid in self.device:
            return self.device[vid][2]
        rc, out, err = mx(machine, "sh", "-ec",
                          f"test -f {img} || (truncate -s 128M {img} && mkfs.ext4 -q -F -L cor089 {img}); losetup --find --show {img}")
        node = out.decode().strip()
        if rc or not node.startswith("/dev/loop"):
            raise RuntimeError(f"loop device on {machine}: rc {rc} {err} {node}")
        self.device[vid] = (machine, img, node)
        return node

    def answer(self, row):
        rid, vid = row.request_id, row.id
        m = f"m{int(row.machine_id)}" if row.machine_id else None
        if row.state in ("creating", "attaching"):
            if row.type == "shared":
                d = f"/export/{vid}"
                nfsx("mkdir", "-p", d)
                nfsx("chmod", "0755", d)
                self.export[row.app_id] = (vid, d)
                self.infra.volumes.done(rid, external_id=f"cor089-{vid}", nfs=f"{NFS_IP}:/{vid}")
                self.log(op=row.state, volume=vid, app=row.app_id, type="shared", nfs=f"{NFS_IP}:/{vid}")
            else:
                node = self.block_device(vid, m)
                self.infra.volumes.done(rid, external_id=f"cor089-{vid}", device=node)
                self.log(op=row.state, volume=vid, app=row.app_id, type=row.type, machine=m, device=node)
        elif row.state == "detaching":
            if vid in self.device:
                machine, img, node = self.device.pop(vid)
                mx(machine, "losetup", "-d", node)
                self.images[vid] = (machine, img)  # the image file stays until the volume is deleted
            self.infra.volumes.done(rid)
            self.log(op="detach", volume=vid, app=row.app_id)
        elif row.state == "deleting":
            if row.type == "shared":
                nfsx("rm", "-rf", f"/export/{vid}")
            else:
                machine, img = self.images.pop(vid, (m, f"/var/lib/nca/cor089-{vid}.img"))
                if machine:
                    mx(machine, "rm", "-f", img)
            self.infra.volumes.done(rid)
            self.log(op="delete", volume=vid, app=row.app_id)
        elif row.state == "resizing":
            self.infra.volumes.done(rid)
            self.log(op="resize", volume=vid, app=row.app_id)

    def run(self):
        while not self.stop.is_set():
            try:
                for row in self.infra.volumes.list():
                    if not row.app_id.startswith("cor089-") or row.request_id in self.answered:
                        continue
                    if row.state in ("creating", "attaching", "detaching", "deleting", "resizing"):
                        self.answered.add(row.request_id)
                        self.answer(row)
            except Exception as exc:  # the cluster may be busy; the next round retries unanswered rows
                self.log(error=repr(exc)[:300])
            time.sleep(0.5)


# ── declarations ───────────────────────────────────────────────────────────────────────────────
def command(vtype):
    f = 'F=f; [ "$NCA_SLOT" != 0 ] && F=g; ' if vtype == "shared" else "F=f; "
    return (f + '( mkdir -p /data/sub && dd if=/dev/urandom of=/data/sub/rand-$NCA_SLOT bs=1024 count=1024 2>/dev/null '
            '&& yes seed-$NCA_SLOT | head -c 1048576 > /data/sub/$F ) 2>&1 && echo write-done || echo write-failed; '
            "exec sleep 3600")


def volume(vtype):
    if vtype == "ephemeral":
        return Volume("vol", type="ephemeral")
    return Volume("vol", type=vtype, size="128Mi", retain=False)


def app_for(app_id, vtype, user, scale):
    return App(app_id, image=IMG[user], port=None, scale=scale, command=["sh", "-c", command(vtype)],
               volumes={"/data": volume(vtype)}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def expected_f(slot):
    return (b"seed-%d\n" % slot * (SIZE // 7 + 2))[:SIZE]


# ── observation ────────────────────────────────────────────────────────────────────────────────
def find_containers(app_id):
    found = {}
    for m in MACHINES:
        rc, out, err = inner(m, "ps", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                             '{{.ID}}\t{{.Label "nca.alloc"}}')
        for line in out.decode().splitlines():
            cid, alloc = (line.split("\t") + [""])[:2]
            parts = alloc.split("/")
            if parts[0] == app_id and len(parts) == 3:
                found[int(parts[2])] = (m, cid)
    return found


def wait_for(description, predicate, timeout, every=1.0):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(every)


def diff_of(m, cid):
    rc, out, err = inner(m, "diff", cid)
    lines = out.decode().splitlines()
    return {"rc": rc, "lines": lines}


def snapshot(m, cid, f_name, host):
    """What the pod sees and what the host side holds, now. ``host`` is a list of (label, runner, dir)."""
    pod = lambda argv: inner(m, "exec", cid, *argv)
    snap = {"pod_id": text(pod(["id"])).strip(), "diff": diff_of(m, cid), "pod_ls_data": listing(pod, "/data"), "pod_ls_sub": listing(pod, "/data/sub"),
            "pod_image_file": probe(pod, ["/data/image-file", "/elsewhere", f"/data/sub/{f_name}", "/data"])["paths"],
            "pod_test_image_file_rc": pod(["test", "-e", "/data/image-file"])[0]}
    for label, runner, d in host:
        snap[f"host_{label}_ls"] = listing(runner, d)
        snap[f"host_{label}_ls_sub"] = listing(runner, f"{d}/sub")
        snap[f"host_{label}_paths"] = probe(runner, [f"{d}/image-file", f"{d}/sub/{f_name}", f"{d}/sub", d])["paths"]
    return snap


def collect_case(case, handler):
    vtype, user, scale = case["type"], case["user"], case["scale"]
    app_id = case["app"]
    CL = case["cluster"]
    event("deploy", app=app_id, type=vtype, user=user, scale=scale)
    dep = CL.deploy(app_for(app_id, vtype, user, scale))
    try:
        dep.wait_ready(timeout="300s")
    except Exception as exc:  # recorded, the analysis judges what is there
        case["deploy_error"] = repr(exc)[:300]
        event("deploy wait failed", app=app_id, error=case["deploy_error"])
    pods = {p.slot: p for p in CL.apps.pods(app_id)}
    case["pods_api"] = {str(s): {"machine": p.machine_id, "state": p.state, "ready": p.ready} for s, p in pods.items()}
    conts = wait_for("containers", lambda: (lambda c: c if len(c) == scale else None)(find_containers(app_id)), 120) or find_containers(app_id)
    case["image_has_file"] = {}
    for slot in sorted(conts):
        m, cid = conts[slot]
        f_name = "g" if (vtype == "shared" and slot != 0) else "f"
        rec = {"slot": slot, "machine": m, "cid": cid[:12], "f_name": f_name, "ops": {}}
        case.setdefault("pods", {})[str(slot)] = rec
        pod = lambda argv, m=m, cid=cid: inner(m, "exec", cid, *argv)
        insp = json.loads(inner(m, "inspect", cid)[1])[0]
        rec["inspect"] = {"user": insp["Config"].get("User"), "image": insp["Config"].get("Image"),
                          "mounts": [{"destination": x["Destination"], "source": x["Source"], "type": x["Type"], "rw": x["RW"]}
                                     for x in insp["Mounts"]],
                          "binds": insp["HostConfig"].get("Binds"), "readonly_rootfs": insp["HostConfig"].get("ReadonlyRootfs")}
        # wait for the pod's own write to finish (its log says write-done or write-failed)
        def written():
            out = text(inner(m, "logs", cid))
            return out if ("write-done" in out or "write-failed" in out) else None
        rec["log"] = wait_for("pod write", written, 90) or text(inner(m, "logs", cid))
        data = [x for x in rec["inspect"]["mounts"] if x["destination"] == "/data"] or \
               [x for x in rec["inspect"]["mounts"] if x["destination"].startswith("/data")]
        src = data[0]["source"] if data else None
        # host side readers: the machine's directory; for a shared volume also the export in the NFS server
        host = []
        if src:
            host.append(("machine", lambda argv, m=m: mx(m, *argv), src))
        export = handler.export.get(app_id)
        if vtype == "shared" and export:
            host.append(("export", lambda argv: nfsx(*argv), export[1]))
            rec["export_dir"] = export[1]
        rec["host_source"] = src
        rec["host_findmnt"] = text(mx(m, "findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "--target", src)) if src else None
        rec["t1"] = snapshot(m, cid, f_name, host)
        f_read = pod(["cat", f"/data/sub/{f_name}"])
        rec["pod_cat_f"] = {"rc": f_read[0], "sha": sha(f_read[1]), "size": len(f_read[1])}
        rec["expected_f"] = {"sha": sha(expected_f(slot)), "size": SIZE}
        rec["host_rand"] = {label: probe(r, [f"{d}/sub/rand-{slot}"])["paths"] for label, r, d in host}
        rec["pod_rand"] = probe(pod, [f"/data/sub/rand-{slot}"])["paths"]
        rec["image_file"] = text(inner(m, "run", "--rm", "--entrypoint", "cat", IMG[user], "/data/image-file")).strip()
        # ops, each read back on the host side
        d = f"/data/ops-{slot}"
        def hostpaths(rels):
            return {label: probe(r, [f"{hd}/{rel}" for rel in rels])["paths"] for label, r, hd in host}
        def op(name, script, rels):
            r = pod(["sh", "-c", script])
            rec["ops"][name] = {"script": script, "rc": r[0], "err": r[2], "out": r[1].decode(errors="replace"),
                                "host": hostpaths(rels), "pod": probe(pod, [f"/data/{rel}" for rel in rels])["paths"]}
        op("create", f"mkdir -p {d} && printf 'created\\n' > {d}/created && printf 'to-rename\\n' > {d}/c2 && printf AAAA > {d}/m",
           [f"ops-{slot}/created", f"ops-{slot}/c2", f"ops-{slot}/m"])
        op("modify", f"printf BB | dd of={d}/m conv=notrunc 2>/dev/null && printf 'rewritten\\n' > {d}/c2",
           [f"ops-{slot}/m", f"ops-{slot}/c2"])
        op("append", f"printf 'appended\\n' >> /data/sub/{f_name}", [f"sub/{f_name}"])
        op("delete", f"rm {d}/created", [f"ops-{slot}/created"])
        op("rename", f"mv {d}/c2 {d}/renamed", [f"ops-{slot}/c2", f"ops-{slot}/renamed"])
        op("chmod", f"chmod 0640 {d}/renamed && chmod 0750 {d}", [f"ops-{slot}/renamed", f"ops-{slot}"])
        rec["t2"] = snapshot(m, cid, f_name, host)
    # what each pod sees of the other pods' files (a shared volume: all of them)
    for slot, rec in case.get("pods", {}).items():
        m, cid = conts[int(slot)]
        pod = lambda argv, m=m, cid=cid: inner(m, "exec", cid, *argv)
        rec["cross"] = {}
        for other in case["pods"]:
            if other == slot:
                continue
            o = case["pods"][other]
            rec["cross"][other] = probe(pod, [f"/data/sub/{o['f_name']}", f"/data/ops-{other}/renamed", f"/data/ops-{other}"])["paths"]
    event("case collected", app=app_id)


def remove_case(case, handler):
    CL = case["cluster"]
    app_id = case["app"]
    CL.apps.remove(app_id)
    gone = wait_for("containers gone", lambda: not find_containers(app_id), 90)
    rows = wait_for("volumes gone", lambda: not [v for v in handler.infra.volumes.list(app_id=app_id)] or None, 120, every=2)
    case["removed"] = {"containers_gone": bool(gone), "volumes_gone": rows is not None}
    event("removed", app=app_id, **case["removed"])


def main():
    os.makedirs(OUT, exist_ok=True)
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    token = CL.tokens.create(scope="infrastructure", expires_in="90m")
    infra = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=token.value)
    RAW["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip(),
                   "images": IMG, "nfs": NFS_IP}
    handler = Handler(infra)
    handler.start()
    job = Job("cor089-vh", image=IMG["root"], on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
              infrastructure=True, command=["sh", "-c", "printf '%s\\n' \"$NCA_EVENT\"; sleep 1"],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", timeout="30s")
    CL.deploy(job)
    event("handler job deployed")
    try:
        for user, scale in (("root", 2), ("nonroot", 1)):
            for vtype in TYPES:
                case = {"type": vtype, "user": user, "scale": scale, "app": f"cor089-{SHORT[vtype]}-{user[:3]}", "cluster": CL}
                try:
                    collect_case(case, handler)
                except Exception as exc:
                    case["error"] = repr(exc)[:500]
                    event("case error", app=case["app"], error=case["error"])
                try:
                    remove_case(case, handler)
                except Exception as exc:
                    case["remove_error"] = repr(exc)[:300]
                del case["cluster"]
                RAW["cases"].append(case)
                save()
    finally:
        try:
            CL.jobs.remove("cor089-vh")
        except Exception as exc:
            event("job removal failed", error=repr(exc)[:200])
        time.sleep(2)
        handler.stop.set()
        handler.join(10)
        try:
            CL.tokens.revoke(token.id)
        except Exception as exc:
            event("token revoke failed", error=repr(exc)[:200])
        RAW["meta"]["loadavg_end"] = open("/proc/loadavg").read().strip()
        save()


if __name__ == "__main__":
    main()
