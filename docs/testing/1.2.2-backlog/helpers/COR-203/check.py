#!/usr/bin/env python3
"""COR-203: a moving tag changes nothing until an explicit refresh (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor203 LIVE_SUBNET_PREFIX=172.31.241 python3 check.py OUT_DIR [--parts main,live,seeds] [--seeds 50]

Parts: main = items (1) to (6) of the record (apps c203-a, c203-b, c203-d), live = item (7) (app c203-l),
seeds = the simulated-cluster part, run on the live cluster (INPROCESS decision), seeds 1..N.
The expectations are in expectations.md, committed before the first run. The admin key is read from the cluster work folder
and never printed. The product is never touched: a negative control is the same check on another daemon binary.
Exit 0 when every judged line holds, 1 otherwise.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App = nca.App

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--parts", default="main,live,seeds")
ap.add_argument("--seeds", type=int, default=50)
ap.add_argument("--parallel", type=int, default=17)
ap.add_argument("--seed-base", type=int, default=203000)
ap.add_argument("--steps", type=int, default=8)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
PARTS = set(ARGS.parts.split(","))

KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
MACHINE_IPS = {f"{SUBNET}.1{n}" for n in (1, 2, 3, 4)}
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
LOOP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
SMALL = dict(reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s", port=None, command=LOOP)
FMT = ('{{.Id}}|{{.Name}}|{{.Image}}|{{.Config.Image}}|{{index .Config.Labels "nca.generation"}}'
       '|{{.State.Status}}|{{.State.ExitCode}}')

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
LOCK = threading.Lock()
RNG = random.Random(ARGS.seed_base)
RESULTS: dict = {"seed_base": ARGS.seed_base}


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    with LOCK:
        TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
        if not cond:
            FAILS.append(f"{tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def info(what: str) -> None:
    say("info " + what)


def sh(*cmd, input=None, check=True, timeout=300) -> str:
    done = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


# -- raw HTTPS to the admin API ---------------------------------------------------------------------------

def get_json(m: str, path: str):
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3", "X-Request-Id": "req_" + uuid.uuid4().hex}
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=30)
    try:
        conn.request("GET", path, headers=hdr)
        r = conn.getresponse()
        text = r.read().decode("utf-8", "replace")
        if r.status != 200:
            raise RuntimeError(f"GET {path} on {m}: {r.status} {text[:160]}")
        return json.loads(text)
    finally:
        conn.close()


def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


CL = {m: client(m) for m in CTRL}
ADMIN = CL["m1"]


def leader() -> str:
    return f"m{int(live.cli('m1', 'cluster', 'status')['leader_id'])}"


# -- the registry: images, manifests, tag moves and the access log ------------------------------------------

PORT = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").splitlines()[0].strip()


def registry(method: str, repo: str, ref: str, body: bytes | None = None, ctype: str | None = None):
    headers = {"Accept": ACCEPT}
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(f"http://{PORT}/v2/{repo}/manifests/{ref}", method=method, headers=headers, data=body)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.headers.get("Docker-Content-Digest"), resp.headers.get("Content-Type"), resp.read()


def head(repo: str, ref: str) -> str:
    return registry("HEAD", repo, ref)[0]


def config_digest(repo: str, digest: str):
    _, _, body = registry("GET", repo, digest)
    doc = json.loads(body)
    if "manifests" in doc:
        import os
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
        pick_ = [x for x in doc["manifests"] if x.get("platform", {}).get("os") == "linux" and x.get("platform", {}).get("architecture") == arch]
        return config_digest(repo, pick_[0]["digest"]) if pick_ else None
    return doc.get("config", {}).get("digest")


ACCESS = re.compile(r'(\S+) \S+ \S+ \[[^\]]+\] "([A-Z]+) (\S+) HTTP/[\d.]+" (\d{3})')


def reg_requests() -> list[tuple[str, str, str, int]]:
    """Every access-log line of the registry container so far: (remote address, method, path, status)."""
    done = subprocess.run(["docker", "logs", f"{PREFIX}-registry"], capture_output=True, text=True, timeout=60)
    out = []
    for line in (done.stdout + done.stderr).splitlines():
        m = ACCESS.search(line)
        if m:
            out.append((m.group(1).split(":")[0], m.group(2), m.group(3), int(m.group(4))))
    return out


def manifest_requests(window: list, repo: str, by_tag: bool, ips: set | None = None) -> list:
    pat = re.compile(rf"^/v2/{re.escape(repo)}/manifests/(.+)$")
    out = []
    for ip, method, path, status in window:
        mm = pat.match(path.split("?")[0])
        if not mm or method not in ("GET", "HEAD"):
            continue
        is_digest = mm.group(1).startswith("sha256:")
        if is_digest == by_tag:
            continue
        if ips is not None and ip not in ips:
            continue
        out.append((ip, method, path, status))
    return out


LOCAL_IMAGES: list[str] = []
CFG_K: dict[str, str] = {}       # config digest -> marker label (m0 .. m8), for any registry digest of that image
DIG_K: dict[str, str] = {}       # manifest digest -> marker label


def build(k: int) -> str:
    local = f"c203-local:m{k}"
    LOCAL_IMAGES.append(local)
    sh("docker", "build", "-q", "-t", local, "-", input=f"FROM busybox:stable\nRUN echo m{k} > /marker\n")
    return local


def push(local: str, repo: str, tag: str) -> str:
    """Pushes the local image to the registry as repo:tag; returns the manifest digest the registry holds."""
    ref = f"{PORT}/{repo}:{tag}"
    sh("docker", "tag", local, ref)
    LOCAL_IMAGES.append(ref)
    pushed = sh("docker", "push", ref)
    found = re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)
    digest = head(repo, tag)
    label = local.split(":")[-1]
    cfg = config_digest(repo, digest)
    DIG_K[digest] = label
    if cfg:
        CFG_K[cfg] = label
    expect("SETUP", bool(digest) and bool(cfg) and (not found or found[-1] == digest),
           f"{repo}:{tag} ({label}) the registry holds the image and the digest of docker push (when it prints one) equals the registry's",
           f"{digest[:19]} config {str(cfg)[:19]} push printed {found[-1][:19] if found else None}")
    return digest


def cfg_of(repo: str, digest: str) -> str:
    return config_digest(repo, digest)


# -- the machines: containers ---------------------------------------------------------------------------------

def rows_of(m: str, flt: str) -> list[dict]:
    cmd = f"docker ps -aq --no-trunc --filter name={flt} | xargs -r docker inspect --format '{FMT}'"
    out = live.mx(m, "sh", "-c", cmd, check=False, timeout=60)
    rows = []
    for line in out.splitlines():
        p = line.split("|")
        if len(p) < 7:
            continue
        gen = p[4]
        rows.append({"m": m, "id": p[0], "name": p[1].lstrip("/"), "image_id": p[2], "cfg_image": p[3],
                     "gen": int(gen) if gen.isdigit() else None, "status": p[5], "exit": p[6]})
    return rows


def containers_now(app: str) -> list[dict]:
    """Every container (any state) of the app on the 4 machines, read now."""
    out = []
    res: dict = {}

    def one(m):
        res[m] = rows_of(m, f"nca-{app}-")

    ts = [threading.Thread(target=one, args=(m,)) for m in MACHINES]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    for m in MACHINES:
        out += [r for r in res.get(m, []) if r["name"].startswith(f"nca-{app}-")]
    return sorted(out, key=lambda r: (r["m"], r["name"]))


class Poller(threading.Thread):
    """Every container of the check (names starting nca-c203) on the 4 machines, every 1 s; keeps every row ever seen."""

    def __init__(self):
        super().__init__(daemon=True)
        self.halt = threading.Event()
        self.cycles: list[tuple[float, float, list[dict]]] = []
        self.seen: dict[str, dict] = {}
        self.samples: list[tuple[str, int, str]] = []   # (container id, generation, image id) of each distinct sighting
        self._sig: set = set()

    def run(self):
        while not self.halt.is_set():
            t0 = time.time()
            res: dict = {}

            def one(m):
                try:
                    res[m] = rows_of(m, "nca-c203")
                except Exception:  # noqa: BLE001
                    res[m] = None

            ts = [threading.Thread(target=one, args=(m,)) for m in MACHINES]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            if any(v is None for v in res.values()):
                continue
            rows = [r for m in MACHINES for r in res[m]]
            for r in rows:
                self.seen.setdefault(r["id"], r)
                sig = (r["id"], r["gen"], r["image_id"])
                if sig not in self._sig:
                    self._sig.add(sig)
                    self.samples.append(sig)
            self.cycles.append((t0, time.time(), rows))
            self.halt.wait(max(0.0, 1.0 - (time.time() - t0)))

    def after(self, t: float, timeout: float = 20.0) -> list[dict]:
        """The rows of the first full sweep that started after time t."""
        end = time.time() + timeout
        while time.time() < end:
            for t0, _t1, rows in list(self.cycles[-8:]):
                if t0 > t:
                    return rows
            time.sleep(0.2)
        return self.cycles[-1][2] if self.cycles else []


POLL = Poller()


def running_rows(app: str, direct: bool, t: float | None = None) -> list[dict]:
    rows = containers_now(app) if direct else [r for r in POLL.after(t if t is not None else time.time())
                                                if r["name"].startswith(f"nca-{app}-")]
    return [r for r in rows if r["status"] == "running"]


class Events:
    """Container events of the inner Docker of every machine, from now on, kept in memory."""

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
                              "id": e.get("id", ""), "name": at.get("name"), "gen": at.get("nca.generation")})

    def of(self, app: str, t_from: float, actions=None) -> list[dict]:
        return sorted((r for r in list(self.rows) if (r["name"] or "").startswith(f"nca-{app}-") and r["t"] >= t_from
                       and (actions is None or r["action"] in actions)), key=lambda r: r["t"])

    def stop(self):
        for p in self.procs:
            p.terminate()


EV = Events()


def repo_digests(m: str, image_id: str) -> list[str]:
    return json.loads(live.mx(m, "docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id, check=False) or "[]")


# -- reading the cluster -------------------------------------------------------------------------------------

def hist(c, app: str) -> list:
    return list(c.apps.history(app))


def hist_state(c, app: str) -> tuple[int, int]:
    h = hist(c, app)
    return len(h), (max(r.id for r in h) if h else 0)


def wait_rollout(app: str, desired: int, want_ref: str, want_cfg: str, timeout: float, gen_above: int | None = None,
                 direct: bool = True, c=None) -> dict:
    """Until `desired` pods are ready at one generation (above gen_above when given), all `want_ref`, and exactly `desired`
    containers run, all with image id want_cfg and Config.Image want_ref."""
    c = c or ADMIN
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            st = c.apps.status(app)
            pods = c.apps.pods(app)
        except Exception as exc:  # noqa: BLE001
            last = f"api {type(exc).__name__}"
            time.sleep(1.0)
            continue
        note_pods(app, pods)
        gens = {p.generation for p in pods}
        api_ok = (len(pods) == desired and st.ready_pods == desired and all(p.ready and p.image == want_ref for p in pods)
                  and len(gens) == 1 and (gen_above is None or st.generation > gen_above) and st.generation in gens)
        if api_ok:
            rows = running_rows(app, direct, time.time() if not direct else None)
            if len(rows) == desired and all(r["image_id"] == want_cfg and r["cfg_image"] == want_ref for r in rows):
                return {"ok": True, "seconds": time.time() - t0, "gen": st.generation, "pods": pods, "rows": rows, "t_end": time.time()}
            last = f"api ok, containers {[(r['m'], r['status'], r['image_id'][:15], r['cfg_image'][-15:]) for r in rows]}"
        else:
            last = (f"gen {st.generation} desired {st.desired_pods} ready {st.ready_pods} pods "
                    f"{[(p.generation, p.ready, p.image.split('@')[-1][:15]) for p in pods]}")
        time.sleep(1.0)
    return {"ok": False, "seconds": time.time() - t0, "last": last, "t_end": time.time()}


POD_SAMPLES: dict[str, set] = {}      # app -> {(generation, pod image)} seen


def note_pods(app: str, pods) -> None:
    with LOCK:
        s = POD_SAMPLES.setdefault(app, set())
        for p in pods:
            s.add((p.generation, p.image))


def proof(r: dict) -> dict:
    return {"m": r["m"], "cid": r["id"][:12], "image_id": r["image_id"], "cfg_image": r["cfg_image"], "gen": r["gen"],
            "repo_digests": repo_digests(r["m"], r["image_id"])}


def judge_running(tag: str, what: str, rows: list[dict], ref: str, cfg: str, expected_n: int) -> None:
    ps = [proof(r) for r in rows]
    good = (len(ps) == expected_n and all(p["image_id"] == cfg and ref in p["repo_digests"] and p["cfg_image"] == ref for p in ps))
    expect(tag, good, f"{what}: {len(ps)} running containers (want {expected_n}), each image id = config digest of the pinned image, "
           f"RepoDigests has it, Config.Image = {ref.split('/', 1)[-1][:40]}",
           "; ".join(f"{p['m']} {p['cid']} gen {p['gen']} {p['image_id'][:19]} image {p['cfg_image'].split('@')[-1][:15]}" for p in ps))


def mkapp(app_id: str, image: str, scale: int, cpu: float = 0.05, env: dict | None = None):
    kw = dict(SMALL)
    kw["reserved_cpu"] = cpu
    if env:
        kw["env"] = env
    return App(app_id, image=image, scale=scale, **kw)


# ----------------------------------------------------------------------------------------------------------------
# Part main: items (1) to (6)
# ----------------------------------------------------------------------------------------------------------------

def part_main(img: dict) -> None:
    say("== part main: items (1) to (6)")
    repo_a, repo_b, repo_d = "live/c203a", "live/c203b", "live/c203d"
    image_a, image_b = f"{REG}/{repo_a}:1", f"{REG}/{repo_b}:1"
    A, B = img["a_A"], img["a_B"]
    refA, refB = f"{REG}/{repo_a}@{A}", f"{REG}/{repo_a}@{B}"
    cfgA, cfgB = cfg_of(repo_a, A), cfg_of(repo_a, B)
    R: dict = {"registry_digests": {"A": A, "B": B, "cfgA": cfgA, "cfgB": cfgB}}
    RESULTS["main"] = R
    expect("M0", head(repo_a, "1") == A, "tag c203a:1 points at digest A", A[:19])

    # M0: first deploy
    w0 = reg_requests()
    t_dep = time.time()
    spec = mkapp("c203-a", image_a, 3)
    dep = CL[RNG.choice(CTRL)].deploy(spec)
    st = dep.wait_ready(timeout="4m")
    info(f"first deploy: action {dep.action} revision {dep.revision}, ready after {time.time() - t_dep:.1f} s, state {st.state}")
    expect("M0", dep.action == "created", "first deploy is created")
    r0 = wait_rollout("c203-a", 3, refA, cfgA, 120)
    expect("M0", r0["ok"], f"3 pods ready, each Pod.image = repo@A, 3 containers on A, after {r0['seconds']:.1f} s", str(r0.get("last", "")))
    h = hist(ADMIN, "c203-a")
    expect("M0", len(h) == 1 and h[0].resolved_images == {image_a: refA}, "history has 1 entry and its resolved_images pins the tag to A",
           str([r.resolved_images for r in h]))
    if r0["ok"]:
        judge_running("M0", "first deploy", r0["rows"], refA, cfgA, 3)
    w1 = reg_requests()
    tags = manifest_requests(w1[len(w0):], repo_a, True, MACHINE_IPS)
    expect("M0", len(tags) >= 1, f"the registry log shows by-tag manifest requests of the repository from the machines during the first deploy: {len(tags)}",
           "; ".join(f"{ip} {m} {p.rsplit('/', 1)[-1]}" for ip, m, p, _ in tags[:4]))
    gen0 = r0.get("gen")
    rev_dep0 = dep.revision

    # the second app, tag not moved
    specb = mkapp("c203-b", image_b, 2)
    depb = CL[RNG.choice(CTRL)].deploy(specb)
    depb.wait_ready(timeout="4m")
    rb = wait_rollout("c203-b", 2, f"{REG}/{repo_b}@{img['b_C']}", cfg_of(repo_b, img["b_C"]), 120)
    expect("M4", rb["ok"], f"second app c203-b: 2 pods ready on its digest, after {rb['seconds']:.1f} s")

    # move the tag to B
    push(img["local_B"], repo_a, "1")
    expect("M1", head(repo_a, "1") == B, "tag c203a:1 now answers digest B (moved by docker push)", B[:19])

    # M1: three identical redeploys through the three controllers, in an order drawn by the seed
    order = CTRL[:]
    RNG.shuffle(order)
    before_c = {r["id"] for r in containers_now("c203-a")}
    before_p = {(p.id, p.generation) for p in ADMIN.apps.pods("c203-a")}
    hs0 = hist_state(ADMIN, "c203-a")
    w0 = reg_requests()
    receipts = []
    for m in order:
        t = time.time()
        d = CL[m].deploy(spec)
        receipts.append((m, d.action, d.revision, round(time.time() - t, 2)))
    info(f"(1) three identical redeploys through {order}: {receipts}")
    expect("M1", all(a == "unchanged" for _, a, _, _ in receipts), "(1) the three identical redeploys are unchanged", str(receipts))
    expect("M1", len({rv for _, _, rv, _ in receipts}) == 1, "(1) the three receipts carry one revision", str([rv for _, _, rv, _ in receipts]))
    info(f"(1) the receipts' revision {receipts[0][2]}; revision of the preceding write (deploy of c203-b) was {depb.revision}")
    time.sleep(10)
    after_c = {r["id"] for r in containers_now("c203-a")}
    after_p = {(p.id, p.generation) for p in ADMIN.apps.pods("c203-a")}
    expect("M1", hist_state(ADMIN, "c203-a") == hs0, f"(1) history count and newest id unchanged: {hs0} -> {hist_state(ADMIN, 'c203-a')}")
    expect("M1", after_c == before_c, f"(1) container IDs unchanged after 10 s ({len(before_c)} before, {len(after_c)} after)")
    expect("M1", after_p == before_p and all(p.image == refA for p in ADMIN.apps.pods("c203-a")),
           "(1) the same pod IDs at the same generation, all on repo@A")
    wr = reg_requests()[len(w0):]
    info(f"(1) by-tag manifest requests of c203a from the machines during the three redeploys: "
         f"{len(manifest_requests(wr, repo_a, True, MACHINE_IPS))}")

    # M2: kill one pod
    rows = running_rows("c203-a", True)
    victim = RNG.choice(rows)
    t_kill = time.time()
    live.mx(victim["m"], "docker", "kill", victim["id"])
    info(f"(2) docker kill of container {victim['id'][:12]} on {victim['m']} at {t_kill:.1f}")
    r2 = wait_rollout("c203-a", 3, refA, cfgA, 120)
    started = [e for e in EV.of("c203-a", t_kill - 0.5, actions={"start"})]
    expect("M2", r2["ok"], f"(2) after the kill 3 pods ready, each repo@A, 3 containers on A, after {r2['seconds']:.1f} s", str(r2.get("last", "")))
    expect("M2", len(started) >= 1, f"(2) a container of the app started after the kill: {len(started)} start events",
           "; ".join(f"{e['m']} {e['name']}" for e in started[:3]))
    if r2["ok"]:
        judge_running("M2", "replacement", r2["rows"], refA, cfgA, 3)
        info(f"(2) containers running after the recovery: {len(r2['rows'])}, of which new since before the kill: "
             f"{len({r['id'] for r in r2['rows']} - before_c)}; the killed container is among them: {victim['id'] in {r['id'] for r in r2['rows']}}")
    expect("M2", hist_state(ADMIN, "c203-a") == hs0, "(2) the kill added no history entry")
    wr = reg_requests()
    info(f"(2) by-tag manifest requests of c203a from the machines since the first deploy ended: "
         f"{len(manifest_requests(wr[len(w1):], repo_a, True, MACHINE_IPS))} (the redeploy and kill parts)")

    # M3: change cpu
    gen_before = ADMIN.apps.status("c203-a").generation
    hs = hist_state(ADMIN, "c203-a")
    t = time.time()
    spec3 = mkapp("c203-a", image_a, 3, cpu=0.06)
    d3 = CL[RNG.choice(CTRL)].deploy(spec3)
    expect("M3", d3.action == "updated", f"(3) cpu change is updated (revision {d3.revision})")
    r3 = wait_rollout("c203-a", 3, refA, cfgA, 120, gen_above=gen_before)
    expect("M3", r3["ok"], f"(3) 3 pods ready at generation {r3.get('gen')} (was {gen_before}), all repo@A, 3 containers on A, after {r3['seconds']:.1f} s",
           str(r3.get("last", "")))
    time.sleep(10)
    h = hist(ADMIN, "c203-a")
    expect("M3", len(h) == hs[0] + 1 and max(r.id for r in h) > hs[1], f"(3) exactly one new revision: history {hs} -> {hist_state(ADMIN, 'c203-a')}")
    expect("M3", h[0].resolved_images == {image_a: refA}, "(3) the new revision's resolved_images pins A", str(h[0].resolved_images))
    if r3["ok"]:
        judge_running("M3", "after the cpu change", r3["rows"], refA, cfgA, 3)

    # M4: refresh on the second app, tag not moved
    hsb = hist_state(ADMIN, "c203-b")
    cb_before = {r["id"] for r in containers_now("c203-b")}
    d4 = CL[RNG.choice(CTRL)].deploy(specb, refresh_images=True)
    info(f"(4) refresh_images=True on c203-b: action {d4.action} revision {d4.revision}")
    expect("M4", d4.action == "unchanged", "(4) refresh_images=True on an app whose tag did not move is unchanged")
    time.sleep(10)
    expect("M4", hist_state(ADMIN, "c203-b") == hsb, f"(4) no revision: history {hsb} -> {hist_state(ADMIN, 'c203-b')}")
    expect("M4", {r["id"] for r in containers_now("c203-b")} == cb_before, "(4) no rollout: container IDs of c203-b unchanged after 10 s")

    # M5: refresh on the moved app
    gen_before = ADMIN.apps.status("c203-a").generation
    hs = hist_state(ADMIN, "c203-a")
    t5 = time.time()
    d5 = CL[RNG.choice(CTRL)].deploy(spec3, refresh_images=True)
    expect("M5", d5.action == "updated", f"(5) refresh_images=True on the moved app is updated (revision {d5.revision})")
    r5 = wait_rollout("c203-a", 3, refB, cfgB, 120, gen_above=gen_before)
    took = time.time() - t5
    expect("M5", r5["ok"] and took <= 120, f"(5) 3 pods ready at generation {r5.get('gen')} (was {gen_before}), all repo@B, 3 containers on B, {took:.1f} s after the call (bound 120 s)",
           str(r5.get("last", "")))
    time.sleep(10)
    h = hist(ADMIN, "c203-a")
    expect("M5", len(h) == hs[0] + 1 and max(r.id for r in h) > hs[1], f"(5) exactly one new revision: history {hs} -> {hist_state(ADMIN, 'c203-a')}")
    expect("M5", h[0].resolved_images == {image_a: refB}, "(5) the new revision's resolved_images pins B", str(h[0].resolved_images))
    if r5["ok"]:
        judge_running("M5", "after the refresh", r5["rows"], refB, cfgB, 3)
    R.update({"rollout_seconds_refresh": r5["seconds"], "load_after_refresh": load()})

    # M6: digest-pinned deploy
    D = img["d_D"]
    refD = f"{REG}/{repo_d}@{D}"
    cfgD = cfg_of(repo_d, D)
    w0 = reg_requests()
    depd = CL[RNG.choice(CTRL)].deploy(mkapp("c203-d", refD, 2))
    depd.wait_ready(timeout="4m")
    rd = wait_rollout("c203-d", 2, refD, cfgD, 120)
    time.sleep(3)
    wd = reg_requests()[len(w0):]
    tags = manifest_requests(wd, repo_d, True)
    digs = manifest_requests(wd, repo_d, False)
    expect("M6", len(tags) == 0, f"(6) deploy of image@sha256:... made {len(tags)} by-tag manifest requests in the registry log (by-digest: {len(digs)})",
           "; ".join(f"{ip} {m} {p.rsplit('/', 1)[-1][:20]}" for ip, m, p, _ in tags[:4]))
    expect("M6", rd["ok"], f"(6) the pods of c203-d ready on repo@D after {rd['seconds']:.1f} s", str(rd.get("last", "")))
    info("(6) by-digest manifest requests in the window: " + "; ".join(f"{ip} {m} {p.rsplit('/', 1)[-1][:19]} {s}" for ip, m, p, s in digs[:10]))
    R["digest_deploy"] = {"by_tag": len(tags), "by_digest": [list(x) for x in digs]}
    for a in ("c203-a", "c203-b", "c203-d"):
        try:
            CL["m1"].apps.remove(a)
        except Exception as exc:  # noqa: BLE001
            info(f"remove {a}: {type(exc).__name__}")


# ----------------------------------------------------------------------------------------------------------------
# Part live: item (7)
# ----------------------------------------------------------------------------------------------------------------

def part_live(img: dict) -> None:
    say("== part live: item (7)")
    repo = "live/c203l"
    image = f"{REG}/{repo}:1"
    A, B = img["l_A"], img["l_B"]
    refA = f"{REG}/{repo}@{A}"
    cfgA = cfg_of(repo, A)
    R: dict = {}
    RESULTS["live"] = R
    spec = mkapp("c203-l", image, 3)
    dep = CL[RNG.choice(CTRL)].deploy(spec)
    dep.wait_ready(timeout="4m")
    r1 = wait_rollout("c203-l", 3, refA, cfgA, 120)
    expect("L1", r1["ok"], f"(7) 3 pods ready on A, 3 containers on A, after {r1['seconds']:.1f} s", str(r1.get("last", "")))
    push(img["local_lB"], repo, "1")
    expect("L1", head(repo, "1") == B, "(7) the tag was pushed to another image: it answers B now", B[:19])
    hs = hist_state(ADMIN, "c203-l")
    d2 = CL[RNG.choice(CTRL)].deploy(spec)
    time.sleep(3)
    expect("L2", d2.action == "unchanged" and hist_state(ADMIN, "c203-l") == hs, f"(7) the unchanged redeploy is unchanged, history {hs} -> {hist_state(ADMIN, 'c203-l')}")
    spec6 = mkapp("c203-l", image, 6)
    d3 = CL[RNG.choice(CTRL)].deploy(spec6)
    r3 = wait_rollout("c203-l", 6, refA, cfgA, 240)
    expect("L3", r3["ok"], f"(7) scale to 6: 6 pods ready on A, 6 containers on A, after {r3['seconds']:.1f} s (receipt {d3.action})", str(r3.get("last", "")))
    rows = r3.get("rows") or running_rows("c203-l", True)
    per_machine: dict[str, list] = {}
    for r in rows:
        per_machine.setdefault(r["m"], []).append(r)
    R["containers_per_machine"] = {m: len(v) for m, v in per_machine.items()}
    # L4: one container removed through the VM's Docker
    P = RNG.choice(sorted(per_machine))
    victim = RNG.choice(per_machine[P])
    ids_before = {r["id"] for r in rows}
    t_rm = time.time()
    live.mx(P, "docker", "rm", "-f", victim["id"])
    info(f"(7) docker rm -f {victim['id'][:12]} on {P} (machines hold {R['containers_per_machine']})")
    r4 = wait_rollout("c203-l", 6, refA, cfgA, 120)
    started = EV.of("c203-l", t_rm - 0.5, actions={"start"})
    expect("L4", r4["ok"], f"(7) after the container was removed: 6 pods ready on A and 6 containers on A, after {r4['seconds']:.1f} s", str(r4.get("last", "")))
    expect("L4", len(started) >= 1 and (not r4["ok"] or victim["id"] not in {r["id"] for r in r4["rows"]}),
           f"(7) the removed container is gone and a container started after the removal ({len(started)} start events)")
    # L5: the old image deleted from one VM's cache
    rows = r4.get("rows") or running_rows("c203-l", True)
    per_machine = {}
    for r in rows:
        per_machine.setdefault(r["m"], []).append(r)
    others = sorted(m for m in per_machine if m != P) or sorted(per_machine)
    Q = RNG.choice(others)
    image_id = per_machine[Q][0]["image_id"]
    gone = [r["id"] for r in containers_now("c203-l") if r["m"] == Q]
    wlog = reg_requests()
    # one shell command on the machine, so that the daemon cannot recreate a container from the cache in between
    live.mx(Q, "sh", "-c", f"docker rm -f {' '.join(gone)}; docker rmi -f {refA}; docker rmi -f {image_id}", check=False)
    absent = live.mx(Q, "docker", "image", "inspect", image_id, check=False, timeout=30).strip() in ("", "[]")
    expect("L5", absent, f"(7) the image of A is absent from the cache of {Q} after docker rm -f of its {len(gone)} containers and docker rmi",
           f"image id {image_id[:19]}")
    t_del = time.time()
    r5 = wait_rollout("c203-l", 6, refA, cfgA, 120)
    expect("L5", r5["ok"], f"(7) after the cache deletion on {Q}: 6 pods ready on A and 6 containers on A, after {r5['seconds']:.1f} s", str(r5.get("last", "")))
    back = live.mx(Q, "docker", "image", "inspect", "--format", "{{.Id}}", refA, check=False).strip()
    expect("L5", back == cfgA, f"(7) the machine {Q} pulled the image of A again (by digest) and holds it: {back[:19]}")
    wq = reg_requests()[len(wlog):]
    tagq = manifest_requests(wq, "live/c203l", True, {live.ip_of(Q)})
    digq = manifest_requests(wq, "live/c203l", False, {live.ip_of(Q)})
    anyq = [x for x in wq if x[0] == live.ip_of(Q) and x[2].startswith("/v2/live/c203l/")]
    expect("L5", len(tagq) == 0, f"(7) {Q} made {len(tagq)} by-tag manifest requests of c203l while it recreated the containers (by-digest manifest: {len(digq)})",
           "; ".join(f"{m} {p.rsplit('/', 1)[-1][:20]}" for _, m, p, _ in tagq[:4]))
    expect("L5", len(anyq) >= 1, f"(7) {Q} fetched the image from the registry again: {len(anyq)} requests of c203l from {Q} in the window "
           f"({sum(1 for x in anyq if '/blobs/' in x[2])} blob, {len(digq)} manifest by digest, {len(tagq)} manifest by tag)")
    # L6: final state
    pods = ADMIN.apps.pods("c203-l")
    expect("L6", len(pods) == 6 and all(p.ready and p.image == refA for p in pods), f"(7) all 6 pods report ready, each Pod.image = repo@A",
           str(sorted({p.image.split('@')[-1][:15] for p in pods})))
    rows = containers_now("c203-l")
    running = [r for r in rows if r["status"] == "running"]
    judge_running("L6", "(7) end state", running, refA, cfgA, 6)
    expect("L6", head(repo, "1") == B, "(7) the registry's tag still answers B at the end (a tag resolution would have given B)", B[:19])
    R.update({"P": P, "Q": Q, "removed": victim["id"][:12], "pods": [(p.id, p.machine_id, p.image.split("@")[-1][:19]) for p in pods]})
    try:
        CL["m1"].apps.remove("c203-l")
    except Exception as exc:  # noqa: BLE001
        info(f"remove c203-l: {type(exc).__name__}")


# ----------------------------------------------------------------------------------------------------------------
# Part seeds: the simulated-cluster part, run on the live cluster
# ----------------------------------------------------------------------------------------------------------------

SEED_REPO = "live/c203s"
VARIANTS: list[dict] = []      # k -> {digest, cfg, ctype, body}
CALLS: list[dict] = []
MOVES: list[dict] = []
SEED_RESULTS: dict[int, dict] = {}
INFLIGHT = {"now": 0, "max": 0}


def put_tag(tag: str, k: int) -> dict:
    v = VARIANTS[k]
    t0 = time.time()
    got, _, _ = registry("PUT", SEED_REPO, tag, body=v["body"], ctype=v["ctype"])
    t1 = time.time()
    rec = {"tag": tag, "k": k, "t0": t0, "t1": t1, "digest": got}
    with LOCK:
        MOVES.append(rec)
    return rec


class Seed:
    def __init__(self, n: int):
        self.n = n
        self.rng = random.Random(ARGS.seed_base + n)
        self.app = f"c203s{n:02d}"
        self.image = f"{REG}/{SEED_REPO}:{self.app}"
        self.steps: list[dict] = []
        self.fails: list[str] = []
        self.cl = {m: client(m) for m in CTRL}

    def ref(self, k: int) -> str:
        return f"{REG}/{SEED_REPO}@{VARIANTS[k]['digest']}"

    def spec(self, scale: int, v: int):
        return mkapp(self.app, self.image, scale, cpu=0.02, env={"V": str(v)})

    def fail(self, step: int, what: str) -> None:
        self.fails.append(f"step {step}: {what}")

    def deploy(self, scale: int, v: int, refresh: bool = False, via: str | None = None):
        m = via or self.rng.choice(CTRL)
        with LOCK:
            INFLIGHT["now"] += 1
            INFLIGHT["max"] = max(INFLIGHT["max"], INFLIGHT["now"])
        t0 = time.time()
        try:
            d = self.cl[m].deploy(self.spec(scale, v), refresh_images=True) if refresh else self.cl[m].deploy(self.spec(scale, v))
        finally:
            with LOCK:
                INFLIGHT["now"] -= 1
        return d, m, t0, time.time()

    def settle(self, desired: int, ref: str, cfg: str, gen_above: int | None, step: int, t_after: float):
        r = wait_rollout(self.app, desired, ref, cfg, 120, gen_above=gen_above, direct=False, c=self.cl["m1"])
        if not r["ok"]:
            self.fail(step, f"did not settle within 120 s on {ref.split('@')[-1][:15]}: {r.get('last')}")
        return r

    def run(self) -> None:
        try:
            self.go()
        except Exception as exc:  # noqa: BLE001
            self.fail(-1, f"exception {type(exc).__name__}: {str(exc)[:200]} {traceback.format_exc().splitlines()[-3][:120]}")
        if getattr(self, "stop_sampler", None):
            self.stop_sampler.set()
        for c in self.cl.values():
            c.close()

    def go(self) -> None:
        rng, app = self.rng, self.app
        nk = len(VARIANTS)
        T = rng.randrange(nk)            # the tag's variant
        P = T                            # the pinned variant
        put_tag(app, T)
        scale, v = 2, 0
        t_start = time.time()
        stop = threading.Event()

        def sample_pods():
            i = 0
            while not stop.is_set():
                try:
                    note_pods(app, self.cl[CTRL[i % 3]].apps.pods(app))
                except Exception:  # noqa: BLE001
                    pass
                i += 1
                stop.wait(1.0)

        sampler = threading.Thread(target=sample_pods, daemon=True)
        sampler.start()
        self.stop_sampler = stop
        d, via, t0, t1 = self.deploy(scale, v)
        d.wait_ready(timeout="4m")
        if d.action != "created":
            self.fail(0, f"first deploy was {d.action}")
        r = self.settle(scale, self.ref(P), VARIANTS[P]["cfg"], None, 0, time.time())
        gen = r.get("gen") or 0
        ops = rng.choices(["redeploy", "change", "scale", "kill", "refresh"], weights=[2, 2, 1, 2, 1], k=ARGS.steps)
        if "refresh" not in ops:
            ops[rng.randrange(len(ops))] = "refresh"
        info_steps = []
        for i, op in enumerate(ops, 1):
            hs0 = hist_state(self.cl["m1"], app)
            before_c = {c["id"] for c in POLL.after(time.time()) if c["name"].startswith(f"nca-{app}-")}
            step = {"i": i, "op": op, "P": P, "T": T, "scale": scale, "v": v, "via": None, "moved": None}
            mover = None
            move_to = None
            if op == "refresh":
                if rng.random() < 0.7:
                    move_to = rng.choice([k for k in range(nk) if k != T])
                    step["moved"] = put_tag(app, move_to)
                    T = move_to
            elif rng.random() < 0.6:
                move_to = rng.choice([k for k in range(nk) if k != T])
                delay_mover, delay_op = (rng.random() * 0.4, 0.0) if rng.random() < 0.5 else (0.0, rng.random() * 0.4)

                def do_move(k=move_to, dl=delay_mover, st=step):
                    time.sleep(dl)
                    st["moved"] = put_tag(app, k)

                mover = threading.Thread(target=do_move)
                mover.start()
                time.sleep(delay_op)
                T = move_to
            step["T_after_move"] = T
            t_op = time.time()
            ok_res = None
            action = None
            gen_above = None
            desired = scale
            expect_updated = False
            try:
                if op == "redeploy":
                    d, via, t0, t1 = self.deploy(scale, v)
                    action = d.action
                    ok_res = d.action == "unchanged"
                elif op == "change":
                    v += 1
                    d, via, t0, t1 = self.deploy(scale, v)
                    action = d.action
                    ok_res, expect_updated = d.action == "updated", True
                    gen_above = gen
                elif op == "scale":
                    scale2 = rng.choice([s for s in (2, 3, 4) if s != scale])
                    scale = scale2
                    desired = scale
                    d, via, t0, t1 = self.deploy(scale, v)
                    action = d.action
                    ok_res, expect_updated = d.action == "updated", True
                elif op == "kill":
                    rows = [c for c in POLL.after(time.time()) if c["name"].startswith(f"nca-{app}-") and c["status"] == "running"]
                    victim = rng.choice(rows)
                    t0 = time.time()
                    live.mx(victim["m"], "docker", "kill", victim["id"], check=False)
                    t1 = time.time()
                    via = victim["m"]
                    ok_res = True
                    step["victim"] = victim["id"][:12]
                    # the API may still show the old state for a moment: wait until the victim is not running
                    end = time.time() + 20
                    while time.time() < end:
                        cur = {c["id"]: c for c in POLL.after(time.time())}
                        if victim["id"] not in cur or cur[victim["id"]]["status"] != "running":
                            break
                elif op == "refresh":
                    changed = P != T
                    d, via, t0, t1 = self.deploy(scale, v, refresh=True)
                    action = d.action
                    ok_res = d.action == ("updated" if changed else "unchanged")
                    expect_updated = changed
                    if changed:
                        P = T
                        gen_above = gen
            except Exception as exc:  # noqa: BLE001
                self.fail(i, f"{op}: exception {type(exc).__name__}: {str(exc)[:160]}")
                break
            if mover:
                mover.join()
            step.update({"t0": t0, "t1": t1, "via": via, "P_after": P, "T_final": T, "action": action})
            with LOCK:
                CALLS.append({"seed": self.n, "step": i, "op": op, "t0": t0, "t1": t1, "via": via})
            if not ok_res:
                self.fail(i, f"{op}: receipt action {step['action']} (expected {'updated' if expect_updated else 'unchanged'}) with P={P}, T={T}")
            res = self.settle(desired, self.ref(P), VARIANTS[P]["cfg"], gen_above, i, t_op)
            if res.get("ok"):
                gen = res["gen"]
                time.sleep(3)
                rows = [c for c in POLL.after(time.time()) if c["name"].startswith(f"nca-{app}-") and c["status"] == "running"]
                pods = self.cl["m1"].apps.pods(app)
                note_pods(app, pods)
                if not (len(rows) == desired and all(c["image_id"] == VARIANTS[P]["cfg"] and c["cfg_image"] == self.ref(P) for c in rows)):
                    self.fail(i, f"{op}: after settling, containers {[(c['m'], c['image_id'][:15], c['cfg_image'].split('@')[-1][:15]) for c in rows]} want {desired} on {P}")
                if not all(p.image == self.ref(P) and p.ready for p in pods):
                    self.fail(i, f"{op}: pods {[(p.generation, p.image.split('@')[-1][:15]) for p in pods]} want {P}")
            h = hist(self.cl["m1"], app)
            hs1 = (len(h), max(r.id for r in h))
            want_new = 1 if expect_updated else 0
            if hs1[0] != hs0[0] + want_new or (want_new and hs1[1] <= hs0[1]) or (not want_new and hs1[1] != hs0[1]):
                self.fail(i, f"{op}: history {hs0} -> {hs1}, expected {want_new} new entries")
            if want_new and h[0].resolved_images != {self.image: self.ref(P)}:
                self.fail(i, f"{op}: new revision pins {h[0].resolved_images} want {self.ref(P)}")
            if op in ("redeploy",) or (op == "refresh" and not expect_updated):
                after_c = {c["id"] for c in POLL.after(time.time()) if c["name"].startswith(f"nca-{app}-")}
                if after_c != before_c:
                    self.fail(i, f"{op}: container IDs changed on a no-op ({len(before_c)} -> {len(after_c)})")
            step.update({"t_end": time.time(), "hist": [hs0, hs1], "settled": bool(res.get("ok")), "seconds": round(res.get("seconds", 0), 1), "gen": gen, "load": load()})
            self.steps.append(step)
            if self.fails:
                break    # the model of the seed is not valid after a failing step
        stop.set()
        try:
            self.cl["m1"].apps.remove(app)
        except Exception:  # noqa: BLE001
            pass
        SEED_RESULTS[self.n] = {"app": app, "seconds": round(time.time() - t_start, 1), "steps": self.steps, "fails": self.fails, "ops": ops}


def part_seeds(img: dict) -> None:
    say(f"== part seeds: {ARGS.seeds} seeds, {ARGS.parallel} at a time, seed base {ARGS.seed_base}, leader {leader()}")
    for k, v in enumerate(img["variants"]):
        VARIANTS.append(v)
    sem = threading.Semaphore(ARGS.parallel)
    done: dict[int, Seed] = {}

    def work(n):
        with sem:
            s = Seed(n)
            t = time.time()
            s.run()
            done[n] = s
            expect("S1", not s.fails, f"seed {n}: {len(s.steps)} steps, ops {','.join(o['op'] for o in s.steps)}, {time.time() - t:.0f} s",
                   "; ".join(s.fails[:3]))

    ts = [threading.Thread(target=work, args=(n,)) for n in range(1, ARGS.seeds + 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    time.sleep(2)
    # S2: generations with two digests, over the container sightings and the pod samples
    k_of_cfg = {v["cfg"]: i for i, v in enumerate(VARIANTS)}
    k_of_dig = {v["digest"]: i for i, v in enumerate(VARIANTS)}
    per: dict[tuple, set] = {}
    for cid, gen, image_id in POLL.samples:
        row = POLL.seen[cid]
        mm = re.match(r"^nca-(c203s\d\d)-", row["name"])
        if not mm or gen is None:
            continue
        per.setdefault((mm.group(1), gen), set()).add(("container", k_of_cfg.get(image_id, image_id)))
    for app, s in POD_SAMPLES.items():
        if not app.startswith("c203s"):
            continue
        for gen, image in s:
            per.setdefault((app, gen), set()).add(("pod", k_of_dig.get(image.split("@")[-1], image)))
    bad = {k: sorted(map(str, v)) for k, v in per.items() if len({d for _, d in v}) > 1}
    expect("S2", not bad, f"no (app, generation) with two digests over {len(per)} generations seen on {len(POLL.samples)} container sightings and "
           f"{sum(len(s) for a, s in POD_SAMPLES.items() if a.startswith('c203s'))} pod samples: {len(bad)}", str(list(bad.items())[:3]))
    # S3: overlap
    raced = 0
    steps_total = 0
    for n, r in SEED_RESULTS.items():
        for s in r["steps"]:
            steps_total += 1
            mv = s.get("moved")
            if mv and "t0" in s and mv["t0"] < s["t1"] and s["t0"] < mv["t1"]:
                raced += 1
    moves_total = sum(1 for r in SEED_RESULTS.values() for s in r["steps"] if s.get("moved"))
    in_window = sum(1 for r in SEED_RESULTS.values() for s in r["steps"]
                    if s.get("moved") and s["op"] != "refresh" and s["t0"] - 0.5 <= s["moved"]["t0"] <= s["t_end"])
    spans = sorted((c["t0"], c["t1"], c["seed"]) for c in CALLS)
    maxc = 0
    for t0, _t1, _s in spans:
        maxc = max(maxc, len({s for a, b, s in spans if a <= t0 <= b}))
    info(f"(S3) {steps_total} steps, {moves_total} with a tag move, {raced} steps whose move overlapped the call in time, "
         f"{in_window} moves of non-refresh steps that landed between the start of the call and the end of the settle; "
         f"most seeds with a call in flight at one instant: {maxc}; most deploy calls in flight at once: {INFLIGHT['max']}")
    RESULTS["seeds"] = {"seeds": ARGS.seeds, "steps": steps_total, "moves": moves_total, "overlapped_moves": raced, "moves_inside_operation_window": in_window, "max_seeds_with_call_in_flight": maxc,
                        "generations_seen": len(per), "violations": {f"{a}/g{g}": v for (a, g), v in bad.items()}, "leader": leader()}
    with gzip.open(OUT / "seeds.json.gz", "wt") as f:
        json.dump({"base": ARGS.seed_base, "results": SEED_RESULTS, "moves": MOVES}, f)
    expect("S3", raced >= 1 or ARGS.seeds < 10, f"at least one tag move overlapped an operation in time ({raced} of {moves_total} moves)")


# ----------------------------------------------------------------------------------------------------------------

def setup() -> dict:
    say("== setup")
    img: dict = {}
    for k in range(9):
        img[f"local_m{k}"] = build(k)
    img["local_B"] = img["local_m6"]
    img["local_lB"] = img["local_m8"]
    if "main" in PARTS:
        img["a_A"] = push(img["local_m5"], "live/c203a", "1")
        img["a_B"] = None
        img["b_C"] = push(img["local_m5"], "live/c203b", "1")
        img["d_D"] = push(img["local_m5"], "live/c203d", "p")
        # the digest B of repo a is only known when it is pushed; push it under another tag now so that the registry holds it
        img["a_B"] = push(img["local_m6"], "live/c203a", "preB")
    if "live" in PARTS:
        img["l_A"] = push(img["local_m7"], "live/c203l", "1")
        img["l_B"] = push(img["local_m8"], "live/c203l", "preB")
    if "seeds" in PARTS:
        variants = []
        for k in range(5):
            digest = push(img[f"local_m{k}"], SEED_REPO, f"v{k}")
            got, ctype, body = registry("GET", SEED_REPO, digest)
            variants.append({"digest": digest, "cfg": cfg_of(SEED_REPO, digest), "ctype": ctype, "body": body})
        img["variants"] = variants
    return img


def cleanup() -> None:
    for ref in dict.fromkeys(LOCAL_IMAGES):
        sh("docker", "rmi", ref, check=False)


def main() -> int:
    info(f"leader {leader()}; registry {REG} (host port {PORT}); parts {sorted(PARTS)}; seeds {ARGS.seeds}; uptime {load()}")
    POLL.start()
    img = setup()
    try:
        if "main" in PARTS:
            part_main(img)
        if "live" in PARTS:
            part_live(img)
        if "seeds" in PARTS:
            part_seeds(img)
    except Exception as exc:  # noqa: BLE001
        expect("HARNESS", False, f"the check stopped on an exception: {type(exc).__name__}: {str(exc)[:200]}", traceback.format_exc().splitlines()[-2][:200])
    finally:
        POLL.halt.set()
        EV.stop()
        cleanup()
    total = sum(sum(v) for v in TAGS.values())
    summary = "; ".join(f"{k}: {v[0]} ok {v[1]} fail" for k, v in sorted(TAGS.items()))
    say(f"SUMMARY {total} judged lines, {len(FAILS)} failing. {summary}")
    for f in FAILS:
        say("FAILED " + f)
    RESULTS["tags"] = TAGS
    RESULTS["fails"] = FAILS
    with open(OUT / "results.json", "w") as f:
        json.dump(RESULTS, f, indent=1, default=str)
    with open(OUT / "summary.txt", "w") as f:
        f.write(f"{total} judged lines, {len(FAILS)} failing\n{summary}\n" + "\n".join(FAILS) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
