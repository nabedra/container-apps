#!/usr/bin/env python3
"""COR-217: a run is pinned to its cron revision and image digest (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor217 LIVE_SUBNET_PREFIX=172.31.243 python3 check.py OUT_DIR [--seed N] [--parts a,b] [--smoke]

Part a: a manual job (``jobs.run``), retries 2, command C1 on digest A; the tag moves to B and the job is redeployed with
C2 and ``refresh_images`` while attempt 1 runs; attempts 2 and 3 must run C1 on A. Part b: the same for a scheduled job whose
run waits for room in a full cluster (a filler app) until the filler is removed after the redeploy. ``--smoke`` shortens
nothing that is judged; it only skips the waiting for the second scheduled run (the shake-out of the harness).
The expectations are in expectations.md, committed before the first run. The admin key is read from the cluster work folder
and never printed. The runtime's create log is recorder.sh on each machine.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Job = nca.App, nca.Job

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seed", type=int, default=217001)
ap.add_argument("--parts", default="a,b")
ap.add_argument("--smoke", action="store_true")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
PARTS = set(ARGS.parts.split(","))
RNG = random.Random(ARGS.seed)

KEY = live.api_key()
PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
LOOP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
C1 = ["sh", "-c", 'echo "C1 marker=$(cat /marker) env=$C217_ENV"; sleep 15; exit 7']
C2 = ["sh", "-c", 'echo "C2 marker=$(cat /marker) env=$C217_ENV"; sleep 30; exit 9']
MIN_ATTEMPT_S = 12.0

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
LOCK = threading.Lock()
RESULTS: dict = {"seed": ARGS.seed, "timeline": []}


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


def mark(name: str, **data) -> float:
    now = time.time()
    with LOCK:
        RESULTS["timeline"].append({"t": round(now, 3), "event": name, "load": load(), **data})
    say(f"event {name} {json.dumps(data, default=str)[:300]}")
    return now


def sh(*cmd, input=None, check=True, timeout=300) -> str:
    done = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


def ts(v) -> float | None:
    """Epoch seconds of a time the API sent (ISO text, datetime or milliseconds)."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.timestamp()
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e11 else float(v)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()


# ── the SDK clients ──────────────────────────────────────────────────────────────────────────────────────

def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


CL = {m: client(m) for m in CTRL}


def pick() -> str:
    return RNG.choice(CTRL)


# ── registry and images ──────────────────────────────────────────────────────────────────────────────────

def registry_get(port: str, repo: str, ref: str, method="GET"):
    import urllib.request
    req = urllib.request.Request(f"http://{port}/v2/{repo}/manifests/{ref}", method=method, headers={"Accept": ACCEPT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.headers.get("Docker-Content-Digest"), resp.read()


def config_digest(port: str, repo: str, digest: str):
    _, body = registry_get(port, repo, digest)
    doc = json.loads(body)
    if "manifests" in doc:
        import os
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
        chosen = [x for x in doc["manifests"] if x.get("platform", {}).get("os") == "linux" and x.get("platform", {}).get("architecture") == arch]
        return config_digest(port, repo, chosen[0]["digest"]) if chosen else None
    return doc.get("config", {}).get("digest")


class Images:
    """One repository of the fixture registry: build `FROM busybox:stable` + a marker, push, read the digests."""

    def __init__(self, name: str):
        self.port = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").splitlines()[0].strip()
        self.name = f"live/{name}"
        self.repo = f"{REG}/{self.name}"
        self.local_ids: list[str] = []
        self.local_tags: list[str] = []
        self.d: dict[str, str] = {}
        self.cfg: dict[str, str | None] = {}
        self.built: dict[str, str] = {}

    def build(self, tag: str, marker: str) -> None:
        local = f"{self.port}/{self.name}:{tag}"
        self.local_ids.append(sh("docker", "build", "-q", "-t", local, "-", input=f"FROM busybox:stable\nRUN echo {marker} > /marker\n").strip())
        self.local_tags.append(local)
        self.built[tag] = local

    def push(self, tag: str, key: str) -> None:
        pushed = sh("docker", "push", self.built[tag])
        found = re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)
        digest, _ = registry_get(self.port, self.name, tag, method="HEAD")
        self.d[key] = digest
        self.cfg[key] = config_digest(self.port, self.name, digest)
        info(f"image {self.name}:{tag} ({key}): registry digest {digest}, docker push digest {found[-1] if found else None}, config digest {self.cfg[key]}")
        expect("S1", bool(found) and found[-1] == digest, f"{self.name}:{tag} ({key}): the digest of docker push equals the registry's")

    def tag_digest(self, tag: str) -> str:
        return registry_get(self.port, self.name, tag, method="HEAD")[0]

    def ref(self, key: str) -> str:
        return f"{self.repo}@{self.d[key]}"

    def drop(self) -> None:
        for t in dict.fromkeys(self.local_tags):
            sh("docker", "rmi", t, check=False)
        for i in dict.fromkeys(self.local_ids):
            sh("docker", "rmi", i, check=False)


# ── the runtime's create log ─────────────────────────────────────────────────────────────────────────────

def start_recorders() -> None:
    src = (HERE / "recorder.sh").read_text()
    for m in MACHINES:
        live.mx(m, "sh", "-c", "cat > /tmp/c217-rec.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c217-rec.sh"], check=True)
    time.sleep(2)


