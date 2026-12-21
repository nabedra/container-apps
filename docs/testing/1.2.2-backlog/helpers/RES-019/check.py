#!/usr/bin/env python3
"""RES-019: cron (job) run logs bounded in size and age. The expectations are in expectations.md and were fixed before the run.

Runs on the WSL host against the cluster of ``live prepare`` + ``live enroll`` (prefix and subnet from LIVE_PREFIX and
LIVE_SUBNET_PREFIX). Standard library and the SDK of this clone only. The admin key is read in memory and never printed.

    check.py --out DIR [--part main|age] [--control] [--runs 300] [--gap 3.0]

``--part main``: sections A, L, B, S, S2 (``--control``: A, L, B only). ``--part age``: section C on a cluster whose configuration has job_log_retention 60 s (second attempt: the product binary itself).
"""

from __future__ import annotations

import argparse
import collections
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE))
import live  # noqa: E402  (copy of helpers/shared/live.py)

sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))
import nabedra_container_apps as nca  # noqa: E402

errors = nca.errors
DIR = "/var/lib/nca/job-logs"
CAP = 1 << 20
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
FILL = "x" * 54  # a line is 8 digits, a space and 54 x: 63 bytes, 64 with the newline
LINE = 64

OUT: Path
LOGF = None
FAILS: list[str] = []
COUNT = [0, 0]  # expectations, failures


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def say(text: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} [load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def E(eid: str, text: str, ok: bool, detail: str = "") -> bool:
    COUNT[0] += 1
    if not ok:
        COUNT[1] += 1
        FAILS.append(eid)
    say(f"{'TRUE ' if ok else 'FALSE'} {eid}: {text}" + (f" :: {detail}" if detail else ""))
    return ok


def mid(machine: str) -> str:
    return f"{int(machine[1:]):016d}"


def sdk(machine: str):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="120s")


class Raw:
    def __init__(self, machine: str):
        ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=120)

    def get(self, path: str):
        h = {"Authorization": "Bearer " + live.api_key(), "X-NCA-API-Version": "3", "Idempotency-Key": uuid.uuid4().hex}
        t0 = time.time()
        self.conn.request("GET", path, headers=h)
        r = self.conn.getresponse()
        body = r.read()
        return r.status, body, t0, time.time()


def mx_bytes(machine: str, *cmd: str, timeout: int = 120) -> bytes:
    r = subprocess.run(["docker", "exec", live.container(machine), *cmd], capture_output=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"{machine} {' '.join(cmd)}: exit {r.returncode} {r.stderr[:200]!r}")
    return r.stdout


def ls(machine: str) -> list[str]:
    out = live.mx(machine, "sh", "-c", f"ls -1 {DIR} 2>/dev/null; true")
    return out.split()


def containers(machine: str) -> str:
    return live.mx(machine, "docker", "ps", "-a", "--format", "{{.Names}}")


def command(lines: int) -> list[str]:
    return ["sh", "-c", f"awk 'BEGIN{{for(i=1;i<={lines};i++) printf \"%08d %s\\n\", i, \"{FILL}\"}}'"]


def job(job_id: str, machine: str, lines: int):
    return nca.Job(job_id, image=IMAGE, command=command(lines), reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s",
                   requires={"res019": machine})


def label_machines() -> None:
    for n in (1, 2, 3, 4):
        live.mx("m1", "nca", "machine", "label", mid(f"m{n}"), f"res019=m{n}")


def settle(machine: str, run_id: str, timeout: float = 150.0) -> str:
    """Waits until the machine lists a stored file of the run and no container of the run is left; returns the file name."""
    t0 = time.time()
    while True:
        names = [n for n in ls(machine) if run_id in n]
        gone = run_id not in containers(machine)
        if names and gone:
            return names[0]
        if time.time() - t0 > timeout:
            raise TimeoutError(f"{machine}: run {run_id}: file {names} container gone {gone} after {timeout} s")
        time.sleep(0.3)


