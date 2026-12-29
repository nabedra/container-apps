"""VSTEP-010: the update to 1.2.12 disturbs nothing.

    python3 check.py NCA_1.2.11 NCA OUT             the whole record, about 10 minutes
    python3 check.py NCA_1.2.11 CHANGED OUT --control    the negative control, about 3 minutes: CHANGED is NCA with
                                                    control.diff. The same measurement of (5) has to fail
    ... --try                                       a try with steps of 15 s, without the machine that is killed
    ... --busy                                      a try as the record is, without waiting for a quiet laptop

NCA_1.2.11 is the release build. A cluster only installs what is signed by a key that its nca trusts, and the
project's key is not here. So the 113 bytes of that public key are replaced in the old program by a key of this run,
as VCTL-005 did it. NCA is installed as it is, byte for byte, by the cluster's own update.

The source of the update is in this process. It sends a machine its program slowly until the check has done what it
wants to do in that moment, as a slow network would. So the check decides how long one machine of three has moved.

Who says what, so that the product does not grade itself:
  the visitors (load.py)      100 requests a second over both ingress machines, every one of them recorded
  the held visitors           connections from before the update. Each asks once more in the middle of the steps
  /proc and ss on a machine   which program an ingress process runs, by its SHA-256, and which connections it has
  the pods and Docker         which containers started, with which image and variables
  the API                     what (2) and (3) are about, and when a share was set

(5) is measured twice. First as it is after an update: the older process was told to finish and holds connections. In
1.2.11 such a process has stopped its trials (`Trials::retire`) and stays with the version before while that has pods,
whatever it is told, so this part cannot fail in the control. Then with an older process that still takes visitors: the
check puts the program of 1.2.11 in the place of the ingress's own and starts it. The daemon of 1.2.12 finds it there,
as it would find one that could not be replaced, and puts its own back within a minute. Here the control has to fail.

The versions: 1 and 2 on 1.2.11, 3 with one machine moved, 4 after the update, with steps, and 5 for the second part of
(5). The app `side` is deployed on 1.2.11 and never changed. OUT/evidence/ is what the evidence keeps. Exit 0: every
number is as the record wants it, or in the control (5) fails. 1: not. 3: the load was no measure.
"""
import argparse
import asyncio
import collections
import contextlib
import gzip
import hashlib
import http.server
import json
import math
import os
import ssl
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import ROOT, Cluster, Visits, done, say, timed, until  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("old", type=Path)
parser.add_argument("new", type=Path)
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--try", dest="short", action="store_true")
parser.add_argument("--busy", action="store_true")
parser.add_argument("--no-restore", action="store_true", help="a try without (6)")
args = parser.parse_args()

STEPS, PODS = [20, 50], 4
# Seconds of a step, and for how long the version before is kept. A machine that is killed in the second step is given
# up after a while, and its pods have to come back while there is a version before.
WAIT, KEEP = (15, 20) if args.short or args.control else (110, 60)
ASKING = 10 if WAIT < 20 else 20  # seconds over which the held connections ask, from the start of each step on
VISITORS = 1000
HELD = 120  # connections to each ingress machine, half of them for each step
ENOUGH = 50  # of them that have to be there in each step
COLOR = {"1": "one", "2": "two", "3": "three", "4": "four", "5": "five"}

results, info = [], {}