def stop_recorders() -> None:
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c217-rec.pid) 2>/dev/null; pkill -f \"format '{{.Actor.ID}}'\" 2>/dev/null; true", check=False)


def create_rows() -> list[dict]:
    """Every container the 4 machines created since the recorders started: only the C217_ variables of the environment are kept."""
    out = []
    for m in MACHINES:
        for line in live.mx(m, "cat", "/tmp/c217-create.log", timeout=60).splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            c = e["c"]
            env = {k: v for k, v in (x.split("=", 1) for x in (c.get("env") or []) if "=" in x) if k.startswith("C217_")}
            alloc = c.get("alloc") or ""
            attempt = alloc.rsplit("/", 1)[-1]
            out.append({"m": m, "t": e["t"], "id": (c.get("id") or "")[:12], "name": c.get("name"), "alloc": alloc,
                        "attempt": int(attempt) if attempt.isdigit() else None, "image_id": c.get("image_id"), "cfg_image": c.get("cfg_image"),
                        "cmd": c.get("cmd"), "entrypoint": c.get("entrypoint"), "env": env, "error": c.get("error")})
    return sorted(out, key=lambda r: r["t"])


def rows_of(run_id: str) -> list[dict]:
    return [r for r in create_rows() if run_id in (r["alloc"] or "") or run_id in (r["name"] or "")]


def runs_command(row: dict, argv: list[str]) -> bool:
    cmd, entry = row.get("cmd") or [], row.get("entrypoint") or []
    return argv in (cmd, entry, entry + cmd)


def digest_in(row: dict, images: Images, key: str) -> bool:
    return images.d[key] in (row.get("cfg_image") or "") and row.get("image_id") == images.cfg[key]


# ── runs ─────────────────────────────────────────────────────────────────────────────────────────────────

TAGMAP = {"A": dict(count="A4", create="A5", final="A4", length="A6", polls="A7"),
          "B": dict(count="B4", create="B4", final="B4", length="B4", polls="B5")}


def TG(prefix: str, what: str) -> str:
    return TAGMAP[prefix][what]


def attempt_view(a: dict) -> dict:
    return {"attempt": a.get("attempt"), "state": a.get("state"), "machine_id": a.get("machine_id"), "created_at": ts(a.get("created_at")),
            "started_at": ts(a.get("started_at")), "finished_at": ts(a.get("finished_at")), "exit_code": a.get("exit_code"), "message": a.get("message")}


def run_view(r) -> dict:
    return {"id": r.id, "job_id": r.job_id, "trigger": r.trigger, "state": r.state, "revision": r.revision, "image": r.image, "attempt": r.attempt,
            "scheduled_at": ts(r.scheduled_at), "created_at": ts(r.created_at), "reason": r.reason, "exit_code": r.exit_code,
            "attempts": [attempt_view(a) for a in r.attempts]}