def parse_file(data: bytes):
    """-> (lines, numbers, longest line length incl. newline, whole). Each line is a JSON object with a message."""
    whole = data.endswith(b"\n")
    raw = data.split(b"\n")
    if raw and raw[-1] == b"":
        raw.pop()
    objs = []
    longest = 0
    for line in raw:
        longest = max(longest, len(line) + 1)
        objs.append(json.loads(line))
    nums = [int(o["message"][:8]) for o in objs]
    good = all(o["message"] == f"{int(o['message'][:8]):08d} {FILL}" and o["stream"] == "stdout" for o in objs)
    return objs, nums, longest, whole, good


def run_one(cl, jid: str):
    r = cl.jobs.run(jid)
    return r


def api_lines(machine: str, run_id: str):
    cl = sdk(machine)
    t0 = time.time()
    logs = list(cl.jobs.runs.logs(run_id))
    return logs, t0, time.time()


def check_run_file(tag: str, machine: str, run_id: str, total: int, readers: list[str], cl) -> None:
    run = cl.jobs.runs.wait(run_id, timeout="300s")
    att = run.attempts[-1]
    E(f"{tag}.run", f"run {run_id} {run.state}, exit {att.get('exit_code')}, machine {att.get('machine_id')} (expected {mid(machine)})",
      run.state == "succeeded" and att.get("exit_code") == 0 and att.get("machine_id") == mid(machine))
    name = settle(machine, run_id)
    files = [n for n in ls(machine)]
    path = f"{DIR}/{name}"
    data = mx_bytes(machine, "cat", path)
    objs, nums, longest, whole, good = parse_file(data)
    S = len(data)
    say(f"{tag}: file {name} on {machine}: {S} bytes, {len(objs)} lines, longest line {longest} bytes, numbers {nums[0]}..{nums[-1]}; "
        f"directory holds {len(files)} file(s)")
    E(f"{tag}.size", f"file size {S} in ({CAP} - {longest}, {CAP}] = ({CAP - longest}, {CAP}]", CAP - longest < S <= CAP)
    consecutive = all(b == a + 1 for a, b in zip(nums, nums[1:]))
    E(f"{tag}.content", f"whole lines only (ends with newline: {whole}), messages intact: {good}, numbers consecutive: {consecutive}, "
      f"last {nums[-1]} == {total}, first {nums[0]} == {total - len(nums) + 1} and > 1",
      whole and good and consecutive and nums[-1] == total and nums[0] == total - len(nums) + 1 and nums[0] > 1)
    expect_msgs = [o["message"] for o in objs]
    for r in readers:
        try:
            logs, t0, t1 = api_lines(r, run_id)
            msgs = [x.message for x in logs]
            E(f"{tag}.api-{r}", f"jobs.runs.logs through {r}{' (the machine of the run)' if r == machine else ''}: {len(msgs)} lines "
              f"(file {len(expect_msgs)}), last {msgs[-1][:8] if msgs else None}; request {t0:.3f} answer {t1:.3f}",
              msgs == expect_msgs)
        except Exception as e:  # noqa: BLE001
            E(f"{tag}.api-{r}", f"jobs.runs.logs through {r}: {type(e).__name__}: {e}", False)
    # raw body size through the first reader
    r0 = readers[0]
    st, body, t0, t1 = Raw(r0).get(f"/v3/runs/{run_id}/logs")
    n = len([b for b in body.split(b"\n") if b])
    E(f"{tag}.raw-{r0}", f"raw GET /v3/runs/{{id}}/logs through {r0}: HTTP {st}, {len(body)} body bytes, {n} lines (file {len(objs)} lines, "
      f"{S} bytes); {t1 - t0:.2f} s", st == 200 and n == len(objs))
    return name


def section_a(cl) -> None:
    say(f"== A: one run of 5 MiB on m1; load {load()}")
    total = 5 * 1024 * 1024 // LINE
    cl.deploy(job("res019a", "m1", total))
    r = run_one(cl, "res019a")
    say(f"A: run {r.id} submitted ({total} lines, {total * LINE} bytes)")
    check_run_file("A", "m1", r.id, total, ["m2", "m4", "m1"], cl)