def expect(criterion, what, value, wanted, ok):
    results.append({"criterion": criterion, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({criterion}) {what}: {value} (wanted {wanted})")
    return ok


def note(criterion, what, value):
    """Something the record sets no limit for."""
    results.append({"criterion": criterion, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({criterion}) {what}: {value}")


# ── the source of the update ──

class Source:
    """A release source at the cluster's gateway: HTTPS, signed with a key of this run."""

    def __init__(self, folder):
        self.folder, self.asked, self.open, self.server = Path(folder), {}, set(), None
        self.key, self.public = self.folder / "key", self.folder / "key.pub"
        done("openssl", "genpkey", "-algorithm", "ed25519", "-out", self.key)
        done("openssl", "pkey", "-in", self.key, "-pubout", "-out", self.public)

    def trusted_by(self, nca):
        """`nca` with the public key of this run in the place of the project's: every other byte is the same."""
        pem = (ROOT / "daemon/release-keys/release-2026-12.pub.pem").read_bytes()
        program, own = nca.read_bytes(), self.public.read_bytes()
        assert program.count(pem) == 1 and len(pem) == len(own), "the trusted key is not where it was"
        changed = self.folder / "nca-old"
        changed.write_bytes(program.replace(pem, own))
        changed.chmod(0o755)
        return changed

    def serve(self, cluster, nca, version, updates_from):
        release = self.folder / "release"
        release.mkdir()
        (release / "nca-linux-amd64").write_bytes(nca.read_bytes())
        done(sys.executable, "-I", ROOT / "scripts/release/sign_release.py", release, "--version", version,
             "--updates-from", updates_from, "--key", self.key, "--trusted", self.public)
        address, name = f"{cluster.subnet}.1", {cluster.ip(m): m for m in cluster.machines}
        done("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2",
             "-subj", "/CN=release source of a check", "-addext", f"subjectAltName=IP:{address}",
             "-addext", "basicConstraints=critical,CA:FALSE",
             "-keyout", self.folder / "tls.key", "-out", self.folder / "tls.crt")
        source = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):  # noqa: N802
                file = release / self.path.rpartition("/")[2]
                if not file.is_file():
                    return self.send_error(404)
                data, machine = file.read_bytes(), name.get(self.client_address[0])
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if file.name.startswith("nca-"):
                    source.asked.setdefault(machine, time.time())
                    while machine not in source.open and len(data) > 1 << 20:
                        self.wfile.write(data[:16384])
                        data = data[16384:]
                        time.sleep(0.2)
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer((address, 0), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.folder / "tls.crt", self.folder / "tls.key")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for m in cluster.machines:
            done("docker", "cp", "-q", self.folder / "tls.crt",
                 f"{cluster.prefix}-{m}:/usr/local/share/ca-certificates/check.crt")
            done("docker", "exec", f"{cluster.prefix}-{m}", "update-ca-certificates")
        return f"https://{address}:{self.server.server_address[1]}"

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


# ── the visitors whose connection is from before the update ──

class Held(threading.Thread):
    """HTTP/1.1 connections that stay open. Each asks once at its start and again every 20 s, until `rest(machine)`.
    From then on it is silent, until `ask` sends one more request over it. Every second one carries a rollout cookie,
    as a visitor has it who also came over a new connection."""

    FIELDS = "conn machine what begin end status version color pod idle closes sent set reason".split()

    def __init__(self, cluster):
        super().__init__(daemon=True)
        self.address, self.host = {m: cluster.ip(m) for m in ("m1", "m2")}, "web.test"
        self.conns, self.rows, self.awake = [], [], {"m1", "m2"}
        self.loop, self.keeper = asyncio.new_event_loop(), None
        self.start()

    def run(self):
        self.loop.run_forever()

    def do(self, work):
        return asyncio.run_coroutine_threadsafe(work, self.loop).result()

    async def one(self, conn, what):
        """One request over the connection as it is."""
        async with conn["lock"]:
            if conn["gone"]:
                return
            begin, cookie = time.time(), conn["cookie"]
            row = dict.fromkeys(self.FIELDS)
            row |= {"conn": conn["id"], "machine": conn["machine"], "what": what, "begin": begin, "status": 0,
                    "idle": round(begin - conn["last"], 1), "sent": cookie}
            if conn["reader"].at_eof():
                row |= {"what": f"{what}, but it was closed before", "end": begin}
                conn["gone"] = True
                self.rows.append(row)
                return
            try:
                async with asyncio.timeout(10):
                    more = f"Cookie: nca-rollout={cookie}\r\n" if cookie else ""
                    conn["writer"].write(f"GET / HTTP/1.1\r\nHost: {self.host}\r\n{more}\r\n".encode())
                    head = (await conn["reader"].readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
                    fields = {n.strip().lower(): v.strip() for n, _, v in (line.partition(":") for line in head[1:]) if n}
                    await conn["reader"].readexactly(int(fields.get("content-length", 0)))
                    row |= {"status": int(head[0].split()[1]), "version": fields.get("x-version"),
                            "color": fields.get("x-color"), "pod": fields.get("x-pod"),
                            "closes": fields.get("connection", "").lower() == "close", "set": fields.get("set-cookie")}
            except (OSError, TimeoutError, asyncio.IncompleteReadError, ValueError) as error:
                row["reason"] = type(error).__name__
            row["end"] = conn["last"] = time.time()
            self.rows.append(row)
            if row["closes"] or row["reason"]:
                conn["gone"] = True
                conn["writer"].close()

    def open(self, count):
        async def connect(number, machine):
            reader, writer = await asyncio.open_connection(self.address[machine], 80)
            conn = {"id": number, "machine": machine, "reader": reader, "writer": writer, "lock": asyncio.Lock(),
                    "last": time.time(), "gone": False, "cookie": f"{number * 7919 % 10000:04d}" if number // 4 % 2 else None}
            self.conns.append(conn)
            await self.one(conn, "opened")

        async def all_of_them():
            await asyncio.gather(*(connect(2 * n + k, m) for n in range(count) for k, m in enumerate(("m1", "m2"))))
            self.keeper = asyncio.create_task(self.keep())

        self.do(all_of_them())

    async def keep(self):
        while True:
            for conn in self.conns:
                if conn["machine"] in self.awake:
                    if time.time() - conn["last"] > 20:
                        await self.one(conn, "kept")
            await asyncio.sleep(0.5)

    def rest(self, machine):
        """No more requests on this machine's connections. Their last one was now."""
        async def last():
            self.awake.discard(machine)
            await asyncio.gather(*(self.one(c, "kept") for c in self.conns if c["machine"] == machine))
        self.do(last())
        return sum(not c["gone"] for c in self.conns if c["machine"] == machine)

    def ask(self, what, half, seconds):
        """The first or the second half of the connections of both machines, spread over `seconds`."""
        mine = [c for c in self.conns if c["id"] // 2 % 2 == half]

        async def spread():
            async def later(index, conn):
                await asyncio.sleep(seconds * index / len(mine))
                await self.one(conn, what)
            await asyncio.gather(*(later(i, c) for i, c in enumerate(mine)))
        return asyncio.run_coroutine_threadsafe(spread(), self.loop)

    def stop(self):
        self.awake.clear()
        if self.keeper:
            self.loop.call_soon_threadsafe(self.keeper.cancel)
        self.loop.call_soon_threadsafe(self.loop.call_later, 0.1, self.loop.stop)
        self.join(10)

    def save(self, path):
        with gzip.open(path, "wt") as file:
            file.write("\t".join(self.FIELDS) + "\n")
            for row in self.rows:
                cells = ("-" if row[f] is None else f"{row[f]:.3f}" if f in ("begin", "end") else str(row[f])
                         for f in self.FIELDS)
                file.write("\t".join(cells) + "\n")


# ── what is there ──

def spec(cluster, version, app="web", steps=False, wait=WAIT, keep=KEEP, **more):
    """The app's declaration. Each version has another image, another COLOR and a variable that only it has."""
    more = {"scale": PODS, "host": f"{app}.test", "env": {"COLOR": COLOR[version], f"ONLY_{version}": "yes"}, **more}
    if steps:
        more["rollout"] = Rollout(STEPS, wait=f"{wait}s", keep=f"{keep}s")
    return cluster.spec(app, image=version, **more)


def everything(cluster, app):
    """All that a refused command must leave as it was."""
    return {"declaration": cluster.get(f"/v3/apps/{app}"), "history": [h["id"] for h in cluster.history(app)],
            "rollout": cluster.status(app).get("rollout"),
            "containers": sorted((c["id"][:12], c["alloc"], c["generation"], c["restarts"]) for c in cluster.containers(app)),
            "events": [e["cursor"] for e in cluster.events(app=app) if e["type"].startswith("app.")]}


def processes(cluster, machine):
    """The ingress processes of a machine: number, the program that each runs and its visitors on port 80."""
    script = r"""for unit in $(systemctl list-units --type=service --state=running --plain --no-legend 'nca-ingress@*' | cut -d' ' -f1); do
        pid=$(systemctl show -p MainPID --value $unit)
        echo "$unit $pid $(sha256sum /proc/$pid/exe | cut -c1-64) $(ss -tnpH state established '( sport = :80 )' | grep -c "pid=$pid,")"
    done"""
    out = []
    for line in cluster.on(machine, "sh", "-c", script).stdout.splitlines():
        unit, pid, digest, connections = line.split()
        out.append({"process": unit.removesuffix(".service"), "pid": int(pid), "connections": int(connections),
                    "program": info["programs"].get(digest, digest)})
    return sorted(out, key=lambda p: int(p["process"].partition("@")[2]))


def versions(cluster):
    """{machine: version} as the cluster says it, and the state of the update."""
    status, names = cluster.get("/v3/update"), {number: m for m, number in cluster.ids().items()}
    return {names[m["machine_id"]]: (m["version"], m["state"]) for m in status["machines"]}, status


def votes(cluster):
    """The controllers that vote and the ready pods of both apps, as the API says it."""
    status, names = cluster.get("/v3/cluster/status"), {number: m for m, number in cluster.ids().items()}
    return {**{k: status[k] for k in ("quorum_available", "voters_ready", "voters_current", "voters_target")},
            "voters": sorted(names[m["id"]] for m in cluster.get("/v3/machines")["items"] if m["voter"]),
            **{app: cluster.status(app)["ready_pods"] for app in ("web", "side")}}


def image_events(cluster, kind, version, app="web"):
    """The app's own lines of this kind, one for each container."""
    mine = {x["container"] for x in cluster.pods_log.find(by="docker") if x["alloc"].split("/")[0] == app}
    return [x for x in cluster.pods_log.find(e=kind, image=version) if x["container"] in mine and "pod" in x]


def takeover(cluster, visits, deployment, ended, old, new):
    """How a deploy without steps reached the visitors. The same for 1.2.11 and in the middle of the update."""
    first, ready = visits.first(new), [x["t"] for x in image_events(cluster, "ready", new)]
    if not first or not ready:
        return {"state": (ended or {}).get("state"), "new_pods_ready": len(ready), "holds": False}
    early, last = visits.between(first.begin, first.begin + 2), visits.last(old)
    after = visits.between(max(ready) + 4)
    out = {"state": (ended or {}).get("state"), "new_pods_ready": len(ready),
           "first_answer_of_the_new_after_s": round(first.begin - deployment["at"], 2),
           "part_of_the_requests_in_its_first_2_s": round(early.request_share(new), 3),
           "last_answer_of_the_old_after_the_first_new_s": round(last.end - first.begin, 2),
           "last_answer_of_the_old_after_the_last_pod_was_ready_s": round(last.end - max(ready), 2),
           "answers_from_4_s_after_that_on": dict(after.versions()),
           "failed": len(visits.between(deployment["at"]).failed())}
    out["holds"] = (out["state"] == "ready" and len(ready) == PODS and set(after.versions()) == {new} and len(after) >= 500
                    and 0 < out["part_of_the_requests_in_its_first_2_s"] <= 0.3 and out["failed"] == 0)
    return out


class Watch(threading.Thread):
    """What the API says, four times a second: of the update, then of the rollout."""

    def __init__(self, ask):
        super().__init__(daemon=True)
        self.ask, self.rows, self.open, self.errors = ask, [], True, 0
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                self.rows.append((at, self.ask()))
            except (RuntimeError, OSError, KeyError, StopIteration):
                self.errors += 1
            time.sleep(max(0, at + 0.25 - time.time()))

    def changes(self, start):
        """One line for each change."""
        lines, before = [], None
        for at, row in self.rows:
            if row != before:
                lines.append(f"{at - start:.1f}\t{json.dumps(row)}")
            before = row
        return "\n".join(lines) + "\n"

    def stop(self):
        self.open = False
        self.join(30)


# ── the record ──

def begin_on_the_old(cluster, source):
    """Two apps on 1.2.11, the visitors, and the connections that will be held."""
    for version in ("3", "4", "5"):
        cluster.image(version)
    first = cluster.call("POST", "/v3/deploy", {"resources": [
        {"kind": "app", "spec": spec(cluster, "1")}, {"kind": "app", "spec": spec(cluster, "1", app="side", scale=2)},
        {"kind": "updates", "spec": {"automatic": False, "source": source}}]})
    if first["status"] >= 300 or cluster.ended(first["json"])["state"] != "ready":
        raise RuntimeError(f"version 1 did not start: {first['body'][:500]}")
    until("two apps", 60, lambda: all(cluster.status(a)["ready_pods"] == n for a, n in (("web", PODS), ("side", 2))))
    load = cluster.visitors("web.test", get=90, post=10, http="both", visitors=VISITORS)
    held = Held(cluster)
    time.sleep(3)
    return load, held


def before_the_update(cluster, load):
    """A deploy without steps on 1.2.11, which (2) is compared with."""
    say("version 2 on 1.2.11, without steps")
    answer = cluster.deploy("web", **declared("2"))
    ended = cluster.ended(answer)
    time.sleep(8)
    info["takeover_on_1.2.11"] = takeover(cluster, load.visits(), answer, ended, "1", "2")
    note("2", "a deploy without steps on 1.2.11", info["takeover_on_1.2.11"])


def declared(version):
    return {"image": version, "host": "web.test", "scale": PODS,
            "env": {"COLOR": COLOR[version], f"ONLY_{version}": "yes"}}


def one_moved(cluster, load, moved, others):
    """(2), with `moved` on 1.2.12 and `others` on 1.2.11."""
    time.sleep(2)
    info["one_moved"] = {"versions": versions(cluster)[0], "leader": cluster.leader(),
                         "ingress": {m: processes(cluster, m) for m in ("m1", "m2")}}
    say(f"one machine moved: {json.dumps(info['one_moved'])}")
    web = {"resources": [{"kind": "app", "spec": spec(cluster, "3", steps=True)}]}
    # What is refused, and the reason that is true: nothing can be in progress that `promote` could go on with.
    update_, nothing = "needs nca 1.2.12 on every machine", "no rollout with steps in progress"
    ways = (("a deploy with steps", "/v3/deploy", web, "nca deploy -f /tmp/steps.json", (update_,)),
            ("promote", "/v3/apps/web:promote", {}, "nca app promote web", (update_, nothing)),
            ("redeploy", "/v3/apps/web:redeploy", {}, "nca app redeploy web", (update_,)))
    before = everything(cluster, "web")
    said = info["refused"] = []
    if cluster.on(moved, "sh", "-c", "cat >/tmp/steps.json", input=json.dumps(web)).returncode:
        raise RuntimeError("no file on the machine")
    for what, path, body, command, reasons in ways:
        answer = cluster.call("POST", path, body, endpoint=cluster.ip(moved))
        error = (answer["json"] or {}).get("error") or {}
        cli = cluster.on(moved, *command.split())
        said.append({"what": what, "at": f"{moved}, 1.2.12", "status": answer["status"], "code": error.get("code"),
                     "message": error.get("message"), "command": command, "exit": cli.returncode,
                     "said": (cli.stderr + cli.stdout).strip()[:400]})
        expect("2", f"{what} at {moved}", [answer["status"], error.get("code"), error.get("message")],
               f"409 conflict: {' or '.join(reasons)}", answer["status"] == 409 and error.get("code") == "conflict"
               and any(reason in (error.get("message") or "") for reason in reasons))
        expect("2", f"`{command}`", [cli.returncode, said[-1]["said"]], "the same reason",
               cli.returncode != 0 and (error.get("message") or "-") in said[-1]["said"])
        for m in others:  # 1.2.11 has no such command. What it says was published long ago
            answer = cluster.call("POST", path, body, endpoint=cluster.ip(m))
            error = (answer["json"] or {}).get("error") or {}
            said.append({"what": what, "at": f"{m}, 1.2.11", "status": answer["status"], "code": error.get("code"),
                         "message": error.get("message")})
            note("2", f"{what} at {m}, which runs 1.2.11", [answer["status"], error.get("code"), error.get("message")])
            expect("2", f"{what} at {m} is an error", answer["status"], "400 or 404", answer["status"] in (400, 404))
    time.sleep(3)
    after = everything(cluster, "web")
    changed = [k for k in before if before[k] != after[k]]
    expect("2", "what the refused commands changed", changed, [], not changed)

    say("version 3 with one machine moved, without steps")
    at = time.time()
    answer = cluster.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec(cluster, "3")}]},
                          endpoint=cluster.ip(moved))
    if not expect("2", "a deploy without steps is taken", answer["status"], "200 to 299", answer["status"] < 300):
        raise RuntimeError(f"{answer['body'][:500]}")
    ended = cluster.ended(answer["json"])
    time.sleep(8)
    measured = info["takeover_with_one_machine_moved"] = takeover(
        cluster, load.visits(), {"at": at}, ended, "2", "3")
    expect("2", "a deploy without steps takes over as on 1.2.11", measured,
           "ready, a tenth first, everybody 4 s after the last pod was ready, none failed", measured["holds"])


def update(cluster, source, load, held, target):
    """The cluster moves by itself, and the check does what it has to do while one of its machines has moved."""
    held.open(HELD)
    say(f"{len(held.conns)} connections held")
    old = {c["id"] for a in ("web", "side") for c in cluster.containers(a)}
    started = info["update_started"] = time.time()
    watch = Watch(lambda: {**{m: " ".join(v) for m, v in versions(cluster)[0].items()}, "leader": cluster.leader()})
    voting = Watch(lambda: votes(cluster))
    answer = cluster.call("POST", "/v3/update:start", {})
    if answer["status"] != 200 or answer["json"]["state"] != "updating":
        raise RuntimeError(f"no update: {answer['status']} {answer['body'][:600]}")
    order, moves = [], info.setdefault("moves", [])
    for _ in cluster.machines:
        machine = until("the next machine asks for the release", 180, lambda: next(
            (m for m in source.asked if m not in order), None))
        if not machine:
            raise RuntimeError(f"the update stopped: {json.dumps(versions(cluster)[1])[:900]}")
        resting = held.rest(machine) if machine in ("m1", "m2") else None
        source.open.add(machine)
        opened = time.time()
        if not until(f"{machine} is on {target}", 240, lambda: with_no_leader(
                lambda: versions(cluster)[0].get(machine) == (target, "updated"))):
            raise RuntimeError(f"{machine} did not move: {json.dumps(versions(cluster)[1])[:900]}")
        order.append(machine)
        moves.append({"machine": machine, "asked_after_s": round(source.asked[machine] - started, 1),
                      "sent_after_s": round(opened - started, 1), "moved_after_s": round(time.time() - started, 1),
                      "held_connections": resting})
        say(f"{machine} moved: {moves[-1]}")
        if len(order) == 1 and not args.control:
            now = {c["id"] for a in ("web", "side") for c in cluster.containers(a)}
            note("1", "containers that the move of the first machine changed", len(old ^ now))
            one_moved(cluster, load, machine, [m for m in cluster.machines if m != machine])
    until("the end of the update", 60, lambda: with_no_leader(lambda: versions(cluster)[1]["state"] == "idle"))
    info["update_ended"] = time.time()
    if not args.control:
        time.sleep(15)  # what the votes do when all three know the new version
    watch.stop()
    voting.stop()
    (kept / "update.tsv").write_text(watch.changes(started))
    (kept / "votes.tsv").write_text(voting.changes(started))
    seen = info["votes_in_the_update"] = {
        "answers": len(voting.rows), "no_answer": voting.errors,
        **{f"{k}_least": min((r[k] for _, r in voting.rows), default=None)
           for k in ("voters_ready", "voters_current", "voters_target", "web", "side")},
        "voters_at_the_end": voting.rows[-1][1]["voters"] if voting.rows else None}
    note("1", "votes and ready pods from the start of the update until 15 s after it", seen)
    programs = cluster.each(lambda m: cluster.on(m, "sha256sum", "/usr/local/bin/nca").stdout.split()[0])
    expect("1", "the machines moved one after another", order, "three", len(order) == 3)
    expect("1", "their program is now", {m: info["programs"].get(p, p) for m, p in programs.items()}, "the new one",
           {info["programs"].get(p) for p in programs.values()} == {"new"})
    note("1", "the update took (s)", round(info["update_ended"] - started, 1))


def with_no_leader(ask):
    """An answer, or None while a machine that restarts gives none."""
    try:
        return ask()
    except (RuntimeError, OSError, KeyError, StopIteration):
        return None


def again(cluster):
    """(3): the declarations from before, once more."""
    for app, resource in (("web", spec(cluster, "3")), ("side", spec(cluster, "1", app="side", scale=2))):
        at, before = time.time(), everything(cluster, app)
        answer = cluster.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": resource}]})
        info.setdefault("again", {})[app] = answer["json"]
        said = [answer["status"], (answer["json"] or {}).get("action"), (answer["json"] or {}).get("changes")]
        time.sleep(5)
        after = everything(cluster, app)
        started = [x["alloc"] for x in cluster.pods_log.find(by="docker", e="start") if x["t"] >= at
                   and x["alloc"].split("/")[0] == app]
        expect("3", f"{app} deployed again", said, "unchanged, without a change",
               answer["status"] < 300 and said[1:] == ["unchanged", []])
        expect("3", f"the pods that it started for {app}", started, [], not started)
        changed = [k for k in before if before[k] != after[k]]
        expect("3", f"what it changed of {app}", changed, [], not changed)


def variables(cluster, container):
    """The variables that a container was started with, and its image's number."""
    found = cluster.on(container["machine"], "docker", "inspect", "-f", "{{json .Config.Env}}", container["id"]).stdout
    return dict(e.split("=", 1) for e in json.loads(found or "[]"))


def lose(cluster, how, machine=None):
    """Takes a pod of version 3 away and waits for its successor. Returns what (4) asks of it."""
    before = [c for c in cluster.containers("web") if c["image"] == "3"]
    lost = [c for c in before if machine in (None, c["machine"])]
    if not lost:
        raise RuntimeError(f"no pod of version 3 on {machine}: {before}")
    lost = lost if machine else [next((c for c in lost if c["machine"] == "m3"), lost[0])]
    if machine:
        cluster.save_logs("logs-before-the-kill")  # nobody can ask that machine afterwards
    had, at = {c["alloc"]: variables(cluster, c) for c in lost}, time.time()
    if machine:
        cluster.kill(machine)
    else:
        done("docker", "exec", f"{cluster.prefix}-{lost[0]['machine']}", "docker", "rm", "-f", lost[0]["id"])
    known = {c["id"] for c in before}
    died = [x["t"] for x in cluster.pods_log.find(by="docker", e="die") if x["container"] == lost[0]["id"]]
    gone = died[0] if died and not machine else time.time()

    def successors():
        """The new pods of version 3, once there are 4 ready ones again. The app's own line says when each one was
        ready and under which name it answers."""
        now = [c for c in cluster.containers("web") if c["generation"] == lost[0]["generation"]]
        ready = {x["container"]: x for x in cluster.pods_log.find(e="ready")}
        if len(now) == PODS and all(c["id"] in ready for c in now):
            return [{**c, "ready": ready[c["id"]]["t"], "pod": ready[c["id"]]["pod"]} for c in now if c["id"] not in known]
        return None

    back = until("4 ready pods of version 3", 150, lambda: with_no_leader(successors), 0.5) or []
    out = {"how": how, "lost": [[c["alloc"], c["machine"], c["id"][:12]] for c in lost], "at": at, "gone": gone,
           "back": [], "pods": [c["pod"] for c in back]}
    for c in back:
        has, own = variables(cluster, c), next(iter(had.values()))
        out["back"].append({"alloc": c["alloc"], "machine": c["machine"], "container": c["id"][:12], "image": c["image"],
                            "color": c["color"], "after_s": round(c["ready"] - gone, 1),
                            "other_variables": sorted(k for k in has.keys() | own.keys() if has.get(k) != own.get(k))})
    expect("4", f"{how}: {len(lost)} lost, back with its image and variables", out["back"],
           "each with image 3, three and ONLY_3", len(back) == len(lost) and all(
               c["image"] == "3" and c["color"] == "three" and variables(cluster, c).get("ONLY_3") == "yes"
               and "ONLY_4" not in variables(cluster, c) for c in back))
    return out


def steps(cluster, load, held):
    """The first rollout with steps: (4), (5) and the backup for (6)."""
    cursor = max(e["cursor"] for e in cluster.events())
    before = {m: processes(cluster, m) for m in ("m1", "m2")}
    info["ingress_before_the_steps"] = before
    for m, found in before.items():
        older = [p for p in found if p["program"] == "old"]
        expect("5", f"{m} still has an ingress process of 1.2.11 with held connections", found, f"at least {2 * ENOUGH}",
               len(older) == 1 and older[0]["connections"] >= 2 * ENOUGH and any(p["program"] == "new" for p in found))
    say("version 4 with steps")
    began = info["steps_deployed"] = time.time()
    answer = cluster.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec(cluster, "4", steps=True)}]})
    if not expect("4", "a deploy with steps is taken", answer["status"], "200 to 299", answer["status"] < 300):
        raise RuntimeError(f"{answer['body'][:500]}")
    watch = Watch(lambda: {k: (r or {}).get(k) for r in [cluster.status("web").get("rollout")]
                           for k in ("state", "share", "next")})

    def at(share):
        return until(f"{share} % in effect", 90 + WAIT, lambda: any(
            (r["share"], r["state"]) == (share, "waiting") for _, r in list(watch.rows)))

    asking, losses, backup = [], [], None
    for index, share in enumerate(STEPS):
        if not at(share):
            raise RuntimeError(f"no {share} %: {json.dumps(cluster.status('web'))[:900]}")
        say(f"{share} % in effect")
        asking.append(held.ask(f"{share}%", index, ASKING))
        if args.control:
            continue
        time.sleep(3)
        if index == 0:
            losses.append(lose(cluster, "its container is removed"))
        else:
            backup = take_backup(cluster)
            asking[-1].result(120)
            if not args.short:
                losses.append(lose(cluster, "the power of its machine goes off", "m3"))
    for one in asking:
        one.result(120)
    ended = cluster.ended(answer["json"], 240 + WAIT) or {}
    time.sleep(3)
    watch.stop()
    (kept / "rollout.tsv").write_text(watch.changes(began))
    changes = [(e["timestamp"] / 1000, e["data"].get("from"), e["data"].get("to"), e["data"].get("by"))
               for e in cluster.events(after=cursor, app="web") if e["type"] == "app.rollout"]
    info["changes_of_the_share"] = [[round(t - began, 2), *more] for t, *more in changes]
    say(f"the share: {info['changes_of_the_share']}, the deployment {ended.get('state')} {ended.get('message') or ''}")
    visits = load.visits()
    judge_held(held, changes, visits)
    if not args.control:
        judge_steps(cluster, visits, changes, ended, losses)
    return losses, backup


