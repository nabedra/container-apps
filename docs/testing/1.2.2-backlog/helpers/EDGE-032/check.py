#!/usr/bin/env python3
"""EDGE-032 on a live cluster (run from run.sh, on the WSL host): python3 check.py IMAGE OUTDIR

One app writes the bytes of gen.py. Three interfaces read its log, each without follow (through the pod's machine and
through another machine) and with follow (through another machine, opened before the container writes):
  http  raw GET /v3/apps/{id}/logs, the NDJSON body bytes as received (client container)
  sdk   cluster.apps.logs(...) (client container)
  cli   `nca app logs` text output, run on a machine (docker exec)
Docker's own log of the container (docker logs on the pod's machine) is read as the byte-exact reference.
Prints CHECK lines; writes summaries to OUTDIR; raw captures go under the cluster work directory (not committed).
"""
import collections
import hashlib
import json
import os
import subprocess
import sys
import time
from uuid import uuid4

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gen  # noqa: E402

IMAGE, OUT = sys.argv[1:3]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
LIVE = os.path.expanduser("~/nca123/bin/live")
RAW = os.path.expanduser("~/nca123/live-%s/raw" % PREFIX)
os.makedirs(RAW, exist_ok=True)
os.makedirs(OUT, exist_ok=True)
APP = "edge032-" + uuid4().hex[:6]
FAILS = []
RESULTS = {}


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True, ensure_ascii=True), flush=True)


def machine_ip(m):
    return "%s.1%s" % (SUBNET, m[1:])


def ctr(m):
    return "%s-%s" % (PREFIX, m)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, **kw)


def client(script, *args, out=None):
    """Popen of a script in the client container (stdin = the script)."""
    f = open(os.path.join(HERE, script), "rb")
    return subprocess.Popen([LIVE, "client", "m2", "python3", "-"] + list(args), stdin=f, stdout=out, stderr=subprocess.PIPE)


def cli(machine, pod, follow, seconds, out):
    cmd = ["docker", "exec", ctr(machine), "timeout", str(seconds), "nca", "app", "logs", APP, "--pod", pod, "--stream", "stdout"]
    if follow:
        cmd.append("--follow")
    return subprocess.Popen(cmd, stdout=out, stderr=subprocess.PIPE)


# ---------------------------------------------------------------- the data the container writes
S1, S2, S3, S4, S5 = gen.sections()
WRITTEN = gen.written()
WRITTEN_SHA = hashlib.sha256(WRITTEN).hexdigest()
PREFIX_LEN = len(WRITTEN) - len(S5)  # everything before the invalid bytes
LOSSY_S5 = S5.decode("utf-8", "replace").encode()
SHORT = [s[:-1].decode() for s in S4]


def parse_http(raw):
    msgs, info = [], {"keepalive_lines": 0, "error_lines": 0}
    body_utf8 = True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        body_utf8 = False
    info["body_is_valid_utf8"] = body_utf8
    info["raw_fffd_bytes"] = raw.count(b"\xef\xbf\xbd")
    info["escaped_fffd"] = raw.lower().count(b"\\ufffd")
    for ln in raw.split(b"\n"):
        if not ln:
            info["keepalive_lines"] += 1
            continue
        obj = json.loads(ln)
        if "error" in obj:
            info["error_lines"] += 1
            continue
        msgs.append(obj["message"])
    return msgs, info


def parse_sdk(raw):
    msgs = []
    for ln in raw.split(b"\n"):
        if ln:
            msgs.append(json.loads(ln)["m"])
    return msgs, {}


def parse_cli(raw):
    msgs, info = [], {"stdout_is_valid_utf8": True}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        info["stdout_is_valid_utf8"] = False
        text = raw.decode("utf-8", "replace")
    lines = text.split("\n")
    assert lines[-1] == "", "output does not end with a newline"
    for ln in lines[:-1]:
        parts = ln.split(" ", 2)
        msgs.append(parts[2] if len(parts) == 3 else "")
    return msgs, info


def sizes(msgs):
    return [len(m.encode()) for m in msgs]


def reassemble(msgs, piece):
    """Concatenation of the messages with an LF after each message shorter than `piece` (the last piece of a line)."""
    out = bytearray()
    for m in msgs:
        b = m.encode()
        out += b
        if len(b) < piece:
            out += b"\n"
    return bytes(out)