def section_l(cl) -> dict:
    say(f"== L: live cluster, manual runs writing 3 MiB; load {load()}")
    total = 3 * 1024 * 1024 // LINE
    cl.deploy(job("res019l3", "m3", total), job("res019l4", "m4", total))
    st = live.cli("m1", "cluster", "status")
    say(f"L: leader {st.get('leader_id')}, voters {st.get('voter_ids')}")
    out = {}
    for jid, machine, readers in (("res019l3", "m3", ["m1", "m2", "m4"]), ("res019l4", "m4", ["m1", "m2"])):
        r = run_one(cl, jid)
        say(f"L: run {r.id} of {jid} on {machine} submitted ({total} lines, {total * LINE} bytes)")
        check_run_file(f"L-{machine}", machine, r.id, total, readers, cl)
        out[machine] = r.id
    return out


class Sampler(threading.Thread):
    def __init__(self, machine: str, outfile: Path):
        super().__init__(daemon=True)
        self.machine = machine
        self.stop = threading.Event()
        self.first: dict[str, tuple[float, int, int]] = {}  # name -> (host time first seen, mtime_ns, size)
        self.gone: dict[str, float] = {}
        self.present: set[str] = set()
        self.hist: list[tuple[float, int]] = []
        self.violations: list[str] = []
        self.max_count = 0
        self.outfile = outfile
        self.errors = 0
        self.other_entries: set[str] = set()

    def sample(self) -> None:
        cmd = f"cd {DIR} 2>/dev/null && {{ stat -c '%n %s %.9Y' * 2>/dev/null; }}; true"
        t0 = time.time()
        out = live.mx(self.machine, "sh", "-c", cmd, timeout=30)
        now = (t0 + time.time()) / 2
        cur: dict[str, tuple[int, int]] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) != 3:
                continue
            name, size, mt = parts
            if not name.endswith(".log"):
                self.other_entries.add(name)
                continue
            sec, _, frac = mt.partition(".")
            cur[name] = (int(sec) * 10**9 + int((frac + "000000000")[:9]), int(size))
        for name, (mt, size) in cur.items():
            if name not in self.first:
                self.first[name] = (now, mt, size)
        for name in self.present - set(cur):
            self.gone[name] = now
        self.present = set(cur)
        self.max_count = max(self.max_count, len(cur))
        self.hist.append((now, len(cur)))
        absent_seen = [self.first[n][1] for n in self.first if n not in cur]
        if absent_seen and cur:
            if max(absent_seen) >= min(v[0] for v in cur.values()):
                self.violations.append(f"{now:.2f}: an absent file is not older than a present one")

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.sample()
            except Exception:  # noqa: BLE001
                self.errors += 1
            self.stop.wait(0.5)

    def finish(self) -> None:
        self.stop.set()
        self.join(30)
        with open(self.outfile, "w") as f:
            f.write("name\tfirst_seen_host_time\tmtime_ns\tsize\tgone_host_time\n")
            for name, (t, mt, size) in sorted(self.first.items(), key=lambda kv: kv[1][1]):
                f.write(f"{name}\t{t:.3f}\t{mt}\t{size}\t{self.gone.get(name, '')}\n")
        with open(str(self.outfile) + ".count", "w") as f:
            for t, n in self.hist:
                f.write(f"{t:.3f}\t{n}\n")