def effect(visits, changes):
    """When the steps began and ended: the first answer of version 4, and the commit that gave it to everybody."""
    first, last = visits.first("4"), next((t for t, _, to, _ in changes if to == 100), time.time())
    return first.begin if first else None, last


def judge_held(held, changes, visits):
    """(5): what the visitors got over the connections from before the update."""
    began, ended = effect(visits, changes)
    note("5", "the steps lasted (s)", round(ended - began, 1) if began else None)
    got = {}
    for m in ("m1", "m2"):
        for share in STEPS:
            rows = [r for r in held.rows if r["machine"] == m and r["what"] == f"{share}%"]
            answers = collections.Counter(r["version"] or f"none: {r['status']} {r['reason']}" for r in rows)
            inside = sum(began is not None and began <= r["begin"] <= ended for r in rows)
            got[f"{m} at {share}%"] = one = {
                "asked": len(rows), "during_the_steps": inside, "answers": dict(answers),
                "colors": sorted({r["color"] or "-" for r in rows}), "said_that_it_closes": sum(bool(r["closes"]) for r in rows),
                "with_a_rollout_cookie": sum(bool(r["sent"]) for r in rows), "got_a_cookie": sum(bool(r["set"]) for r in rows),
                "idle_before_s": [min((r["idle"] for r in rows), default=None), max((r["idle"] for r in rows), default=None)],
                "closed_before_they_asked": sum(r["machine"] == m and r["what"].startswith(f"{share}%,") for r in held.rows)}
            expect("5", f"{m} at {share}%", one, f"at least {ENOUGH} during the steps, all of version {BEFORE}",
                   inside >= ENOUGH and set(answers) == {BEFORE})
    info["held"] = got