class Poller(threading.Thread):
    """jobs.runs.get of one run every 0.5 s, through the three controllers in turn (own clients)."""

    def __init__(self, run_id: str):
        super().__init__(daemon=True)
        self.run_id = run_id
        self.clients = [client(m) for m in CTRL]
        self.rows: list[dict] = []
        self.halt = threading.Event()

    def run(self):
        i = 0
        while not self.halt.is_set():
            c, m = self.clients[i % 3], CTRL[i % 3]
            i += 1
            t0 = time.time()
            try:
                r = c.jobs.runs.get(self.run_id)
                row = {"t": t0, "via": m, "state": r.state, "revision": r.revision, "image": r.image, "n": len(r.attempts),
                       "machines": [a.get("machine_id") for a in r.attempts], "reason": r.reason}
            except Exception as exc:  # noqa: BLE001
                row = {"t": t0, "via": m, "err": f"{type(exc).__name__}: {str(exc)[:100]}"}
            self.rows.append(row)
            self.halt.wait(max(0.0, 0.5 - (time.time() - t0)))

    def end(self):
        self.halt.set()
        self.join(5)
        for c in self.clients:
            c.close()


def wait_for(what: str, fn, timeout: float, every: float = 0.4):
    end = time.monotonic() + timeout
    while True:
        try:
            v = fn()
            if v:
                return v
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {str(exc)[:100]}"
            info(f"wait {what}: {last}")
        if time.monotonic() > end:
            return None
        time.sleep(every)


def wait_terminal(run_id: str, timeout: float):
    def done():
        r = CL[pick()].jobs.runs.get(run_id)
        return r if r.state in ("succeeded", "failed", "cancelled", "skipped") else None
    return wait_for(f"run {run_id} terminal", done, timeout, every=1.0)


def save_gz(name: str, rows: list) -> None:
    with gzip.open(OUT / name, "wt") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")


def job_decl(job_id: str, image: str, which: int, cpu: float, mem: str, schedule: str | None = None):
    base = dict(reserved_cpu=cpu, reserved_memory=mem, stop_timeout="2s")
    if which == 1:
        return Job(job_id, image=image, command=C1, env={"C217_ENV": "one"}, retries=2, timeout="40s", schedule=schedule, **base)
    return Job(job_id, image=image, command=C2, env={"C217_ENV": "two"}, retries=0, timeout="4s", schedule=schedule, **base)


def check_declaration(tag: str, job_id: str, which: int) -> None:
    d = CL[pick()].jobs.get(job_id).to_dict()
    want = (C1, "one", 2, 40000) if which == 1 else (C2, "two", 0, 4000)
    expect(tag, d.get("command") == want[0] and (d.get("env") or {}).get("C217_ENV") == want[1] and d.get("retries") == want[2] and d.get("timeout") == want[3],
           f"jobs.get({job_id}) shows command C{which}, env {want[1]}, retries {want[2]}, timeout {want[3]} ms",
           f"retries {d.get('retries')} timeout {d.get('timeout')} env {d.get('env')}")


def judge_attempts(prefix: str, run_id: str, rows: list[dict], images: Images, a_key: str, b_key: str, t_redeploy: float, t_room: float | None,
                   first_attempt_before: bool) -> None:
    """Attempts 1..3 of a run created before the redeploy: C1 on A, nothing of C2 or B."""
    by_attempt: dict[int, dict] = {}
    for r in rows:
        if r["attempt"] is not None:
            by_attempt.setdefault(r["attempt"], r)
    expect(TG(prefix, "count"), sorted(by_attempt) == [1, 2, 3] and len(rows) == 3, f"the runtime created exactly 3 containers for the run, attempts 1, 2 and 3 (current spec says retries 0)",
           f"attempts {sorted(by_attempt)} rows {len(rows)}")
    for n in (1, 2, 3):
        r = by_attempt.get(n)
        if r is None:
            expect(TG(prefix, "create"), False, f"attempt {n} has a create row")
            continue
        ok = (runs_command(r, C1) and r["env"].get("C217_ENV") == "one" and digest_in(r, images, a_key))
        expect(TG(prefix, "create"), ok, f"attempt {n}: create row has command C1, C217_ENV=one, reference with digest A and image id = A's config digest",
               f"machine {r['m']} cfg_image {r['cfg_image']} image_id {(r['image_id'] or '')[:19]} env {r['env']} argv {((r['entrypoint'] or []) + (r['cmd'] or []))[-1:][0][:30] if (r['entrypoint'] or r['cmd']) else None}")
        if n >= 2:
            expect(TG(prefix, "create"), r["t"] > t_redeploy, f"attempt {n} was created {r['t'] - t_redeploy:+.2f} s after the redeploy receipt")
        if t_room is not None:
            expect(TG(prefix, "create"), r["t"] > t_room, f"attempt {n} was created {r['t'] - t_room:+.2f} s after the room appeared")
    bad = [r for r in rows if runs_command(r, C2) or r["env"].get("C217_ENV") == "two" or images.d[b_key] in (r.get("cfg_image") or "") or r.get("image_id") == images.cfg[b_key]]
    expect(TG(prefix, "create"), not bad, "no container of the run has command C2, C217_ENV=two, B's reference or B's image id", f"{len(bad)} found")