def section_b(cl, runs: int, gap: float, control: bool) -> list[str]:
    say(f"== B: {runs} runs of 10 KiB on m2, one every {gap} s; load {load()}")
    N = 10 * 1024 // LINE
    # a job keeps only its newest 100 finished runs in the history (RUNS_KEPT, daemon/src/state/decl_cron.rs), and a run that left the
    # history answers not_found for its logs whatever its file: the 300 runs are spread over 3 jobs (100 each), all pinned to m2
    cl.deploy(job("res019b1", "m2", N), job("res019b2", "m2", N), job("res019b3", "m2", N))
    ctrl = {m: sdk(m) for m in ("m1", "m2", "m4")}
    rot = ["m1", "m2", "m4"]
    sampler = Sampler("m2", OUT / "files-b.tsv")
    sampler.start()
    ids: list[str] = []
    submits: list[tuple[str, float, str]] = []
    t_start = time.time()
    for k in range(runs):
        wait = t_start + k * gap - time.time()
        if wait > 0:
            time.sleep(wait)
        via = rot[k % 3]
        t0 = time.time()
        r = ctrl[via].jobs.run(f"res019b{k % 3 + 1}")
        ids.append(r.id)
        submits.append((r.id, t0, via))
        if k % 25 == 0:
            say(f"B: submitted {k + 1} of {runs} (run {r.id} via {via}); files seen {len(sampler.first)}, present {len(sampler.present)}")
    with open(OUT / "submits.tsv", "w") as f:
        f.write("index\trun_id\tsubmit_time\tvia\n")
        for i, (rid, t0, via) in enumerate(submits, 1):
            f.write(f"{i}\t{rid}\t{t0:.3f}\t{via}\n")
    say(f"B: all submitted in {time.time() - t_start:.0f} s; waiting for the runs")
    states = collections.Counter()
    for rid in ids:
        try:
            rr = cl.jobs.runs.wait(rid, timeout="600s")
            states[rr.state] += 1
        except errors.NotFoundError:
            states["run record gone"] += 1
    E("B1", f"all {runs} runs succeeded: {dict(states)}", states.get("succeeded", 0) == runs)
    # the last file, then 15 s without a change
    try:
        settle("m2", ids[-1], timeout=180)
    except TimeoutError as e:
        say(f"B: {e}")
    last_change = time.time()
    prev = None
    while time.time() - last_change < 15:
        cur = tuple(sorted(sampler.present))
        if cur != prev:
            prev, last_change = cur, time.time()
        time.sleep(0.5)
    sampler.finish()
    final = sorted(n for n in ls("m2"))
    logs_final = [n for n in final if n.endswith(".log")]
    say(f"B: final directory: {len(final)} entries, {len(logs_final)} *.log; sampler: {len(sampler.hist)} samples, {sampler.errors} errors, "
        f"{len(sampler.first)} files seen, max count {sampler.max_count}")
    (OUT / "final-listing-b.txt").write_text("\n".join(final) + "\n")
    E("B2", f"never more than 256 *.log files at a sample (max {sampler.max_count}); a sample with exactly 256: "
      f"{any(n == 256 for _, n in sampler.hist)}", sampler.max_count <= 256 and any(n == 256 for _, n in sampler.hist))
    E("B3", f"after the last file and 15 s without a change: {len(logs_final)} *.log files, {len(final)} entries in all "
      f"(other entries ever seen: {sorted(sampler.other_entries)[:3]})", len(logs_final) == 256 and len(final) == 256)
    E("B4", f"oldest deleted first at every sample ({len(sampler.violations)} violations)", not sampler.violations,
      "; ".join(sampler.violations[:3]))
    by_run = {}
    for name in sampler.first:
        for i, rid in enumerate(ids):
            if rid in name:
                by_run[rid] = name
                break
    order = sorted(sampler.first, key=lambda n: sampler.first[n][1])
    drop = set(order[: max(0, runs - 256)])
    keep = set(order[max(0, runs - 256):])
    ok5 = len(sampler.first) == runs and set(logs_final) == keep and not (drop & set(logs_final))
    sub_oldest = {by_run.get(r) for r in ids[: max(0, runs - 256)]}
    same = sub_oldest == drop
    E("B5", f"files seen {len(sampler.first)} of {runs}; the {len(drop)} smallest mtimes are absent and the other {len(keep)} present: {ok5}; "
      f"the same set as runs 1..{len(drop)} in submission order: {same}", ok5)
    if not same:
        diff = sorted(i + 1 for i, r in enumerate(ids) if (by_run.get(r) in drop) != (i < len(drop)))
        say(f"B5 detail: submission indexes that differ from the first {len(drop)}: {diff}")
    # API reads
    absent_ids = [r for r in ids if by_run.get(r) in drop]
    present_ids = [r for r in ids if by_run.get(r) not in drop]
    nf = 0
    detail = []
    for i, rid in enumerate(absent_ids):
        via = ("m1", "m4")[i % 2]
        try:
            list(ctrl[via].jobs.runs.logs(rid)) if via in ctrl else list(sdk(via).jobs.runs.logs(rid))
            detail.append(f"{rid}: answered")
        except errors.NotFoundError as e:
            if getattr(e, "code", "not_found") == "not_found":
                nf += 1
            else:
                detail.append(f"{rid}: {e}")
        except Exception as e:  # noqa: BLE001
            detail.append(f"{rid}: {type(e).__name__} {e}")
    st, body, _, _ = Raw("m1").get(f"/v3/runs/{absent_ids[0]}/logs") if absent_ids else (0, b"", 0, 0)
    E("B6", f"jobs.runs.logs raised NotFoundError (not_found) for {nf} of {len(absent_ids)} runs whose file is absent; raw GET of the first: "
      f"HTTP {st} {body[:160]!r}", nf == len(absent_ids) == runs - 256 and st == 404, "; ".join(detail[:3]))
    good = 0
    bad = []
    for i, rid in enumerate(present_ids):
        via = ("m1", "m4")[i % 2]
        try:
            logs = list(sdk(via).jobs.runs.logs(rid))
            nums = [int(x.message[:8]) for x in logs]
            if nums == list(range(1, N + 1)):
                good += 1
            else:
                bad.append(f"{rid}: {len(nums)} lines {nums[:1]}..{nums[-1:]}")
        except Exception as e:  # noqa: BLE001
            bad.append(f"{rid}: {type(e).__name__} {e}")
    E("B7", f"jobs.runs.logs returned lines 1..{N} for {good} of {len(present_ids)} runs whose file is present", good == len(present_ids) == 256,
      "; ".join(bad[:3]))
    return ids


