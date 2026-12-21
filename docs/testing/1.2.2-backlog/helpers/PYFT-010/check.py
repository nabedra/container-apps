#!/usr/bin/env python3
"""PYFT-010: a watch raises CursorExpiredError on a trimmed cursor (Python SDK, 1.2.2).

    python3 check.py --recording daemon-recording.json [--out DIR] [--runs 20]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone.

A scripted HTTPS endpoint (shared/endpoint.py) answers GET /v3/events from a script with a floor
(the oldest retained event) that the check can raise. A cursor C with C + 1 < floor gets the 410
answer whose body is the one recorded from a real daemon (record.py): its status, its JSON shape,
and its message sentence, with only the two numbers (the cursor asked and the oldest retained
event) substituted. Any other cursor gets an NDJSON event stream whose event lines have the shape
of an event recorded from the daemon. A request without a cursor gets a stream "from now": the
header X-NCA-Event-Cursor = HEAD and one event after HEAD, so a watch that restarts from the newest
event is seen yielding it.

Expectations come from the record, not from the SDK source.

  new watch   floor F, cursor C below it (C + 1 < F; C = 0 on some runs): cluster.watch(cursor=C)
              returns; the first next() / __anext__ raises CursorExpiredError within 2 s of the
              call of watch(); the error is not NotFoundError, has status 410 and code
              cursor_expired, carries the message sentence of the recording with C in it; no event
              is yielded; the endpoint saw exactly one GET /v3/events (cursor C) and no later one.
              Done with next() / await __anext__ and again with a for / async for loop.
  reconnect   a watch from cursor C is served 3 events (C+1..C+3); the floor is raised above C+3
              0.2 s later; the stream is cut at 0.5 s without a terminating chunk. Iterating with
              for / async for yields exactly C+1, C+2, C+3 and then raises CursorExpiredError
              naming C+3; the endpoint saw GET cursor=C then GET cursor=C+3 (answered 410) and no
              third request; no event past the gap was yielded.
  baseline    (single runs, show that the script does not answer 410 to everything) cursor F-1 is
              accepted and yields the event F, cursor F-2 is expired; a cut with the floor not
              raised resumes with cursor C+3 and yields C+4.

20 runs of each of the four combinations (new watch and reconnect, sync and async). Exit 0 when
every check holds.
"""

import argparse
import asyncio
import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, stream, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- the recording -------------------------------------------------------------------------------
class Recording:
    SENTENCE = re.compile(r"cursor (\d+) is older than the oldest retained event (\d+)")

    def __init__(self, path: Path):
        doc = json.loads(path.read_text(encoding="utf-8"))
        gone = [a for a in doc["answers"] if a["status"] == 410]
        samples = doc.get("sample_event_lines") or []
        if not gone or not samples:
            raise SystemExit("the recording has no 410 answer or no event line")
        self.status = gone[0]["status"]
        self.raw = gone[0]["body"]
        self.match = self.SENTENCE.search(self.raw)
        if not self.match:
            raise SystemExit("the recorded body does not contain the cursor / oldest event sentence")
        self.cursor, self.oldest = (int(g) for g in self.match.groups())
        self.envelope = json.loads(self.raw)["error"]
        self.event = json.loads(samples[0])
        self.content_type = gone[0]["headers"].get("content-type")

    def body(self, cursor: int, oldest: int) -> bytes:
        """The recorded body with only the two numbers of the sentence replaced."""
        start, end = self.match.span()
        text = self.raw[:start] + f"cursor {cursor} is older than the oldest retained event {oldest}" + self.raw[end:]
        return text.encode()

    def sentence(self, cursor: int, oldest: int) -> str:
        message = self.envelope["message"]
        return message.replace(self.match.group(0), f"cursor {cursor} is older than the oldest retained event {oldest}")

    def event_line(self, event_id: int, cluster_id: str) -> dict:
        line = dict(self.event)
        line["id"] = event_id
        line["cursor"] = event_id
        line["cluster_id"] = cluster_id
        return line