def analyze(msgs):
    """The record's measurements for one read. A final "[PING]" line (written after the data) is split off first."""
    ping = bool(msgs) and msgs[-1] == "[PING]"
    if ping:
        msgs = msgs[:-1]
    sz = sizes(msgs)
    piece = max(sz) if sz else 0
    r = {"messages": len(msgs), "ping_after_data": ping, "max_message_bytes": piece, "empty_messages": sz.count(0),
         "messages_over_16KiB": sum(1 for s in sz if s > 16384), "messages_over_64KiB": sum(1 for s in sz if s > 65536)}
    r["size_histogram"] = dict(collections.Counter(sz).most_common(6))
    i1 = [i for i, m in enumerate(msgs) if m.startswith("[S1]")]
    i2 = [i for i, m in enumerate(msgs) if m.startswith("[S2]")]
    i3 = [i for i, m in enumerate(msgs) if m.startswith("[S3]")]
    il0 = [i for i, m in enumerate(msgs) if m.startswith("[L00000]")]
    il9 = [i for i, m in enumerate(msgs) if m.startswith("[L09999]")]
    r["s1_messages"] = len(i1)
    r["s1_one_message_byte_for_byte"] = bool(i1) and msgs[i1[0]].encode() == S1[:-1] and (not i2 or i2[0] == i1[0] + 1)
    if i2 and i3 and il0:
        r["s2_messages"] = i3[0] - i2[0]
        r["s2_sizes"] = dict(collections.Counter(sz[i2[0]:i3[0]]))
        r["s3_messages_up_to_and_including_first_short_line"] = il0[0] - i3[0] + 1
        r["s3_sizes"] = dict(collections.Counter(sz[i3[0]:il0[0] + 1]))
    short = [m for m in msgs if m.startswith("[L")]
    r["short_lines"] = len(short)
    r["short_lines_exact_in_order"] = short == SHORT
    r["short_lines_100_bytes"] = sum(1 for m in short if len(m.encode()) == 100)
    # the invalid bytes: the messages after the last short line
    tail_msgs = msgs[il9[0] + 1:] if il9 else []
    tail = "".join(tail_msgs).encode()
    r["s5_messages"] = len(tail_msgs)
    r["s5_bytes_delivered"] = len(tail)
    r["s5_fffd_count"] = tail.decode("utf-8", "replace").count("�")
    r["s5_equals_utf8_replacement_of_written"] = tail == LOSSY_S5[:-1]
    r["s5_equals_written_bytes"] = tail == S5[:-1]
    # reassembly and hashes
    whole = reassemble(msgs, piece)
    r["reassembled_bytes"] = len(whole)
    r["reassembled_sha256"] = hashlib.sha256(whole).hexdigest()
    r["reassembled_equals_written"] = whole == WRITTEN
    r["before_invalid_bytes_equal_written"] = whole[:PREFIX_LEN] == WRITTEN[:PREFIX_LEN]
    r["before_invalid_bytes_sha256"] = hashlib.sha256(whole[:PREFIX_LEN]).hexdigest()
    r["no_lf_concatenation_equals_written_before_invalid_bytes"] = (
        "".join(msgs[: il9[0] + 1]).encode() == WRITTEN[:PREFIX_LEN].replace(b"\n", b"") if il9 else False)
    return r


# ---------------------------------------------------------------- 1. deploy
print("CHECK " + json.dumps({"check": "fixture", "image": IMAGE, "app": APP, "uptime": os.popen("uptime").read().strip()}), flush=True)
p = subprocess.run([LIVE, "client", "m2", "python3", "-", APP, IMAGE], stdin=open(os.path.join(HERE, "deploy.py"), "rb"), capture_output=True)
pods = json.loads(p.stdout.decode().strip().splitlines()[-1]) if p.returncode == 0 else []
check("app deployed with one pod", len(pods) == 1, pods=pods, rc=p.returncode, err=p.stderr.decode()[-300:])
POD = pods[0]["id"]
PM = "m%d" % int(pods[0]["machine_id"], 16)
OTHER = next(m for m in ("m1", "m2", "m3", "m4") if m != PM)
print("INFO pod %s on %s; follow and second reads through %s" % (POD, PM, OTHER), flush=True)
ps = run(["docker", "exec", ctr(PM), "docker", "ps", "--format", "{{.ID}} {{.Image}}"]).stdout.decode()
CID = next(l.split()[0] for l in ps.splitlines() if "edge032" in l)

# ---------------------------------------------------------------- 2. follow readers open before the container writes
follow = {}
reads = {}
for name, popen in (("http", lambda f: client("reader.py", "http", machine_ip(OTHER), APP, POD, "1", "stdout", "90", out=f)),
                    ("sdk", lambda f: client("reader.py", "sdk", machine_ip(OTHER), APP, POD, "1", "stdout", "90", out=f)),
                    ("cli", lambda f: cli(OTHER, POD, True, 75, f))):
    f = open(os.path.join(RAW, "follow-%s.bin" % name), "wb")
    follow[name] = (popen(f), f)