def section_s(cl, ids: list[str]) -> None:
    say(f"== S: age limit 7 days with set-back modification times (the clock is untouched); load {load()}")
    out = live.mx("m2", "sh", "-c", f"cd {DIR} && ls -1tr").split()  # oldest first
    old8, six = out[:3], out[3]
    for n in old8:
        live.mx("m2", "touch", "-d", "8 days ago", f"{DIR}/{n}")
    live.mx("m2", "touch", "-d", "6 days ago", f"{DIR}/{six}")
    before = ls("m2")
    t_set = time.time()
    say(f"S: set back 3 files to 8 days ago and 1 to 6 days ago; directory holds {len(before)}")
    # S1a (extra): with no run submitted, the housekeeping deletes the three files within 30 s + 2 s
    gone_at = None
    while time.time() - t_set < 40:
        cur = ls("m2")
        if not any(n in cur for n in old8):
            gone_at = time.time() - t_set
            break
        time.sleep(1)
    cur = ls("m2")
    E("S1a", f"extra, no run submitted: the 3 files of 8 days absent {gone_at is not None} after {gone_at if gone_at is None else round(gone_at, 1)} s "
      f"(expected within 32.0 s), the file of 6 days present {six in cur}, directory holds {len(cur)} (expected 253)",
      gone_at is not None and gone_at <= 32.0 and six in cur and len(cur) == 253)
    r = cl.jobs.run("res019b1")
    cl.jobs.runs.wait(r.id, timeout="300s")
    name = settle("m2", r.id)
    after = ls("m2")
    E("S1", f"after one more run: the 3 files of 8 days absent: {not any(n in after for n in old8)}, the file of 6 days present: {six in after}, "
      f"new file present: {name in after}, directory holds {len(after)} (expected 254)",
      not any(n in after for n in old8) and six in after and name in after and len(after) == 254)