# -- the scripted answer -------------------------------------------------------------------------
class Script:
    """The state of the endpoint's /v3/events answers; one per endpoint."""

    def __init__(self, ep: Endpoint, rec: Recording):
        self.ep, self.rec = ep, rec
        self.floor = 1
        self.head = 10_000
        self.raise_to = None  # a floor to raise after the first stream's events (reconnect runs)
        self.raised_at = None
        self.answers: list[tuple] = []  # (request.at, target, label)
        self.first_stream = True
        ep.on("GET", "/v3/events", self.answer)

    def reset(self, floor: int, raise_to: int | None = None):
        self.ep.clear()
        self.ep.on("GET", "/v3/events", self.answer)
        self.floor, self.raise_to, self.raised_at, self.first_stream = floor, raise_to, None, True
        self.answers.clear()

    def events(self, first: int, count: int):
        return [self.rec.event_line(first + n, self.ep.cluster_id) for n in range(count)]

    def answer(self, request):
        q = parse_qs(request.query)
        cursor = int(q["cursor"][0]) if "cursor" in q else None
        if cursor is None:
            reply = stream(self.events(self.head + 1, 1), end=False, hold=0.5)
            reply.headers = {"X-NCA-Event-Cursor": str(self.head)}
            self.answers.append((request.at, request.target, f"stream from now, header {self.head}, event {self.head + 1}"))
            return reply
        if cursor + 1 < self.floor:
            self.answers.append((request.at, request.target, f"410 recorded body (floor {self.floor})"))
            return ok(self.rec.body(cursor, self.floor), status=self.rec.status)
        reply = stream(self.events(cursor + 1, 3), end=False, hold=0.5)
        self.answers.append((request.at, request.target, f"stream events {cursor + 1}..{cursor + 3}, cut after 0.5 s"))
        if self.raise_to is not None and self.first_stream:
            self.first_stream = False
            threading.Timer(0.2, self._raise).start()
        return reply

    def _raise(self):
        self.floor = self.raise_to
        self.raised_at = time.time()

    def requests(self):
        return [r for r in self.ep.log if r.path == "/v3/events"]


# -- driving a watch -----------------------------------------------------------------------------
class Outcome:
    def __init__(self):
        self.ids: list[int] = []
        self.error: BaseException | None = None
        self.ended = False
        self.t_watch = 0.0  # seconds from the call of watch() until watch() returned
        self.t_raise = 0.0  # seconds from the call of watch() until the iteration raised
        self.watch = None


def drive_sync(cluster, cursor, how, stop_after=None, budget=8.0) -> Outcome:
    out = Outcome()
    start = time.monotonic()
    try:
        w = cluster.watch(cursor=cursor)
    except Exception as exc:  # noqa: BLE001
        out.error, out.t_raise = exc, time.monotonic() - start
        return out
    out.watch = w
    out.t_watch = time.monotonic() - start
    timer = threading.Timer(budget, w.close)
    timer.start()
    try:
        if how == "next":
            out.ids.append(next(w).id)
        else:
            for event in w:
                out.ids.append(event.id)
                if stop_after is not None and event.id > stop_after:
                    break
            else:
                out.ended = True
    except StopIteration:
        out.ended = True
    except Exception as exc:  # noqa: BLE001
        out.error = exc
    finally:
        timer.cancel()
        out.t_raise = time.monotonic() - start
    return out


async def drive_async(cluster, cursor, how, stop_after=None, budget=8.0) -> Outcome:
    out = Outcome()
    start = time.monotonic()
    try:
        w = cluster.watch(cursor=cursor)
    except Exception as exc:  # noqa: BLE001
        out.error, out.t_raise = exc, time.monotonic() - start
        return out
    out.watch = w
    out.t_watch = time.monotonic() - start
    timer = threading.Timer(budget, w.close)
    timer.start()
    try:
        if how == "next":
            out.ids.append((await w.__anext__()).id)
        else:
            async for event in w:
                out.ids.append(event.id)
                if stop_after is not None and event.id > stop_after:
                    break
            else:
                out.ended = True
    except StopAsyncIteration:
        out.ended = True
    except Exception as exc:  # noqa: BLE001
        out.error = exc
    finally:
        timer.cancel()
        out.t_raise = time.monotonic() - start
    return out


def run(flavour, cluster, cursor, how, stop_after=None) -> Outcome:
    if flavour == "sync":
        return drive_sync(cluster, cursor, how, stop_after)
    return asyncio.run(drive_async(cluster, cursor, how, stop_after))


def after_error(flavour, out: Outcome):
    """One more step on a watch that raised. The record forbids a silent resume: the step must not
    yield an event (and must not open a connection: the caller checks the request log). Returns
    (kind, text): "stop" (StopIteration / StopAsyncIteration), "again" (the same error raised
    again), "event" or "other"; the last two fail the run."""
    if out.watch is None:
        return "other", "no watch object"
    try:
        if flavour == "sync":
            event = next(out.watch)
        else:
            event = asyncio.run(out.watch.__anext__())
        return "event", f"yielded event {event.id}"
    except (StopIteration, StopAsyncIteration):
        return "stop", None
    except errors.CursorExpiredError:
        return "again", None
    except Exception as exc:  # noqa: BLE001
        return "other", f"raised {type(exc).__name__}"