time.sleep(8)
check("three follow readers are open before the container writes", all(pr.poll() is None for pr, _ in follow.values()),
      exits={n: pr.poll() for n, (pr, _) in follow.items()})
t0 = time.time()
run(["docker", "exec", ctr(PM), "docker", "exec", CID, "touch", "/tmp/go"])
wrote = ""
for _ in range(180):
    wrote = run(["docker", "exec", ctr(PM), "docker", "logs", CID]).stderr.decode()
    if "WROTE" in wrote:
        break
    time.sleep(1)
WROTE_LINE = next((l for l in wrote.splitlines() if l.startswith("WROTE")), "")
print("INFO container finished writing %.1f s after the go signal: %s" % (time.time() - t0, WROTE_LINE), flush=True)
check("container reports the sha256 and length of what it wrote",
      WROTE_LINE == "WROTE %s %d" % (WRITTEN_SHA, len(WRITTEN)), reported=WROTE_LINE, expected_sha256=WRITTEN_SHA, expected_bytes=len(WRITTEN))
time.sleep(4)

# ---------------------------------------------------------------- 3. Docker's own log of the container (what the daemon reads)
raw_docker = run(["docker", "exec", ctr(PM), "docker", "logs", CID]).stdout
info = run(["docker", "exec", ctr(PM), "docker", "inspect", "--format", "{{json .HostConfig.LogConfig}} {{.LogPath}}", CID]).stdout.decode().strip()
logpath = info.split(" ")[-1]
esc = run(["docker", "exec", ctr(PM), "sh", "-c", "grep -o '\\\\ufffd' %s | wc -l; grep -c -a 'ufffd' %s" % (logpath, logpath)]).stdout.decode().split()
RESULTS["docker_logs"] = {"bytes": len(raw_docker), "sha256": hashlib.sha256(raw_docker).hexdigest(), "log_config_and_path": info,
                          "json_file_ufffd_escapes": esc[0] if esc else None}
check("docker logs equals the written bytes before the 0x80..0xFF line", raw_docker[:PREFIX_LEN] == WRITTEN[:PREFIX_LEN], **RESULTS["docker_logs"])
check("docker logs holds the 0x80..0xFF bytes unchanged", raw_docker == WRITTEN, docker_logs_tail_bytes=len(raw_docker) - PREFIX_LEN,
      written_tail_bytes=len(S5), tail_equals_utf8_replacement=raw_docker[PREFIX_LEN:] == LOSSY_S5)

# ---------------------------------------------------------------- 4. a line after the invalid bytes, then the follow readers finish
run(["docker", "exec", ctr(PM), "docker", "exec", CID, "sh", "-c", 'echo "[PING]" > /proc/1/fd/1'])
for name, (pr, f) in follow.items():
    try:
        err = pr.communicate(timeout=150)[1].decode()
    except subprocess.TimeoutExpired:
        pr.kill()
        err = "killed"
    f.close()
    reads["follow-%s-other_machine" % name] = (f.name, pr.returncode, err.strip())

# ---------------------------------------------------------------- 5. reads without follow (they also hold the PING line, split off by analyze)
for name in ("http", "sdk", "cli"):
    for where in ("pod_machine", "other_machine"):
        m = PM if where == "pod_machine" else OTHER
        path = os.path.join(RAW, "nofollow-%s-%s.bin" % (name, where))
        with open(path, "wb") as f:
            if name == "cli":
                pr = cli(m, POD, False, 120, f)
            else:
                pr = client("reader.py", name, machine_ip(m), APP, POD, "0", "stdout", "120", out=f)
            err = pr.communicate(timeout=180)[1].decode()
        reads["nofollow-%s-%s" % (name, where)] = (path, pr.returncode, err.strip())
# the container's stderr as the API gives it (one line)
with open(os.path.join(RAW, "stderr-http.bin"), "wb") as f:
    pr = client("reader.py", "http", machine_ip(OTHER), APP, POD, "0", "stderr", "60", out=f)
    pr.communicate(timeout=90)
stderr_msgs, _ = parse_http(open(os.path.join(RAW, "stderr-http.bin"), "rb").read())
check("the API's stderr stream is the container's report line", stderr_msgs == [WROTE_LINE], got=stderr_msgs)

