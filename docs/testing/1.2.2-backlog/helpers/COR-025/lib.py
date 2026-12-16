"""COR-025 shared pieces: running `nca`, curl against the admin API, comparing JSON values.

Standard library only. The cluster is chosen like the other live helpers (LIVE_PREFIX, LIVE_SUBNET_PREFIX;
``live.py`` of ``helpers/shared``). The admin API key is read from the cluster's work directory, put in a 0600
header file and never printed or stored.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

PREFIX = live.PREFIX
SUBNET = live.SUBNET
PORT = live.ADMIN_PORT
REGISTRY_IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
KEY_RE = re.compile(r"nca_v1\.[A-Za-z0-9_.=\-]+")


def redact(text: str) -> str:
    return KEY_RE.sub("nca_v1.REDACTED", text)


def now() -> str:
    return time.strftime("%H:%M:%S")


def say(*a):
    print(now(), *a, flush=True)


# ---------------------------------------------------------------- running nca


class Run:
    __slots__ = ("argv", "rc", "out", "err", "secs", "timed_out")

    def __init__(self, argv, rc, out, err, secs, timed_out=False):
        self.argv, self.rc, self.out, self.err, self.secs, self.timed_out = argv, rc, out, err, secs, timed_out

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", errors="replace")

    @property
    def etext(self) -> str:
        return self.err.decode("utf-8", errors="replace")


def parse_single(text: str):
    """(ok, value, why): the text is exactly one JSON value, with nothing else but whitespace."""
    if not text.strip():
        return False, None, "stdout is empty"
    try:
        return True, json.loads(text), ""
    except ValueError as e:
        # How many values are there? (NDJSON, or text after a value)
        dec = json.JSONDecoder()
        i, n, values = 0, len(text), 0
        try:
            while i < n:
                while i < n and text[i] in " \t\r\n":
                    i += 1
                if i >= n:
                    break
                _, j = dec.raw_decode(text, i)
                values += 1
                i = j
        except ValueError:
            return False, None, f"not JSON ({e}); {values} value(s) parse before the failure"
        return False, None, f"{values} JSON values on stdout, not one"


def parse_lines(text: str):
    """(ok, values, why): every line of the text is one JSON value."""
    values = []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    elif lines and lines[-1] != "":
        return False, values, "the last line has no newline (cut)"
    for n, line in enumerate(lines, 1):
        if line == "":
            return False, values, f"line {n} is empty"
        try:
            values.append(json.loads(line))
        except ValueError as e:
            return False, values, f"line {n} does not parse ({e}): {line[:80]!r}"
    return True, values, ""


class Cli:
    """One `nca` binary run on the host with its own HOME (contexts) and, optionally, NCA_SOCKET."""

    def __init__(self, binary: str, home: Path, socket: str | None = None):
        self.binary, self.home, self.socket = binary, Path(home), socket
        self.home.mkdir(parents=True, exist_ok=True)

    def run(self, argv, stdin: bytes | str | None = None, timeout: float = 120, cwd=None, interrupt_after=None) -> Run:
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        if self.socket:
            env["NCA_SOCKET"] = self.socket
        if isinstance(stdin, str):
            stdin = stdin.encode()
        t = time.monotonic()
        # A shell that starts this script in the background leaves SIGINT ignored, and an ignored signal is inherited by a child:
        # the child gets the default again, so that the SIGINT of a followed stream stops it as a person's Ctrl-C does.
        p = subprocess.Popen([self.binary, *argv], stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        timed_out = False
        try:
            if interrupt_after is not None:
                try:
                    out, err = p.communicate(stdin, timeout=interrupt_after)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    p.send_signal(2)  # SIGINT, as a person stopping a stream
                    out, err = p.communicate(timeout=15)
            else:
                out, err = p.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
            timed_out = True
        return Run(argv, p.returncode, out, err, round(time.monotonic() - t, 3), timed_out)


def machine_run(machine: str, argv, stdin=None, timeout: float = 180, interrupt_after=None, binary="nca") -> Run:
    """`nca` inside a machine container (the local socket, as root). With `interrupt_after` the command runs under
    `timeout --preserve-status -s INT N`, so that only this process gets the SIGINT (the daemon is a `nca` too)."""
    prefix = ["timeout", "--preserve-status", "-s", "INT", str(interrupt_after)] if interrupt_after is not None else []
    cmd = ["docker", "exec", "-i", live.container(machine), *prefix, binary, *argv]
    t = time.monotonic()
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if isinstance(stdin, str):
        stdin = stdin.encode()
    timed_out = False
    try:
        out, err = p.communicate(stdin, timeout=(interrupt_after + 30) if interrupt_after is not None else timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        timed_out = True
    secs = round(time.monotonic() - t, 3)
    if interrupt_after is not None and secs >= interrupt_after - 0.5:
        timed_out = True
    return Run(argv, p.returncode, out, err, secs, timed_out)


# ---------------------------------------------------------------- curl against the API


class Api:
    """The admin API with curl, the admin key and the cluster CA, as `nca` uses them."""

    def __init__(self, base: str, workdir: Path):
        self.base = base.rstrip("/")
        self.work = Path(workdir)
        self.work.mkdir(parents=True, exist_ok=True)
        os.chmod(self.work, 0o700)
        self.ca = self.work / "ca.pem"
        self.ca.write_text(live.ca_pem())
        self.hdr = self.work / "headers"
        self.hdr.write_text(f"Authorization: Bearer {live.api_key()}\nX-NCA-API-Version: 3\nContent-Type: application/json\n")
        os.chmod(self.hdr, 0o600)
        self.curl_version = subprocess.run(["curl", "--version"], capture_output=True, text=True).stdout.split("\n")[0]
        self.calls = 0

    def get(self, path: str, timeout=60):
        """(status, body bytes). Same identity as the CLI: the admin key."""
        self.calls += 1
        out = self.work / "body"
        r = subprocess.run(["curl", "-s", "--cacert", str(self.ca), "-H", f"@{self.hdr}", "-o", str(out), "-w", "%{http_code}",
                            "--max-time", str(timeout), self.base + path], capture_output=True, text=True)
        status = int(r.stdout or 0)
        return status, (out.read_bytes() if out.exists() else b"")

    def post(self, path: str, body, timeout=60):
        """A read sent as POST (usage:costs): (status, body bytes)."""
        self.calls += 1
        out = self.work / "body"
        r = subprocess.run(["curl", "-s", "--cacert", str(self.ca), "-H", f"@{self.hdr}", "-X", "POST", "-d", json.dumps(body),
                            "-o", str(out), "-w", "%{http_code}", "--max-time", str(timeout), self.base + path],
                           capture_output=True, text=True)
        return int(r.stdout or 0), (out.read_bytes() if out.exists() else b"")

    def json(self, path: str):
        st, body = self.get(path)
        if st != 200:
            raise RuntimeError(f"GET {path}: {st} {body[:200]!r}")
        return json.loads(body)

    def pages(self, path: str, post_body=None):
        """Every page of a list route, default page size, with the page documents. Returns (merged, pages)."""
        pages, token = [], None
        while True:
            q = path + ("&" if "?" in path else "?") + "page_token=" + token if token else path
            if post_body is None:
                st, body = self.get(q)
            else:
                st, body = self.post(q, post_body)
            if st != 200:
                raise RuntimeError(f"{path}: {st} {body[:200]!r}")
            doc = json.loads(body)
            pages.append(doc)
            token = doc.get("next_page_token")
            if not token:
                break
        merged = {k: v for k, v in pages[0].items() if k not in ("items", "next_page_token")}
        merged["items"] = [i for p in pages for i in p.get("items", [])]
        merged["next_page_token"] = None
        return merged, pages


# ---------------------------------------------------------------- comparing


def typed(v):
    """A JSON value with its types made explicit, so that 1, 1.0 and true differ and key order does not matter."""
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, int):
        return ("int", v)
    if isinstance(v, float):
        return ("float", v)
    if v is None:
        return ("null", None)
    if isinstance(v, str):
        return ("str", v)
    if isinstance(v, list):
        return ("list", [typed(x) for x in v])
    if isinstance(v, dict):
        return ("obj", {k: typed(x) for k, x in sorted(v.items())})
    raise TypeError(type(v))


def scrub(v, keys: set, counter: dict):
    """Remove the named keys at any depth (the fixed list of fields that are ignored); count what was removed."""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k in keys:
                counter[k] = counter.get(k, 0) + 1
                continue
            out[k] = scrub(x, keys, counter)
        return out
    if isinstance(v, list):
        return [scrub(x, keys, counter) for x in v]
    return v


def diff(a, b, path="$", out=None, limit=8):
    """The first differences between two JSON values (a is the CLI's, b the API's)."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if typed(a) == typed(b):
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"{path}.{k}: missing from the CLI output (API: {short(b[k])})")
            elif k not in b:
                out.append(f"{path}.{k}: not in the API body (CLI: {short(a[k])})")
            else:
                diff(a[k], b[k], f"{path}.{k}", out, limit)
            if len(out) >= limit:
                break
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} items in the CLI output, {len(b)} in the API body")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out, limit)
            if len(out) >= limit:
                break
        return out
    out.append(f"{path}: CLI {short(a)} vs API {short(b)}")
    return out


def short(v, n=70):
    s = json.dumps(v, sort_keys=True)
    return s if len(s) <= n else s[: n - 1] + "..."


def shape(v):
    """The kind of a JSON value, for the report: object with keys, array of n, ..."""
    if isinstance(v, dict):
        return "object{" + ",".join(sorted(v)[:6]) + ("..." if len(v) > 6 else "") + "}"
    if isinstance(v, list):
        return f"array[{len(v)}]"
    return type(v).__name__


def load_cluster_key() -> str:
    return live.api_key()