LATER: dict = {}


def note_later(group, flavour, out, v, label):
    kind, text = after_error(flavour, out)
    LATER[(group, kind)] = LATER.get((group, kind), 0) + 1
    if kind in ("event", "other"):
        v.fail(label, f"a later step {text}")


# -- the checks ----------------------------------------------------------------------------------
class Verdicts:
    def __init__(self):
        self.failures: list[str] = []
        self.rows: list[tuple] = []

    def fail(self, label, why):
        self.failures.append(f"{label}: {why}")
        print(f"FAIL {label}: {why}")


def describe(error) -> str:
    return "none" if error is None else f"{type(error).__name__}"


def check_expired(v: Verdicts, label, out: Outcome, script: Script, cursor, floor, limit_s=None):
    """The error half common to every run: class, status, code, the recorded sentence naming the cursor."""
    error = out.error
    if error is None:
        v.fail(label, f"no error raised (yielded {out.ids}, ended {out.ended})")
        return False
    good = True
    if not isinstance(error, errors.CursorExpiredError):
        v.fail(label, f"raised {type(error).__module__}.{type(error).__name__}: {error}")
        return False
    if isinstance(error, errors.NotFoundError):
        v.fail(label, "the error is a NotFoundError")
        good = False
    if getattr(error, "status", None) != 410 or getattr(error, "code", None) != "cursor_expired":
        v.fail(label, f"status {getattr(error, 'status', None)}, code {getattr(error, 'code', None)}")
        good = False
    sentence = script.rec.sentence(cursor, floor)
    if sentence not in str(error) or str(cursor) not in str(error):
        v.fail(label, f"message {str(error)!r} lacks the recorded sentence {sentence!r}")
        good = False
    return good


def new_watch_runs(v, ep, cluster, script, flavour, how, runs):
    for i in range(runs):
        floor = 100 + 13 * i
        cursor = 0 if i % 5 == 4 else floor - 2 - (i % 4) * 2  # C + 1 < F every time
        label = f"new-watch {flavour} {how} run {i + 1} (cursor {cursor}, floor {floor})"
        script.reset(floor)
        out = run(flavour, cluster, cursor, how)
        ok_error = check_expired(v, label, out, script, cursor, floor)
        if out.ids:
            v.fail(label, f"yielded events {out.ids}")
        if out.t_raise >= 2.0:
            v.fail(label, f"raised after {out.t_raise:.3f} s")
        note_later(f"new-watch {flavour} {how}", flavour, out, v, label)
        time.sleep(0.15)
        reqs = script.requests()
        wanted = [(cursor, "true")]
        got = [(int(parse_qs(r.query)["cursor"][0]), parse_qs(r.query).get("follow", [""])[0]) for r in reqs if "cursor" in parse_qs(r.query)]
        if len(reqs) != 1 or got != wanted:
            v.fail(label, f"requests to /v3/events: {[r.target for r in reqs]}")
        v.rows.append((f"new-watch {flavour} {how}", i + 1, cursor, floor, describe(out.error), len(out.ids),
                       f"{out.t_watch * 1000:.1f}", f"{out.t_raise * 1000:.1f}", len(reqs), ok_error))
        dump_requests(v, f"new-watch {flavour} {how} run {i + 1}", script)


def reconnect_runs(v, ep, cluster, script, flavour, runs):
    how = "for" if flavour == "sync" else "async for"
    for i in range(runs):
        cursor = 10 + i
        raised = 1000 + 7 * i
        script.head = raised + 500
        label = f"reconnect {flavour} {how} run {i + 1} (cursor {cursor}, floor raised to {raised})"
        script.reset(1, raise_to=raised)
        script.head = raised + 500
        out = run(flavour, cluster, cursor, "loop", stop_after=cursor + 3)
        want = [cursor + 1, cursor + 2, cursor + 3]
        good = check_expired(v, label, out, script, cursor + 3, raised)
        if out.ids != want:
            v.fail(label, f"yielded {out.ids}, expected {want}")
        past = [n for n in out.ids if n > cursor + 3]
        if past:
            v.fail(label, f"yielded events {past} past the gap")
        note_later(f"reconnect {flavour} {how}", flavour, out, v, label)
        time.sleep(0.3)
        reqs = script.requests()
        cursors = [parse_qs(r.query).get("cursor", [None])[0] for r in reqs]
        if cursors != [str(cursor), str(cursor + 3)]:
            v.fail(label, f"cursors asked {cursors}, expected {[str(cursor), str(cursor + 3)]}")
        elif script.raised_at is None or reqs[1].at <= script.raised_at:
            v.fail(label, "the reconnect request was not made after the floor was raised")
        v.rows.append((f"reconnect {flavour} {how}", i + 1, cursor, raised, describe(out.error), len(out.ids),
                       "", f"{out.t_raise * 1000:.1f}", len(reqs), good))
        dump_requests(v, f"reconnect {flavour} {how} run {i + 1}", script)


