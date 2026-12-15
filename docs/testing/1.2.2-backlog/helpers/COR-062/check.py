#!/usr/bin/env python3
"""COR-062 on a live cluster: pod logs read and follow, from a pod on a worker, through controllers.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Usage: check.py OUT_DIR [--from-worker]

The fixture (image/w.py) is one app ``lg`` (mode ``tick``) with its pod on machine m3, a worker: one numbered line every
100 ms, odd numbers on stdout and even numbers on stderr, each carrying the kernel time of its write (T) and its schedule
(S), and one line of exactly 16384 bytes of content on stdout after line 20. A second app ``big`` (mode ``long``)
writes seven longer lines once, for the information beside the 16 KiB criterion. All machines and this script share one
kernel clock, so ``arrival - T`` is the delay from write to delivery.

Steps: roles; deploy; reads through m1, m2 and m4 (SDK) and through m4 (CLI) checked against Docker's own json log on
m3; the worker's refusal; longer lines; a follow closed by the client; then a follow through m1 (SDK, tail=0) and one
through m2 (CLI, everything retained then new lines) for 60 s of writing, and the redeploy of ``lg`` with scale=0.

Prints one CHECK line per judged fact, writes results.json and samples to OUT_DIR. Exit status 1 when a required check
fails. The admin key is read by live.py and never printed or written.
"""
import collections
import datetime
import gzip
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = sys.argv[1]
PART = "--from-worker" in sys.argv  # skip the reads of steps 1 to 3 (the rerun of the second half)
APP, BIGAPP = "lg", "big"
IMAGE = f"{live.SUBNET}.29:5000/live/cor062:1"
WORKER = "m3"
WORKER_ID = f"{int(WORKER[1:]):016d}"
BIG_BYTES = 16384
FOLLOW_SECONDS = 60
SCALE0_LIMIT = 45
DELAY_LIMIT = 5.0
MIN_LINES = 300          # a read is judged when the app has written at least this many lines
LONG_SIZES = (16383, 16385, 32768, 65535, 65536, 65537, 100000)
T0 = time.monotonic()
RESULTS = {"checks": [], "notes": {}}
LINE_RE = re.compile(r"^L(\d{7}) (out|err) T(\d+) S(\d+)$")
BIG_RE = re.compile(r"^BIG T(\d+) ")
CLI_RE = re.compile(r"^(\S+) (\S+)( \[stderr\])? (.*)$", re.S)
KEY = live.api_key()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return str(value)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault)[:1500], flush=True)


def note(name, value):
    RESULTS["notes"][name] = value
    say(f"{name}: {json.dumps(value, default=jdefault)[:300]}")


