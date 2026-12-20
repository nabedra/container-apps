#!/usr/bin/env python3
"""Observers of COR-040: raw polls of ``GET /v3/apps/{id}/pods`` (and ``/v3/machines/{id}/pods`` for job runs)
through one controller each, the pod lists of the machines (for the pods of job runs), and ``nca --json app pods``
through the CLI of one machine.

Standard library only; runs on the WSL host against a cluster made by ``~/nca123/bin/live``. The admin key is read by
``live.py`` and goes only into the Authorization header. A reading is the list of pods one poll returned. The log keeps
every reading as a run: consecutive polls that returned the same pods are one line with the time of the first and of the
last poll and their count, so the log holds every state each observer saw and every poll is counted.

Log line (JSON): {"o": observer, "a": subject, "t0": s, "t1": s, "n": polls, "p": [[pod id, slot|job id, state, ready 0/1,
machine id, message or ""], ...]} with times in seconds on the monotonic clock of the run (``T0``); ``subject`` is an app
id, or ``machines`` for the pods of job runs read through the machines (the slot field is then the job id).
"""
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

T0 = time.monotonic()
PERIOD = 0.2  # seconds between two raw polls of one subject
CLI_PERIOD = 2.0  # seconds between two `nca app pods` of one app


def now():
    return time.monotonic() - T0


class RawClient:
    """A keep-alive HTTPS client with the cluster CA as only trust anchor."""

    def __init__(self, machine):
        self.host = live.ip_of(machine)
        self.ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()
        self.conn = None

    def get(self, path):
        for attempt in (0, 1):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=self.ctx, timeout=8)
                self.conn.request("GET", path, headers={
                    "Authorization": f"Bearer {self.key}", "Accept": "application/json", "X-NCA-API-Version": "3"})
                r = self.conn.getresponse()
                body = r.read()
                if r.status != 200:
                    return r.status, body.decode("utf-8", "replace")[:300]
                return 200, json.loads(body)
            except (OSError, http.client.HTTPException, ValueError):
                self.close()
                if attempt:
                    raise
        raise RuntimeError("unreachable")

    def pages(self, path):
        items, token = [], None
        while True:
            q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={token}" if token else "")
            status, data = self.get(q)
            if status != 200:
                return status, data
            items.extend(data.get("items", []))
            token = data.get("next_page_token")
            if not token:
                return 200, items

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None


def reading(items, owner):
    """The comparable form of one poll: sorted pod rows."""
    rows = []
    for p in items:
        who = p.get("slot") if owner == "app" else p.get("job_id")
        rows.append([p.get("id"), who, p.get("state"), 1 if p.get("ready") else 0, p.get("machine_id") or "",
                     (p.get("message") or "") if p.get("state") in ("pending", "failed", "unknown") else ""])
    rows.sort(key=lambda r: (str(r[1]), r[0]))
    return rows


class RunLog:
    """Run-length log of one observer and subject; one writer thread."""

    def __init__(self, observer, subject, sink):
        self.observer, self.subject, self.sink = observer, subject, sink
        self.cur = None  # [t0, t1, n, rows]
        self.lines = []  # kept in memory too, for the judge
        self.polls = 0
        self.errors = []  # (t, text)
        self.absent = 0  # polls that answered 404 (the app is not declared yet, or no longer)
        self.gaps = []  # seconds between two polls
        self._last = None

    def add(self, t, rows):
        self.polls += 1
        if self._last is not None:
            self.gaps.append(t - self._last)
        self._last = t
        if self.cur is not None and self.cur[3] == rows:
            self.cur[1] = t
            self.cur[2] += 1
            return
        self.flush()
        self.cur = [t, t, 1, rows]

    def error(self, t, text):
        self.errors.append((round(t, 3), text[:200]))

    def flush(self):
        if self.cur is None:
            return
        rec = {"o": self.observer, "a": self.subject, "t0": round(self.cur[0], 3), "t1": round(self.cur[1], 3),
               "n": self.cur[2], "p": self.cur[3]}
        self.lines.append(rec)
        self.sink(rec)
        self.cur = None


class Sink:
    """Writes log lines to one gzip file (thread safe)."""

    def __init__(self, path):
        import gzip
        self.f = gzip.open(path, "wt", compresslevel=6)
        self.lock = threading.Lock()

    def __call__(self, rec):
        with self.lock:
            self.f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def close(self):
        with self.lock:
            self.f.close()


class AppPoller(threading.Thread):
    """Polls ``GET /v3/apps/{id}/pods`` of one app through one controller every PERIOD."""

    def __init__(self, observer, machine, app_id, sink):
        super().__init__(daemon=True)
        self.client = RawClient(machine)
        self.app_id = app_id
        self.log = RunLog(observer, app_id, sink)
        self.stop_flag = threading.Event()
        self.last_rows = None  # latest reading, for the round's logic

    def run(self):
        nxt = time.monotonic()
        while not self.stop_flag.is_set():
            t_send = now()
            try:
                status, data = self.client.pages(f"/v3/apps/{self.app_id}/pods")
            except Exception as e:  # noqa: BLE001
                self.log.error(now(), f"{type(e).__name__}: {e}")
                time.sleep(0.2)
                continue
            t = (t_send + now()) / 2
            if status == 200:
                rows = reading(data, "app")
                self.last_rows = rows
                self.log.add(t, rows)
            elif status == 404:
                self.last_rows = None
                self.log.absent += 1
            else:
                self.log.error(t, f"HTTP {status} {data}")
            nxt += PERIOD
            wait = nxt - time.monotonic()
            if wait > 0:
                self.stop_flag.wait(wait)
            else:
                nxt = time.monotonic()
        self.log.flush()
        self.client.close()