def baselines(v, ep, cluster, script):
    # cursor F-1 is accepted, F-2 is expired (the daemon refuses when cursor + 1 < oldest)
    script.reset(100)
    out = run("sync", cluster, 99, "next")
    if out.error is not None or out.ids != [100]:
        v.fail("baseline cursor F-1", f"error {out.error!r}, yielded {out.ids}, expected [100]")
    out.watch.close()
    script.reset(100)
    out = run("sync", cluster, 98, "next")
    check_expired(v, "baseline cursor F-2", out, script, 98, 100)
    # a cut with the floor not raised resumes from the last event
    script.reset(1)
    out = run("sync", cluster, 20, "loop", stop_after=23)
    if out.error is not None or out.ids[:4] != [21, 22, 23, 24]:
        v.fail("baseline resume", f"error {out.error!r}, yielded {out.ids}, expected 21..24")
    cursors = [parse_qs(r.query).get("cursor", [None])[0] for r in script.requests()]
    if cursors[:2] != ["20", "23"]:
        v.fail("baseline resume", f"cursors asked {cursors}")
    out.watch.close()
    print(f"baselines: F-1 accepted, F-2 expired, resume after a cut asked cursors {cursors[:2]}")


def dump_requests(v, name, script):
    first = script.ep.log[0].at if script.ep.log else 0
    for n, (at, target, answered) in enumerate(script.answers, 1):
        v.requests.append((name, n, f"{(at - first) * 1000:.0f}", target, answered))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--recording", required=True)
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-010"))
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    rec = Recording(Path(args.recording))
    print(f"recording: HTTP {rec.status}, body {rec.raw.strip()}")
    v = Verdicts()
    v.requests = []
    with Endpoint() as ep:
        script = Script(ep, rec)
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            baselines(v, ep, cluster, script)
            for flavour in ("sync", "async"):
                for how in ("next", "loop"):
                    new_watch_runs(v, ep, cluster, script, flavour, "next" if how == "next" else "loop", args.runs)
            for flavour in ("sync", "async"):
                reconnect_runs(v, ep, cluster, script, flavour, args.runs)
    summary = {}
    for row in v.rows:
        group = summary.setdefault(row[0], {"runs": 0, "raised": 0, "yielded": 0, "max_ms": 0.0})
        group["runs"] += 1
        group["raised"] += row[4] == "CursorExpiredError" and row[9] is True
        group["yielded"] += row[5]
        group["max_ms"] = max(group["max_ms"], float(row[7]))
    for name, g in summary.items():
        print(f"{name}: {g['runs']} runs, {g['raised']} raised CursorExpiredError as expected, events yielded {g['yielded']}, slowest raise {g['max_ms']:.0f} ms")
    for (name, kind), n in sorted(LATER.items()):
        print(f"{name}: one more step after the error: {kind} x{n}")
    with open(out_dir / "runs.tsv", "w", encoding="utf-8") as handle:
        handle.write("scenario\trun\tcursor\tfloor\terror\tevents_yielded\twatch_returned_ms\traised_ms\trequests\terror_ok\n")
        for row in v.rows:
            handle.write("\t".join(str(c) for c in row) + "\n")
    with open(out_dir / "requests.tsv", "w", encoding="utf-8") as handle:
        handle.write("run\trequest\tms_after_first_request\ttarget\tscripted_answer\n")
        for row in v.requests:
            handle.write("\t".join(str(c) for c in row) + "\n")
    print(f"{'PASS' if not v.failures else 'FAIL'}: {len(v.failures)} failures")
    return 1 if v.failures else 0


if __name__ == "__main__":
    sys.exit(main())