def judge_final(prefix: str, run, images: Images, a_key: str, rev: int, polls: list[dict]) -> None:
    view = run_view(run)
    att = view["attempts"]
    expect(TG(prefix, "final"), view["state"] == "failed" and len(att) == 3, "the run ends failed with exactly 3 attempts", f"state {view['state']} attempts {len(att)}")
    expect(TG(prefix, "final"), [a["exit_code"] for a in att] == [7, 7, 7], "each of the 3 attempts ended with exit code 7", f"exit codes {[a['exit_code'] for a in att]}")
    lens = [round((a["finished_at"] - a["started_at"]), 1) if a["finished_at"] and a["started_at"] else None for a in att]
    expect(TG(prefix, "length"), all(x is not None and x >= MIN_ATTEMPT_S for x in lens), f"each attempt lasted at least {MIN_ATTEMPT_S:.0f} s (C1's timeout of 40 s applies, not C2's 4 s)", f"lengths {lens}")
    good = [p for p in polls if "err" not in p]
    bad = [p for p in good if p["revision"] != rev or p["image"] != images.ref(a_key)]
    expect(TG(prefix, "polls"), len(good) > 30 and not bad, f"in {len(good)} polls through 3 controllers of jobs.runs.get, revision == {rev} and image == the reference of A, 0 deviations",
           f"polls {len(good)} errors {len(polls) - len(good)} deviations {len(bad)}")
    expect(TG(prefix, "polls"), view["revision"] == rev and view["image"] == images.ref(a_key), "the last read after the run ended reports the same revision and image", f"revision {view['revision']} image {view['image']}")


def judge_new_run(prefix: str, label: str, run, images: Images, b_key: str, rev: int, rows: list[dict], old_rev: int) -> None:
    view = run_view(run)
    expect(prefix, view["revision"] == rev and rev > old_rev and view["image"] == images.ref(b_key),
           f"{label}: revision == {rev} (newer than {old_rev}) and image == the reference of B", f"revision {view['revision']} image {view['image']}")
    r1 = rows[0] if rows else None
    expect(prefix, r1 is not None and r1["attempt"] == 1 and runs_command(r1, C2) and r1["env"].get("C217_ENV") == "two" and digest_in(r1, images, b_key),
           f"{label}: attempt 1 create row has command C2, C217_ENV=two, reference with digest B and image id = B's config digest",
           f"{None if r1 is None else (r1['cfg_image'], (r1['image_id'] or '')[:19], r1['env'])}")
    att = view["attempts"]
    one = att[0] if att else {}
    length = (one["finished_at"] - one["started_at"]) if one.get("finished_at") and one.get("started_at") else None
    expect(prefix, len(rows) == 1 and len(att) == 1 and view["state"] == "failed" and one.get("exit_code") not in (7, 0),
           f"{label}: exactly 1 attempt (C2's retries 0), cut by its 4 s timeout (exit code not 7, not 0), run failed",
           f"state {view['state']} attempts {len(att)} containers {len(rows)} exit {one.get('exit_code')} length {length and round(length, 1)} message {str(one.get('message'))[:80]}")
    expect(prefix, length is not None and length < MIN_ATTEMPT_S, f"{label}: the attempt lasted {None if length is None else round(length, 1)} s, under {MIN_ATTEMPT_S:.0f} s", "")


# ── part a ───────────────────────────────────────────────────────────────────────────────────────────────

