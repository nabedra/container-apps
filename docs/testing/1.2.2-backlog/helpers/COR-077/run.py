#!/usr/bin/env python3
"""COR-077 on a live cluster: same-app traffic is allowed on every port, with no connection declared.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). App ``same`` (scale 4, no
``connects_to``, ``port=None``) runs ``pod.py serve`` (TCP 80, 5432, 40000 and UDP 5353, every answer names the
pod). App ``other`` (one pod, no connection either) is the control for the default denial.

Probe sets (one attempt per probe, timeout PROBE_TIMEOUT fixed here, no retry; the probe runs *inside* the
source pod's network namespace through ``docker exec`` and goes to the pod address of the target):
  A  after the first deploy, 4 pods:  4 x 3 x 4 = 48
  B  after a deploy that changes only the image (rolling update), 4 pods: 48
  C  after a scale to 6 by deploy, 6 pods: 6 x 5 x 4 = 120
  dA, dB, dC  from the pod of ``other`` to every pod of ``same`` (the default denial): 16, 16, 24
While the roll and the scale-up run, every new pod probes its peers at once (pod.py eager log).

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; NCA_BIN names the
binary of the cluster). Writes OUT_DIR/raw.json; analyze.py judges. The admin key is never printed.
"""
import concurrent.futures
import datetime
import ipaddress
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG1 = f"{REGISTRY}/live/py077:1"      # python:3.11-alpine
IMG2 = f"{REGISTRY}/live/py077:2"      # python:3.11-slim-bookworm
PROBE_TIMEOUT = 3.0                    # seconds per probe, fixed before the run
STABLE_SECONDS = 5
SRC = open(os.path.join(HERE, "pod.py")).read()
RAW = {"probe_timeout": PROBE_TIMEOUT, "marks": {}, "uptime": {}, "sets": {}, "declarations": {}, "eager": {},
       "polls": [], "sigs": [], "notes": [], "readiness": {}}
T0 = time.time()
POLLER = None


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = {"t": time.time(), "uptime": out}
    say(f"uptime {tag}: {out}")


def mark(name, **extra):
    RAW["marks"][name] = {"t": time.time(), **extra}
    say(f"mark {name} {json.dumps(extra, default=str)[:300]}")
    uptime(name)
    save()


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def same(scale, image):
    return App("same", image=image, command=["python", "-u", "/opt/t/pod.py", "serve"], env={"APP": "same"},
               files={"/opt/t/pod.py": SRC}, port=None, scale=scale, reserved_cpu=0.1, reserved_memory="64Mi",
               stop_timeout="1s")


def other():
    return App("other", image=IMG1, command=["python", "-u", "/opt/t/pod.py", "serve"], env={"APP": "other"},
               files={"/opt/t/pod.py": SRC}, port=None, scale=1, reserved_cpu=0.1, reserved_memory="64Mi",
               stop_timeout="1s")


def m_of(pod):
    return "m" + str(int(pod.machine_id))


def pod_row(p):
    return {"id": p.id, "slot": p.slot, "machine": m_of(p) if p.machine_id else None, "generation": p.generation,
            "image": p.image, "state": p.state, "ready": p.ready, "addresses": list(p.addresses),
            "created_at": p.created_at.isoformat() if p.created_at else None}


class Poller(threading.Thread):
    """Reads apps.pods('same') from the leader (50 ms pause) and stores each distinct view with the time bracket of every read."""

    def __init__(self, m):
        super().__init__(daemon=True)
        self.cluster = cluster_at(m)
        self.stop = threading.Event()
        self.index = {}

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                pods = self.cluster.apps.pods("same")
                sig = json.dumps(sorted(({k: v for k, v in pod_row(p).items() if k != "created_at"} for p in pods),
                                        key=lambda r: (r["slot"], r["id"])), sort_keys=True)
            except Exception as e:  # noqa: BLE001
                RAW["notes"].append(f"poll error {type(e).__name__}: {str(e)[:100]}")
                time.sleep(0.2)
                continue
            if sig not in self.index:
                self.index[sig] = len(RAW["sigs"])
                RAW["sigs"].append(json.loads(sig))
            RAW["polls"].append([round(t0, 3), round(time.time(), 3), self.index[sig]])
            time.sleep(0.05)


def container_of(pod):
    m = m_of(pod)
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={pod.app_id}/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return m, out[0]


def started_at(m, cid):
    s = live.mx(m, "docker", "inspect", "-f", "{{.State.StartedAt}}", cid).strip()
    base, _, frac = s.rstrip("Z").partition(".")
    dt = datetime.datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp() + float("0." + (frac or "0"))


