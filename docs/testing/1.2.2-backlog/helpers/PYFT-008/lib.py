"""PYFT-008, shared pieces of the scripted and the live part: how a connection is seen (`ss`), the bytes of a chunked
log stream and the "leave" cases (break, close, Watch) that run the same way against the scripted endpoint and a
cluster.

Definitions fixed before the first run
  * A connection is "held" while `ss -tan` on this machine lists a socket whose peer is host:port in the state ESTAB or
    CLOSE-WAIT (a socket this process still owns). FIN-WAIT-1/2, LAST-ACK, CLOSING and TIME-WAIT belong to the kernel after
    the process closed the socket, so they are not held.
  * "Released within 2 s of X": the first sample with 0 held sockets is taken at most 2.0 s after X (X is read from
    time.monotonic() right before the call that should release it; samples are about 50 ms apart).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))

HELD = ("ESTAB", "CLOSE-WAIT")
RELEASE_BOUND = 2.0


# -- sockets ------------------------------------------------------------------------------------------------------
def sockets(host: str, port: int) -> list[tuple[str, str]]:
    """(state, local address) of every TCP socket of this machine whose peer is host:port."""
    out = subprocess.run(["ss", "-tanH"], capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[4] == f"{host}:{port}":
            rows.append((fields[0], fields[3]))
    return rows


def held(host: str, port: int) -> int:
    return sum(1 for state, _ in sockets(host, port) if state in HELD)


def release_time(host: str, port: int, t0: float, bound: float = RELEASE_BOUND, step: float = 0.05, only=None):
    """Seconds from ``t0`` (monotonic) to the first sample with 0 held sockets; None when still held after ``bound`` + 1 s.
    Also returns the sockets seen in the last sample. ``only``: a set of local addresses; other sockets are not looked at."""
    while True:
        rows = [r for r in sockets(host, port) if only is None or r[1] in only]
        now = time.monotonic() - t0
        if not any(state in HELD for state, _ in rows):
            return now, rows
        if now > bound + 1.0:
            return None, rows
        time.sleep(step)


# -- a chunked answer made by hand -----------------------------------------------------------------------------------
def log_line(k: int, app_id: str = "web", run_id: str | None = None) -> bytes:
    """One log record of the stream (JSON, UTF-8 as is, ended by \\n). Its message starts with the number k."""
    pad = "x" * (k * 7 % 150) + ("é" if k % 5 == 0 else "") + ("日本" if k % 11 == 0 else "")
    rec = {"timestamp": 1765275243000 + k, "app_id": app_id, "pod_id": "web:0:4711", "stream": "stdout" if k % 3 else "stderr",
           "message": f"{k}:{pad}"}
    if run_id:
        rec.update(run_id=run_id, job_id="job", attempt=1)
    return (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")


def expected_message(k: int) -> str:
    return json.loads(log_line(k))["message"]


@dataclass
class Wire:
    data: bytes
    head_len: int
    chunks: list  # (header_start, data_start, data_end, end) absolute offsets of each chunk
    line_ends: list  # absolute offset just after the "\n" of each line
    term_start: int


def chunked(head: bytes, lines: list[bytes], layout: str) -> Wire:
    """The whole answer: ``head``, the lines in chunks, the terminating chunk. Layouts: A one line per chunk, B 16 lines per
    chunk, C chunks of 700 bytes cut anywhere (a line, or one character, can be split across two chunks)."""
    body = b"".join(lines)
    ends, pos = [], 0
    for line in lines:
        pos += len(line)
        ends.append(pos)  # offset in the body after each line
    if layout == "A":
        pieces = list(lines)
    elif layout == "B":
        pieces = [b"".join(lines[i:i + 16]) for i in range(0, len(lines), 16)]
    elif layout == "C":
        pieces = [body[i:i + 700] for i in range(0, len(body), 700)]
    else:
        raise ValueError(layout)
    out, chunks, bounds = bytearray(head), [], []  # bounds: (body offset where the chunk's data starts, absolute data start)
    consumed = 0
    for piece in pieces:
        header = f"{len(piece):x}\r\n".encode()
        h0 = len(out)
        out += header
        d0 = len(out)
        out += piece
        d1 = len(out)
        out += b"\r\n"
        chunks.append((h0, d0, d1, len(out)))
        bounds.append((consumed, d0))
        consumed += len(piece)
    term = len(out)
    out += b"0\r\n\r\n"

    line_ends = []
    for end in ends:
        # the end of a line is the byte before body offset `end`; its absolute offset is that byte's offset + 1
        b = end - 1
        for (b0, d0), piece in zip(bounds, pieces):
            if b0 <= b < b0 + len(piece):
                line_ends.append(d0 + (b - b0) + 1)
                break
    return Wire(bytes(out), len(head), chunks, line_ends, term)


def head_bytes(cluster_id: str, n: int) -> bytes:
    return (f"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nTransfer-Encoding: chunked\r\n"
            f"X-Request-Id: req_pyft008_{n}\r\nX-NCA-Cluster-Id: {cluster_id}\r\n\r\n").encode()


# -- the "leave" cases -----------------------------------------------------------------------------------------------
class Leave:
    """The cases of PYFT-008 where the caller leaves a stream. ``mk()`` gives a fresh Cluster (and, for the scripted part, a
    fresh endpoint); ``logs(cluster)`` and ``run_logs(cluster)`` open the two follow streams; ``watch(cluster)`` a Watch."""

    def __init__(self, host, say, fail, label, mk, watch_setup=None):
        self.host, self.say, self.fail_, self.label = host, say, fail, label
        self.mk, self.watch_setup = mk, watch_setup
        self.rows = []

    def fail(self, case, why):
        self.fail_(f"{self.label}/{case}", why)

    def row(self, case, **kw):
        self.rows.append({"case": case, **kw})
        self.say(f"  {self.label}/{case}: " + " ".join(f"{k}={v}" for k, v in kw.items()))

    # a case that must end with 0 held sockets within 2 s of t0
    def released(self, case, port, t0, what="released"):
        took, rows = release_time(self.host, port, t0)
        if took is None or took > RELEASE_BOUND:
            self.fail(case, f"{what}: still {sum(1 for s, _ in rows if s in HELD)} socket(s) held {RELEASE_BOUND} s after ({rows})")
        return took

    def _read10(self, it):
        got = []
        for log in it:
            got.append(log)
            if len(got) == 10:
                break
        return got

    # --- leaving a log stream
    def break_temporary(self, name, opener):
        """`for line in cluster.X.logs(..., follow=True): ... break` over a temporary: nothing but the for loop references the
        iterator, so CPython drops it at the `break` (LogStream.__del__ closes the stream)."""
        cluster, port = self.mk()
        with cluster:
            got = []
            for log in opener(cluster):
                got.append(log)
                if len(got) == 10:
                    n = held(self.host, port)
                    if n != 1:
                        self.fail(name, f"before the break {n} socket(s) held, expected 1")
                    t0 = time.monotonic()
                    break
            if len(got) != 10:
                self.fail(name, f"only {len(got)} lines before the stream ended")
                return
            took = self.released(name, port, t0, "after `break` over a temporary")
        self.row(name, lines=len(got), released_after_s=None if took is None else round(took, 3), referenced_by_caller="no (temporary)")

    def break_kept_then_close(self, name, opener):
        """The caller keeps the iterator: a plain `break` does not close it (the stream is still referenced); `it.close()` does."""
        cluster, port = self.mk()
        with cluster:
            it = opener(cluster)
            got = self._read10(it)
            t0 = time.monotonic()
            if len(got) != 10:
                self.fail(name, f"only {len(got)} lines")
                return
            time.sleep(1.0)
            after_break = held(self.host, port)
            t1 = time.monotonic()
            it.close()
            took = self.released(name, port, t1, "after it.close()")
            again = None
            try:
                it.close()
                it.close()
            except Exception as exc:  # noqa: BLE001
                again = f"{type(exc).__name__}: {exc}"
                self.fail(name, f"closing again raised {again}")
            try:
                next(it)
                self.fail(name, "next() after close returned a line")
            except StopIteration:
                pass
            except Exception as exc:  # noqa: BLE001
                self.fail(name, f"next() after close raised {type(exc).__name__}: {exc}")
        self.row(name, lines=len(got), held_1s_after_plain_break_with_kept_iterator=after_break,
                 released_after_close_s=None if took is None else round(took, 3), closed_twice_without_error=again is None)

    def with_exit(self, name, opener):
        cluster, port = self.mk()
        with cluster:
            with opener(cluster) as it:
                got = self._read10(it)
                n = held(self.host, port)
                t0 = time.monotonic()
            if len(got) != 10:
                self.fail(name, f"only {len(got)} lines")
                return
            if n != 1:
                self.fail(name, f"inside the block {n} socket(s) held, expected 1")
            took = self.released(name, port, t0, "after leaving the `with` block")
        self.row(name, lines=len(got), released_after_s=None if took is None else round(took, 3))

    def close_from_other_thread(self, name, opener):
        """A log stream blocked in next() while another thread calls close(): the iteration ends (StopIteration, no error)."""
        cluster, port = self.mk()
        with cluster:
            it = opener(cluster)
            out = {"n": 0, "exc": None, "end": None}

            def run():
                try:
                    for _ in it:
                        out["n"] += 1
                except BaseException as exc:  # noqa: BLE001
                    out["exc"] = f"{type(exc).__name__}: {exc}"
                out["end"] = time.monotonic()

            th = threading.Thread(target=run)
            th.start()
            deadline = time.monotonic() + 15
            while out["n"] < 10 and time.monotonic() < deadline:
                time.sleep(0.02)
            # the loop has taken 10 lines; wait until it is blocked waiting (the script holds the stream open and quiet)
            time.sleep(1.0)
            t0 = time.monotonic()
            it.close()
            th.join(10)
            ended = None if out["end"] is None else out["end"] - t0
            if th.is_alive() or ended is None or ended > RELEASE_BOUND:
                self.fail(name, f"the loop in the other thread ended after {ended} s (alive={th.is_alive()})")
            if out["exc"]:
                self.fail(name, f"the loop raised {out['exc']}")
            took = self.released(name, port, t0, "after close() from a second thread")
        self.row(name, lines_before_close=out["n"], loop_ended_after_s=None if ended is None else round(ended, 3), loop_error=out["exc"],
                 released_after_s=None if took is None else round(took, 3))

    # --- the Watch
    def watch_thread(self, name, mode):
        """A Watch iterated in one thread (`for` or `async for`) and closed from this one."""
        cluster, port = self.mk()
        with cluster:
            w = cluster.watch()
            if self.watch_setup:
                self.watch_setup(cluster, w)
            out = {"events": 0, "exc": None, "end": None, "stop": None}

            def run_sync():
                try:
                    for _ in w:
                        out["events"] += 1
                except BaseException as exc:  # noqa: BLE001
                    out["exc"] = f"{type(exc).__name__}: {exc}"
                out["end"] = time.monotonic()

            def run_async():
                async def main():
                    try:
                        async for _ in w:
                            out["events"] += 1
                    except BaseException as exc:  # noqa: BLE001
                        out["exc"] = f"{type(exc).__name__}: {exc}"

                asyncio.run(main())
                out["end"] = time.monotonic()

            th = threading.Thread(target=run_sync if mode == "sync" else run_async)
            th.start()
            time.sleep(1.5)
            n = held(self.host, port)
            if n != 1:
                self.fail(name, f"before the close {n} socket(s) held, expected 1")
            t0 = time.monotonic()
            w.close()
            th.join(10)
            ended = None if out["end"] is None else out["end"] - t0
            if th.is_alive() or ended is None or ended > RELEASE_BOUND:
                self.fail(name, f"the loop ended after {ended} s (alive={th.is_alive()})")
            if out["exc"]:
                self.fail(name, f"the loop raised {out['exc']}")
            took = self.released(name, port, t0, "after Watch.close() from a second thread")
        self.row(name, loop=mode, events_before_close=out["events"], loop_ended_after_s=None if ended is None else round(ended, 3),
                 loop_error=out["exc"], released_after_s=None if took is None else round(took, 3))

    def watch_with_exit(self, name):
        cluster, port = self.mk()
        with cluster:
            with cluster.watch() as w:
                if self.watch_setup:
                    self.watch_setup(cluster, w)
                n = held(self.host, port)
                if n != 1:
                    self.fail(name, f"inside the block {n} socket(s) held, expected 1")
                t0 = time.monotonic()
            took = self.released(name, port, t0, "after leaving the `with` block of a Watch")
            res = {}
            try:
                next(w)
                self.fail(name, "next() after the block returned an event")
                res["sync"] = "event"
            except StopIteration:
                res["sync"] = "StopIteration"
            except Exception as exc:  # noqa: BLE001
                res["sync"] = f"{type(exc).__name__}"
                self.fail(name, f"next() after the block raised {type(exc).__name__}: {exc}")

            async def one():
                try:
                    await w.__anext__()
                    return "event"
                except StopAsyncIteration:
                    return "StopAsyncIteration"
                except Exception as exc:  # noqa: BLE001
                    return type(exc).__name__

            res["async"] = asyncio.run(one())
            if res["async"] != "StopAsyncIteration":
                self.fail(name, f"await __anext__() after the block gave {res['async']}")
            after = held(self.host, port)
            if after:
                self.fail(name, f"{after} socket(s) held after the iteration calls")
        self.row(name, released_after_s=None if took is None else round(took, 3), next_after_block=res["sync"], anext_after_block=res["async"])

    def watch_same_thread(self, name, mode):
        """close() in the thread that iterates: the next step of the loop ends it."""
        cluster, port = self.mk()
        with cluster:
            w = cluster.watch()
            if self.watch_setup:
                self.watch_setup(cluster, w)
            t0 = time.monotonic()
            w.close()
            if mode == "sync":
                try:
                    next(w)
                    res = "event"
                except StopIteration:
                    res = "StopIteration"
                except Exception as exc:  # noqa: BLE001
                    res = type(exc).__name__
                want = "StopIteration"
            else:
                async def one():
                    try:
                        await w.__anext__()
                        return "event"
                    except StopAsyncIteration:
                        return "StopAsyncIteration"
                    except Exception as exc:  # noqa: BLE001
                        return type(exc).__name__

                res = asyncio.run(one())
                want = "StopAsyncIteration"
            ended = time.monotonic() - t0
            if res != want:
                self.fail(name, f"after close() the next step gave {res}, expected {want}")
            if ended > RELEASE_BOUND:
                self.fail(name, f"the step after close() took {ended:.3f} s")
            took = self.released(name, port, t0, "after Watch.close() in the same thread")
        self.row(name, loop=mode, step_after_close=res, step_took_s=round(ended, 3), released_after_s=None if took is None else round(took, 3))

    def watch_close_twice(self, name):
        cluster, port = self.mk()
        with cluster:
            w = cluster.watch()
            if self.watch_setup:
                self.watch_setup(cluster, w)
            t0 = time.monotonic()
            w.close()
            took = self.released(name, port, t0, "after the first close()")
            err = None
            try:
                w.close()
                w.close()
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                self.fail(name, f"a second close() raised {err}")
            time.sleep(0.5)
            after = held(self.host, port)
            if after:
                self.fail(name, f"{after} socket(s) held after the second close()")
            try:
                next(w)
                self.fail(name, "next() after close returned an event")
            except StopIteration:
                pass
        self.row(name, released_after_first_close_s=None if took is None else round(took, 3), second_and_third_close_error=err,
                 held_after_second_close=after)