def part_a() -> None:
    info("part a: manual job c217-man")
    img = Images("c217-man")
    img.build("stable", "A")
    img.push("stable", "A")
    img.build("b", "B")
    ref = f"{img.repo}:stable"
    receipt1 = CL[pick()].deploy(job_decl("c217-man", ref, 1, 0.05, "16Mi"))
    R1 = receipt1.revision
    mark("a deploy C1", revision=R1, action=receipt1.action)
    check_declaration("A1", "c217-man", 1)
    status_rev = CL[pick()].status().revision
    t_trigger = time.time()
    run = CL[pick()].jobs.run("c217-man")
    mark("a trigger", run=run.id, revision=run.revision, image=run.image)
    expect("A1", R1 == status_rev == run.revision and run.image == img.ref("A"),
           "deploy receipt revision == status revision before the trigger == jobs.run revision; image == the reference of A",
           f"R1 {R1} status {status_rev} run.revision {run.revision} image {run.image}")
    poller = Poller(run.id)
    poller.start()
    # attempt 1 is running: only then move the tag and redeploy
    first = wait_for("attempt 1 running", lambda: (lambda r: r if r.attempts and r.attempts[0].get("started_at") else None)(CL[pick()].jobs.runs.get(run.id)), 120)
    expect("A2", first is not None, "attempt 1 started (jobs.runs.get shows a started_at)", f"{None if first is None else attempt_view(first.attempts[0])}")
    time.sleep(1.0)
    img.push("b", "B")
    expect("A3", img.d["B"] != img.d["A"] and img.tag_digest("b") == img.d["B"], "image B pushed; B differs from A", f"B {img.d['B']}")
    # move the tag stable -> B: same repository, push B's content under the tag `stable`
    sh("docker", "tag", img.built["b"], img.built["stable"])
    sh("docker", "push", img.built["stable"])
    moved = img.tag_digest("stable")
    expect("A3", moved == img.d["B"] and moved != img.d["A"], "the registry tag `stable` now answers digest B", f"tag digest {moved}")
    receipt2 = CL[pick()].deploy(job_decl("c217-man", ref, 2, 0.05, "16Mi"), refresh_images=True)
    t_redeploy = mark("a redeploy C2 + refresh", revision=receipt2.revision, action=receipt2.action)
    R2 = receipt2.revision
    check_declaration("A3", "c217-man", 2)
    rows_now = [r for r in rows_of(run.id) if r["attempt"] and r["attempt"] >= 2 and r["t"] <= t_redeploy]
    expect("A3", receipt2.action == "updated" and R2 > R1 and not rows_now,
           "the redeploy (C2, refresh_images) is `updated` at a newer revision and returned before attempt 2 was created",
           f"action {receipt2.action} R2 {R2} R1 {R1} attempt>=2 rows before the receipt {len(rows_now)}")
    final = wait_terminal(run.id, 240)
    poller.end()
    time.sleep(2.5)
    expect("A4", final is not None, "the run reached a final state", "")
    rows = rows_of(run.id)
    save_gz("a-run-creates.jsonl.gz", rows)
    save_gz("a-run-polls.jsonl.gz", poller.rows)
    if final is None:
        return
    RESULTS["a_run"] = run_view(final)
    judge_attempts("A", run.id, rows, img, "A", "B", t_redeploy, None, True)
    judge_final("A", final, img, "A", R1, poller.rows)
    listed = [r for r in CL[pick()].jobs.runs.list("c217-man") if r.id == run.id]
    expect("A7", len(listed) == 1 and listed[0].revision == R1 and listed[0].image == img.ref("A"), "jobs.runs.list of the job reports the same revision and image for the run", f"{[(r.revision, r.image) for r in listed]}")
    # the run created after the redeploy
    status_rev2 = CL[pick()].status().revision
    run2 = CL[pick()].jobs.run("c217-man")
    mark("a trigger after the redeploy", run=run2.id, revision=run2.revision, image=run2.image)
    expect("A8", run2.revision == R2 == receipt2.revision, "jobs.run after the redeploy returns revision == the redeploy receipt's", f"run2.revision {run2.revision} R2 {R2} status {status_rev2}")
    final2 = wait_terminal(run2.id, 120)
    time.sleep(2.5)
    rows2 = rows_of(run2.id)
    save_gz("a-run2-creates.jsonl.gz", rows2)
    if final2 is None:
        expect("A8", False, "the run created after the redeploy reached a final state")
    else:
        RESULTS["a_run2"] = run_view(final2)
        judge_new_run("A8", "run after the redeploy", final2, img, "B", R2, rows2, R1)
    again = CL[pick()].jobs.runs.get(run.id)
    expect("A8", again.revision == R1 and again.image == img.ref("A"), "the first run still reports R1 and A after the second run ended", f"{again.revision} {again.image}")
    RESULTS["a"] = {"R1": R1, "R2": R2, "A": img.d["A"], "B": img.d["B"], "A_config": img.cfg["A"], "B_config": img.cfg["B"]}
    img.drop()


# ── part b ───────────────────────────────────────────────────────────────────────────────────────────────