def section_s2(cl, run_l3: str) -> None:
    say(f"== S2: logs lost with the machine; load {load()}")
    m3 = mid("m3")
    try:
        cl.machines.drain(m3, timeout="120s")
        cl.machines.remove(m3)
        removed = True
    except Exception as e:  # noqa: BLE001
        removed = False
        say(f"S2: drain/remove of m3 failed: {type(e).__name__}: {e}")
    msg = ""
    try:
        list(sdk("m1").jobs.runs.logs(run_l3))
        ok = False
    except errors.NotFoundError as e:
        msg = str(e)
        ok = "removed" in msg
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        ok = False
    E("S2", f"m3 removed: {removed}; jobs.runs.logs of the run that was on it raised NotFoundError with a message about the removal", removed and ok, msg[:200])


class AgeSampler(threading.Thread):
    """One machine's job-logs directory every ~0.5 s: per file the first and last sample that found it, and the first that found it absent."""

    def __init__(self, machine: str):
        super().__init__(daemon=True)
        self.machine = machine
        self.stop = threading.Event()
        self.mtime: dict[str, float] = {}
        self.seen_first: dict[str, float] = {}
        self.last_present: dict[str, float] = {}
        self.first_absent: dict[str, float] = {}
        self.present: set[str] = set()
        self.other: set[str] = set()
        self.times: list[float] = []
        self.errors = 0
        self.last_entries: list[str] = []

    def sample(self) -> None:
        cmd = f"cd {DIR} 2>/dev/null && {{ stat -c '%n %s %.9Y' * 2>/dev/null; }}; true"
        t0 = time.time()
        out = live.mx(self.machine, "sh", "-c", cmd, timeout=30)
        now = (t0 + time.time()) / 2
        cur = {}
        self.last_entries = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) != 3:
                continue
            self.last_entries.append(parts[0])
            if not parts[0].endswith(".log"):
                self.other.add(parts[0])
                continue
            cur[parts[0]] = float(parts[2])
        for name, mt in cur.items():
            self.mtime.setdefault(name, mt)
            self.seen_first.setdefault(name, now)
            self.last_present[name] = now
        for name in self.present - set(cur):
            self.first_absent.setdefault(name, now)
        self.present = set(cur)
        self.times.append(now)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.sample()
            except Exception:  # noqa: BLE001
                self.errors += 1
            self.stop.wait(0.5)

    def finish(self) -> None:
        self.stop.set()
        self.join(30)

    def max_step(self) -> float:
        return max((b - a for a, b in zip(self.times, self.times[1:])), default=0.0)