def still_serves(cluster):
    """(5) with an older process on m1 that still takes visitors, as at the moment before it is replaced."""
    done("docker", "cp", "-q", work / "nca-old", f"{cluster.prefix}-m1:/root/nca-old")

    def older():
        """The program of 1.2.11 in the place of the ingress's own, and a change of process as an update makes it."""
        said = cluster.on("m1", "sh", "-ec", "cd /usr/local/libexec/nca; cp /root/nca-old .older; chmod 755 .older; "
                          "mv -f .older nca; systemctl restart nca-ingress")
        newest = processes(cluster, "m1")[-1]
        if said.returncode or newest["program"] != "old":
            raise RuntimeError(f"no older process: {said.stderr[-300:]} {newest}")
        return newest["process"]

    # The daemon looks once a minute whether the process is of its version. Right after a look there is the most time.
    older()
    if not until("the daemon puts its own ingress back", 120, lambda: processes(cluster, "m1")[-1]["program"] == "new", 0.3):
        raise RuntimeError("the older process stayed")
    unit = older()
    load = cluster.visitors("web.test", name="older", get=100, http="both", visitors=VISITORS)
    time.sleep(1)
    answer = cluster.call("POST", "/v3/deploy", {"resources": [
        {"kind": "app", "spec": spec(cluster, "5", steps=True, wait=15, keep=10)}]})
    if answer["status"] >= 300:
        raise RuntimeError(f"{answer['body'][:500]}")
    ended = cluster.ended(answer["json"], 150) or {}
    visits = load.stop()
    journal = cluster.on("m1", "journalctl", "-u", unit, "--no-pager", "-o", "short-unix").stdout.splitlines()
    told = next((float(line.split()[0]) for line in journal if "finishing: a newer process serves" in line), time.time())
    everybody = next((e["timestamp"] / 1000 for e in reversed(cluster.events(app="web")) if e["type"] == "app.rollout"
                      and e["data"].get("to") == 100), time.time())
    first = visits.where(ingress="m2").first("5")
    began, until_ = first.begin if first else time.time(), min(told, everybody)
    part = visits.between(began, until_)
    got = {m: dict(part.where(ingress=m).versions()) for m in ("m1", "m2")}
    info["still_serves"] = {"process": unit, "seconds": round(until_ - began, 1), "answers": got, "ended": ended.get("state"),
                            "failed": len(visits.failed()), "by_second_at_m1": [
        dict(part.where(ingress="m1").between(began + n, began + n + 1).versions()) for n in range(int(until_ - began))]}
    say(f"an older process still served for {until_ - began:.1f} s of the steps: {info['still_serves']}")
    note("5", "the new process on m2 meanwhile gave its visitors", got["m2"])
    expect("5", "the older process that still takes visitors gave them", got["m1"], "at least 200 answers, all of version 4",
           set(got["m1"]) == {"4"} and got["m1"]["4"] >= 200)