class MachinePoller(threading.Thread):
    """Polls the pod lists of all given machines through one controller every PERIOD and keeps the pods of job runs
    (``job_id`` set), of every job at once. One reading is the answers of the machines in turn (a few tens of ms)."""

    def __init__(self, observer, machine, machines, sink):
        super().__init__(daemon=True)
        self.client = RawClient(machine)
        self.machines = machines
        self.log = RunLog(observer, "machines", sink)
        self.stop_flag = threading.Event()

    def run(self):
        nxt = time.monotonic()
        mids = [f"{int(m[1:]):016d}" for m in self.machines]
        while not self.stop_flag.is_set():
            t_send = now()
            items = []
            try:
                for mid in mids:
                    status, data = self.client.pages(f"/v3/machines/{mid}/pods")
                    if status != 200:
                        raise RuntimeError(f"HTTP {status} {data}")
                    items.extend(p for p in data if p.get("job_id"))
            except Exception as e:  # noqa: BLE001
                self.log.error(now(), f"{type(e).__name__}: {e}")
                time.sleep(0.2)
                continue
            self.log.add((t_send + now()) / 2, reading(items, "job"))
            nxt += PERIOD
            wait = nxt - time.monotonic()
            if wait > 0:
                self.stop_flag.wait(wait)
            else:
                nxt = time.monotonic()
        self.log.flush()
        self.client.close()


class CliPoller(threading.Thread):
    """Runs ``nca --json app pods ID`` in the container of one machine every CLI_PERIOD."""

    def __init__(self, machine, app_id, sink):
        super().__init__(daemon=True)
        self.machine, self.app_id = machine, app_id
        self.log = RunLog("cli", app_id, sink)
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            t0 = now()
            r = subprocess.run(["docker", "exec", live.container(self.machine), "nca", "--json", "app", "pods", self.app_id],
                               capture_output=True, text=True, timeout=60)
            t = (t0 + now()) / 2
            try:
                if r.returncode:
                    raise ValueError(f"exit {r.returncode}: {r.stderr.strip()[:160]}")
                data = json.loads(r.stdout)
                items = data["items"] if isinstance(data, dict) else data
                self.log.add(t, reading(items, "app"))
            except (ValueError, KeyError, TypeError) as e:
                self.log.error(t, f"{type(e).__name__}: {e}")
            self.stop_flag.wait(max(0.0, CLI_PERIOD - (now() - t0)))
        self.log.flush()


class Observers:
    """Leader and follower raw observers plus the CLI observer for each watched app, and the leader and follower
    machine-list observers for the pods of job runs."""

    def __init__(self, out_dir, leader, follower, cli_machine, machines):
        self.leader, self.follower, self.cli_machine, self.machines = leader, follower, cli_machine, machines
        self.sink = Sink(os.path.join(out_dir, "polls.jsonl.gz"))
        self.pollers = {}  # subject -> list of threads
        self.stats = {}  # "observer/subject" -> poll count, errors and gaps of the finished pollers

    def watch_app(self, app_id):
        ps = [AppPoller("leader", self.leader, app_id, self.sink), AppPoller("follower", self.follower, app_id, self.sink),
              CliPoller(self.cli_machine, app_id, self.sink)]
        self.pollers[app_id] = ps
        for p in ps:
            p.start()
        return ps

    def watch_machines(self):
        ps = [MachinePoller("leader", self.leader, self.machines, self.sink),
              MachinePoller("follower", self.follower, self.machines, self.sink)]
        self.pollers["machines"] = ps
        for p in ps:
            p.start()
        return ps

    def stop(self, subject):
        ps = self.pollers.pop(subject, [])
        for p in ps:
            p.stop_flag.set()
        for p in ps:
            p.join(timeout=30)
        for p in ps:
            g = sorted(p.log.gaps)
            self.stats[f"{p.log.observer}/{subject}"] = {
                "polls": p.log.polls, "absent_404": p.log.absent, "errors": len(p.log.errors), "error_samples": p.log.errors[:5],
                "gap_max": round(g[-1], 3) if g else None, "gap_p50": round(g[len(g) // 2], 3) if g else None,
                "gap_p99": round(g[int(len(g) * 0.99)], 3) if g else None, "gaps_over_0.5": sum(1 for x in g if x > 0.5)}
        return {p.log.observer: p.log for p in ps}

    def close(self):
        for s in list(self.pollers):
            self.stop(s)
        self.sink.close()