def section_c(cl) -> None:
    say(f"== C: age limit 60 s through /etc/nca/config.json on the product binary; load {load()}")
    N = 10 * 1024 // LINE
    cfg_ok = True
    for m in ("m1", "m2", "m3", "m4"):
        c = json.loads(live.mx(m, "cat", "/etc/nca/config.json"))
        v = c.get("job_log_retention")
        say(f"C0: {m}: job_log_retention {v}")
        cfg_ok &= v == {"secs": 60, "nanos": 0}
    states = [x["state"] for x in live.cli("m1", "machines")["items"]]
    E("C0", f"job_log_retention equals {{'secs': 60, 'nanos': 0}} on m1..m4: {cfg_ok}; machine states {states}",
      cfg_ok and len(states) == 4 and all(s == "active" for s in states))
    cl.deploy(job("res019c", "m2", N), job("res019c1", "m1", N), job("res019c3", "m3", N), job("res019c4", "m4", N))
    samplers = {m: AgeSampler(m) for m in ("m1", "m2", "m3", "m4")}
    for s_ in samplers.values():
        s_.start()
    time.sleep(2)
    plan = [(0.0, "res019c", "m2"), (0.0, "res019c1", "m1"), (0.0, "res019c3", "m3"), (0.0, "res019c4", "m4"),
            (13.0, "res019c", "m2"), (26.0, "res019c", "m2"), (39.0, "res019c", "m2"), (52.0, "res019c", "m2")]
    reader = {"m1": "m4", "m2": "m1", "m3": "m1", "m4": "m1"}
    t0 = time.time()
    say(f"C: t0 (first submission) {t0:.3f}; submissions at +0 (4 runs), +13, +26, +39, +52 s; none after")
    runs: list[dict] = []
    pending = list(plan)
    last_sub = None
    deadline = None
    while True:
        now = time.time()
        while pending and now - t0 >= pending[0][0]:
            at, jid, m = pending.pop(0)
            r = cl.jobs.run(jid)
            runs.append({"id": r.id, "machine": m, "t_sub": time.time(), "read": None, "name": None})
            last_sub = time.time()
            say(f"C: run {r.id} of {jid} on {m} submitted at +{time.time() - t0:.1f} s")
        for ru in runs:
            if ru["name"] is None:
                for n in list(samplers[ru["machine"]].seen_first):
                    if ru["id"] in n:
                        ru["name"] = n
            if ru["name"] is not None and ru["read"] is None:
                try:
                    msgs = [x.message for x in sdk(reader[ru["machine"]]).jobs.runs.logs(ru["id"])]
                    nums = [int(x[:8]) for x in msgs]
                    age = time.time() - samplers[ru["machine"]].mtime[ru["name"]]
                    ru["read"] = (len(msgs), nums == list(range(1, N + 1)), age)
                except Exception as e:  # noqa: BLE001
                    ru["read"] = (0, False, f"{type(e).__name__}: {e}")
        if not pending and len(runs) == len(plan) and all(ru["name"] and ru["name"] in samplers[ru["machine"]].first_absent for ru in runs):
            break
        if last_sub is not None and not pending and time.time() - last_sub > 200:
            say("C: stopped waiting: 200 s after the last submission some file was still present")
            break
        time.sleep(0.5)
    time.sleep(5)
    for s_ in samplers.values():
        s_.finish()
    # C1
    okruns = 0
    for ru in runs:
        try:
            rr = cl.jobs.runs.wait(ru["id"], timeout="120s")
            ru["state"] = rr.state
            ru["exit"] = rr.attempts[-1].get("exit_code")
            okruns += rr.state == "succeeded" and rr.attempts[-1].get("exit_code") == 0
        except Exception as e:  # noqa: BLE001
            ru["state"] = f"{type(e).__name__}"
    reads = [ru["read"] for ru in runs]
    E("C1", f"{okruns} of {len(runs)} runs succeeded; files seen {sum(1 for r_ in runs if r_['name'])} of {len(runs)}; jobs.runs.logs at once returned "
      f"160 lines 1..160 for {sum(1 for r_ in reads if r_ and r_[1] and r_[0] == N)} of {len(runs)} (ages at the read "
      f"{[round(r_[2], 1) if r_ and isinstance(r_[2], float) else None for r_ in reads]} s)",
      okruns == len(plan) and all(r_["name"] for r_ in runs) and all(r_ and r_[1] and r_[0] == N for r_ in reads))
    # C2, C3
    rows = []
    early, late, never = [], [], []
    for ru in runs:
        sm = samplers[ru["machine"]]
        n = ru["name"]
        if n is None or n not in sm.first_absent:
            never.append(ru["id"])
            continue
        mt = sm.mtime[n]
        a_present, a_absent = sm.last_present[n] - mt, sm.first_absent[n] - mt
        rows.append((ru["machine"], ru["id"], round(a_present, 2), round(a_absent, 2), round(sm.first_absent[n] - sm.last_present[n], 2)))
        if a_absent < 60.0:
            early.append((ru["id"], round(a_absent, 2)))
        if a_absent > 92.0:
            late.append((ru["id"], round(a_absent, 2)))
    for r_ in rows:
        say(f"C: file of run {r_[1]} on {r_[0]}: last present at age {r_[2]} s, first absent at age {r_[3]} s (step {r_[4]} s)")
    say("C: sampler: " + "; ".join(f"{m}: {len(s_.times)} samples, {s_.errors} errors, largest step {s_.max_step():.2f} s" for m, s_ in samplers.items()))
    E("C2", f"no file deleted before it is 60 s old: {len(early)} of {len(rows)} files found absent at an age below 60.0 s {early}; {len(never)} files never seen absent {never}",
      not early and not never)
    E("C3", f"every file absent at a sample no later than age 92.0 s (60 + 30 + 2.0): ages at the first absent sample {[r_[3] for r_ in rows]}; "
      f"{len(late)} later than 92.0 {late}", not late and not never and len(rows) == len(plan))
    # C4
    tail = {m: live.mx(m, "sh", "-c", f"ls -A1 {DIR} 2>/dev/null; true").split() for m in ("m1", "m2", "m3", "m4")}
    nf, other = 0, []
    for ru in runs:
        try:
            list(sdk(reader[ru["machine"]]).jobs.runs.logs(ru["id"]))
            other.append(f"{ru['id']}: answered")
        except errors.NotFoundError as e:
            nf += getattr(e, "code", "not_found") == "not_found"
        except Exception as e:  # noqa: BLE001
            other.append(f"{ru['id']}: {type(e).__name__} {e}")
    st, body, _, _ = Raw("m1").get(f"/v3/runs/{runs[0]['id']}/logs")
    E("C4", f"after the last file and 5 s: directory entries {{{', '.join(f'{m}: {len(v)}' for m, v in tail.items())}}}; not_found for {nf} of {len(runs)} runs; "
      f"raw GET of the first: HTTP {st} {body[:120]!r}; other entries ever seen: {sorted(set().union(*[s_.other for s_ in samplers.values()]))[:3]}",
      all(not v for v in tail.values()) and nf == len(runs) and st == 404, "; ".join(other[:3]))
    with open(OUT / "files-c.tsv", "w") as f:
        f.write("machine\trun\tfile\tmtime\tfirst_seen\tlast_present\tfirst_absent\tage_last_present\tage_first_absent\n")
        for ru in runs:
            sm = samplers[ru["machine"]]
            n = ru["name"]
            if n:
                f.write(f"{ru['machine']}\t{ru['id']}\t{n}\t{sm.mtime[n]:.3f}\t{sm.seen_first[n]:.3f}\t{sm.last_present[n]:.3f}\t"
                        f"{sm.first_absent.get(n, 0):.3f}\t{sm.last_present[n] - sm.mtime[n]:.2f}\t{sm.first_absent.get(n, 0) - sm.mtime[n]:.2f}\n")
    with open(OUT / "submits-c.tsv", "w") as f:
        f.write("run\tmachine\tsubmit_offset_s\n")
        for ru in runs:
            f.write(f"{ru['id']}\t{ru['machine']}\t{ru['t_sub'] - t0:.2f}\n")