def part_b() -> None:
    info("part b: scheduled job c217-sch in a full cluster")
    img = Images("c217-sch")
    img.build("stable", "SA")
    img.push("stable", "A")
    img.build("b", "SB")
    fill = Images("c217-fill")
    fill.build("1", "F")
    fill.push("1", "F")
    machines = CL[pick()].machines.list()
    avail = {m.id: m.resources.available.cpu for m in machines}
    info(f"machines report available.cpu {json.dumps(avail)}")
    n = len(machines)
    x = math.floor((min(avail.values()) - 0.2) * 1000) / 1000
    expect("B1", x > 0 and 2 * x > max(avail.values()), f"filler size {x} cores: one pod per machine (twice it exceeds the largest availability {max(avail.values())})")
    CL[pick()].deploy(App("c217-fill", image=f"{fill.repo}:1", scale=n, reserved_cpu=x, reserved_memory="32Mi", stop_timeout="2s", port=None, command=LOOP))
    ready = wait_for("filler ready", lambda: CL[pick()].apps.status("c217-fill").ready_pods == n, 240, every=2.0)
    machines = CL[pick()].machines.list()
    avail2 = {m.id: round(m.resources.available.cpu, 3) for m in machines}
    pods = CL[pick()].apps.pods("c217-fill")
    on = sorted(p.machine_id for p in pods if p.ready)
    expect("B1", bool(ready) and all(v < 0.5 for v in avail2.values()) and len(on) == n and len(set(on)) == n,
           f"the filler has {n} ready pods, one on each machine, and every machine reports available.cpu below 0.5",
           f"available {json.dumps(avail2)} pods on {on}")
    mark("b full cluster", available=avail2)
    ref = f"{img.repo}:stable"
    receipt1 = CL[pick()].deploy(job_decl("c217-sch", ref, 1, 0.5, "64Mi", schedule="1m"))
    R1 = receipt1.revision
    mark("b deploy C1 scheduled", revision=R1, action=receipt1.action)
    check_declaration("B2", "c217-sch", 1)

    def find_run():
        runs = [r for r in CL[pick()].jobs.runs.list("c217-sch") if r.state != "skipped"]
        return runs[0] if runs else None
    first = wait_for("the first scheduled run", find_run, 200, every=1.0)
    if first is None:
        expect("B2", False, "a scheduled run was created within 200 s")
        return
    run_id = first.id
    mark("b run created", run=run_id, state=first.state, revision=first.revision, image=first.image, scheduled_at=ts(first.scheduled_at))
    sched = ts(first.scheduled_at)
    expect("B2", first.trigger == "schedule" and sched is not None and int(sched) % 60 == 0 and first.revision == R1 and first.image == img.ref("A"),
           "the run has trigger schedule, a scheduled_at at a full minute, revision == the deploy receipt's and image == the reference of A",
           f"trigger {first.trigger} scheduled_at {sched} revision {first.revision} (R1 {R1}) image {first.image}")
    poller = Poller(run_id)
    poller.start()
    waits = []
    t_wait0 = time.time()
    while time.time() - t_wait0 < 6.0 or len(waits) < 3:
        r = CL[pick()].jobs.runs.get(run_id)
        waits.append((round(time.time() - t_wait0, 1), r.state, [a.get("machine_id") for a in r.attempts], r.reason))
        time.sleep(1.0)
    created = [r for r in rows_of(run_id)]
    expect("B2", len(waits) >= 3 and all(w[1] == "pending" and not any(w[2]) for w in waits) and not created,
           f"the run waits for room: {len(waits)} polls over {waits[-1][0]} s all `pending`, no attempt placed on a machine, no container created for it",
           f"polls {waits} containers {len(created)}")
    info(f"reason of the waiting run: {waits[-1][3]}")
    img.push("b", "B")
    expect("B3", img.d["B"] != img.d["A"], "image B2 pushed; differs from A2", f"B2 {img.d['B']}")
    sh("docker", "tag", img.built["b"], img.built["stable"])
    sh("docker", "push", img.built["stable"])
    moved = img.tag_digest("stable")
    expect("B3", moved == img.d["B"] and moved != img.d["A"], "the registry tag now answers digest B2", f"tag digest {moved}")
    receipt2 = CL[pick()].deploy(job_decl("c217-sch", ref, 2, 0.5, "64Mi", schedule="1m"), refresh_images=True)
    t_redeploy = mark("b redeploy C2 + refresh", revision=receipt2.revision, action=receipt2.action)
    R2 = receipt2.revision
    check_declaration("B3", "c217-sch", 2)
    mid = CL[pick()].jobs.runs.get(run_id)
    mid_rows = rows_of(run_id)
    expect("B3", receipt2.action == "updated" and R2 > R1 and mid.state == "pending" and mid.revision == R1 and mid.image == img.ref("A") and not mid_rows,
           "the redeploy is `updated` at a newer revision; the run is still pending, reports R1 and A2, and has no container",
           f"action {receipt2.action} R2 {R2} state {mid.state} revision {mid.revision} image {mid.image} containers {len(mid_rows)}")
    CL[pick()].apps.remove("c217-fill")
    t_room = mark("b filler removed (room appears)")
    final = wait_terminal(run_id, 360)
    poller.end()
    time.sleep(2.5)
    expect("B4", final is not None, "the delayed run reached a final state", "")
    rows = rows_of(run_id)
    save_gz("b-run-creates.jsonl.gz", rows)
    save_gz("b-run-polls.jsonl.gz", poller.rows)
    if final is not None:
        RESULTS["b_run"] = run_view(final)
        judge_attempts("B", run_id, rows, img, "A", "B", t_redeploy, t_room, False)
        judge_final("B", final, img, "A", R1, poller.rows)
    # the next run the schedule creates after the redeploy
    if not ARGS.smoke:
        def next_run():
            runs = [r for r in CL[pick()].jobs.runs.list("c217-sch") if r.state != "skipped" and r.id != run_id and ts(r.created_at) > t_redeploy]
            return runs[0] if runs else None
        second = wait_for("the next scheduled run", next_run, 240, every=1.0)
        if second is None:
            expect("B6", False, "the schedule created a further run after the redeploy within 240 s")
        else:
            mark("b second run created", run=second.id, revision=second.revision, image=second.image, trigger=second.trigger)
            final2 = wait_terminal(second.id, 120)
            time.sleep(2.5)
            rows2 = rows_of(second.id)
            save_gz("b-run2-creates.jsonl.gz", rows2)
            expect("B6", second.trigger == "schedule", "the further run's trigger is schedule", f"trigger {second.trigger}")
            if final2 is None:
                expect("B6", False, "the further run reached a final state")
            else:
                RESULTS["b_run2"] = run_view(final2)
                judge_new_run("B6", "scheduled run after the redeploy", final2, img, "B", R2, rows2, R1)
    CL[pick()].jobs.pause("c217-sch")
    again = CL[pick()].jobs.runs.get(run_id)
    expect("B7", again.revision == R1 and again.image == img.ref("A"), "the delayed run still reports R1 and A2 at the end", f"{again.revision} {again.image}")
    RESULTS["b"] = {"R1": R1, "R2": R2, "A": img.d["A"], "B": img.d["B"], "A_config": img.cfg["A"], "B_config": img.cfg["B"]}
    img.drop()
    fill.drop()