def judge_steps(cluster, visits, changes, ended, losses):
    """(4): the steps as the visitors saw them."""
    path = [(a, b, by) for _, a, b, by in changes]
    after = [*STEPS[1:], 100]
    expect("4", "the changes of the share", path, "each step in its turn, by time",
           [(a, b) for a, b, _ in path if a] == list(zip(STEPS, after)) and all(by == "time" for a, _, by in path if a))
    expect("4", "the deployment", ended.get("state"), "ready", ended.get("state") == "ready")
    first = visits.first("4")
    times = [first.begin if first else None, *(t for t, a, _, _ in changes if a)]
    killed = losses[1]["at"] if len(losses) > 1 else float("inf")
    for share, start, end in zip(STEPS, times, times[1:]):
        step = visits.between(start + 1, min(end, killed))
        part, sigma = step.share("4"), math.sqrt(share * (100 - share) / 1e4 / max(1, len(step.visitors())))
        low, high = share / 100 - 4 * sigma, share / 100 + 4 * sigma
        expect("4", f"{share}% for {end - start:.1f} s: the part of the {len(step.visitors())} visitors with version 4",
               round(part, 4), [round(low, 3), round(high, 3), f"at least {WAIT} s"],
               low <= part <= high and end - start >= WAIT - 1)
    last = visits.last("3")
    note("4", "the last answer of version 3 after everybody got version 4 (s)", round(last.end - times[-1], 2))
    for loss in losses:
        answers = collections.Counter((v.version, v.color) for v in visits if v.pod in loss["pods"])
        expect("4", f"what the visitors got from the pods that came back ({loss['how']})",
               [[*k, n] for k, n in answers.items()], "only version 3 and three", set(answers) == {("3", "three")})