def cat(m, cid, path):
    return live.mx(m, "docker", "exec", cid, "cat", path, check=False)


def wait_ready(tag, scale, accept, image_note):
    """Readiness: apps.pods lists exactly ``scale`` pods of ``same``, every one in state ready with ready true and an
    image that ``accept`` takes (the digest the wanted tag resolved to), the same set of pod ids for STABLE_SECONDS in a row, and every pod's own /tmp/self.json says that its
    four listeners answered a loopback probe."""
    c = cluster_at("m2")
    stable = {"ids": None, "since": None}
    box = {}

    def ok():
        pods = c.apps.pods("same")
        ids = sorted(p.id for p in pods)
        good = len(pods) == scale and all(p.state == "ready" and p.ready and accept(p.image) for p in pods)
        now = time.monotonic()
        if not good:
            stable["ids"], stable["since"] = None, None
            return False
        if stable["ids"] != ids:
            stable["ids"], stable["since"] = ids, now
            return False
        if now - stable["since"] < STABLE_SECONDS:
            return False
        selfs = {}
        for p in pods:
            m, cid = container_of(p)
            text = cat(m, cid, "/tmp/self.json")
            selfs[p.id] = json.loads(text) if text.strip() else None
        box["pods"], box["selfs"] = pods, selfs
        return all(s and s["ok"] for s in selfs.values())

    t = time.time()
    live.wait_until(f"{tag}: {scale} pods ready", ok, 420, every=1)
    RAW["readiness"][tag] = {"waited_s": round(time.time() - t, 1), "rule": wait_ready.__doc__.strip(), "image": image_note,
                             "pods": [pod_row(p) for p in box["pods"]], "self": box["selfs"]}
    say(f"{tag}: ready after {time.time() - t:.1f}s: " + ", ".join(f"{p.id}@{m_of(p)}" for p in box["pods"]))
    return box["pods"]


def declarations(tag):
    d = {}
    for app in ("same", "other"):
        d[app] = live.cli("m1", "app", "get", app)
    d["sources_same"] = live.cli("m1", "app", "sources", "same")
    d["cluster_status"] = live.cli("m1", "cluster", "status")
    RAW["declarations"][tag] = d
    s = d["same"]
    say(f"declaration {tag}: same keys {sorted(s) if isinstance(s, dict) else type(s)}; connects_to="
        f"{s.get('connects_to') if isinstance(s, dict) else '?'} port={s.get('port') if isinstance(s, dict) else '?'}")