def main() -> int:
    mark("start", seed=ARGS.seed, parts=sorted(PARTS))
    info(f"cluster {PREFIX} subnet {SUBNET} controllers {CTRL}")
    start_recorders()
    try:
        if "a" in PARTS:
            part_a()
        if "b" in PARTS:
            part_b()
    except Exception as exc:  # noqa: BLE001
        import traceback
        say("harness exception: " + traceback.format_exc().replace(KEY, "<key>")[-1500:])
        expect("HARNESS", False, f"the check ran to its end: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        for job in ("c217-sch", "c217-man"):
            try:
                CL["m1"].jobs.remove(job)
            except Exception as exc:  # noqa: BLE001
                info(f"cleanup {job}: {type(exc).__name__}: {str(exc)[:100]}")
        try:
            CL["m1"].apps.remove("c217-fill")
        except Exception:  # noqa: BLE001
            pass
        stop_recorders()
    judged = sum(a + b for a, b in TAGS.values())
    failed = sum(b for _, b in TAGS.values())
    RESULTS["tags"] = TAGS
    RESULTS["fails"] = FAILS
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    say(f"expectations judged: {judged}, failed: {failed}")
    for tag in sorted(TAGS):
        say(f"  {tag}: {TAGS[tag][0]} ok, {TAGS[tag][1]} failed")
    for line in FAILS:
        say(f"FAILED {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