def take_backup(cluster):
    """In the second step, on m1."""
    status = cluster.status("web")["rollout"]
    for command in ("nca --json cluster backup --out /root/cluster.db",
                    "nca --json cluster restore-authority --out /root/authority.json"):
        said = cluster.on("m1", *command.split(), timeout=90)
        if said.returncode:
            raise RuntimeError(f"{command}: {said.stderr[-300:]}")
    digest = json.loads(said.stdout)["sha256"]
    for name in ("cluster.db", "authority.json"):
        done("docker", "cp", "-q", f"{cluster.prefix}-m1:/root/{name}", work / name)
    say(f"a backup at {status['share']}%, {status['state']}")
    return {"share": status["share"], "state": status["state"], "sha256": digest,
            "token": (status.get("preview") or "").rpartition("nca-preview=")[2]}


def another_machine(cluster):
    """m9, which has Docker and no nca. It is there from the beginning, so that a laptop that has no room for it says
    so before anything is measured."""
    name = f"{cluster.prefix}-m9"
    done("docker", "run", "-d", "--name", name, "--hostname", "m9", "--privileged", "--cgroupns=private", "--cpus", "4",
         "--memory", "4g", "--network", f"{cluster.prefix}-net", "--ip", f"{cluster.subnet}.19", "--tmpfs", "/run",
         "--tmpfs", "/run/lock", "--tmpfs", "/tmp", "-v", f"{name}-docker:/var/lib/docker",
         "-v", "/lib/modules:/lib/modules:ro", "nca-check-machine:1")
    if not until("Docker on m9", 90, lambda: cluster.on("m9", "docker", "version").returncode == 0, 0.5):
        say(cluster.on("m9", "journalctl", "-b", "-n", "30", "--no-pager").stdout)
        raise RuntimeError("the machine for the restore has no Docker")