def keyed(value):
    if isinstance(value, dict):
        return {str(k): keyed(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [keyed(v) for v in value]
    return value


def save():
    text = json.dumps(keyed(RESULTS), indent=1, sort_keys=True, default=jdefault)
    assert KEY not in text, "the API key must never reach a result file"
    with open(os.path.join(OUT, "results.json"), "w") as f:
        f.write(text)


def pattern(n):
    return ("0123456789abcdef" * (n // 16 + 1))[:n]


def ns(ts):
    return int(ts.timestamp() * 1e9) if ts is not None else None


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


# ---------------------------------------------------------------- analysis of a tick log

def analyze(recs, pod):
    """``recs``: Log records in the order received. Facts about the numbered lines and the 16 KiB line."""
    numbered, bigs, other = [], [], []
    for idx, r in enumerate(recs):
        m = LINE_RE.match(r.message)
        if m:
            numbered.append((idx, int(m[1]), m[2], int(m[3]), int(m[4]), r))
        elif BIG_RE.match(r.message):
            bigs.append((idx, r))
        else:
            other.append((idx, r.message[:60]))
    nums = [n for _i, n, *_ in numbered]
    top = max(nums) if nums else 0
    missing = sorted(set(range(1, top + 1)) - set(nums))
    f = {"records": len(recs), "numbered": len(numbered), "highest": top, "duplicates": len(nums) - len(set(nums)),
         "missing": missing[:20], "missing_count": len(missing), "unrecognised": other[:5], "unrecognised_count": len(other)}
    f["contiguous_from_1"] = bool(nums) and not missing and f["duplicates"] == 0
    f["streams_present"] = sorted({r.stream for r in recs})
    f["stream_matches_parity"] = all(r.stream == ("stdout" if n % 2 else "stderr") and kind == ("out" if n % 2 else "err")
                                     for _i, n, kind, _t, _s, r in numbered)
    f["pod_ids_ok"] = all(r.pod_id == pod and r.app_id == APP for r in recs)
    # order: response order against number, across both streams and within each stream
    f["descents_across_streams"] = sum(1 for a, b in zip(nums, nums[1:]) if b < a)
    f["in_order_across_streams"] = f["descents_across_streams"] == 0 and f["duplicates"] == 0
    for name, kind in (("stdout", "out"), ("stderr", "err")):
        own = [n for _i, n, k, *_ in numbered if k == kind]
        f[f"descents_{name}"] = sum(1 for a, b in zip(own, own[1:]) if b <= a)
        f[f"{name}_count"] = len(own)
    f["write_times_increase"] = all(a[3] < b[3] for a, b in zip(sorted(numbered, key=lambda x: x[1]), sorted(numbered, key=lambda x: x[1])[1:]))
    steps = [(b[4] - a[4]) / 1e6 for a, b in zip(sorted(numbered, key=lambda x: x[1]), sorted(numbered, key=lambda x: x[1])[1:])]
    f["schedule_step_ms"] = [min(steps), max(steps)] if steps else None
    jitter = [(t - s) / 1e6 for _i, _n, _k, t, s, _r in numbered]
    f["write_after_schedule_ms"] = {"min": round(min(jitter), 3), "p50": round(pct(jitter, .5), 3), "p99": round(pct(jitter, .99), 3),
                                    "max": round(max(jitter), 3)} if jitter else None
    stamps = [ns(r.timestamp) for r in recs if r.timestamp is not None]
    f["timestamps_missing"] = len(recs) - len(stamps)
    f["timestamp_decreases"] = sum(1 for a, b in zip(stamps, stamps[1:]) if b < a)
    skew = [abs(ns(r.timestamp) - t) / 1e6 for _i, _n, _k, t, _s, r in numbered if r.timestamp is not None]
    f["log_timestamp_minus_write_ms_abs"] = {"p50": round(pct(skew, .5), 3), "max": round(max(skew), 3)} if skew else None
    # the 16 KiB line
    big = {"count": len(bigs)}
    if len(bigs) == 1:
        idx, r = bigs[0]
        msg = r.message
        prefix = re.match(r"^BIG T\d+ ", msg)[0]
        before = next((n for i, n, *_ in reversed(numbered) if i < idx), None)
        after = next((n for i, n, *_ in numbered if i > idx), None)
        stdout_before = next((n for i, n, k, *_ in reversed(numbered) if i < idx and k == "out"), None)
        stdout_after = next((n for i, n, k, *_ in numbered if i > idx and k == "out"), None)
        big.update({"stream": r.stream, "content_bytes": len(msg.encode()), "exact": len(msg.encode()) == BIG_BYTES and msg == prefix + pattern(BIG_BYTES - len(prefix)),
                    "number_before": before, "number_after": after, "stdout_number_before": stdout_before, "stdout_number_after": stdout_after,
                    "stdout_neighbours_are_19_and_21": (stdout_before, stdout_after) == (19, 21)})
        big["whole"] = big["stream"] == "stdout" and big["exact"]
    else:
        big["whole"] = False
    f["big"] = big
    return f


def sample(recs, path):
    """The first records, those around the 16 KiB line and the last, one line each; long messages shortened."""
    def one(r):
        m = r.message
        m = m if len(m) <= 90 else f"{m[:50]}...[{len(m.encode())} bytes]"
        return f"{r.timestamp.isoformat() if r.timestamp else '-'} {r.pod_id} {r.stream} {m}"
    idx = next((i for i, r in enumerate(recs) if r.message.startswith("BIG T")), None)
    keep = list(range(0, min(6, len(recs))))
    if idx is not None:
        keep += list(range(max(0, idx - 2), min(len(recs), idx + 3)))
    keep += list(range(max(0, len(recs) - 4), len(recs)))
    seen = sorted(set(keep))
    with open(path, "w") as f:
        for i in seen:
            f.write(f"{i:5d} {one(recs[i])}\n")


# ---------------------------------------------------------------- the machine's Docker and the endpoints

def pod_container(app):
    out = live.mx(WORKER, "docker", "ps", "-a", "-q", "--no-trunc", "--filter", "label=nca.alloc", check=False)
    for cid in out.split():
        alloc = live.mx(WORKER, "docker", "inspect", "--format", '{{index .Config.Labels "nca.alloc"}}', cid, check=False).strip()
        if alloc.split("/")[0] == app:
            return cid
    return None


def docker_reference(cid):
    """Docker's own json log of the container on m3, as lines (partial pieces joined): [(stream, text, time)]."""
    path = live.mx(WORKER, "docker", "inspect", "--format", "{{.LogPath}}", cid).strip()
    raw = live.mx(WORKER, "cat", path)
    out, buf = [], {}
    for line in raw.splitlines():
        rec = json.loads(line)
        s, text = rec["stream"], rec["log"]
        if text.endswith("\n"):
            out.append((s, buf.pop(s, "") + text[:-1], rec["time"]))
        else:
            buf[s] = buf.get(s, "") + text
    return out


def raw_get(ip, path, auth=True):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the fixture's own CA; this probes the status, not the certificate
    conn = http.client.HTTPSConnection(ip, live.ADMIN_PORT, context=ctx, timeout=20)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + KEY} if auth else {})
        resp = conn.getresponse()
        return {"status": resp.status, "content_type": resp.getheader("Content-Type"), "body": resp.read(400).decode("utf-8", "replace")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        conn.close()


def sdk_read(cluster, app, pod, **kw):
    t0 = time.time_ns()
    with cluster.apps.logs(app, pod_id=pod, **kw) as stream:
        recs = list(stream)
    return recs, t0, time.time_ns()


def cli_args(app, *extra):
    return ["nca", "app", "logs", app, *extra]


def ctr(machine):
    return live.container(machine)


# ---------------------------------------------------------------- followers

class SdkFollow(threading.Thread):
    def __init__(self, cluster, app, pod, **kw):
        super().__init__(daemon=True)
        self.cluster, self.app, self.pod, self.kw = cluster, app, pod, kw
        self.rows, self.exc, self.stream = [], None, None
        self.t_call = self.t_open = self.t_end = None
        self.clean = False

    def run(self):
        self.t_call = time.time_ns()
        try:
            self.stream = self.cluster.apps.logs(self.app, follow=True, pod_id=self.pod, **self.kw)
            self.t_open = time.time_ns()
            with self.stream:
                for r in self.stream:
                    self.rows.append((time.time_ns(), r))
            self.clean = True
        except BaseException as e:  # noqa: BLE001
            self.exc = f"{type(e).__name__}: {e}"[:300]
        self.t_end = time.time_ns()


class CliFollow(threading.Thread):
    def __init__(self, machine, app, pod):
        super().__init__(daemon=True)
        self.machine, self.app, self.pod = machine, app, pod
        self.rows, self.rc, self.stderr = [], None, b""
        self.t_call = self.t_end = None
        self.proc = None

    def run(self):
        self.t_call = time.time_ns()
        self.proc = subprocess.Popen(["docker", "exec", ctr(self.machine), *cli_args(self.app, "--pod", self.pod, "--follow")],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for raw in self.proc.stdout:
            self.rows.append((time.time_ns(), raw.decode("utf-8", "replace").rstrip("\n")))
        self.rc = self.proc.wait()
        self.stderr = self.proc.stderr.read()
        self.t_end = time.time_ns()


def parse_cli(lines, arrivals=None):
    """[(n, kind 'out'|'err', T, S, time column)] of numbered lines from `nca app logs` text output, plus the 16 KiB
    lines. With ``arrivals`` (one ns per line) the arrival is appended to each numbered line."""
    nums, bigs, bad = [], [], 0
    for at, line in enumerate(lines):
        m = CLI_RE.match(line)
        if not m:
            bad += 1
            continue
        stream = "err" if m[3] else "out"
        msg = m[4]
        n = LINE_RE.match(msg)
        if n:
            nums.append((int(n[1]), stream, int(n[3]), int(n[4]), m[2]) + ((arrivals[at],) if arrivals else ()))
        elif BIG_RE.match(msg):
            bigs.append((stream, len(msg.encode()), msg == msg[:len(BIG_RE.match(msg)[0])] + pattern(BIG_BYTES - len(BIG_RE.match(msg)[0]))))
        else:
            bad += 1
    return nums, bigs, bad


# ---------------------------------------------------------------- the run

def app_spec(name, mode, scale=1):
    return App(name, image=IMAGE, port=None, command=["python3", "-u", "/w.py", mode], requires={"vm": "3"},
               reserved_cpu=0.1, reserved_memory="64Mi", scale=scale)


def step(name, fn):
    """Run one step; an exception is a failed required check, never a crash of the whole run."""
    try:
        return fn()
    except BaseException as e:  # noqa: BLE001
        if isinstance(e, KeyboardInterrupt):
            raise
        check(f"{name}: raised", False, error=f"{type(e).__name__}: {e}"[:300])
        return None


def main():
    os.makedirs(OUT, exist_ok=True)
    clusters = {m: Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY) for m in ("m1", "m2", "m4")}
    c1, c2, c4 = clusters["m1"], clusters["m2"], clusters["m4"]
    cdeploy = Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)  # its own connection, apart from the follow's
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "image": IMAGE,
                       "load_start": open("/proc/loadavg").read().strip(), "kernel": os.uname().release}

    # roles: what each endpoint is
    status = live.cli("m1", "cluster", "status")
    machines = live.cli("m1", "machines")
    note("cluster_status", status)
    note("machines", [{k: m.get(k) for k in ("id", "name", "role", "state", "leader", "voter", "controller") if k in m}
                      for m in (machines.get("items", []) if isinstance(machines, dict) else [])])

    c1.machines.label(WORKER_ID, {"vm": "3"})
    c1.deploy(app_spec(APP, "tick"), app_spec(BIGAPP, "long")).wait_ready(timeout="180s")
    pods = {a: c1.apps.pods(a) for a in (APP, BIGAPP)}
    pod = pods[APP][0]
    bigpod = pods[BIGAPP][0]
    check("both pods are on m3, a worker", all(len(p) == 1 and p[0].machine_id == WORKER_ID for p in pods.values()),
          machines={a: [p.machine_id for p in ps] for a, ps in pods.items()}, pod=pod.id, state=str(pod.state))
    cid = pod_container(APP)
    started = live.mx(WORKER, "docker", "inspect", "--format", "{{.State.StartedAt}}", cid).strip()
    note("container", {"id": cid[:12], "started_at": started, "pod": pod.id, "big_pod": bigpod.id})

    # let the app write lines; reads are judged at MIN_LINES
    while True:
        age = time.time() - datetime.datetime.fromisoformat(started[:26] + "+00:00").timestamp()
        if age >= MIN_LINES / 10 + 3:
            break
        time.sleep(2)

    if not PART:
        # 1. reads through m1, m2 and m4 with the SDK
        reads = {}
        for ep, cl in (("m1", c1), ("m2", c2), ("m4", c4)):
            out = step(f"read via {ep}", lambda cl=cl: sdk_read(cl, APP, pod.id))
            if out is None:
                continue
            recs, t0, t1 = out
            reads[ep] = recs
            f = analyze(recs, pod.id)
            f["seconds"] = round((t1 - t0) / 1e9, 2)
            RESULTS.setdefault("reads", {})[ep] = f
            sample(recs, os.path.join(OUT, f"read-{ep}-sample.txt"))
            check(f"read via {ep}: lines 1 to {f['highest']} each once, no gap, no duplicate", f["contiguous_from_1"] and f["highest"] >= MIN_LINES,
                  highest=f["highest"], records=f["records"], missing=f["missing_count"], duplicates=f["duplicates"], unrecognised=f["unrecognised_count"])
            check(f"read via {ep}: both streams, each line on its own stream", f["streams_present"] == ["stderr", "stdout"] and f["stream_matches_parity"] and f["pod_ids_ok"],
                  streams=f["streams_present"], stdout=f["stdout_count"], stderr=f["stderr_count"])
            check(f"read via {ep}: order within stdout and within stderr", f["descents_stdout"] == 0 and f["descents_stderr"] == 0,
                  descents_stdout=f["descents_stdout"], descents_stderr=f["descents_stderr"])
            check(f"read via {ep}: order across the two streams equals the order written", f["in_order_across_streams"],
                  descents=f["descents_across_streams"])
            check(f"read via {ep}: the 16 KiB line arrives whole, once, on stdout", f["big"]["whole"], **{k: v for k, v in f["big"].items() if k != "whole"})
        if len(reads) >= 2:
            eps = list(reads)
            n = min(len(reads[e]) for e in eps)
            key = lambda r: (r.stream, r.message, ns(r.timestamp), r.pod_id)  # noqa: E731
            same = all([key(r) for r in reads[eps[0]][:n]] == [key(r) for r in reads[e][:n]] for e in eps[1:])
            check("reads via m1, m2 and m4 agree on their common first records (stream, message, timestamp, pod)", same, common=n, endpoints=eps)

        # 2. Docker's own log on m3 as the reference
        ref = step("docker reference", lambda: docker_reference(cid))
        if ref is not None and "m1" in reads:
            api = [(r.stream, r.message) for r in reads["m1"]]
            dock = [("stdout" if s == "stdout" else "stderr", t) for s, t, _ in ref]
            n = len(api)
            equal = api == dock[:n]
            first_diff = next((i for i, (a, b) in enumerate(zip(api, dock)) if a != b), None)
            RESULTS["docker_reference"] = {"docker_lines": len(ref), "api_lines": n, "first_difference": first_diff}
            check("the read via m1 equals Docker's own log on m3 (stream, text, order) for every record it holds", equal and len(dock) >= n,
                  docker_lines=len(ref), api_lines=n, first_difference=first_diff)
            # Docker stores stdout and stderr through separate pipes: how many adjacent pairs of numbered lines did it store out of number order?
            ds = [LINE_RE.match(t) for _s, t, _ in ref]
            dn = [int(m[1]) for m in ds if m]
            RESULTS["docker_reference"]["descents_in_docker_order"] = sum(1 for a, b in zip(dn, dn[1:]) if b < a)

        # 3. the CLI read through m4
        def cli_read():
            t0 = time.time_ns()
            p = subprocess.run(["docker", "exec", ctr("m4"), *cli_args(APP, "--pod", pod.id)], capture_output=True, timeout=120)
            lines = p.stdout.decode("utf-8", "replace").splitlines()
            nums, bigs, bad = parse_cli(lines)
            ns_ = [n for n, *_ in nums]
            top = max(ns_) if ns_ else 0
            check("CLI read via m4: exit 0, lines 1 to N each once, streams by parity, 16 KiB line whole",
                  p.returncode == 0 and ns_ == list(range(1, top + 1)) and top >= MIN_LINES and all(s == ("out" if n % 2 else "err") for n, s, *_ in nums)
                  and len(bigs) == 1 and bigs[0] == ("out", BIG_BYTES, True) and bad == 0,
                  rc=p.returncode, highest=top, lines=len(lines), bigs=bigs, unrecognised=bad, seconds=round((time.time_ns() - t0) / 1e9, 2),
                  stderr=p.stderr.decode()[:100])
            with open(os.path.join(OUT, "cli-read-sample.txt"), "w") as f:
                for line in lines[:4] + [l if len(l) < 120 else l[:90] + f"...[{len(l)} chars]" for l in lines if "BIG T" in l] + lines[-3:]:
                    f.write(line + "\n")

        step("CLI read", cli_read)

    # 4. a worker refuses
    ip3 = live.ip_of(WORKER)
    logs_path = f"/v3/apps/{APP}/logs?pod_id={pod.id.replace(':', '%3A')}"
    raw = {"logs_with_key": raw_get(ip3, logs_path), "apps_with_key": raw_get(ip3, "/v3/apps"), "logs_without_key": raw_get(ip3, logs_path, auth=False),
           "logs_via_m1_for_comparison": {k: v for k, v in raw_get(live.ip_of("m1"), logs_path + "&tail=1").items() if k != "body"}}
    sdk_err = None
    try:
        with Cluster(f"https://{ip3}:{live.ADMIN_PORT}", api_key=KEY) as w:
            list(w.apps.logs(APP, pod_id=pod.id))
        sdk_err = "no error"
    except BaseException as e:  # noqa: BLE001
        sdk_err = {"class": type(e).__name__, "status": getattr(e, "status", None), "code": getattr(e, "code", None), "message": str(e)[:200]}
    raw["sdk_logs"] = sdk_err
    note("worker_refusal", raw)
    check("the worker answers the logs read 403 forbidden (with the key and without)", all(raw[k].get("status") == 403 for k in ("logs_with_key", "logs_without_key"))
          and '"forbidden"' in raw["logs_with_key"].get("body", ""), with_key=raw["logs_with_key"].get("status"), without_key=raw["logs_without_key"].get("status"),
          body=raw["logs_with_key"].get("body", "")[:120])
    check("the worker answers another v3 call (GET /v3/apps) 403 forbidden", raw["apps_with_key"].get("status") == 403, status=raw["apps_with_key"].get("status"))
    check("the SDK against the worker raises, and does not return logs", isinstance(sdk_err, dict), required=False, error=sdk_err)

    # 5. longer lines (information beside the 16 KiB criterion)
    def long_lines():
        results = {}
        for ep, cl in (("m1", c1), ("m2", c2)):
            recs, _t0, _t1 = sdk_read(cl, BIGAPP, bigpod.id)
            msgs = [r.message for r in recs]
            i = 0
            per = {}
            for size in LONG_SIZES:
                want = f"LONG{size} " + pattern(size - len(f"LONG{size} "))
                got, pieces = "", []
                while i < len(msgs) and len(got) < size:
                    got += msgs[i]
                    pieces.append(len(msgs[i].encode()))
                    i += 1
                empty_after = 0
                while i < len(msgs) and msgs[i] == "" and len(got) >= size:
                    empty_after += 1
                    i += 1
                per[size] = {"messages": len(pieces), "piece_sizes": pieces[:6] + (["..."] if len(pieces) > 6 else []),
                             "joined_equals_written": got == want, "empty_messages_after": empty_after}
            per["records"] = len(recs)
            per["unconsumed"] = len(msgs) - i
            results[ep] = per
        note("long_lines", results)
        sizes = results["m1"]
        check("information: a line of 16383 bytes of content (16384 with its newline) arrives as one whole message", sizes[16383]["messages"] == 1 and sizes[16383]["joined_equals_written"],
              required=False, **{k: v for k, v in sizes[16383].items()})
        check("information: a line of 16385 bytes of content arrives as one whole message", sizes[16385]["messages"] == 1 and sizes[16385]["joined_equals_written"],
              required=False, **{k: v for k, v in sizes[16385].items()})
        check("information: every longer line's pieces joined equal what was written", all(sizes[s]["joined_equals_written"] for s in LONG_SIZES),
              required=False, failing=[s for s in LONG_SIZES if not sizes[s]["joined_equals_written"]])
        return results

    step("long lines", long_lines)
    step("remove big", lambda: c1.apps.remove(BIGAPP))

    # 6. a follow the client closes
    def client_close():
        t0 = time.monotonic()
        got = 0
        exc = None
        stream = c2.apps.logs(APP, follow=True, pod_id=pod.id, tail=5)
        try:
            for _r in stream:
                got += 1
                if got == 12:
                    break
            t1 = time.monotonic()
            stream.close()
            t2 = time.monotonic()
            after = next(stream, "end")
        except BaseException as e:  # noqa: BLE001
            exc = f"{type(e).__name__}: {e}"[:200]
            t1 = t2 = time.monotonic()
            after = None
        check("a follow closed by the client: 12 lines read, close() returns at once, no exception, iteration then ends",
              exc is None and got == 12 and (t2 - t1) < 1 and after == "end", read=got, seconds_to_12_lines=round(t1 - t0, 2),
              close_seconds=round(t2 - t1, 3), exception=exc)

    step("client close", client_close)

    # 7. follow for 60 s through m1 (SDK) and through m2 (CLI), then scale=0
    cli_f = CliFollow("m2", APP, pod.id)
    sdk_f = SdkFollow(c1, APP, pod.id, tail=0)
    cli_f.start()
    sdk_f.start()
    say("following through m1 (SDK, tail=0) and m2 (CLI)")
    deadline = time.monotonic() + FOLLOW_SECONDS + 40
    first_s = None
    while time.monotonic() < deadline and sdk_f.is_alive():
        if first_s is None and sdk_f.rows:
            m = LINE_RE.match(sdk_f.rows[0][1].message)
            first_s = int(m[4]) if m else None
        if first_s is not None and any((m := LINE_RE.match(r.message)) and int(m[4]) >= first_s + FOLLOW_SECONDS * 10**9 for _a, r in sdk_f.rows[-5:]):
            time.sleep(1.5)
            break
        time.sleep(0.5)
    note("follow_state_before_redeploy", {"sdk_rows": len(sdk_f.rows), "cli_rows": len(cli_f.rows), "sdk_alive": sdk_f.is_alive(), "sdk_exc": sdk_f.exc,
                                           "load": open("/proc/loadavg").read().strip()})

    # the redeploy with scale=0
    cid_before = pod_container(APP)
    t_deploy = time.time_ns()
    dep_exc = None
    try:
        cdeploy.deploy(app_spec(APP, "tick", scale=0))
    except BaseException as e:  # noqa: BLE001
        dep_exc = f"{type(e).__name__}: {e}"[:300]
    t_deployed = time.time_ns()
    note("redeploy_scale0", {"exception": dep_exc, "call_seconds": round((t_deployed - t_deploy) / 1e9, 2)})
    sdk_f.join(SCALE0_LIMIT + 60)
    cli_f.join(max(1, SCALE0_LIMIT + 60 - (time.time_ns() - t_deploy) / 1e9))
    if sdk_f.is_alive() and sdk_f.stream is not None:
        sdk_f.stream.close()
    if cli_f.is_alive() and cli_f.proc is not None:
        cli_f.proc.terminate()

    # Docker's events on m3: SIGTERM and exit of the container
    events = []
    if cid_before:
        raw_ev = live.mx(WORKER, "docker", "events", "--since", str(int(t_deploy / 1e9) - 5), "--until", str(int(time.time()) + 1), "--filter", f"container={cid_before}",
                         "--format", "{{json .}}", check=False)
        for line in raw_ev.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            events.append({"action": e.get("Action"), "t_ns": e.get("timeNano"), "signal": e.get("Actor", {}).get("Attributes", {}).get("signal"),
                           "exit_code": e.get("Actor", {}).get("Attributes", {}).get("exitCode")})
    kill = next((e for e in events if e["action"] == "kill" and e["signal"] == "15"), None)
    die = next((e for e in events if e["action"] == "die"), None)
    destroy = next((e for e in events if e["action"] == "destroy"), None)
    note("docker_events_on_m3", {"events": [{**e, "after_deploy_call_s": round((e["t_ns"] - t_deploy) / 1e9, 2)} for e in events if e["t_ns"]]})
    if kill and die:
        check("the process exits within 2 s of SIGTERM", (die["t_ns"] - kill["t_ns"]) / 1e9 <= 2 and die["exit_code"] == "0",
              required=False, sigterm_to_exit_s=round((die["t_ns"] - kill["t_ns"]) / 1e9, 3), exit_code=die["exit_code"])
    else:
        check("the process exits within 2 s of SIGTERM", False, required=False, events=[e["action"] for e in events])

    # judge the SDK follow
    rows = sdk_f.rows
    parsed = [(arr, LINE_RE.match(r.message), r) for arr, r in rows]
    nums = [(arr, int(m[1]), int(m[3]), int(m[4]), r) for arr, m, r in parsed if m]
    other = [r.message[:60] for _arr, m, r in parsed if not m]
    f = {"records": len(rows), "unrecognised": other[:5], "exception": sdk_f.exc, "ended_cleanly": sdk_f.clean, "open_after_call_s": round((sdk_f.t_open - sdk_f.t_call) / 1e9, 3) if sdk_f.t_open else None}
    if nums:
        a = nums[0][1]
        seq = [n for _arr, n, *_ in nums]
        f.update({"first_number": a, "last_number": seq[-1], "contiguous": seq == list(range(a, a + len(seq))), "duplicates": len(seq) - len(set(seq)),
                  "streams_by_parity": all(r.stream == ("stdout" if n % 2 else "stderr") for _arr, n, _t, _s, r in nums)})
        s0 = nums[0][3]
        in60 = [x for x in nums if x[3] < s0 + FOLLOW_SECONDS * 10**9]
        f["lines_scheduled_within_60s_of_the_first"] = len(in60)
        f["lines_arrived_within_60s_of_open"] = sum(1 for x in nums if x[0] < sdk_f.t_open + FOLLOW_SECONDS * 10**9)
        f["first_line_written_after_call_s"] = round((nums[0][2] - sdk_f.t_call) / 1e9, 3)
        delays = [(arr - t) / 1e9 for arr, _n, t, _s, _r in nums]
        f["delay_s"] = {"min": round(min(delays), 4), "p50": round(pct(delays, .5), 4), "p99": round(pct(delays, .99), 4), "max": round(max(delays), 4),
                        "over_5s": sum(1 for d in delays if d >= DELAY_LIMIT)}
        f["delay_s_first_600"] = round(max(delays[:600]), 4) if len(delays) >= 600 else None
        f["last_line_written_before_sigterm_ms"] = round((kill["t_ns"] - nums[-1][2]) / 1e6, 1) if kill else None
        with gzip.open(os.path.join(OUT, "follow-sdk-m1.csv.gz"), "wt") as fh:
            fh.write("number,stream,write_ns,arrival_ns,delay_s\n")
            for arr, n, t, _s, r in nums:
                fh.write(f"{n},{r.stream},{t},{arr},{(arr - t) / 1e9:.4f}\n")
    f["end_after_redeploy_call_s"] = round((sdk_f.t_end - t_deploy) / 1e9, 2) if sdk_f.t_end and not sdk_f.is_alive() else None
    f["end_after_redeploy_returned_s"] = round((sdk_f.t_end - t_deployed) / 1e9, 2) if sdk_f.t_end and not sdk_f.is_alive() else None
    RESULTS["follow_sdk_m1"] = f
    say(f"SDK follow: {json.dumps(f, default=jdefault)[:700]}")
    check("follow via m1 (SDK): delivered lines are consecutive, no gap, no duplicate, streams by parity", bool(nums) and f.get("contiguous") and f.get("duplicates") == 0
          and f.get("streams_by_parity") and not other, records=f["records"], first=f.get("first_number"), last=f.get("last_number"), unrecognised=other[:3])
    check("follow via m1 (SDK): 600 lines for 60 s of writing (scheduled within 60 s of the first delivered line)", f.get("lines_scheduled_within_60s_of_the_first") == 600,
          count=f.get("lines_scheduled_within_60s_of_the_first"), arrived_within_60s_of_open=f.get("lines_arrived_within_60s_of_open"))
    check("follow via m1 (SDK): every line delivered within 5 s of its write time", bool(nums) and f["delay_s"]["over_5s"] == 0, **(f.get("delay_s") or {}))
    check(f"follow via m1 (SDK): the redeploy with scale=0 ends the stream within {SCALE0_LIMIT} s", dep_exc is None and f["end_after_redeploy_call_s"] is not None
          and f["end_after_redeploy_call_s"] <= SCALE0_LIMIT, redeploy_exception=dep_exc, seconds=f["end_after_redeploy_call_s"])
    check("follow via m1 (SDK): the end is a clean close (iteration ends, no exception)", sdk_f.clean and sdk_f.exc is None, exception=sdk_f.exc)

    # judge the CLI follow
    lines = [t for _arr, t in cli_f.rows]
    cnums, cbigs, cbad = parse_cli(lines, [arr for arr, _t in cli_f.rows])
    seq = [n for n, *_ in cnums]
    fresh = [(arr - t_) / 1e9 for (_n, _s, t_, _S, _ts, arr) in cnums if t_ > cli_f.t_call + 1e9]
    with gzip.open(os.path.join(OUT, "follow-cli-m2.csv.gz"), "wt") as fh:
        fh.write("number,stream,write_ns,arrival_ns,delay_s\n")
        for n, st, t_, _S, _ts, arr in cnums:
            fh.write(f"{n},{st},{t_},{arr},{(arr - t_) / 1e9:.4f}\n")
    fc = {"lines": len(lines), "first": seq[0] if seq else None, "last": seq[-1] if seq else None, "contiguous_from_1": seq == list(range(1, len(seq) + 1)), "big_lines": cbigs,
          "unrecognised": cbad, "exit_code": cli_f.rc, "stderr": cli_f.stderr.decode("utf-8", "replace")[:200],
          "streams_by_parity": all(s == ("out" if n % 2 else "err") for n, s, *_ in cnums),
          "new_lines_after_start": len(fresh), "delay_s_new_lines": {"p50": round(pct(fresh, .5), 4), "max": round(max(fresh), 4)} if fresh else None,
          "end_after_redeploy_call_s": round((cli_f.t_end - t_deploy) / 1e9, 2) if cli_f.t_end and not cli_f.is_alive() else None}
    RESULTS["follow_cli_m2"] = fc
    say(f"CLI follow: {json.dumps(fc, default=jdefault)[:600]}")
    check("follow via m2 (CLI): history then new lines are consecutive from 1, streams by parity, 16 KiB line whole once", bool(seq) and fc["contiguous_from_1"] and fc["streams_by_parity"]
          and fc["unrecognised"] == 0 and cbigs == [("out", BIG_BYTES, True)], lines=len(lines), first=fc["first"], last=fc["last"], big_lines=cbigs)
    check("follow via m2 (CLI): every new line printed within 5 s of its write time", bool(fresh) and fc["delay_s_new_lines"]["max"] < DELAY_LIMIT, new_lines=len(fresh),
          **(fc["delay_s_new_lines"] or {}))
    check(f"follow via m2 (CLI): after the redeploy with scale=0 it ends within {SCALE0_LIMIT} s with exit code 0 and nothing on stderr",
          fc["end_after_redeploy_call_s"] is not None and fc["end_after_redeploy_call_s"] <= SCALE0_LIMIT and cli_f.rc == 0 and not cli_f.stderr,
          seconds=fc["end_after_redeploy_call_s"], exit_code=cli_f.rc, stderr=fc["stderr"])
    with open(os.path.join(OUT, "follow-cli-m2-sample.txt"), "w") as fh:
        for line in lines[:3] + lines[-3:]:
            fh.write((line if len(line) < 140 else line[:100] + f"...[{len(line)} chars]") + "\n")

    # what is left
    time.sleep(5)
    left = {"pods": [(p.id, str(p.state)) for p in c1.apps.pods(APP)],
            "containers_on_m3": live.mx(WORKER, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format", "{{.ID}} {{.Status}}", check=False).split("\n")[:5]}
    note("after_scale0", left)
    try:
        c1.apps.logs(APP, pod_id=pod.id).close()
        after = "accepted"
    except BaseException as e:  # noqa: BLE001
        after = f"{type(e).__name__}: {str(e)[:150]}"
    note("read_of_the_removed_pod_after_scale0", after)
    c1.apps.remove(APP)
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    save()
    bad = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    print(f"SUMMARY required checks failing {len(bad)} of {sum(1 for c in RESULTS['checks'] if c['required'])}")
    return 1 if bad else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        save()
    sys.exit(code)