# ---------------------------------------------------------------- 6. analysis
PARSERS = {"http": parse_http, "sdk": parse_sdk, "cli": parse_cli}
msgs_by = {}
for key, (path, rc, err) in reads.items():
    raw = open(path, "rb").read()
    msgs, info = PARSERS[key.split("-")[1]](raw)
    msgs_by[key] = msgs
    a = analyze(msgs)
    a.update(info)
    a["transport_exit"] = rc
    a["transport_status"] = [l for l in err.splitlines() if l.startswith(("STATUS", "HTTP"))]
    a["raw_bytes_received"] = len(raw)
    RESULTS[key] = a
    first = key.startswith("nofollow")
    check("%s: reassembled sha256 equals the written bytes" % key, a["reassembled_equals_written"],
          reassembled_sha256=a["reassembled_sha256"], written_sha256=WRITTEN_SHA, reassembled_bytes=a["reassembled_bytes"], written_bytes=len(WRITTEN))
    check("%s: everything before the invalid bytes equals the written bytes" % key, a["before_invalid_bytes_equal_written"],
          sha256=a["before_invalid_bytes_sha256"], bytes=PREFIX_LEN, sha256_written=hashlib.sha256(WRITTEN[:PREFIX_LEN]).hexdigest())
    check("%s: the 16 KiB line arrives as one message, byte for byte" % key, a["s1_one_message_byte_for_byte"], s1_messages=a["s1_messages"])
    check("%s: no message exceeds 16 KiB" % key, a["messages_over_16KiB"] == 0, max_message_bytes=a["max_message_bytes"],
          over_16KiB=a["messages_over_16KiB"], histogram=a["size_histogram"], s2_messages=a.get("s2_messages"), s3_messages=a.get("s3_messages_up_to_and_including_first_short_line"))
    check("%s: 10,000 short lines of 100 bytes, exact and in order" % key,
          a["short_lines"] == 10000 and a["short_lines_exact_in_order"] and a["short_lines_100_bytes"] == 10000, short_lines=a["short_lines"])
    check("%s: the 256 bytes 0x80..0xFF arrive unchanged" % key, a["s5_equals_written_bytes"], s5_bytes_delivered=a["s5_bytes_delivered"],
          fffd=a["s5_fffd_count"], equals_utf8_replacement=a["s5_equals_utf8_replacement_of_written"], messages=a["s5_messages"])
    if key.startswith("follow"):
        check("%s: the stream stayed open past the invalid bytes (a later line arrived)" % key, a["ping_after_data"],
              status=a["transport_status"], exit=rc)
    else:
        check("%s: the read ended by itself" % key, rc == 0 and not any("error" in s for s in a["transport_status"]), status=a["transport_status"], exit=rc)

# follow equals no-follow, per interface
for name in ("http", "sdk", "cli"):
    f_, n_ = RESULTS["follow-%s-other_machine" % name], RESULTS["nofollow-%s-other_machine" % name]
    check("%s: follow and no-follow deliver the same bytes" % name, f_["reassembled_sha256"] == n_["reassembled_sha256"],
          follow=f_["reassembled_sha256"], nofollow=n_["reassembled_sha256"])
# the three interfaces agree on the messages themselves
base = msgs_by["nofollow-http-other_machine"]
check("http, sdk and cli deliver the same messages (no follow, other machine)",
      msgs_by["nofollow-sdk-other_machine"] == base and msgs_by["nofollow-cli-other_machine"] == base,
      http=len(base), sdk=len(msgs_by["nofollow-sdk-other_machine"]), cli=len(msgs_by["nofollow-cli-other_machine"]))

# ---------------------------------------------------------------- 7. negative control: the comparison can fail
msgs = msgs_by["nofollow-sdk-other_machine"]
piece = max(sizes(msgs))
good = reassemble(msgs, piece)
dropped = good[: len(good) // 2] + good[len(good) // 2 + 1:]
check("control: the hash comparison matches the real read", hashlib.sha256(good[:PREFIX_LEN]).digest() == hashlib.sha256(WRITTEN[:PREFIX_LEN]).digest())
check("control: one dropped byte makes the hash comparison fail",
      hashlib.sha256(dropped[:PREFIX_LEN]).digest() != hashlib.sha256(WRITTEN[:PREFIX_LEN]).digest(),
      sha256_with_one_byte_dropped=hashlib.sha256(dropped[:PREFIX_LEN]).hexdigest(), sha256_written=hashlib.sha256(WRITTEN[:PREFIX_LEN]).hexdigest())
no_one = [m for m in msgs if not m.startswith("[L05000]")]
a2 = analyze(no_one)
check("control: one dropped short line fails the line check", not (a2["short_lines"] == 10000 and a2["short_lines_exact_in_order"]), short_lines=a2["short_lines"])

# ---------------------------------------------------------------- 8. summaries
json.dump(RESULTS, open(os.path.join(OUT, "summary.json"), "w"), indent=1, sort_keys=True)
print("RESULT " + ("FAIL " + "; ".join(FAILS) if FAILS else "all checks held"), flush=True)
sys.exit(1 if FAILS else 0)