def restore(cluster, backup):
    """(6): the backup on a machine that never was in the cluster. The old machines are off its network."""
    expect("6", "the backup was made during a step", [backup["share"], backup["state"]], "a step in effect",
           backup["share"] in STEPS)
    cluster.save_logs()
    for m in cluster.machines:
        done("docker", "network", "disconnect", "-f", f"{cluster.prefix}-net", f"{cluster.prefix}-{m}")
    name, address = f"{cluster.prefix}-m9", f"{cluster.subnet}.19"
    done("docker", "cp", "-q", args.new, f"{name}:/usr/local/bin/nca")
    for file in ("cluster.db", "authority.json"):
        done("docker", "cp", "-q", work / file, f"{name}:/root/{file}")
    began = time.time()
    said = cluster.on("m9", "nca", "--json", "setup", "--restore", "/root/cluster.db", "--restore-authority",
                      "/root/authority.json", "--restore-authority-sha256", backup["sha256"], "--advertise",
                      f"{address}:7400", timeout=300)
    if not expect("6", "nca setup --restore", said.returncode, 0, said.returncode == 0):
        raise RuntimeError(f"no restore: {said.stderr[-400:]}")  # its output has the new API key, its errors do not
    load = cluster.visitors("web.test", name="restored", to=f"m9={address}", get=100, http="both", visitors=VISITORS,
                            timeout=5)

    def status():
        found = cluster.on("m9", "nca", "--json", "app", "status", "web")
        return json.loads(found.stdout) if found.returncode == 0 else {}

    whole = until("4 ready pods on m9", 240, lambda: status().get("ready_pods") == PODS and time.time(), 1)
    time.sleep(20)
    trial = cluster.visitors("web.test", name="restored-preview", to=f"m9={address}", get=20, visitors=20, seconds=5,
                             cookie=f"nca-preview={backup['token']}", timeout=5)
    trial.process.wait(60)
    preview, now = trial.stop(), status()
    visits = load.stop()
    after = visits.between(whole or began)
    found = cluster.on("m9", "sh", "-c", "docker inspect $(docker ps -q --filter label=nca.alloc) "
                       "-f '{{index .Config.Labels \"nca.alloc\"}} {{json .Config.Env}}'").stdout.splitlines()
    pods = {line.partition(" ")[0]: dict(e.split("=", 1) for e in json.loads(line.partition(" ")[2])) for line in found}
    web = {alloc: env.get("COLOR") for alloc, env in pods.items() if alloc.startswith("web/")}
    info["restored"] = {"state": now.get("state"), "message": now.get("message"), "rollout": now.get("rollout"),
                        "ready_after_s": round(whole - began, 1) if whole else None, "pods": web, "sum": load.sum}
    note("6", "the app's status after the restore", [now.get("state"), now.get("message")])
    expect("6", "its containers", web, "4, all three", len(web) == PODS and set(web.values()) == {"three"})
    got = collections.Counter((v.version, v.color) for v in visits.answered())
    expect("6", f"the answers that {len(visits.visitors())} visitors got since the restore", [[*k, n] for k, n in got.items()],
           "one version, the one before", set(got) == {("3", "three")} and len(visits.visitors()) == VISITORS)
    expect("6", f"failed of {len(after)} requests once 4 pods were ready", len(after.failed()), 0,
           not after.failed() and len(after) >= 1500)
    note("6", "over the preview link of the rollout in the backup", dict(preview.versions()))
    (kept / "restored-by-second.tsv").write_text(visits.table(began, 1) + "\n")
    for unit in ("nca", "nca-ingress*"):
        journal = cluster.on("m9", "journalctl", "-u", unit, "--no-pager", "-o", "short-iso-precise").stdout
        (args.out / "logs" / f"m9-{unit.strip('*')}.log").write_text(journal)