def main() -> int:
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--part", default="main", choices=["main", "age"])
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--gap", type=float, default=3.0)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    OUT = Path(a.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOGF = open(OUT / "run.log", "w")
    say(f"RES-019 check start: part {a.part}, control {a.control}, runs {a.runs}, gap {a.gap}; commit {subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()}; "
        f"python {sys.version.split()[0]}; sdk {nca.__version__ if hasattr(nca, '__version__') else '?'}; subnet {live.SUBNET}")
    label_machines()
    cl = sdk("m1")
    only = set(a.only.split(",")) if a.only else None
    want = lambda s: only is None or s in only  # noqa: E731
    try:
        if a.part == "age":
            section_c(cl)
        else:
            if want("A"):
                section_a(cl)
            lruns = {}
            if want("L"):
                lruns = section_l(cl)
            ids = []
            if want("B"):
                ids = section_b(cl, a.runs, a.gap, a.control)
            if not a.control:
                if want("S") and ids:
                    section_s(cl, ids)
                if want("S2") and lruns:
                    section_s2(cl, lruns["m3"])
    except Exception as e:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR: " + "".join(traceback.format_exception(e))[-1500:])
        FAILS.append("harness")
    say(f"RES-019 check end: {COUNT[0]} expectations, {COUNT[1]} false {FAILS}; load {load()}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
