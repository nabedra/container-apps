#!/usr/bin/env python3
"""CON-006: conditional deploy against rollback of one app, on the live cluster of 3 controllers (m1, m2, m4).

    python3 check.py --out DIR [--seeds 50] [--rounds 1000] [--cli-rounds 100] [--restarts 5]

Expectations: expectations.md, written before the first run. LIVE_PREFIX and LIVE_SUBNET_PREFIX name the cluster. The admin key
is read from the live work directory into memory and never written below DIR. Only the standard library is used: the writes are
raw HTTP requests, so that the check chooses their idempotency keys and can find each one in the committed log.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import gzip
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--seeds", type=int, default=50)
ap.add_argument("--rounds", type=int, default=1000)
ap.add_argument("--cli-rounds", type=int, default=100)
ap.add_argument("--restarts", type=int, default=5)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

KEY = live.api_key()
TLS = ssl.create_default_context(cadata=live.ca_pem())
NODES = ["m1", "m2", "m4"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
VALUES = "abcdef"
QUOTA = [("change", 400), ("same-deploy", 150), ("multi-same", 50), ("rb-same", 100), ("both-same", 30), ("uncond", 150),
         ("dup", 60), ("unknown", 58), ("scale-heal", 1), ("scale-change", 1)]
TOTAL = ARGS.seeds * ARGS.rounds

ROUNDS: list[dict] = []
PROBES: list[dict] = []
CLI: list[dict] = []
HISTORIES: list[dict] = []
SENT: dict[str, dict] = {}
RETRIES: collections.Counter = collections.Counter()
DONE = [0]
RESTARTS: list[dict] = []
ERRORS: list[str] = []
LINES: list[str] = []
FAILS: list[str] = []


def say(text: str) -> None:
    text = text.replace(KEY, "<key>")
    LINES.append(text)
    print(text, flush=True)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def spec(app: str, v: str, scale: int = 0) -> dict:
    return {"id": app, "image": IMAGE, "command": ["httpd", "-f", "-p", "8080", "-h", "/tmp"], "env": {"V": v},
            "reserved_cpu": 0.01, "reserved_memory": 8 * 1024 * 1024, "stop_timeout": 1000, "scale": scale}


def body_of(app: str, v: str, scale: int = 0, **extra) -> dict:
    return {"resources": [{"kind": "app", "spec": spec(app, v, scale)}], **extra}


# ── HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────

POOL: dict[str, list] = {n: [] for n in NODES}


async def connect(node: str):
    return await asyncio.wait_for(asyncio.open_connection(live.ip_of(node), live.ADMIN_PORT, ssl=TLS, limit=1 << 22), 10)


def encode(node: str, method: str, path: str, body: bytes, headers: dict) -> bytes:
    head = [f"{method} {path} HTTP/1.1", f"Host: {live.ip_of(node)}:{live.ADMIN_PORT}", f"Authorization: Bearer {KEY}",
            "Content-Type: application/json", f"Content-Length: {len(body)}"]
    head += [f"{k}: {v}" for k, v in headers.items()]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body


async def read_answer(reader):
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    hdr = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:] if ":" in line)}
    if hdr.get("transfer-encoding", "").lower() == "chunked":
        data = b""
        while True:
            size = int((await reader.readuntil(b"\r\n")).split(b";")[0], 16)
            chunk = await reader.readexactly(size + 2)
            if size == 0:
                break
            data += chunk[:-2]
    else:
        data = await reader.readexactly(int(hdr.get("content-length", "0")))
    return status, data, hdr.get("connection", "").lower() == "close"


async def once(node: str, raw: bytes):
    conn = POOL[node].pop() if POOL[node] else await connect(node)
    reader, writer = conn
    try:
        writer.write(raw)
        await writer.drain()
        status, data, close = await asyncio.wait_for(read_answer(reader), 20)
    except BaseException:
        writer.close()
        raise
    if close:
        writer.close()
    else:
        POOL[node].append(conn)
    return status, data


async def call(node: str, method: str, path: str, body=None, headers: dict | None = None):
    """One request, sent again (same key, next controller) for up to 30 s when the answer is lost or there is no leader."""
    payload = json.dumps(body).encode() if body is not None else b""
    end = time.monotonic() + 30
    tries = 0
    at = NODES.index(node)
    while True:
        n = NODES[at % 3]
        try:
            status, data = await once(n, encode(n, method, path, payload, headers or {}))
            answer = json.loads(data) if data else None
            code = (answer or {}).get("error", {}).get("code") if status >= 400 else None
            if code not in ("unavailable", "unknown_outcome"):
                return status, answer, tries
            reason = f"{status} {code}: {answer['error']['message'][:60]}"
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, TimeoutError) as exc:
            reason = f"no answer ({type(exc).__name__})"
        RETRIES[("write " if method != "GET" else "read ") + re.sub(r" \(request.*", "", reason)] += 1
        tries += 1
        if time.monotonic() > end:
            ERRORS.append(f"{method} {path}: no answer within 30 s, last: {reason}")
            return 0, None, tries
        await asyncio.sleep(0.2)
        at += 1


async def get(node: str, path: str) -> dict:
    status, answer, _ = await call(node, "GET", path)
    if status != 200:
        raise RuntimeError(f"GET {path}: {status} {answer}")
    return answer


def new_request(op: str, app: str, node: str, **kw) -> dict:
    req = {"k": uuid.uuid4().hex, "op": op, "app": app, "node": node, **kw}
    SENT[req["k"]] = req
    return req


def deploy_request(app: str, node: str, v: str, scale: int = 0, token: str | None = None) -> dict:
    body = body_of(app, v, scale, **({"review_token": token} if token else {}))
    return new_request("deploy", app, node, cond=token is not None, v=v, scale=scale, path="/v3/deploy", body=body, headers={})


def rollback_request(app: str, node: str, target: tuple, if_match: int | None) -> dict:
    headers = {} if if_match is None else {"If-Match": str(if_match)}
    return new_request("rollback", app, node, cond=if_match is not None, v=target[1], scale=target[2], target=target[0],
                       if_match=if_match, path=f"/v3/apps/{app}:rollback", body={"revision": target[0]}, headers=headers)


def fields(status: int, answer) -> dict:
    if status == 200:
        return {"status": 200, "action": answer["action"], "rev": answer["revision"], "id": answer["id"],
                "changes": len(answer["changes"])}
    err = (answer or {}).get("error", {})
    return {"status": status, "code": err.get("code"), "msg": err.get("message")}


async def send(req: dict, node: str | None = None, body=None) -> dict:
    """Send ``req`` with its key; the answer's fields. Does not change ``req``."""
    n = node or req["node"]
    sent = time.monotonic()
    status, answer, tries = await call(n, "POST", req["path"], req["body"] if body is None else body,
                                       {**req["headers"], "Idempotency-Key": req["k"]})
    return {**fields(status, answer), "via": n, "sent": sent, "recv": time.monotonic(), "tries": tries}