def requests(visits, held, load, losses):
    """(1): every request of the visitors and of the held connections."""
    update_, moments = (info["update_started"], info["update_ended"]), [loss["gone"] for loss in losses]
    power = losses[1]["at"] if len(losses) > 1 else float("inf")
    bad = visits.failed()
    during = visits.between(*update_)
    expect("1", f"failed of {len(during)} requests during the update", len(during.failed()), 0, not during.failed()
           and len(during) >= 0.95 * 100 * (update_[1] - update_[0]))
    rest = [v for v in bad if v.begin < power]
    flying = [v for v in rest if any(v.begin <= t <= v.end for t in moments)]
    expect("1", f"failed of {len(visits.between(0, power))} requests from before the update until a machine is killed",
           len(rest) - len(flying), 0, len(rest) == len(flying))
    note("1", "of them in flight at a container that the check removed", len(flying))
    note("1", f"failed of {len(visits.between(power))} requests after the check killed a machine",
         [[round(v.begin - power, 2), v.method, v.http, v.status, v.reason] for v in bad if v.begin >= power][:20])
    expect("1", "requests that were sent and recorded", [load.sum["requests"], len(visits)], "the same",
           load.sum["requests"] == len(visits))
    quiet = [r for r in held.rows if r["what"] in ("opened", "kept")]
    expect("1", f"failed of {len(quiet)} requests over held connections before and during the update",
           sum(r["status"] != 200 for r in quiet), 0, all(r["status"] == 200 for r in quiet))
    note("1", "the slowest answer during the update (s)", round(max((v.end - v.begin for v in during), default=0), 2))


def record(cluster, source):
    load = held = visits = None
    losses, backup = [], None
    try:
        if not args.control and not args.no_restore:
            another_machine(cluster)
        url = source.serve(cluster, args.new, version, "1.2.11")
        load, held = begin_on_the_old(cluster, url)
        if not args.control:
            before_the_update(cluster, load)
        update(cluster, source, load, held, version)
        if not args.control:
            again(cluster)
        losses, backup = steps(cluster, load, held)
        load.stop()  # the record's visitors end here
        still_serves(cluster)
    except Exception as error:  # noqa: BLE001  what was measured until then is still judged and kept
        traceback.print_exc()
        expect("-", "the check ran to its end", repr(error)[:500], "no error", False)
    if held:
        held.stop()
        held.save(kept / "held.tsv.gz")
    if load:
        visits = load.stop()
        info["load"] = load.sum
        if "update_ended" in info:
            requests(visits, held, load, losses)
        start = info.get("update_started", visits[0].begin)
        (kept / "by-second.tsv").write_text(visits.table(start, 1) + "\n")
        Visits(visits.failed()[:500]).save(kept / "failed.tsv.gz")
        (kept / "events.json").write_text("[\n" + ",\n".join(json.dumps(
            {"second": round(e["timestamp"] / 1000 - start, 2), "type": e["type"], "data": e["data"]})
            for e in cluster.events() if e["type"].split(".")[0] in ("app", "update")) + "\n]\n")
    if backup and not args.no_restore:
        try:
            restore(cluster, backup)
        except Exception as error:  # noqa: BLE001
            traceback.print_exc()
            expect("6", "the restore ran to its end", repr(error)[:500], "no error", False)
    return load


def verdict(load):
    """The exit code, and what the evidence keeps of the numbers."""
    failed = [r for r in results if not r["ok"]]
    held = load and load.sum
    slow = not held or abs(held["rate"] / 100 - 1) > 0.02 or held["late_p99"] > 0.1
    if args.control:
        # It fails (5) by a version that these visitors must not get, and nothing else.
        right = bool(failed) and all(r["criterion"] == "5" and "5" in r["value"] for r in failed)
    else:
        right = not failed
    text = {"control": args.control, "tried_only": args.short or args.busy, "steps": STEPS, "wait_s": WAIT, "keep_s": KEEP,
            "load_too_slow": slow, "loadavg": [round(x, 1) for x in os.getloadavg()],
            "failed": [f"({r['criterion']}) {r['what']}" for r in failed], "results": results, **info}
    (kept / "result.json").write_text(json.dumps(text, indent=1) + "\n")
    say(f"load: {held}")
    say(f"failed: {text['failed'] or 'nothing'}")
    say(f"evidence in {kept}")
    return 3 if slow else 0 if right else 1


def main():
    global work
    with contextlib.nullcontext() if args.short or args.busy else timed(), tempfile.TemporaryDirectory(prefix="nca-v010-") as folder:
        work, load = Path(folder), None
        source = Source(work)
        old = source.trusted_by(args.old)
        digest = {name: hashlib.sha256(path.read_bytes()).hexdigest()
                  for name, path in (("release", args.old), ("old", old), ("new", args.new))}
        info["programs"] = {digest["old"]: "old", digest["new"]: "new"}
        try:
            with Cluster("v010control" if args.control else "v010", old, args.out) as cluster:
                kept.mkdir()
                (kept / "version.txt").write_text(
                    f"{done(args.old, '--version').strip()} sha256 {digest['release']}\n"
                    f"the same with this run's release key sha256 {digest['old']}\n"
                    f"{done(args.new, '--version').strip()} sha256 {digest['new']}\n")
                load = record(cluster, source)
        finally:
            source.close()
        return verdict(load)


version = done(args.new, "--version").split()[-1]
BEFORE = "1" if args.control else "3"  # the version before, during the steps
kept, work = args.out / "evidence", None
if __name__ == "__main__":
    sys.exit(main())
