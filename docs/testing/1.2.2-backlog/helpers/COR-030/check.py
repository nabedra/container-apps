#!/usr/bin/env python3
"""COR-030: rollback keeps retained volumes and leaves other apps alone (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor030 LIVE_SUBNET_PREFIX=172.31.236 python3 check.py OUT_DIR [--seeds 20] [--wave 5] [--first-seed 30001]

Twenty seeds (30001..30020), run in waves of 5 in parallel, each on its own apps A and B. The expectations are in
expectations.md, committed before the first run. The admin key is read from the cluster work folder and never printed.
The product tree is never touched: a control is the same check on another daemon binary.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Volume = nca.App, nca.Volume

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--wave", type=int, default=5)
ap.add_argument("--first-seed", type=int, default=30001)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
LOOP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
SMALL = dict(reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s", port=None, command=LOOP)
VOL = "32Mi"
VOLROOT = "/var/lib/nca/volumes"
BOUND = 180.0

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
LOCK = threading.Lock()
RESULTS: dict[int, dict] = {}


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def expect(seed: str, tag: str, cond: bool, what: str, detail: str = "") -> bool:
    with LOCK:
        TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
        if not cond:
            FAILS.append(f"{seed} {tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{seed} {tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def info(seed: str, what: str) -> None:
    say(f"info [{seed}] {what}")


def sha(data) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def sh(*cmd, input=None, check=True, timeout=300) -> str:
    done = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


# -- raw HTTPS -----------------------------------------------------------------------------------------------

def raw(m: str, method: str, path: str, timeout: float = 30.0) -> dict:
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3", "X-Request-Id": "req_" + uuid.uuid4().hex}
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=timeout)
    try:
        conn.request(method, path, headers=hdr)
        r = conn.getresponse()
        return {"status": r.status, "text": r.read().decode("utf-8", "replace")}
    finally:
        conn.close()


def raw_items(text: str) -> dict[int, tuple[dict, str]]:
    """The items of a history answer: id -> (parsed, exact text of the item in the body)."""
    dec = json.JSONDecoder()
    i = text.index('"items"')
    j = text.index("[", i) + 1
    out = {}
    while True:
        while text[j] in " \n\r\t,":
            j += 1
        if text[j] == "]":
            return out
        obj, end = dec.raw_decode(text, j)
        out[obj["id"]] = (obj, text[j:end])
        j = end


def history_raw(app: str, m: str) -> dict[int, tuple[dict, str]]:
    r = raw(m, "GET", f"/v3/apps/{app}/history?limit=100")
    assert r["status"] == 200, r["status"]
    return raw_items(r["text"])


def app_raw(app: str, m: str) -> str:
    r = raw(m, "GET", f"/v3/apps/{app}")
    assert r["status"] == 200, r["status"]
    return r["text"]


def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


# -- Docker side ---------------------------------------------------------------------------------------------

class Events:
    """Container events of the inner Docker of every machine, from now on (`docker events`), kept in memory."""

    def __init__(self):
        self.rows: list[dict] = []
        self.procs = []
        for m in MACHINES:
            p = subprocess.Popen(["docker", "exec", live.container(m), "timeout", "7000", "docker", "events", "--filter", "type=container",
                                  "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            at = (e.get("Actor", {}).get("Attributes", {}) or {})
            self.rows.append({"m": m, "t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0],
                              "id": e.get("id", "")[:12], "name": at.get("name"), "gen": at.get("nca.generation")})

    def of(self, app: str, t_from: float, t_to: float | None = None) -> list[dict]:
        t_to = t_to or time.time() + 1
        return sorted((r for r in list(self.rows) if (r["name"] or "").startswith(f"nca-{app}-") and t_from <= r["t"] <= t_to), key=lambda r: r["t"])

    def stop(self):
        for p in self.procs:
            p.terminate()


def containers(app: str, running_only: bool = False) -> list[dict]:
    out = []
    for m in MACHINES:
        args = ["docker", "ps", "--no-trunc", "--format", '{{.ID}}|{{.Names}}|{{.State}}|{{.Label "nca.generation"}}'] + ([] if running_only else ["-a"])
        for line in live.mx(m, *args).splitlines():
            cid, name, state, gen = (line.split("|") + ["", "", "", ""])[:4]
            if name.startswith(f"nca-{app}-"):
                out.append({"m": m, "id": cid, "name": name, "state": state, "gen": int(gen) if gen.isdigit() else None})
    return sorted(out, key=lambda c: (c["m"], c["name"]))


def image_digests(c: dict) -> list[str]:
    m, cid = c["m"], c["id"]
    image_id = live.mx(m, "docker", "inspect", "--format", "{{.Image}}", cid).strip()
    return json.loads(live.mx(m, "docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id))


def mounts(c: dict) -> list[str]:
    out = live.mx(c["m"], "docker", "inspect", "--format", "{{json .Mounts}}", c["id"])
    return sorted(x["Destination"] for x in json.loads(out))


def registry_digest(port: str, repo: str, ref: str) -> str:
    import urllib.request
    req = urllib.request.Request(f"http://{port}/v2/{repo}/manifests/{ref}", method="HEAD", headers={"Accept": ACCEPT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.headers.get("Docker-Content-Digest")


class Images:
    """Two images of one seed in the fixture registry: `FROM busybox:stable` plus a marker, pushed, digests read."""

    def __init__(self, port: str, name: str):
        self.port, self.name = port, f"live/{name}"
        self.repo = f"{REG}/{self.name}"
        self.tags: list[str] = []
        self.ids: list[str] = []
        self.d: dict[str, str] = {}

    def push(self, tag: str, marker: str) -> None:
        local = f"{self.port}/{self.name}:{tag}"
        self.ids.append(sh("docker", "build", "-q", "-t", local, "-", input=f"FROM busybox:stable\nRUN echo {marker} > /marker\n").strip())
        self.tags.append(local)
        pushed = sh("docker", "push", local)
        found = re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)
        self.d[tag] = registry_digest(self.port, self.name, tag)
        self.pushed_ok = bool(found) and found[-1] == self.d[tag]

    def pin(self, tag: str) -> str:
        return f"{self.repo}@{self.d[tag]}"

    def drop(self) -> None:
        for t in dict.fromkeys(self.tags):
            sh("docker", "rmi", t, check=False)
        for i in dict.fromkeys(self.ids):
            sh("docker", "rmi", i, check=False)


def machine_of(machine_id: str) -> str:
    return f"m{int(machine_id, 16)}"


def cname(app: str, slot: int, gen: int) -> str:
    return f"nca-{app}-main-{slot}-g{gen}"


def put(app: str, pod, path: str, text: str) -> None:
    live.mx(machine_of(pod.machine_id), "docker", "exec", "-i", cname(app, pod.slot, pod.generation), "sh", "-c", f"cat > {path} && sync", input=text)


def sha_in(app: str, pod, path: str) -> str:
    out = live.mx(machine_of(pod.machine_id), "docker", "exec", cname(app, pod.slot, pod.generation), "sha256sum", path, check=False)
    return out.split()[0] if out.split() else ""


def sha_on(machine: str, path: str) -> str:
    out = live.mx(machine, "sha256sum", path, check=False)
    return out.split()[0] if out.split() else ""


def vdir(app: str, name: str, slot: int, vid: str) -> str:
    return f"{VOLROOT}/{app}/{name}/main/{slot}.{vid}"


def dir_entries(app: str) -> dict[str, list[str]]:
    out = {}
    for m in MACHINES:
        out[m] = sorted(x for x in live.mx(m, "sh", "-c", f"ls -A {VOLROOT}/{app} 2>/dev/null", check=False).split() if x)
    return out


def vols(cl, app: str, state: str | None = None) -> list:
    return sorted(cl.volumes.list(app_id=app, **({"state": state} if state else {})), key=lambda v: (v.name, v.slot if v.slot is not None else -1))


def pods_of(cl, app: str) -> list:
    return sorted(cl.apps.pods(app), key=lambda p: p.slot)


def pod_key(p) -> tuple:
    return (p.id, p.slot, p.generation, p.image, p.machine_id, p.ready)


def wait_until(what: str, pred, timeout: float, every: float = 1.0):
    end = time.monotonic() + timeout
    last = None
    while True:
        try:
            last = pred()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = None
            err = f"{type(exc).__name__}: {str(exc)[:100]}"
        if time.monotonic() >= end:
            return None
        time.sleep(every)


def running_ok(app: str, pods: list, gen: int | None = None) -> bool:
    """Exactly the containers of these pods run, and no other container of the app."""
    want = {cname(app, p.slot, gen if gen is not None else p.generation) for p in pods}
    have = {c["name"] for c in containers(app, running_only=True)}
    return want == have


def settled(cl, app: str, n: int, pin: str, min_gen: int):
    pods = pods_of(cl, app)
    if len(pods) != n or not all(p.ready and p.image == pin and p.generation >= min_gen for p in pods):
        return None
    return pods if running_ok(app, pods) else None


class Gate:
    """Lets every thread of a wave start its rollback together; a seed that fails earlier still arrives."""

    def __init__(self, n: int):
        self.n = n
        self.cv = threading.Condition()

    def arrive(self, wait: bool = True, timeout: float = 900.0) -> None:
        with self.cv:
            self.n -= 1
            self.cv.notify_all()
            end = time.monotonic() + timeout
            while wait and self.n > 0 and time.monotonic() < end:
                self.cv.wait(1.0)


# -- one seed ------------------------------------------------------------------------------------------------

def run_seed(idx: int, seed: int, port: str, gate: Gate, ev: Events, rb_ctrl: str, R: dict) -> None:
    S = f"S{idx + 1:02d}"
    A, B = f"c030-s{idx + 1:02d}-a", f"c030-s{idx + 1:02d}-b"
    rng = random.Random(seed)
    n = rng.choice([1, 2, 3])
    nb = rng.choice([1, 2])
    order = rng.choice(["AB", "BA"])
    wr = [rng.choice(CTRL) for _ in range(5)]
    sizes = [rng.randrange(4096, 262144) for _ in range(8)]
    jitter = rng.uniform(0.0, 1.5)
    R.update(seed=seed, A=A, B=B, scale=n, scale_b=nb, order=order, write_ctrl=wr, rollback_ctrl=rb_ctrl, jitter=round(jitter, 3))
    info(S, f"seed {seed}: A={A} scale {n}, B={B} scale {nb}, deploy order {order}, write controllers {wr}, file sizes {sizes[:3]}, rollback through {rb_ctrl}, delay after the common start {jitter:.2f} s")
    cls = {m: client(m) for m in CTRL}
    imgs = Images(port, f"c030-s{idx + 1:02d}")
    arrived = False
    try:
        imgs.push("one", f"one-{seed}")
        imgs.push("two", f"two-{seed}")
        expect(S, "r1", imgs.pushed_ok and imgs.d["one"] != imgs.d["two"], "image 1 and image 2 pushed, digests differ and the digest of docker push equals the registry's",
               f"one {imgs.d['one'][:19]} two {imgs.d['two'][:19]}")
        pin1, pin2 = imgs.pin("one"), imgs.pin("two")

        def decl_a(tag: str, with_w: bool):
            vs = {"/data": Volume("v", type="local", size=VOL, retain=True)}
            if with_w:
                vs["/scratch"] = Volume("w", type="local", size=VOL, retain=False)
            return App(A, image=f"{imgs.repo}:{tag}", scale=n, volumes=vs, **SMALL)

        decl_b = App(B, image=f"{REG}/live/busybox:stable", scale=nb, volumes={"/data": Volume("b", type="local", size=VOL, retain=True)}, **SMALL)

        # r1: A (image 1, v retain true) and B, in the seed's order, through the seed's controllers
        dep = {}
        for k, who in enumerate(order):
            d = cls[wr[k]].deploy(decl_a("one", False) if who == "A" else decl_b)
            dep[who] = d
        r1 = dep["A"].revision
        R["r1"] = r1
        pods_a = wait_until("A on image 1", lambda: settled(cls[wr[2]], A, n, pin1, 1), 240)
        pods_b = wait_until("B up", lambda: (lambda ps: ps if len(ps) == nb and all(p.ready for p in ps) and running_ok(B, ps) else None)(pods_of(cls[wr[2]], B)), 240)
        vs = vols(cls[wr[2]], A)
        vb = vols(cls[wr[2]], B)
        ok = (dep["A"].action == "created" and dep["B"].action == "created" and pods_a is not None and pods_b is not None
              and [v.name for v in vs] == ["v"] * n and all(v.state == "available" for v in vs)
              and [v.name for v in vb] == ["b"] * nb and all(v.state == "available" for v in vb))
        expect(S, "r1", ok, f"r1 of A (revision {r1}) and B created; A {n} pods ready on image 1, B {nb} pods ready, volumes v x{n} and b x{nb} available, one running container per pod",
               f"A action {dep['A'].action} B action {dep['B'].action}")
        if not ok:
            return
        v_ids = {v.slot: v.id for v in vs}
        v_mach = {v.slot: v.machine_id for v in vs}
        b_ids = {v.slot: v.id for v in vb}
        # known files
        files = {}
        for p in pods_a:
            text = random.Random(f"{seed}-a-{p.slot}").randbytes(sizes[p.slot] // 2).hex()
            put(A, p, "/data/known", text)
            files[p.slot] = sha(text)
        bfiles = {}
        for p in pods_b:
            text = random.Random(f"{seed}-b-{p.slot}").randbytes(sizes[4 + p.slot] // 2).hex()
            put(B, p, "/data/known", text)
            bfiles[p.slot] = sha(text)
        ok = (all(sha_in(A, p, "/data/known") == files[p.slot] for p in pods_a)
              and all(sha_in(B, p, "/data/known") == bfiles[p.slot] for p in pods_b)
              and all(sha_on(machine_of(v_mach[s]), f"{vdir(A, 'v', s, v_ids[s])}/known") == files[s] for s in files))
        expect(S, "file", ok, f"known file written into v of each of the {n} slots of A and b of B's {nb}, read back in the containers and on the machine disks with the host's sha256",
               "A " + ",".join(f"{s}:{h[:12]}" for s, h in sorted(files.items())))

        # state of B before r2
        b_before = {"containers": [(c["m"], c["id"], c["name"], c["state"]) for c in containers(B)],
                    "pods": [pod_key(p) for p in pods_b], "app": app_raw(B, wr[3])}
        t_b0 = time.time()

        # r2: image 2, added volume w (retain false), scale unchanged
        hist1 = history_raw(A, wr[3])
        d2 = cls[wr[3]].deploy(decl_a("two", True))
        r2 = d2.revision
        R["r2"] = r2
        pods2 = wait_until("A on image 2", lambda: settled(cls[wr[4]], A, n, pin2, 2), 240)
        vs2 = vols(cls[wr[4]], A)
        st2 = cls[wr[4]].apps.status(A)
        v2 = [v for v in vs2 if v.name == "v"]
        w2 = [v for v in vs2 if v.name == "w"]
        ok = (d2.action == "updated" and pods2 is not None and len(v2) == n and len(w2) == n and all(v.state == "available" for v in vs2)
              and {v.slot: v.id for v in v2} == v_ids and {v.slot: v.machine_id for v in v2} == v_mach and st2.desired_pods == n)
        expect(S, "r2", ok, f"r2 (revision {r2}) updated A to image 2 with w (retain false): {n} pods ready on image 2 at generation >= 2, v x{n} with the same ids and machines, w x{n}, desired {st2.desired_pods}",
               f"action {d2.action}, generations {[p.generation for p in pods2 or []]}")
        if not ok:
            return
        w_ids = {v.slot: v.id for v in w2}
        for p in pods2:
            put(A, p, "/scratch/wfile", random.Random(f"{seed}-w-{p.slot}").randbytes(sizes[p.slot] // 4 + 8).hex())
        w_dirs_before = dir_entries(A)
        expect(S, "r2", sum("w" in e for e in w_dirs_before.values()) >= 1
               and all(sha_in(A, p, "/data/known") == files[p.slot] for p in pods2),
               "after r2 the directory w exists on the machines of A's slots and the known file of v is unchanged in the new containers",
               f"entries per machine {w_dirs_before}")
        gen2 = max(p.generation for p in pods2)
        hist2 = history_raw(A, wr[0])
        rev_before = cls[wr[0]].status().revision

        # common start of the rollbacks of the wave
        arrived = True
        gate.arrive()
        time.sleep(jitter)
        cl = cls[rb_ctrl]
        t_call0 = time.time()
        m_call0 = time.monotonic()
        dep3 = cl.apps.rollback(A, r1)
        t_call1 = time.time()
        R["call"] = {"start": t_call0, "end": t_call1, "via": rb_ctrl, "revision": dep3.revision, "action": dep3.action}
        info(S, f"rollback of {A} to {r1} through {rb_ctrl}: request {t_call0:.3f}, answer {t_call1:.3f} ({t_call1 - t_call0:.3f} s), new revision {dep3.revision}, action {dep3.action}")
        hist3 = history_raw(A, rb_ctrl)
        new = hist3.get(dep3.revision)
        rev_after = cl.status().revision
        same_entries = all(hist3.get(k, (None, None))[1] == v[1] for k, v in hist2.items())
        spec_eq = (new is not None and hist3[r1][0].get("spec") == new[0].get("spec")
                   and hist3[r1][0].get("resolved_images") == new[0].get("resolved_images"))
        a_after = json.loads(app_raw(A, rb_ctrl))
        only_v = [x.get("name") for x in (a_after.get("volumes") or {}).values()] == ["v"] if isinstance(a_after.get("volumes"), dict) else None
        expect(S, "call", dep3.revision > max(r2, rev_before) and rev_after >= dep3.revision and len(hist3) == len(hist2) + 1 and new is not None and spec_eq and same_entries and only_v is True,
               f"rollback committed a new revision {dep3.revision} (above r2 = {r2}; the cluster revision read before the call {rev_before}, after {rev_after}, other seeds commit in between), A's history {len(hist2)} to {len(hist3)} with the new entry under that id; its spec and resolved_images equal r1's; entries r1 and r2 byte-identical; A now declares only v",
               f"spec_eq {spec_eq}, entries identical {same_entries}, volumes declared {only_v}")

        # within 180 s
        deadline = m_call0 + BOUND
        t_pods = t_w = None
        pods3 = None
        wmsg = ""
        while time.monotonic() < deadline and (t_pods is None or t_w is None):
            if t_pods is None:
                try:
                    pods3 = settled(cl, A, n, pin1, gen2 + 1)
                except Exception:  # noqa: BLE001
                    pods3 = None
                if pods3:
                    t_pods = time.monotonic() - m_call0
                    tl = load()
            if t_w is None:
                try:
                    lw = [v for v in vols(cl, A) if v.name == "w"]
                    rw = [v for v in vols(cl, A, "retained") if v.name == "w"]
                    wmsg = f"api {len(lw)} retained {len(rw)}"
                    if not lw and not rw:
                        de = dir_entries(A)
                        if all("w" not in e for e in de.values()):
                            t_w = time.monotonic() - m_call0
                        else:
                            wmsg += f" dirs {de}"
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(1.0)
        R["t_pods"], R["t_w_gone"] = t_pods, t_w
        cons = containers(A, running_only=True)
        digs = {c["name"]: image_digests(c) for c in cons}
        digest1 = imgs.d["one"]
        on1 = bool(cons) and all(any(d.endswith("@" + digest1) for d in ds) for ds in digs.values())
        on2 = any(any(d.endswith("@" + imgs.d["two"]) for d in ds) for ds in digs.values())
        mnt = {c["name"]: mounts(c) for c in cons}
        ok = (t_pods is not None and pods3 is not None and t_pods <= BOUND and len(cons) == n and on1 and not on2
              and all("/scratch" not in x and "/data" in x for x in mnt.values()))
        expect(S, "pods", ok, f"within {BOUND:.0f} s every pod of A ran image 1's digest: {n} pods ready on image 1's pin at generation > {gen2}, {len(cons)} running containers, each with the digest of image 1 among its RepoDigests, none of image 2, none mounting /scratch",
               f"after {t_pods if t_pods is None else round(t_pods, 1)} s, generations {[p.generation for p in pods3 or []]}, digest {digest1[:19]}")
        expect(S, "w", t_w is not None and t_w <= BOUND, f"within {BOUND:.0f} s volume w is gone: not in volumes.list, not retained, no directory w on any machine",
               f"after {t_w if t_w is None else round(t_w, 1)} s" + ("" if t_w is not None else f"; last state: {wmsg}"))
        # v
        vs3 = vols(cl, A)
        v3 = [v for v in vs3 if v.name == "v"]
        okv = (len(vs3) == n and len(v3) == n and {v.slot: v.id for v in v3} == v_ids and {v.slot: v.machine_id for v in v3} == v_mach
               and all(v.state == "available" and v.size_bytes == 32 * 1024 * 1024 for v in v3))
        okf = bool(pods3) and all(sha_in(A, p, "/data/known") == files[p.slot] for p in pods3) and \
            all(sha_on(machine_of(v_mach[s]), f"{vdir(A, 'v', s, v_ids[s])}/known") == files[s] for s in files)
        expect(S, "v", okv and okf, f"volume v exists: {len(v3)} slots, same ids and machines, available; its file has the sha256 written before r2 in each new container and on each machine disk",
               "sha256 " + ",".join(f"{s}:{h[:12]}" for s, h in sorted(files.items())))
        t_end = time.time()
        # B
        pods_b2 = pods_of(cls[wr[0]], B)
        b_after = {"containers": [(c["m"], c["id"], c["name"], c["state"]) for c in containers(B)],
                   "pods": [pod_key(p) for p in pods_b2], "app": app_raw(B, wr[1])}
        ev_b = ev.of(B, t_b0, t_end)
        bsha = all(sha_in(B, p, "/data/known") == bfiles[p.slot] for p in pods_b2) and \
            all(sha_on(machine_of(p.machine_id), f"{vdir(B, 'b', p.slot, b_ids[p.slot])}/known") == bfiles[p.slot] for p in pods_b2)
        expect(S, "B", b_before["containers"] == b_after["containers"] and b_before["pods"] == b_after["pods"] and b_before["app"] == b_after["app"]
               and not ev_b and bsha and len(b_after["containers"]) == nb,
               f"B untouched from the start of r2 to the end: the {len(b_after['containers'])} container ids, B's pods, its app body and its file's sha256 unchanged, 0 container events",
               f"events {len(ev_b)}, ids {[c[1][:12] for c in b_after['containers']]}")
        R["b_ids"] = [c[1] for c in b_after["containers"]]
        R["b_app"] = sha(b_before["app"])
        R["events_a"] = len(ev.of(A, t_b0, t_end))
        R["load_at_pods"] = tl if t_pods is not None else None
    except Exception as exc:  # noqa: BLE001
        import traceback
        expect(S, "harness", False, f"exception {type(exc).__name__}: {str(exc)[:200]}", traceback.format_exc().splitlines()[-3:][0][:200])
    finally:
        if not arrived:
            gate.arrive(wait=False)
        imgs.drop()
        for c in cls.values():
            c.close()


# -- main ----------------------------------------------------------------------------------------------------

def main() -> int:
    port = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").splitlines()[0].strip()
    info("G", f"binary {live.mx('m1', 'nca', '--version').strip()}; leader at the start: m{int(live.cli('m1', 'cluster', 'status')['leader_id'])}; seeds {ARGS.first_seed}..{ARGS.first_seed + ARGS.seeds - 1}, waves of {ARGS.wave}")
    ev = Events()
    time.sleep(1.0)
    R0 = random.Random(ARGS.first_seed)
    shift = R0.randrange(3)
    seeds = list(range(ARGS.seeds))
    waves = [seeds[i:i + ARGS.wave] for i in range(0, len(seeds), ARGS.wave)]
    leader_start = f"m{int(live.cli('m1', 'cluster', 'status')['leader_id'])}"
    for w, wave in enumerate(waves):
        info("G", f"wave {w + 1} of {len(waves)}: seeds {[ARGS.first_seed + i for i in wave]}")
        gate = Gate(len(wave))
        ths = []
        for i in wave:
            RESULTS[i] = {}
            th = threading.Thread(target=run_seed, args=(i, ARGS.first_seed + i, port, gate, ev, CTRL[(i + shift) % 3], RESULTS[i]))
            th.start()
            ths.append(th)
        for th in ths:
            th.join()
        # A rollback is in flight from its request until its pods have settled (or 180 s): the call itself takes about 0.05 s.
        spans = sorted((RESULTS[i]["call"]["start"], RESULTS[i]["call"]["end"] + (RESULTS[i].get("t_pods") or BOUND)) for i in wave if "call" in RESULTS[i])
        inflight = max((sum(1 for a, b in spans if a <= s < b) for s, _ in spans), default=0)
        info("G", f"wave {w + 1}: {len(spans)} rollback calls, request times span {spans[-1][0] - spans[0][0] if spans else 0:.2f} s, "
                  f"answers {[round(RESULTS[i]['call']['end'] - RESULTS[i]['call']['start'], 3) for i in wave if 'call' in RESULTS[i]]} s, "
                  f"rollouts ended after {[round(RESULTS[i].get('t_pods') or 0, 1) for i in wave]} s, most rollouts in flight at once {inflight}")
        expect("G", "G", len(spans) == len(wave) and inflight >= 2 if len(wave) >= 2 else len(spans) == len(wave),
               f"the rollbacks of wave {w + 1} overlapped: {len(spans)} of {len(wave)} issued, the most rollouts (request until the pods settled) in flight at once {inflight}")
    # final sweep: every B still has its container ids
    sweep_ok = True
    for i in seeds:
        r = RESULTS.get(i, {})
        if "b_ids" not in r:
            sweep_ok = False
            continue
        now = [c["id"] for c in containers(r["B"])]
        if now != r["b_ids"]:
            sweep_ok = False
            info("G", f"sweep: {r['B']} had {r['b_ids']} now {now}")
        raw_now = sha(app_raw(r["B"], "m1"))
        if raw_now != r["b_app"]:
            sweep_ok = False
    expect("G", "G", sweep_ok, f"final sweep after all {len(seeds)} seeds: the container ids and the app body of every B equal what they were before its seed's r2")
    used = {}
    for i in seeds:
        c = RESULTS.get(i, {}).get("call")
        if c:
            used[c["via"]] = used.get(c["via"], 0) + 1
    lead_end = f"m{int(live.cli('m1', 'cluster', 'status')['leader_id'])}"
    expect("G", "G", all(used.get(m, 0) >= (len(seeds) // 3) for m in CTRL) if len(seeds) >= 3 else True,
           f"rollbacks per controller {used} (leader at the start {leader_start}, at the end {lead_end})")
    ev.stop()
    # summary
    lines = ["seed  app           scale  via  r1  r2  t_pods_s  t_w_gone_s  events_of_A"]
    for i in seeds:
        r = RESULTS.get(i, {})
        lines.append(f"{r.get('seed', '-')}  {r.get('A', '-'):12}  {r.get('scale', '-'):>5}  {r.get('rollback_ctrl', '-'):>3}  {r.get('r1', '-'):>3}  {r.get('r2', '-'):>3}  "
                     f"{'-' if r.get('t_pods') is None else round(r['t_pods'], 1):>8}  {'-' if r.get('t_w_gone') is None else round(r['t_w_gone'], 1):>10}  {r.get('events_a', '-')}")
    tot = {t: tuple(v) for t, v in sorted(TAGS.items())}
    lines.append("")
    lines.append(f"expectations judged: {sum(a + b for a, b in tot.values())}, failed {sum(b for _, b in tot.values())}; by tag (held, failed): {tot}")
    for f in FAILS:
        lines.append("FAIL " + f)
    (OUT / "summary.txt").write_text("\n".join(lines) + "\n")
    with gzip.open(OUT / "results.json.gz", "wt") as f:
        json.dump({str(k): v for k, v in RESULTS.items()}, f, indent=1, default=str)
    with gzip.open(OUT / "docker-events.jsonl.gz", "wt") as f:
        for r in sorted(ev.rows, key=lambda r: r["t"]):
            if (r["name"] or "").startswith("nca-c030-"):
                f.write(json.dumps(r) + "\n")
    print("\n".join(lines[-(len(FAILS) + 2):]))
    return 1 if FAILS else 0


if __name__ == "__main__":
    rc = main()
    say(f"expectations judged {sum(a + b for a, b in TAGS.values())}, failed {len(FAILS)}")
    sys.exit(rc)