def probe_set(name, pods, other_pods):
    """48/120 probes between the pods of ``same`` and the denial probes from ``other``."""
    info = []
    for p in pods + other_pods:
        m, cid = container_of(p)
        info.append({"app": p.app_id, "slot": p.slot, "id": p.id, "machine": m, "container": cid[:12],
                     "ip": p.addresses[0], "n_addresses": len(p.addresses), "image": p.image})
        ipaddress.ip_address(p.addresses[0])
    same_info = [i for i in info if i["app"] == "same"]
    other_info = [i for i in info if i["app"] == "other"]
    cross = sum(1 for a in same_info for b in same_info if a is not b and a["machine"] != b["machine"])
    total = len(same_info) * (len(same_info) - 1)
    entry = {"placement": same_info, "other": other_info, "ordered_pairs": total, "cross_pairs": cross,
             "machines": sorted({i["machine"] for i in same_info}), "rows": [], "served": {}, "t_start": time.time()}
    RAW["sets"][name] = entry
    say(f"set {name}: placement " + ", ".join(f"{i['slot']}@{i['machine']}={i['ip']}" for i in same_info)
        + f"; other {other_info[0]['machine']}={other_info[0]['ip']}; cross pairs {cross} of {total}")
    save()

    def run_from(src, targets, setname):
        req = {"set": setname, "src_slot": src["slot"], "timeout": PROBE_TIMEOUT,
               "targets": [{"slot": t["slot"], "ip": t["ip"]} for t in targets]}
        out = live.mx(src["machine"], "docker", "exec", "-i", src["container"], "python", "/opt/t/pod.py", "probe",
                      input=json.dumps(req), timeout=180)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    jobs = [(s, [t for t in same_info if t is not s], name) for s in same_info]
    jobs += [(other_info[0], same_info, "d" + name)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        for rows in ex.map(lambda j: run_from(*j), jobs):
            entry["rows"] += rows
    entry["t_end"] = time.time()
    for i in same_info:
        text = cat(i["machine"], i["container"], "/tmp/served.jsonl")
        entry["served"][str(i["slot"])] = [json.loads(l) for l in text.splitlines() if l.strip()]
    ok_n = sum(1 for r in entry["rows"] if r["set"] == name and r["raw"] and r["err"] is None)
    say(f"set {name}: {len(entry['rows'])} rows, {ok_n} same-app replies (judged later), t={entry['t_end'] - entry['t_start']:.1f}s")
    uptime("set-" + name)
    save()


def collect_eager(tag, pods):
    """The eager log of each pod: wait until the pod has written its end line (EAGER_SECONDS after its start)."""
    for p in pods:
        m, cid = container_of(p)
        t = time.time()

        def done():
            return '"k": "end"' in cat(m, cid, "/tmp/eager.jsonl")

        live.wait_until(f"eager log of {p.id}", done, 120, every=2)
        lines = [json.loads(l) for l in cat(m, cid, "/tmp/eager.jsonl").splitlines() if l.strip()]
        start = json.loads(cat(m, cid, "/tmp/start.json"))
        RAW["eager"][f"{tag}:{p.id}"] = {"tag": tag, "pod": pod_row(p), "container": cid[:12], "started_at": started_at(m, cid),
                                         "t0_wall": start["t0_wall"], "lines": lines}
    save()


def main():
    global POLLER
    os.makedirs(OUT, exist_ok=True)
    c = cluster_at("m2")
    RAW["machines"] = [{"id": m.id, "address": m.address, "role": m.role, "state": m.state} for m in c.machines.list()]
    say("machines: " + json.dumps(RAW["machines"]))
    POLLER = Poller("m1")
    POLLER.start()

    # A: first deploy
    mark("A-deploy", images=[IMG1], scale=4)
    c.deploy(same(4, IMG1), other())
    digest_prefix = f"{REGISTRY}/live/py077@sha256:"
    pods_a = wait_ready("A", 4, lambda i: i.startswith(digest_prefix), f"{IMG1} resolved to a digest")
    img_a = pods_a[0].image
    assert all(p.image == img_a for p in pods_a)
    other_a = [p for p in c.apps.pods("other")]
    live.wait_until("other ready", lambda: all(p.ready for p in c.apps.pods("other")) and len(c.apps.pods("other")) == 1, 180, every=2)
    other_a = c.apps.pods("other")
    time.sleep(2)
    mark("A-ready", pods=[p.id for p in pods_a])
    declarations("A")
    probe_set("A", pods_a, other_a)
    collect_eager("A", pods_a)

    # B: roll to a new image (the declaration differs in the image only)
    before = {p.id: p.image for p in c.apps.pods("same")}
    mark("B-deploy", images=[IMG2], scale=4, before=before)
    c.deploy(same(4, IMG2))
    pods_b = wait_ready("B", 4, lambda i: i.startswith(digest_prefix) and i != img_a,
                        f"{IMG2} resolved to a digest other than {img_a}")
    img_b = pods_b[0].image
    assert all(p.image == img_b for p in pods_b)
    other_b = c.apps.pods("other")
    assert len(other_b) == 1 and other_b[0].ready, "app other must survive a deploy of same"
    RAW["roll"] = {"before": before, "after": {p.id: p.image for p in pods_b},
                   "ids_changed": sorted(before) != sorted(p.id for p in pods_b),
                   "images_changed": set(before.values()).isdisjoint({p.image for p in pods_b})}
    mark("B-ready", pods=[p.id for p in pods_b], roll=RAW["roll"])
    declarations("B")
    probe_set("B", pods_b, other_b)
    collect_eager("B", pods_b)

    # C: scale to 6
    mark("C-deploy", scale=6, before=sorted(p.id for p in pods_b))
    c.deploy(same(6, IMG2))
    pods_c = wait_ready("C", 6, lambda i: i == img_b, f"{IMG2} resolved to {img_b}")
    other_c = c.apps.pods("other")
    assert len(other_c) == 1 and other_c[0].ready
    mark("C-ready", pods=[p.id for p in pods_c])
    declarations("C")
    probe_set("C", pods_c, other_c)
    new = [p for p in pods_c if p.id not in {q.id for q in pods_b}]
    collect_eager("C", new)
    mark("end")
    POLLER.stop.set()
    time.sleep(0.2)
    save()


if __name__ == "__main__":
    try:
        main()
    finally:
        if POLLER:
            POLLER.stop.set()
        save()