async def cut(req: dict) -> float:
    """Send ``req`` on a fresh connection and close it before the answer: an unknown outcome."""
    sent = time.monotonic()
    try:
        reader, writer = await connect(req["node"])
        writer.write(encode(req["node"], "POST", req["path"], json.dumps(req["body"]).encode(),
                            {**req["headers"], "Idempotency-Key": req["k"]}))
        await writer.drain()
        await asyncio.sleep(random.random() * 0.02)
        writer.close()
    except (OSError, asyncio.TimeoutError, TimeoutError) as exc:
        RETRIES[f"cut request not sent ({type(exc).__name__})"] += 1
    return sent


async def preview(node: str, app: str, v: str, scale: int = 0) -> str:
    status, answer, _ = await call(node, "POST", "/v3/deploy", body_of(app, v, scale, dry_run=True))
    if status != 200:
        raise RuntimeError(f"preview of {app}: {status} {answer}")
    return answer["review_token"]


async def app_state(node: str, app: str) -> tuple[int, str, int]:
    a = await get(node, f"/v3/apps/{app}")
    return a["version"], a["env"]["V"], a["scale"]


async def history(node: str, app: str) -> list[tuple]:
    a = await get(node, f"/v3/apps/{app}/history")
    return [(i["id"], i["spec"]["env"]["V"], i["spec"]["scale"]) for i in a["items"]]


# ── one seed ─────────────────────────────────────────────────────────────────────────────────────────────

def kinds_of(rng: random.Random, rounds: int) -> list[str]:
    counts = {k: max(1, round(q * rounds / 1000)) for k, q in QUOTA}
    counts["change"] += rounds - sum(counts.values())
    if counts["change"] < 1:
        raise SystemExit(f"--rounds {rounds} is too small for one round of each kind")
    out = [k for k, n in counts.items() for _ in range(n)]
    rng.shuffle(out)
    return out


