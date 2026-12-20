#!/usr/bin/env python3
"""PYEDGE-011, live part (run on the WSL host; cluster up with ~/nca123/bin/live prepare + enroll, image from image.sh).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 live_check.py --out DIR [--control --sdk DIR]

Product run: deploys the writer app ``pyedge011`` (image/w.py: 5,368,710 numbered 100-byte lines at 2 MiB/s, waits for /tmp/go), starts
``follow.py`` (tracemalloc, ``apps.logs(follow=True)``, no record kept) from this host against a controller that is not the pod's machine,
sends the go trigger when ``logs()`` has returned, samples the container's log files (inode of the current file for the rotations, sizes
of all files) and the host disk once a second, then reads the retained log with ``apps.logs()`` (``read``, and ``store``, the deliberate
allocation), and finally runs a manual job whose run log is followed. Control run (``--control --sdk DIR``): the same follow from a copy of
the SDK that reads the whole body first, on the app ``pyedge011-c``, cancelled when its traced peak passes 32 MiB or after 90 s, then the
same retained read. Expectations: expectations.md. Nothing here prints or stores the API key. Exit 0 when every expectation holds.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()  # the product SDK, used for deploying and for the job part (the follower may use a copy)
ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--control", action="store_true")
ap.add_argument("--sdk", default=None, help="the SDK copy the follower uses (control)")
ap.add_argument("--quick", action="store_true", help="debugging the harness only: a writer of 200,000 lines; judges nothing")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
MiB = 1 << 20
TOTAL = 200_000 if ARGS.quick else 5_368_710
APP = "pyedge011-q" if ARGS.quick else "pyedge011-c" if ARGS.control else "pyedge011"
IMAGE = f"{live.SUBNET}.29:5000/live/pyedge011:1"
FAILS: list[str] = []
LOCK = threading.Lock()


def say(text):
    print(text, flush=True)


def expect(cond, what, detail=""):
    if cond:
        say(f"ok   {what} {detail}".rstrip())
    else:
        FAILS.append(what)
        say(f"FAIL {what} {detail}".rstrip())
    return bool(cond)


def free_gb():
    s = os.statvfs("/mnt/c")
    return s.f_bavail * s.f_frsize / 1e9


def uptime():
    return os.popen("uptime").read().strip()


def sh(*cmd, input=None, timeout=300, check=True):
    r = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:160]} exit {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def cluster_at(machine):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def run_follower(url, mode, total, label, *extra, sdk=None, on_open=None):
    """Runs follow.py; returns (result dict or None, wall seconds)."""
    env = dict(os.environ, NCA_KEY_FILE=os.path.join(live.WORK, "api_key"))
    if sdk:
        env["NCA_SDK_SRC"] = sdk
    else:
        env.pop("NCA_SDK_SRC", None)
    proc = subprocess.Popen([sys.executable, str(HERE / "follow.py"), url, APP, mode, str(total), str(OUT), label, *extra], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    result = {}

    def pump():
        for ln in proc.stdout:
            if ln.startswith("OPENED") and on_open:
                on_open()
            elif ln.startswith("RESULT "):
                result["r"] = json.loads(ln[7:])

    th = threading.Thread(target=pump, daemon=True)
    th.start()
    return proc, th, result


def main():
    free0 = free_gb()
    say(f"== PYEDGE-011 live, {'CONTROL (whole body first)' if ARGS.control else 'product'}: prefix {live.PREFIX}, app {APP}")
    say(f"python {sys.version.split()[0]}; sdk of the follower: {ARGS.sdk or 'sdk/python/src of this clone'}; uptime: {uptime()}")
    say(f"/mnt/c free {free0:.1f} GB at the start (must stay above 40)")
    if free0 < 42:
        sys.exit("stop: the host disk has too little room")
    m1 = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    say(f"daemon binary on m1: sha256 {m1[:16]}; {live.mx('m1', 'nca', '--version').strip()}")
    c = cluster_at("m1")
    app = nca.App(APP, image=IMAGE, port=None, reserved_cpu=0.2, reserved_memory="128Mi", max_memory="512Mi", stop_timeout="1s",
                  env={"LINES": str(TOTAL)} if ARGS.quick else {})
    c.deploy(app).wait_ready(timeout="180s")
    pod = c.apps.pods(APP)[0]
    machine = "m" + str(int(pod.machine_id))
    mc = live.container(machine)
    cid = live.mx(machine, "docker", "ps", "-a", "--filter", f"label=nca.alloc={APP}/main/0", "-q").split()[0]
    cid = live.mx(machine, "docker", "inspect", cid, "--format", "{{.Id}}").strip()
    cdir = f"/var/lib/docker/containers/{cid}"
    reader = next(m for m in ("m1", "m2", "m4") if m != machine)
    url = f"https://{live.ip_of(reader)}:{live.ADMIN_PORT}"
    say(f"pod {pod.id} on {machine}, container {cid[:12]}; the reader is attached to {reader}")
    say("HostConfig.LogConfig: " + live.mx(machine, "docker", "inspect", cid, "--format", "{{json .HostConfig.LogConfig}}").strip())
    say("machine docker daemon.json: " + live.mx(machine, "cat", "/etc/docker/daemon.json").strip())

    sample_cmd = (f"cd {cdir} 2>/dev/null || {{ echo gone; exit 0; }}; ino=$(stat -c %i {cid}-json.log 2>/dev/null); set -- *-json.log*; "
                  f'a=$(du -cb "$@" 2>/dev/null | tail -n1 | cut -f1); echo "$ino $# $a"; docker exec {cid} cat /tmp/written 2>/dev/null')

    def sample():
        o = live.mx(machine, "sh", "-c", sample_cmd, check=False).split("\n")
        try:
            ino, nfiles, size = o[0].split()
            w = o[1].split() if len(o) > 1 and o[1].strip() else None
            return int(ino), int(nfiles), int(size), (int(w[0]), w[2]) if w else None
        except (ValueError, IndexError):
            return None

    state = live.mx(machine, "docker", "exec", cid, "cat", "/tmp/written").split()
    say(f"writer before the start: {state}")
    assert state[2] == "waiting", state

    # the go trigger: an exec that waits for one line on its standard input, then touches /tmp/go
    trigger = subprocess.Popen(["docker", "exec", "-i", mc, "docker", "exec", "-i", cid, "sh", "-c", "read x; touch /tmp/go"],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2.0)
    fired = {}

    def fire():
        fired["t"] = time.time()
        trigger.stdin.write(b"\n")
        trigger.stdin.flush()
        trigger.stdin.close()

    stop_file = str(OUT / "stop")
    if os.path.exists(stop_file):
        os.unlink(stop_file)
    extra = ["--deadline", "420", "--stop-file", stop_file]
    if ARGS.control:
        extra = ["--abort-peak", str(32 * MiB), "--deadline", "90", "--stop-file", stop_file]
    t_start = time.monotonic()
    proc, pump, result = run_follower(url, "follow", TOTAL, "follow", *extra, sdk=ARGS.sdk, on_open=fire)
    rows = []
    rot = 0
    prev_ino = None
    free_min = free_gb()
    size_max_1s = size_max_5s = 0
    lag_max = 0
    wrote_done = None
    tick = 0
    samples = open(OUT / "samples.tsv", "w")
    samples.write("t_s\tinode\tnfiles\tapparent_bytes\twriter_lines\twriter_state\tfollower_records\tfree_gb\tload1\n")
    prog = OUT / "progress-follow.tsv"
    stopped = None
    while proc.poll() is None:
        tick += 1
        time.sleep(max(0, t_start + tick - time.monotonic()))
        s = sample()
        t = time.monotonic() - t_start
        fn = None
        try:
            lines = prog.read_text().splitlines()
            fn = int(lines[-1].split("\t")[1]) if len(lines) > 1 else 0
        except (OSError, ValueError, IndexError):
            fn = None
        if s is None:
            continue
        ino, nfiles, size, w = s
        if prev_ino is not None and ino != prev_ino:
            rot += 1
        prev_ino = ino
        size_max_1s = max(size_max_1s, size)
        fg = free_gb()
        free_min = min(free_min, fg)
        samples.write(f"{t:.1f}\t{ino}\t{nfiles}\t{size}\t{w[0] if w else ''}\t{w[1] if w else ''}\t{fn if fn is not None else ''}\t{fg:.2f}\t{os.getloadavg()[0]:.1f}\n")
        samples.flush()
        if w and fn is not None:
            lag_max = max(lag_max, w[0] - fn)
        if tick % 5 == 0:
            size_max_5s = max(size_max_5s, size)
            say(f"t={t:6.1f}s files={nfiles} log={size / MiB:6.2f} MiB rotations={rot} writer={w[0] if w else '-'} ({w[1] if w else '-'}) "
                f"follower={fn} lag={(w[0] - fn) if (w and fn is not None) else '-'} free={fg:.1f} GB load={os.getloadavg()[0]:.1f}")
        if fg < 41 and stopped is None:
            stopped = t
            say(f"stop: host disk {fg:.1f} GB free; writer and reader stopped")
            sh("docker", "exec", mc, "docker", "exec", cid, "kill", "-USR1", "1", check=False)
            open(stop_file, "w").close()
        if w and w[1] == "done" and wrote_done is None:
            wrote_done = t
            say(f"writer done at t={t:.1f}s: {w}")
        if wrote_done is not None and t - wrote_done > 90 and stopped is None:
            stopped = t
            say("stop: 90 s after the writer ended the reader has not finished; stopping it")
            open(stop_file, "w").close()
        if ARGS.control and t > 100 and stopped is None:
            stopped = t
            open(stop_file, "w").close()
    pump.join(timeout=10)
    r = result.get("r")
    err = proc.stderr.read()[-500:]
    if r is None:
        say(f"the follower gave no result (exit {proc.returncode}): {err}")
        FAILS.append("follower gave no result")
        r = {}
    # stop the writer when it is still running (control, aborts), then read its own count and progress
    cnt = live.mx(machine, "docker", "exec", cid, "cat", "/tmp/written").split()
    if cnt[2] != "done":
        sh("docker", "exec", mc, "docker", "exec", cid, "kill", "-USR1", "1", check=False)
        time.sleep(1.0)
        cnt = live.mx(machine, "docker", "exec", cid, "cat", "/tmp/written").split()
    prog_rows = [ln.split() for ln in live.mx(machine, "docker", "exec", cid, "cat", "/tmp/progress").splitlines() if ln.strip()]
    (OUT / "writer-progress.txt").write_text("\n".join(" ".join(x) for x in prog_rows) + "\n")
    written_lines = int(cnt[0])
    t_last, n_last = float(prog_rows[-1][0]), int(prog_rows[-1][1])
    if "t" not in fired:
        FAILS.append("the follower never opened: no go trigger")
        say("the follower never opened: no go trigger was sent")
    rate = n_last * 100 / (t_last - fired["t"]) / MiB if "t" in fired else 0
    say(f"writer's own count: {cnt} ; from the trigger to its last progress row: {n_last * 100 / MiB:.1f} MiB in {t_last - fired.get('t', t_last):.1f} s = {rate:.3f} MiB/s")
    say(f"log: largest apparent size {size_max_5s / MiB:.2f} MiB on the 5 s grid, {size_max_1s / MiB:.2f} MiB over all 1 s samples (cap 50 MiB = {50 * MiB}); "
        f"rotations seen (inode of the current file changed): {rot}; /mnt/c free min {free_min:.1f} GB; follower lag max {lag_max} lines; uptime {uptime()}")
    say("follower: " + json.dumps({k: r.get(k) for k in ("t_call_returned_s", "t_first_s", "records", "first_number", "last_number", "missing_numbers",
                                                           "counts", "peak_traced_bytes", "traced_before_call", "elapsed_s", "aborted", "exc_type", "exc_message")}))
    if r.get("examples"):
        say("examples of what differed: " + json.dumps(r["examples"]))

    if not ARGS.control:
        expect(written_lines == TOTAL and int(cnt[1]) >= 512 * MiB and cnt[2] == "done", "precondition: the writer's own count is 5,368,710 lines, at least 512 MiB",
               f"({cnt})")
        expect(1.8 <= rate <= 2.2, "the writer's average is about 2 MiB/s (1.8 to 2.2)", f"({rate:.3f} MiB/s)")
        expect(r.get("t_first_s") is not None and r["t_first_s"] < 2.0, "L1: the first record arrives within 2 s of the call",
               f"(t_first {r.get('t_first_s')}, logs() returned after {r.get('t_call_returned_s')} s)")
        expect(r.get("exc_type") is None and r.get("aborted") is None, "L1: the follow raised nothing and was not stopped", f"({r.get('exc_type')} {r.get('aborted')})")
        expect(r.get("records") == TOTAL == written_lines, "L1: the count of records yielded equals the count written", f"({r.get('records')} yielded, {written_lines} written)")
        c0 = r.get("counts") or {}
        expect(r.get("first_number") == 1 and r.get("last_number") == TOTAL and r.get("missing_numbers") == 0 and not any(c0.values()),
               "L1: every line yielded in order: 0 gaps, 0 repeats, 0 swaps, 0 unequal messages", f"({c0}, missing {r.get('missing_numbers')})")
        expect(r.get("peak_traced_bytes", 1 << 60) < 32 * MiB, "L1: tracemalloc peak under 32 MiB", f"({r.get('peak_traced_bytes', 0) / MiB:.2f} MiB)")
        expect(free_min >= 40, "the host disk stayed above 40 GB free", f"(min {free_min:.1f} GB)")
        expect(size_max_5s <= 50 * MiB, "the container's log files stayed within 50 MiB on every 5 s sample", f"({size_max_5s / MiB:.2f} MiB)")
        expect(60 <= rot <= 120, "the follow passed about 90 rotations (60 to 120 observed by the inode)", f"({rot})")
    else:
        expect(r.get("t_first_s") is not None and r["t_first_s"] < 2.0, "L1 (control): the first record arrives within 2 s of the call",
               f"(t_first {r.get('t_first_s')}, aborted: {r.get('aborted')})")
        expect(r.get("peak_traced_bytes", 1 << 60) < 32 * MiB, "L1 (control): tracemalloc peak under 32 MiB", f"({r.get('peak_traced_bytes', 0) / MiB:.2f} MiB)")
        expect(r.get("aborted") is None and r.get("records", 0) > 0, "L1 (control): records were yielded while the follow ran", f"({r.get('records')} records)")

    # L2: the retained log, after the writer
    final = written_lines
    for mode, label in (("read", "read"), ("store", "store")) if not ARGS.control else (("read", "read"),):
        proc2, pump2, res2 = run_follower(url, mode, final, label, "--deadline", "300", sdk=ARGS.sdk)
        proc2.wait(timeout=400)
        pump2.join(timeout=10)
        r2 = res2.get("r") or {}
        say(f"L2 {mode}: " + json.dumps({k: r2.get(k) for k in ("t_call_returned_s", "t_first_s", "records", "first_number", "last_number", "missing_numbers", "counts",
                                                               "peak_traced_bytes", "elapsed_s", "kept", "exc_type", "exc_message")}))
        c2 = r2.get("counts") or {}
        contiguous = r2.get("last_number") == final and r2.get("missing_numbers") == 0 and not any(c2.values())
        if mode == "read":
            retained = r2.get("records", 0)
            ok_peak = r2.get("peak_traced_bytes", 1 << 60) < 32 * MiB
            expect(r2.get("t_first_s") is not None and r2["t_first_s"] < 2.0, f"L2{' (control)' if ARGS.control else ''}: apps.logs(): the first record within 2 s of the call",
                   f"(t_first {r2.get('t_first_s')}, whole read {r2.get('elapsed_s', 0):.2f} s, {retained} records)")
            expect(contiguous and r2.get("exc_type") is None, f"L2{' (control)' if ARGS.control else ''}: the retained log ascends by 1 to the last number written",
                   f"(first {r2.get('first_number')}, last {r2.get('last_number')}, {retained} records)")
            expect(ok_peak, f"L2{' (control)' if ARGS.control else ''}: apps.logs(): tracemalloc peak under 32 MiB", f"({r2.get('peak_traced_bytes', 0) / MiB:.2f} MiB)")
        else:
            expect(r2.get("kept") == r2.get("records") and r2.get("kept", 0) > 0 and r2.get("peak_traced_bytes", 0) > 32 * MiB,
                   "L2: the same read keeping every record shows a peak above 32 MiB (the measurement sees an allocation)",
                   f"(kept {r2.get('kept')}, peak {r2.get('peak_traced_bytes', 0) / MiB:.2f} MiB)")

    if not ARGS.control:
        job_part(c)

    # clean up what this run made
    c.apps.remove(APP)
    for _ in range(40):
        left = live.mx(machine, "docker", "ps", "-a", "--filter", f"label=nca.alloc={APP}/main/0", "-q").split()
        if not left:
            break
        time.sleep(1)
    say(f"app {APP} removed; its container left: {bool(left)}; /mnt/c free {free_gb():.1f} GB; uptime {uptime()}")
    say("RESULT: " + ("PASS (every expectation held)" if not FAILS else f"FAIL ({len(FAILS)}): " + "; ".join(FAILS)))
    return 0 if not FAILS else 1


def job_part(c):
    job_id = "pyedge011-job"
    code = ("import time\nfor i in range(1, 101): print('%012d %s' % (i, 'x' * 86), flush=True)\ntime.sleep(40)\n"
            "for i in range(101, 201): print('%012d %s' % (i, 'x' * 86), flush=True)\n")
    c.deploy(nca.Job(job_id, image=IMAGE, command=["python3", "-c", code], reserved_cpu=0.2, reserved_memory="128Mi", max_memory="256Mi"))
    run = c.jobs.run(job_id)
    t_run = time.monotonic()
    for _ in range(120):
        st = c.jobs.runs.get(run.id).state
        if st == "running":
            break
        time.sleep(0.5)
    for _ in range(60):
        have = sum(1 for _ in c.jobs.runs.logs(run.id))
        if have >= 100:
            break
        time.sleep(0.5)
    say(f"L3: run {run.id} is {c.jobs.runs.get(run.id).state}; {have} lines of the first batch are readable {time.monotonic() - t_run:.1f} s after the run was asked for")
    time.sleep(3.0)
    t0 = time.monotonic()
    s = c.jobs.runs.logs(run.id, follow=True)
    msgs = []
    t_first = None
    state_at_first = None
    deadline = time.monotonic() + 120
    timer = threading.Timer(120, s.close)
    timer.start()
    err = None
    try:
        for rec in s:
            if t_first is None:
                t_first = time.monotonic() - t0
                state_at_first = c.jobs.runs.get(run.id).state
            msgs.append(rec.message)
    except Exception as e:  # noqa: BLE001
        err = e
    timer.cancel()
    elapsed = time.monotonic() - t0
    want = [f"{i:012d} " + "x" * 86 for i in range(1, 201)]
    final = c.jobs.runs.wait(run.id, timeout="120s")
    after = [rec.message for rec in c.jobs.runs.logs(run.id)]
    say(f"L3: first record after {t_first} s, run state then {state_at_first}; "
        f"{len(msgs)} lines in {elapsed:.1f} s, error {type(err).__name__ if err else None}; run ended {final.state}; the finished run's log has {len(after)} lines")
    expect(t_first is not None and t_first < 2.0 and state_at_first == "running", "L3: jobs.runs.logs(follow=True): the first record within 2 s of the call, the run still running",
           f"(t_first {t_first}, state {state_at_first})")
    expect(msgs == want and err is None, "L3: the 200 lines of the run arrive in order, the second 100 after the first record", f"({len(msgs)} lines, error {err})")
    expect(after == want, "L3: jobs.runs.logs(run_id) of the finished run has the same 200 lines", f"({len(after)} lines)")
    c.jobs.remove(job_id)


sys.exit(main())
