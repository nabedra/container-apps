"""Replacements in an independent cluster with a local metadata service."""
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fixture import Worker, bootstrap, cli, join, log, mx, rows, run, sql, status, subnet, wait

zones = {1: "A", 2: "B", 3: "C", 4: "C", 5: "A", 6: "C", 7: "C", 8: "C"}


class Metadata(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body):
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_PUT(self):
        self.reply("local" if self.path == "/latest/api/token" else "")

    def do_GET(self):
        n = int(self.client_address[0].split(".")[-1])-10
        self.reply({"/latest/meta-data/placement/availability-zone": zones.get(n, ""),
                    "/latest/meta-data/instance-id": f"i-local{n}",
                    "/latest/meta-data/instance-type": "local"}.get(self.path, ""))


def configure():
    server = ThreadingHTTPServer((subnet+".1", 0), Metadata)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = json.dumps({"metadata_url": "http://%s:%d" % server.server_address})
    for n in zones:
        mx(n, "sh", "-ec", "umask 077; mkdir -p /etc/nca; cat >/etc/nca/config.json", data=config)
    return server


def seed(blockers):
    # No real update or old daemon needed. Set identical fixture inputs while
    # every state replica is stopped, then let each rebuild its cached rows.
    _, updating, lost, incompatible, _ = blockers
    point = int(sql(1, "SELECT log_idx FROM applied"))
    for n in (2, 3, 4):
        wait("caught-up replica", lambda: int(sql(n, "SELECT log_idx FROM applied")) >= point)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda n: mx(n, "systemctl", "stop", "nca"), [1, 2, 3, 4]))
    for n in (1, 2, 3, 4):
        mx(n, "sqlite3", "/var/lib/nca/state.db", f"""
            BEGIN;
            INSERT INTO update_machine(machine,state,attempt,since)
                VALUES ('{updating.mid}','updating',1,1);
            UPDATE machine SET reachable=0 WHERE id='{lost.mid}';
            UPDATE machine SET info=json_set(info,'$.daemon_version','1.2.11')
                WHERE id='{incompatible.mid}';
            COMMIT;
        """)
    for n in (1, 2):
        mx(n, "systemctl", "start", "nca")
    wait("quorum", lambda: status()["quorum_available"])
    for n in (3, 4):
        mx(n, "systemctl", "start", "nca")
    wait("three ready again", lambda: status()["voters_ready"] == 3)
    for w in blockers:
        for c in w.conns.values():
            c.close()
        w.conns.clear()


def at_leader():
    leader = status()["leader_id"]
    return next(n for n, m in rows().items() if m["id"] == leader)


def describe(m):
    return [m["id"], m["zone"], m["constraint"], m["state"], m["daemon_version"],
            m["role"], m["raft_role"], m["resources"]["available"]]


def main():
    server = configure()
    bootstrap()
    # m7 and m8 have equal spare capacity. m6 has an earlier ID but less
    # spare. m5 has even more spare in a zone already covered by m1.
    for n, reserve in ((5, "0.25"), (6, "1"), (7, "0.5"), (8, "0.5")):
        join(n, "auto", reserve)
    join(4, "controller")
    wait("ready standby", lambda: rows()[4]["raft_role"] == "learner")
    blockers = [Worker(i, "auto", i == 44) for i in range(40, 45)]
    cli(1, "machine", "drain", blockers[0].mid)
    seed(blockers)
    stop = threading.Event()
    last = {}

    def heartbeat():
        while not stop.is_set():
            for w in blockers:
                if w.n == 42:
                    continue
                try:
                    w.report(leader)
                    last[w.n] = time.monotonic()
                except (RuntimeError, OSError, http.client.HTTPException):
                    continue
            stop.wait(0.5)

    leader = at_leader()
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        def controls():
            r = rows()
            updated = sql(leader, "SELECT machine FROM update_machine WHERE state='updating'")
            return (updated == blockers[1].mid and r[40]["state"] == "draining"
                    and r[42]["state"] == "unreachable" and r[43]["daemon_version"] == "1.2.11"
                    and r[44]["resources"]["available"]["disk"] <= 0
                    and all(r[i]["state"] == "active" for i in (41, 43, 44))
                    and all(time.monotonic()-last.get(i, 0) < 3 for i in (40, 41, 43, 44))
                    and all(r[i]["constraint"] == "auto" and r[i]["role"] == "worker"
                            for i in range(40, 45)))

        try:
            wait("fixture controls", controls, 45)
        except RuntimeError:
            log("fixture", machines={n: describe(m) for n, m in rows().items()},
                heard=list(last), updating=sql(leader, "SELECT machine FROM update_machine WHERE state='updating'"))
            raise
        wait("all competitors active", lambda: all(m["state"] == "active" for i, m in rows().items() if i < 10))
        r = rows()
        log("pool", machines={n: describe(m) for n, m in r.items()}, updating=41)
        assert all(r[n]["zone"] == z for n, z in zones.items())
        spare = {n: r[n]["resources"]["available"] for n in range(4, 9)}
        assert spare[4] == spare[7] == spare[8]
        assert spare[5]["cpu"] > spare[7]["cpu"] > spare[6]["cpu"]
        assert r[6]["id"] < r[7]["id"] < r[8]["id"] < r[4]["id"]
        assert all(r[n]["resources"]["available"]["cpu"] > spare[5]["cpu"] for n in range(40, 45))
        point = int(sql(leader, "SELECT log_idx FROM applied"))
        copied = wait("learner copy", lambda: i if (i := int(sql(4, "SELECT log_idx FROM applied"))) >= point else 0)
        log("ready", leader=leader, through=point, copied=copied, learner=r[4]["raft_role"])
        assert r[4]["raft_role"] == "learner" and leader in (1, 2)

        for old, new in ((3, 4), (4, 7), (7, 8), (8, 6), (6, 5)):
            assert controls()
            cli(1, "machine", "drain", r[old]["id"])
            expected = sorted(r[n]["id"] for n in (1, 2, new))

            def ready():
                view = status()
                if view["voters_ready"] == 3 and sorted(view["voter_ids"]) == expected:
                    return view

            try:
                view = wait(f"m{old} replaced by m{new}", ready, 120)
            except RuntimeError:
                log("unexpected", expected=expected, observed=status()["voter_ids"],
                    machines={n: describe(m) for n, m in rows().items()})
                raise
            excluded = controls()
            log("replace", drained=old, promoted=new, voters=view["voter_ids"],
                zones=view["voter_zones"], warning=view["voter_blocker"], controls=excluded)
            assert excluded
            assert view["voter_zones"] == (2 if new == 5 else 3)
            assert view["voter_blocker"] == ("reduced zone protection" if new == 5 else None)
    finally:
        stop.set()
        thread.join()
        server.shutdown()


run(main)