class Seed:
    def __init__(self, seed: int):
        self.seed = seed
        self.rng = random.Random(seed)
        self.app = f"c6s{seed:02d}"
        self.local: list[tuple] = []  # (revision, V, scale), oldest first: what this seed knows of the history

    def two_nodes(self, n: int = 2) -> list[str]:
        nodes = self.rng.sample(NODES, 3)
        return (nodes * 3)[:n]

    def other_value(self, v: str) -> str:
        return self.rng.choice([x for x in VALUES if x != v])

    def target(self, current: str, identical: bool) -> tuple:
        rows = [r for r in self.local[-40:] if r[2] == 0 and (r[1] == current) == identical]
        if not rows:
            raise RuntimeError(f"{self.app}: no rollback target (identical={identical}) in {self.local[-5:]}")
        return self.rng.choice(rows)

    def learn(self, req: dict, ans: dict) -> None:
        if ans["status"] == 200 and ans["action"] in ("updated", "created") and all(r[0] != ans["rev"] for r in self.local):
            self.local.append((ans["rev"], req["v"], req["scale"]))
            self.local.sort()

    async def setup(self) -> None:
        for v in "ab":
            req = deploy_request(self.app, self.rng.choice(NODES), v)
            ans = await send(req)
            req["answers"] = [ans]
            if ans["status"] != 200:
                raise RuntimeError(f"setup of {self.app}: {ans}")
            self.learn(req, ans)

    async def pre(self) -> tuple[int, int, str, int]:
        node = self.rng.choice(NODES)
        (version, v, scale), status = await asyncio.gather(app_state(node, self.app), get(node, "/v3/cluster/status"))
        return version, status["revision"], v, scale

    async def race(self, reqs: list[dict], cuts: set | None = None) -> None:
        """Send all of ``reqs`` at once, in a seeded order with a seeded jitter of 0 to 3 ms."""
        order = list(range(len(reqs)))
        self.rng.shuffle(order)
        jitter = [self.rng.random() * 0.003 if i else 0.0 for i in range(len(reqs))]

        async def one(req, wait, is_cut):
            await asyncio.sleep(wait)
            if is_cut:
                sent = await cut(req)
                req["cut"] = True
                req["cut_at_ms"] = int(time.time() * 1000)
                req["race"] = {"sent": sent, "recv": time.monotonic()}
            else:
                ans = await send(req)
                req["answers"] = [ans]
                req["race"] = {"sent": ans["sent"], "recv": ans["recv"]}

        await asyncio.gather(*(one(reqs[i], jitter[n], i in (cuts or ())) for n, i in enumerate(order)))
        for i in cuts or ():
            req = reqs[i]
            await asyncio.sleep(0.1 + self.rng.random() * 0.2)
            req["retry_at_ms"] = int(time.time() * 1000)
            req["answers"] = [await send(req, node=self.rng.choice([n for n in NODES if n != req["node"]]))]
        for req in reqs:
            self.learn(req, req["answers"][0])

    async def round(self, n: int, kind: str) -> None:
        version, cluster, v, scale = await self.pre()
        row = {"seed": self.seed, "n": n, "kind": kind, "pre_version": version, "pre_cluster": cluster, "pre": [v, scale],
               "reqs": [], "extra": []}
        if kind == "scale-heal":
            await self.scale_heal(row, v)
        elif kind == "scale-change":
            await self.scale_change(row, v)
        else:
            await self.plain(row, kind, version, v)
        if n % 25 == 24 or n == ARGS.rounds - 1:
            rows = await history(self.rng.choice(NODES), self.app)
            HISTORIES.append({"seed": self.seed, "n": n, "items": rows, "keys": [r["k"] for r in row["reqs"] + row["extra"]]})
            self.local = sorted(rows)
        ROUNDS.append(row)
        DONE[0] += 1

    async def plain(self, row: dict, kind: str, version: int, v: str) -> None:
        nd, nr, *more = self.two_nodes(4)
        new = self.other_value(v)
        if kind == "uncond":
            dv = v if self.rng.random() < 0.3 else new
            target = self.target(v, identical=self.rng.random() < 0.2)
            reqs = [deploy_request(self.app, nd, dv), rollback_request(self.app, nr, target, None)]
        else:
            dv = v if kind in ("same-deploy", "multi-same", "both-same") else new
            token = await preview(self.rng.choice(NODES), self.app, dv)
            target = self.target(v, identical=kind in ("rb-same", "both-same"))
            nodes = [nd, *more][: 3 if kind == "multi-same" else 1]
            reqs = [deploy_request(self.app, m, dv, token=token) for m in nodes]
            reqs.append(rollback_request(self.app, nr, target, version))
        cuts = None
        if kind == "unknown":
            cuts = self.rng.choice([{0}, {1}, {0, 1}])
        row["reqs"] = reqs
        await self.race(reqs, cuts)
        if kind == "dup":
            await self.duplicates(row)

    async def duplicates(self, row: dict) -> None:
        for req in row["reqs"]:  # the winner and the loser again, through other controllers, the precondition stale by now
            ans = await send(req, node=self.rng.choice([n for n in NODES if n != req["node"]]))
            req["answers"].append(ans)
        version, v, _ = await app_state(self.rng.choice(NODES), self.app)
        first, second = self.two_nodes(2)
        if self.rng.random() < 0.5:
            pair = rollback_request(self.app, first, self.target(v, identical=False), version)
        else:
            new = self.other_value(v)
            pair = deploy_request(self.app, first, new, token=await preview(first, self.app, new))
        pair["answers"] = list(await asyncio.gather(send(pair, node=first), send(pair, node=second)))
        self.learn(pair, pair["answers"][0])
        row["extra"] = [pair]
        req = row["reqs"][self.rng.randrange(2)]
        if req["op"] == "rollback":
            other = {"revision": req["target"] + 1}
        else:
            other = json.loads(json.dumps(req["body"]))
            other["resources"][0]["spec"]["env"]["V"] = "z"
        row["other_body"] = {"op": req["op"], **await send(req, node=self.rng.choice(NODES), body=other)}

    # ── scale reconciliation ──

    async def wait_app(self, scale: int, seconds: int = 120) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            st = await get(self.rng.choice(NODES), f"/v3/apps/{self.app}/status")
            pods = (await get(self.rng.choice(NODES), f"/v3/apps/{self.app}/pods"))["items"]
            if st["desired_pods"] == scale and st["ready_pods"] == scale and len(pods) == scale:
                return True
            await asyncio.sleep(1)
        return False

    async def containers(self) -> list[tuple]:
        """(machine, id, StartedAt, running) of every container of this app."""
        rows = []
        for m in NODES:
            command = (f"ids=$(docker ps -aq --no-trunc --filter name=nca-{self.app}-); [ -z \"$ids\" ] || "
                       "docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.State.Running}}' $ids 2>/dev/null; true")
            proc = await asyncio.create_subprocess_exec("docker", "exec", live.container(m), "sh", "-c", command,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, _ = await proc.communicate()
            rows += [(m, *line.split()) for line in out.decode().splitlines() if line.strip()]
        return rows

    async def write(self, req: dict) -> dict:
        ans = await send(req)
        req["answers"] = [ans]
        self.learn(req, ans)
        return ans

    async def scale_heal(self, row: dict, v: str) -> None:
        up = deploy_request(self.app, self.rng.choice(NODES), v, scale=1)
        await self.write(up)
        row["extra"] = [up]
        ready = await self.wait_app(1)
        before = [c for c in await self.containers() if c[3] == "true"]
        row["scale"] = {"ready_before": ready, "containers_before": len(before)}
        generation = (await get(self.rng.choice(NODES), f"/v3/apps/{self.app}/status"))["generation"]
        version, _, _ = await app_state(self.rng.choice(NODES), self.app)
        nd, nr = self.two_nodes(2)
        token = await preview(self.rng.choice(NODES), self.app, v, scale=1)
        current = next(r for r in reversed(self.local) if r[0] == version)
        reqs = [deploy_request(self.app, nd, v, scale=1, token=token), rollback_request(self.app, nr, current, version)]
        row["reqs"] = reqs
        # Without a ready pod there is nothing to kill: the race is run all the same and E11 fails for this round.
        kill = ready and len(before) == 1
        if kill:
            machine, cid, started, _ = before[0]
            proc = await asyncio.create_subprocess_exec("docker", "exec", live.container(machine), "docker", "kill", cid,
                                                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            row["scale"]["killed_exit"] = await proc.wait()
        t0 = time.monotonic()
        await self.race(reqs)
        healed = None
        while kill and time.monotonic() - t0 < 120:
            now = [c for c in await self.containers() if c[3] == "true"]
            if len(now) == 1 and now[0][2] > started and await self.wait_app(1, 5):
                healed = round(time.monotonic() - t0, 1)
                break
            await asyncio.sleep(1)
        after = (await get(self.rng.choice(NODES), f"/v3/apps/{self.app}/status"))["generation"]
        row["scale"].update(healed_s=healed, generation=[generation, after])
        down = deploy_request(self.app, self.rng.choice(NODES), v, scale=0)
        await self.write(down)
        row["extra"].append(down)
        row["scale"]["down"] = await self.wait_app(0)

    async def scale_change(self, row: dict, v: str) -> None:
        version, _, _ = await app_state(self.rng.choice(NODES), self.app)
        new = self.other_value(v)
        nd, nr = self.two_nodes(2)
        token = await preview(self.rng.choice(NODES), self.app, new, scale=2)
        reqs = [deploy_request(self.app, nd, new, scale=2, token=token),
                rollback_request(self.app, nr, self.target(v, identical=False), version)]
        row["reqs"] = reqs
        await self.race(reqs)
        won = [r for r in reqs if r["answers"][0]["status"] == 200]
        want = won[0]["scale"] if len(won) == 1 else 0
        row["scale"] = {"winner_scale": want, "reached": await self.wait_app(want)}
        if row["scale"]["reached"]:
            row["scale"]["containers"] = len([c for c in await self.containers() if c[3] == "true"])
        _, now, scale = await app_state(self.rng.choice(NODES), self.app)
        if scale:
            down = deploy_request(self.app, self.rng.choice(NODES), now, scale=0)
            await self.write(down)
            row["extra"] = [down]
            row["scale"]["down"] = await self.wait_app(0)

    async def run(self) -> None:
        failed = 0
        for n, kind in enumerate(kinds_of(self.rng, ARGS.rounds)):
            try:
                await self.round(n, kind)
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                ERRORS.append(f"seed {self.seed} round {n} ({kind}) raised {type(exc).__name__}: {str(exc)[:200]}")
                failed += 1
                if failed == 20:
                    return

    # ── probes of the cluster-revision sentence and of a stale request, with no other writer ──

    async def unrelated(self) -> None:
        other = f"c6u{self.seed:02d}"
        req = deploy_request(other, self.rng.choice(NODES), uuid.uuid4().hex[:8])
        ans = await send(req)
        req["answers"] = [ans]
        if ans["status"] != 200:
            raise RuntimeError(f"unrelated write: {ans}")

    async def probe(self) -> None:
        out = {"seed": self.seed, "reqs": []}
        node = lambda: self.rng.choice(NODES)  # noqa: E731

        async def put(name, req):
            out[name] = await self.write(req)
            out["reqs"].append(req)

        version, v, _ = await app_state(node(), self.app)
        await self.unrelated()
        cluster = (await get(node(), "/v3/cluster/status"))["revision"]
        out["P2_cluster_vs_version"] = [cluster, version]
        await put("P2", rollback_request(self.app, node(), self.target(v, identical=False), cluster))
        await put("P1", rollback_request(self.app, node(), self.target(v, identical=False), version))
        version, v, _ = await app_state(node(), self.app)
        new = self.other_value(v)
        token = await preview(node(), self.app, new)
        await self.unrelated()
        await put("P3", deploy_request(self.app, node(), new, token=token))
        version, v, _ = await app_state(node(), self.app)
        dv = v if self.rng.random() < 0.5 else self.other_value(v)
        token = await preview(node(), self.app, dv)
        target = self.target(v, identical=False)
        await put("competing", deploy_request(self.app, node(), self.other_value(v)))
        before = (await get(node(), f"/v3/apps/{self.app}"), await get(node(), f"/v3/apps/{self.app}/history"))
        await put("P4_deploy", deploy_request(self.app, node(), dv, token=token))
        await put("P4_rollback", rollback_request(self.app, node(), target, version))
        after = (await get(node(), f"/v3/apps/{self.app}"), await get(node(), f"/v3/apps/{self.app}/history"))
        out["P4_unchanged"] = before == after
        out["P4_history_entries"] = len(after[1]["items"])
        PROBES.append(out)


# ── leader restarts and progress ────────────────────────────────────────────────────────────────────────

async def sh(*cmd: str) -> int:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    return await proc.wait()


async def restarter(stop: asyncio.Event) -> None:
    for k in range(1, ARGS.restarts + 1):
        while DONE[0] < TOTAL * k // (ARGS.restarts + 1):
            if stop.is_set():
                return
            await asyncio.sleep(0.2)
        status = await get("m1", "/v3/cluster/status")
        leader = f"m{int(status['leader_id'], 16)}"
        at = DONE[0]
        await sh("docker", "exec", live.container(leader), "systemctl", "stop", "nca")
        await asyncio.sleep(3)
        other = next(n for n in NODES if n != leader)
        during = status["leader_id"]
        end = time.monotonic() + 12
        while during in (status["leader_id"], None) and time.monotonic() < end:
            await asyncio.sleep(0.5)
            during = (await get(other, "/v3/cluster/status"))["leader_id"]
        await sh("docker", "exec", live.container(leader), "systemctl", "start", "nca")
        RESTARTS.append({"at_round": at, "stopped": leader, "leader_while_stopped": during, "load": load()})
        say(f"leader restart {k}: stopped {leader} after {at} rounds, leader meanwhile {during}; load {load()}")


async def progress(stop: asyncio.Event) -> None:
    start = time.monotonic()
    last = 0
    while not stop.is_set():
        await asyncio.sleep(5)
        if DONE[0] - last >= max(1, TOTAL // 20):
            last = DONE[0]
            say(f"progress: {DONE[0]} of {TOTAL} rounds after {time.monotonic() - start:.0f} s; load {load()}")


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────────

async def cli_part(home: Path) -> None:
    app = "c6cli"
    nca = str(Path(live.WORK) / "nca")
    env = dict(os.environ, HOME=str(home))
    env.pop("NCA_API_KEY", None)
    for m in NODES:
        r = subprocess.run([nca, "--json", "context", "add", m, "--endpoint", f"https://{live.ip_of(m)}:{live.ADMIN_PORT}",
                            "--api-key-stdin"], input=KEY, capture_output=True, text=True, env=env)
        if r.returncode:
            raise RuntimeError(f"nca context add exited {r.returncode}")

    async def run(node: str, *args: str) -> dict:
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(nca, "--context", node, "--json", *args, env=env,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 60)
        return {"args": list(args), "via": node, "exit": proc.returncode, "out": out.decode().replace(KEY, "<key>"),
                "err": err.decode().replace(KEY, "<key>")[:300], "sent": t0, "recv": time.monotonic()}

    async def ok(node: str, *args: str):
        r = await run(node, *args)
        if r["exit"]:
            raise RuntimeError(f"nca {' '.join(args)} exited {r['exit']}: {r['err']}")
        return json.loads(r["out"])

    rng = random.Random(1000)
    path = home / "deploy.json"

    def write_file(v: str) -> None:
        path.write_text(json.dumps(body_of(app, v)))

    local = []
    for v in "ab":
        write_file(v)
        ans = await ok("m1", "deploy", "-f", str(path))
        local.append((ans["revision"], v))
    CLI.append({"setup": local[:]})
    kinds = ["change"] * (ARGS.cli_rounds - ARGS.cli_rounds // 2) + ["same-deploy"] * (ARGS.cli_rounds // 2)
    rng.shuffle(kinds)
    for n, kind in enumerate(kinds):
        a, b = rng.sample(NODES, 2)
        got = await ok(rng.choice(NODES), "app", "get", app)
        version, v = got["version"], got["env"]["V"]
        dv = v if kind == "same-deploy" else rng.choice([x for x in VALUES if x != v])
        write_file(dv)
        token = (await ok(rng.choice(NODES), "deploy", "-f", str(path), "--dry-run"))["review_token"]
        target = rng.choice([r for r in local[-40:] if r[1] != v])
        commands = [(a, ("deploy", "-f", str(path), f"--review-token={token}")),
                    (b, ("app", "rollback", app, str(target[0]), "--if-version", str(version)))]
        order = [0, 1]
        rng.shuffle(order)
        results = [None, None]

        async def one(i):
            results[i] = await run(commands[i][0], *commands[i][1])

        await asyncio.gather(*(one(i) for i in order))
        row = {"n": n, "kind": kind, "pre_version": version, "dv": dv, "target": list(target), "reqs": []}
        for i, r in enumerate(results):
            answer = json.loads(r["out"]) if r["exit"] == 0 else None
            row["reqs"].append({"op": ("deploy", "rollback")[i], "via": r["via"], "exit": r["exit"], "err": r["err"].strip(),
                                "action": answer and answer["action"], "rev": answer and answer["revision"],
                                "sent": r["sent"], "recv": r["recv"]})
            if answer and answer["action"] == "updated":
                local.append((answer["revision"], dv if i == 0 else target[1]))
        local.sort()
        hist = await ok(rng.choice(NODES), "app", "history", app)
        items = hist["items"] if isinstance(hist, dict) else hist
        row["history"] = [(i["id"], i["spec"]["env"]["V"]) for i in items]
        after = await ok(rng.choice(NODES), "app", "get", app)
        row["after"] = [after["version"], after["env"]["V"]]
        CLI.append(row)


# ── the model of the committed log ──────────────────────────────────────────────────────────────────────

class Model:
    def __init__(self, cluster: int):
        self.cluster = cluster
        self.apps: dict = {}
        self.keys: dict = {}
        self.entries: list = []

    def app(self, name: str) -> dict:
        return self.apps.setdefault(name, {"version": None, "content": None, "history": [], "after": {}})

    def apply(self, e: dict) -> None:
        """One committed entry: the outcome the contract gives it."""
        kind = e["c"]
        name = e["res"][0][1] if kind == "deploy_resources" else e["app"]
        a = self.app(name)
        key = e.get("k")
        if key and key in self.keys:
            first = self.keys[key]
            out = {"replay": True, **first} if first["hash"] == e["h"] else {"replay": True, "status": 409}
        else:
            out = {"replay": False, "hash": e.get("h"), "idx": e["i"], "at": e.get("at"), "app": name, "conditional": False,
                   "appended": False}
            if kind == "deploy_resources":
                content = e["res"][0][2:]
                stale = False
                if e["exp"] is not None:
                    out["conditional"] = True
                    current, last = e["exp"][f"app/{name}"]
                    held = a["history"][-1][0] if a["history"] else None
                    stale = (current[0] if current else None) != a["version"] or last != held
                if stale:
                    out["status"] = 409
                elif content == a["content"]:
                    out.update(status=200, action="unchanged", rev=self.cluster)
                else:
                    self.change(a, content, out, "created" if a["version"] is None else "updated")
            elif kind == "rollback_app":
                out["conditional"] = e["exp"] is not None
                target = next((c for r, c in a["history"][-100:] if r == e["rev"]), None)
                if e["exp"] is not None and e["exp"] != a["version"]:
                    out["status"] = 409
                elif target is None:
                    out["status"] = 404
                elif target == a["content"]:
                    out.update(status=200, action="unchanged", rev=self.cluster)
                else:
                    self.change(a, target, out, "updated")
            else:
                self.cluster += 1
                a.update(version=None, content=None)
                out.update(status=200, action="removed", rev=self.cluster)
            if key:
                self.keys[key] = out
        a["after"][e["i"]] = (a["version"], a["content"], len(a["history"]), self.cluster)
        self.entries.append({**e, "outcome": out})

    def change(self, a: dict, content, out: dict, action: str) -> None:
        self.cluster += 1
        a["version"] = self.cluster
        a["content"] = content
        a["history"].append((self.cluster, content))
        out.update(status=200, action=action, rev=self.cluster, appended=True)


def summary_of(content) -> tuple:
    return (content[1], content[2])


def history_at(model: Model, app: str, idx: int) -> list[tuple]:
    a = model.apps[app]
    length = a["after"][idx][2]
    return [(r, *summary_of(c)) for r, c in reversed(a["history"][:length])][:100]


# ── judgement ────────────────────────────────────────────────────────────────────────────────────────────

class Tally:
    def __init__(self):
        self.n = collections.Counter()
        self.bad = collections.Counter()
        self.first: dict = {}

    def check(self, name: str, good: bool, what="") -> bool:
        self.n[name] += 1
        if not good:
            self.bad[name] += 1
            examples = self.first.setdefault(name, [])
            if len(examples) < 5:
                examples.append(what() if callable(what) else what)
        return good


def same_as_model(ans: dict, first: dict | None) -> bool:
    if first is None:
        return False
    if ans["status"] != first["status"]:
        return False
    if ans["status"] == 200:
        return ans["action"] == first["action"] and ans["rev"] == first["rev"]
    return ans["status"] != 409 or ans.get("code", "conflict") == "conflict"


def public(ans: dict) -> tuple:
    return tuple(ans.get(k) for k in ("status", "action", "rev", "id", "changes", "code", "msg"))


def judge(model: Model, terms: list[int], rows: dict) -> dict:
    t = Tally()
    cases: collections.Counter = collections.Counter()

    # E1: every answer against the model.
    for req in SENT.values():
        first = model.keys.get(req["k"])
        for ans in req.get("answers", []):
            t.check("E1 answer equals the model at the key's first entry", same_as_model(ans, first),
                    lambda: f"{req['app']} {req['op']} via {ans['via']}: answer {public(ans)}, model {first}")
    # E2: every entry is traced to a request.
    cli_entries = []
    for e in model.entries:
        name = e["outcome"].get("app") or (e["res"][0][1] if "res" in e else e.get("app"))
        if not name.startswith("c6"):
            continue
        if name == "c6cli":
            cli_entries.append(e)
            continue
        t.check("E2 entry carries a key the run sent", e.get("k") in SENT, lambda: f"index {e['i']} {e['c']} {name} key {e.get('k')}")

    def first_of(req):
        return model.keys.get(req["k"])

    overlap: collections.Counter = collections.Counter()
    for row in ROUNDS:
        kind, reqs = row["kind"], row["reqs"]
        where = f"seed {row['seed']} round {row['n']} ({kind})"
        cases[kind] += 1
        app = f"c6s{row['seed']:02d}"
        firsts = [first_of(r) for r in reqs]
        answers = [r["answers"][0] for r in reqs if r.get("answers")]
        if not reqs or any(f is None for f in firsts) or len(answers) != len(reqs):
            t.check("round complete (both writes answered and in the log)", False, f"{where}: {row.get('scale')}")
            continue
        t.check("round complete (both writes answered and in the log)", True)
        overlap[max(r["race"]["sent"] for r in reqs) < min(r["race"]["recv"] for r in reqs)] += 1
        rollback = reqs[-1]
        deploys = reqs[:-1]
        rb_first = firsts[-1]["idx"] < min(f["idx"] for f in firsts[:-1])
        cases[f"{kind}: {'rollback' if rb_first else 'a deploy'} first in the log"] += 1
        if row["pre_cluster"] != row["pre_version"]:
            cases["rounds where the cluster revision read before the race differed from the app's version"] += 1
        status = [a["status"] for a in answers]
        appended = sum(f["appended"] for f in firsts)
        show = lambda: f"{where}: {[public(a) for a in answers]} idx {[f['idx'] for f in firsts]}"  # noqa: E731
        if kind in ("change", "unknown", "dup", "scale-change"):
            winner = min(range(2), key=lambda i: firsts[i]["idx"])
            t.check("E3 one winner, the first in the log, one revision",
                    sorted(status) == [200, 409] and appended == 1 and answers[winner]["status"] == 200
                    and answers[winner]["action"] == "updated", show)
        if kind in ("same-deploy", "multi-same", "both-same", "scale-heal"):
            succeeded = 0
            for d, a, f in zip(deploys, answers, firsts):
                before = f["idx"] < firsts[-1]["idx"] or not firsts[-1]["appended"]
                if before:
                    succeeded += 1
                    t.check("E4 identical deploy before any changing write: unchanged, nothing appended",
                            a["status"] == 200 and a["action"] == "unchanged" and not f["appended"], show)
                else:
                    t.check("E4 identical deploy after a changing write: conflict", a["status"] == 409, show)
            if kind == "multi-same" and succeeded >= 2:
                cases["multi-same: several identical deploys succeeded"] += 1
            if kind == "same-deploy" and succeeded and answers[-1]["status"] == 200 and firsts[-1]["appended"]:
                cases["same-deploy: identical deploy succeeded before the competing write at the same version"] += 1
        if kind in ("both-same", "scale-heal"):
            t.check("E5 identical rollback beside an identical deploy: unchanged", answers[-1]["status"] == 200
                    and answers[-1]["action"] == "unchanged" and appended == 0, show)
        if kind == "rb-same":
            if rb_first:
                t.check("E5 rollback to identical content first: unchanged, the deploy succeeds",
                        answers[-1]["status"] == 200 and answers[-1]["action"] == "unchanged" and answers[0]["status"] == 200
                        and answers[0]["action"] == "updated" and appended == 1, show)
            else:
                t.check("E5 deploy first: it appends, the rollback conflicts", status == [200, 409] and appended == 1, show)
        if kind == "uncond":
            t.check("E6 without a precondition: both succeed", status == [200, 200], show)
            cases[f"uncond: {appended} revisions appended"] += 1
        if kind == "unknown":
            for r, f in zip(reqs, firsts):
                if r.get("cut"):
                    cases["unknown: writes whose connection was closed before the answer"] += 1
                    cases["unknown: of those, committed before the retry was sent" if f["at"] <= r["retry_at_ms"]
                          else "unknown: of those, not yet committed when the retry was sent"] += 1
        if kind == "dup":
            for r, f in zip(reqs, firsts):
                orig, again = r["answers"][0], r["answers"][1]
                cases[f"dup: duplicates of a {'succeeded' if orig['status'] == 200 else 'conflicted'} write"] += 1
                t.check("E7 duplicate answers as the first delivery", public(orig) == public(again),
                        lambda: f"{where}: {public(orig)} then {public(again)}")
            pair = row["extra"][0]
            pf = first_of(pair)
            cases[f"dup: concurrent pairs with one key ({pair['op']})"] += 1
            t.check("E7 concurrent pair with one key: one outcome, one append",
                    public(pair["answers"][0]) == public(pair["answers"][1]) and pair["answers"][0]["status"] == 200
                    and pf is not None and pf["appended"], lambda: f"{where}: {[public(a) for a in pair['answers']]}")
            other = row["other_body"]
            t.check("E7 the same key with another body: conflict", other["status"] == 409
                    and "already used" in (other.get("msg") or ""), lambda: f"{where}: {public(other)}")
        if kind == "scale-heal":
            s = row["scale"]
            t.check("E11 scale-heal: killed pod replaced, same generation",
                    s.get("healed_s") is not None and s["generation"][0] == s["generation"][1], lambda: f"{where}: {s}")
        if kind == "scale-change":
            s = row["scale"]
            t.check("E11 scale-change: the app reaches the winner's scale",
                    s.get("reached") and s.get("containers") == s["winner_scale"], lambda: f"{where}: {s}")
            cases[f"scale-change: the winner had scale {s['winner_scale']}"] += 1
        # E8: the app as the next round read it.
        last = max(f["idx"] for f in firsts + [first_of(r) for r in row["extra"] if first_of(r)])
        row["last_idx"] = last
    cases["rounds whose writes overlapped"] = overlap[True]
    t.check("E13 the writes overlapped in at least 95 % of the rounds", overlap[True] * 100 >= 95 * sum(overlap.values()),
            f"{overlap[True]} of {sum(overlap.values())}")
    by_seed: dict = collections.defaultdict(list)
    for row in ROUNDS:
        by_seed[row["seed"]].append(row)
    for seed, rounds in by_seed.items():
        rounds.sort(key=lambda r: r["n"])
        app = f"c6s{seed:02d}"
        for prev, row in zip(rounds, rounds[1:]):
            if "last_idx" not in prev:
                continue
            version, content, _, _ = model.apps[app]["after"][prev["last_idx"]]
            t.check("E8 version and content read after a round equal the model",
                    row["pre_version"] == version and tuple(row["pre"]) == summary_of(content),
                    lambda: f"seed {seed} round {prev['n']}: read {row['pre_version']} {row['pre']}, model {version} {content}")
    for h in HISTORIES:
        app = f"c6s{h['seed']:02d}"
        idx = max(model.keys[k]["idx"] for k in h["keys"] if k in model.keys)
        t.check("E8 history read through the API equals the model", [tuple(i) for i in h["items"]] == history_at(model, app, idx),
                lambda: f"seed {h['seed']} round {h['n']}: read {h['items'][:4]}, model {history_at(model, app, idx)[:4]}")

    # Sentences reported against the record.
    record: collections.Counter = collections.Counter()
    for req in SENT.values():
        f = model.keys.get(req["k"])
        if not f or f.get("status") != 200 or f.get("action") != "unchanged":
            continue
        app = model.apps[f["app"]]
        version = app["after"][f["idx"]][0]
        record[f"unchanged {req['op']}s"] += 1
        if req["op"] == "rollback":
            record["R1 rollbacks to identical content: unchanged, nothing appended (the record expects an append)"] += 1
        if f["rev"] != version:
            record[f"R3 unchanged {req['op']}s whose answer revision is not the app's latest revision"] += 1

    # P1 to P4.
    for p in PROBES:
        where = f"seed {p['seed']}"
        t.check("probe precondition: the cluster revision is past the app's version",
                p["P2_cluster_vs_version"][0] > p["P2_cluster_vs_version"][1], where)
        record[f"R2 P2 If-Match = current cluster revision after an unrelated write (record: succeeds): status {p['P2']['status']}"] += 1
        record[f"R2 P1 If-Match = app version after an unrelated write (record: conflict): status {p['P1']['status']} {p['P1'].get('action')}"] += 1
        record[f"R2 P3 preview committed after an unrelated write (record: conflict): status {p['P3']['status']} {p['P3'].get('action')}"] += 1
        t.check("probe P1 to P3 as 1.2 says", p["P2"]["status"] == 409 and p["P1"]["status"] == 200 and p["P3"]["status"] == 200,
                lambda: f"{where}: {public(p['P2'])} {public(p['P1'])} {public(p['P3'])}")
        t.check("E10 stale deploy and rollback: conflict, app and history unchanged",
                p["P4_deploy"]["status"] == 409 and p["P4_rollback"]["status"] == 409 and p["P4_unchanged"],
                lambda: f"{where}: {public(p['P4_deploy'])} {public(p['P4_rollback'])} unchanged {p['P4_unchanged']}")

    # CLI.
    cli_cases: collections.Counter = collections.Counter()
    if ARGS.cli_rounds:
        rounds = [r for r in CLI if "n" in r]
        t.check("CLI rounds complete", len(rounds) == ARGS.cli_rounds and len(cli_entries) == 2 + 2 * len(rounds),
                f"{len(rounds)} rounds, {len(cli_entries)} entries")
        keys = [e.get("k") for e in cli_entries]
        t.check("CLI entries have one key each, none twice", all(keys) and len(set(keys)) == len(keys), "duplicate or missing key")
        for r, pair in zip(rounds, zip(cli_entries[2::2], cli_entries[3::2])):
            where = f"CLI round {r['n']} ({r['kind']})"
            by_op = {("deploy" if e["c"] == "deploy_resources" else "rollback"): e for e in pair}
            if not t.check("CLI one deploy and one rollback entry per round", set(by_op) == {"deploy", "rollback"}, where):
                continue
            cli_cases[r["kind"]] += 1
            rb_first = by_op["rollback"]["i"] < by_op["deploy"]["i"]
            cli_cases[f"{r['kind']}: {'rollback' if rb_first else 'deploy'} first in the log"] += 1
            t.check("CLI the deploy was conditional and so was the rollback",
                    by_op["deploy"]["exp"] is not None and by_op["rollback"]["exp"] == r["pre_version"], where)
            for q in r["reqs"]:
                f = by_op[q["op"]]["outcome"]
                good = (q["exit"] == 0 and f["status"] == 200 and q["action"] == f["action"] and q["rev"] == f["rev"]) or (
                    q["exit"] != 0 and f["status"] == 409 and '"code":"conflict"' in q["err"])
                t.check("CLI answer equals the model", good, lambda: f"{where} {q['op']}: exit {q['exit']} {q['err']}, model {f}")
            exits = [q["exit"] == 0 for q in r["reqs"]]
            if r["kind"] == "change":
                t.check("CLI changing race: one winner, the first in the log",
                        sum(exits) == 1 and exits[1] == rb_first, lambda: f"{where}: {r['reqs']}")
            else:
                deploy, rollback = r["reqs"]
                if rb_first:
                    t.check("CLI identical deploy after the rollback: conflict", exits == [False, True], f"{where}: {exits}")
                else:
                    t.check("CLI identical deploy first: unchanged, the rollback succeeds",
                            exits == [True, True] and deploy["action"] == "unchanged" and rollback["action"] == "updated",
                            lambda: f"{where}: {r['reqs']}")
            cli_cases["overlapped"] += max(q["sent"] for q in r["reqs"]) < min(q["recv"] for q in r["reqs"])
            idx = max(e["i"] for e in pair)
            want = [(rev, v) for rev, v, _ in history_at(model, "c6cli", idx)]
            t.check("CLI history equals the model", [tuple(i) for i in r["history"]] == want,
                    lambda: f"{where}: {r['history'][:3]} model {want[:3]}")
            version, content, _, _ = model.apps["c6cli"]["after"][idx]
            t.check("CLI version and content equal the model", r["after"] == [version, content[1]], where)

    # E9: the stored rows.
    names = [n for n in model.apps if n.startswith("c6")]
    for name in sorted(names):
        a = model.apps[name]
        want_decl = [a["version"], *a["content"]]
        want_hist = [[r, *c] for r, c in a["history"][-100:]]
        per = {m: (rows[m]["app_decl"].get(name), rows[m]["revision_v2"].get(name), rows[m]["resource"].get(name)) for m in NODES}
        t.check("E9 app_decl equals the model on every controller", all(p[0] == want_decl for p in per.values()),
                lambda: f"{name}: {[p[0] for p in per.values()]} model {want_decl}")
        t.check("E9 revision_v2 equals the model on every controller", all(p[1] == want_hist for p in per.values()),
                lambda: f"{name}: lengths {[len(p[1] or []) for p in per.values()]} model {len(want_hist)}")
        t.check("E9 resource rows equal on the three controllers", per["m1"][2] is not None and per["m1"][2] == per["m2"][2] == per["m4"][2],
                lambda: f"{name}: {[p[2] for p in per.values()]}")

    # E12: leader changes.
    changes = sum(1 for a, b in zip(terms, terms[1:]) if b != a)
    t.check("E12 a leader change for every restart", changes >= len(RESTARTS) and len(RESTARTS) == ARGS.restarts,
            f"{changes} term changes, {len(RESTARTS)} restarts")
    return {"tally": t, "cases": dict(sorted(cases.items())), "record": dict(sorted(record.items())),
            "cli_cases": dict(sorted(cli_cases.items())), "term_changes": changes}


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────

def machine_pid(m: str) -> str:
    return subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", live.container(m)], text=True).strip()


class Tail:
    def __init__(self, m: str):
        self.path = Path(live.WORK) / f"con006-tail-{m}.jsonl"
        self.out = open(self.path, "w")
        self.proc = subprocess.Popen(["sudo", "python3", str(HERE / "raftdb.py"), "tail", machine_pid(m)],
                                     stdin=subprocess.PIPE, stdout=self.out)

    def stop(self) -> list[dict]:
        self.proc.stdin.close()
        self.proc.wait(timeout=60)
        self.out.close()
        with open(self.path) as f:
            lines = [json.loads(line) for line in f if line.endswith("\n")]
        self.path.unlink()
        return lines


async def main() -> int:
    say(f"CON-006 check: {ARGS.seeds} seeds x {ARGS.rounds} rounds, {ARGS.cli_rounds} CLI rounds, {ARGS.restarts} leader restarts")
    say(f"load at the start: {load()}")
    status = await get("m1", "/v3/cluster/status")
    say(f"cluster: voters {status['voter_ids']}, machines {status['machine_count']}, apps {status['app_count']}, "
        f"revision {status['revision']}, leader {status['leader_id']}")
    if len(status["voter_ids"]) != 3 or status["machine_count"] != 3 or status["app_count"] != 0:
        say("FAIL: the cluster must have 3 machines, all controllers, and no app")
        return 2
    tails = {m: Tail(m) for m in NODES}
    await asyncio.sleep(3)
    cluster0 = (await get("m1", "/v3/cluster/status"))["revision"]
    t0 = time.monotonic()
    home = Path(tempfile.mkdtemp(prefix="con006-cli-", dir=live.WORK))
    stop = asyncio.Event()
    seeds = [Seed(s) for s in range(1, ARGS.seeds + 1)]
    try:
        await asyncio.gather(*(s.setup() for s in seeds))
        helpers = [asyncio.ensure_future(restarter(stop)), asyncio.ensure_future(progress(stop))]
        await asyncio.gather(*(s.run() for s in seeds))
        stop.set()
        await asyncio.gather(*helpers)
        say(f"races: {DONE[0]} rounds in {time.monotonic() - t0:.0f} s; load {load()}")
        for s in seeds:
            try:
                await s.probe()
            except Exception as exc:  # noqa: BLE001
                ERRORS.append(f"probe of seed {s.seed}: {type(exc).__name__}: {str(exc)[:200]}")
        say(f"probes done for {len(PROBES)} seeds; load {load()}")
        if ARGS.cli_rounds:
            t1 = time.monotonic()
            await cli_part(home)
            say(f"CLI: {len([r for r in CLI if 'n' in r])} rounds in {time.monotonic() - t1:.0f} s; load {load()}")
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ERRORS.append(f"the run stopped: {type(exc).__name__}: {str(exc)[:200]}")
        stop.set()
    finally:
        shutil.rmtree(home, ignore_errors=True)
    await asyncio.sleep(5)

    logs = {m: t.stop() for m, t in tails.items()}
    start = min(lines[0]["start"] for lines in logs.values())
    merged: dict = {}
    disagree = 0
    for lines in logs.values():
        for e in lines[1:]:
            if merged.setdefault(e["i"], e) != e:
                disagree += 1
    missing = [i for i in range(start + 1, max(merged, default=start) + 1) if i not in merged]
    say(f"committed log: indexes {start + 1} to {max(merged, default=start)}, {len(merged)} entries read, {len(missing)} missing, "
        f"{disagree} differences between controllers")
    rows = {}
    for m in NODES:
        rows[m] = json.loads(subprocess.check_output(["sudo", "python3", str(HERE / "raftdb.py"), "rows", machine_pid(m)], text=True))

    model = Model(cluster0)
    for i in sorted(merged):
        if "c" in merged[i]:
            model.apply(merged[i])
    terms = [merged[i]["t"] for i in sorted(merged)]
    try:
        result = judge(model, terms, rows)
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ERRORS.append(f"the judgement stopped: {type(exc).__name__}: {str(exc)[:200]}")
        result = {"tally": Tally(), "cases": {}, "record": {}, "cli_cases": {}, "term_changes": 0}
    t: Tally = result["tally"]
    t.check("committed log read without a gap, equal on all controllers", not missing and not disagree, f"{missing[:5]} {disagree}")
    t.check("no error of the run", not ERRORS, lambda: str(ERRORS[:5]))

    say("\nrounds by kind and order:")
    for k, v in result["cases"].items():
        say(f"  {k}: {v}")
    say("CLI rounds:")
    for k, v in result["cli_cases"].items():
        say(f"  {k}: {v}")
    say("reported against the record:")
    for k, v in result["record"].items():
        say(f"  {k}: {v}")
    say(f"term changes in the log: {result['term_changes']}; leader restarts: {len(RESTARTS)}")
    healed = sorted(r["scale"]["healed_s"] for r in ROUNDS if r.get("scale", {}).get("healed_s") is not None)
    if healed:
        say(f"scale-heal seconds from the kill to a ready replacement: {len(healed)} rounds, min {healed[0]}, "
            f"median {healed[len(healed) // 2]}, max {healed[-1]}")
    say(f"scale rounds whose pods were not gone 120 s after the write back to scale 0: "
        f"{sum(1 for r in ROUNDS if r.get('scale', {}).get('down') is False)}")
    say("retries (request sent again with the same key):")
    for k, v in sorted(RETRIES.items()):
        say(f"  {k}: {v}")
    say("\nchecks (passed of made):")
    for name in sorted(t.n):
        good = t.n[name] - t.bad[name]
        say(f"  {'ok  ' if not t.bad[name] else 'FAIL'} {name}: {good} of {t.n[name]}")
        for what in t.first.get(name, []):
            say(f"       {what}"[:600])
        if t.bad[name]:
            FAILS.append(name)
    for e in ERRORS[:10]:
        say(f"error: {e}")

    with gzip.open(OUT / "rounds.jsonl.gz", "wt") as f:
        for row in sorted(ROUNDS, key=lambda r: (r["seed"], r["n"])):
            f.write(json.dumps(compact_round(row, model), separators=(",", ":")) + "\n")
    with gzip.open(OUT / "log.jsonl.gz", "wt") as f:
        for i in sorted(merged):
            f.write(json.dumps(merged[i], separators=(",", ":")) + "\n")
    with open(OUT / "cli.jsonl", "w") as f:
        for row in CLI:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    with open(OUT / "probes.jsonl", "w") as f:
        for p in PROBES:
            f.write(json.dumps({k: (public(v) if isinstance(v, dict) else v) for k, v in p.items() if k != "reqs"}) + "\n")
    with open(OUT / "seeds.tsv", "w") as f:
        f.write("seed\trounds\twrites\tsucceeded\tconflicted\trevisions_appended\tlast_revision\n")
        for s in seeds:
            mine = [r for r in SENT.values() if r["app"] == s.app]
            answers = [r["answers"][0] for r in mine if r.get("answers")]
            a = model.app(s.app)
            f.write(f"{s.seed}\t{sum(1 for r in ROUNDS if r['seed'] == s.seed)}\t{len(mine)}\t"
                    f"{sum(x['status'] == 200 for x in answers)}\t{sum(x['status'] == 409 for x in answers)}\t"
                    f"{len(a['history'])}\t{a['version']}\n")
    with open(OUT / "restarts.json", "w") as f:
        json.dump(RESTARTS, f, indent=1)
    made = sum(t.n.values())
    say(f"\nwhole run {time.monotonic() - t0:.0f} s; load at the end: {load()}")
    say(f"{'FAIL' if FAILS else 'PASS'}: {sum(t.bad.values())} of {made} checks failed" + (f"; failing: {FAILS}" if FAILS else ""))
    (OUT / "summary.txt").write_text("\n".join(LINES) + "\n")
    return 1 if FAILS else 0


def compact_round(row: dict, model: Model) -> list:
    """One line per round: seed, round, kind, version and cluster revision read before, and per write its op, controller,
    precondition, log index, status, action and revision."""
    writes = []
    for r in row["reqs"] + row["extra"]:
        f = model.keys.get(r["k"]) or {}
        for n, a in enumerate(r.get("answers", [])):
            writes.append([r["op"][0], a["via"], int(r["cond"]), f.get("idx"), a["status"], a.get("action"), a.get("rev"),
                           "first" if not n else "again"] + (["cut"] if r.get("cut") else []))
    return [row["seed"], row["n"], row["kind"], row["pre_version"], row["pre_cluster"], writes]


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
