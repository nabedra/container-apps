# PYEDGE-011: expectations, written before the run

Record (frozen): `apps.logs`, `apps.logs(follow=True)` and `crons.runs.logs` yield records one at a time as they arrive: the first record is
yielded before the rest of the stream has arrived, and the memory of the SDK stays bounded by the longest line plus a fixed buffer. Lines up to
16 KiB are yielded whole. A stream that sends more than 16 MiB without a line end raises `TransportError` without the SDK holding more than
16 MiB plus the buffer. Live: a container writes 512 MiB of 100-byte numbered lines at about 2 MiB/s while `apps.logs(follow=True)` iterates;
every line is yielded in order (count equals the lines written), the `tracemalloc` peak stays under 32 MiB, the first record arrives within 2 s
of the call. Scripted HTTPS endpoint: a 16 KiB line arrives whole; 64 MiB without a line end raises `TransportError` with a peak under 40 MiB.
Negative control: a build that reads the whole body before splitting it exceeds the bound.

## Reading

- Reading table of the backlog README: `/v2` is `/v3`; `crons.runs.logs` is `jobs.runs.logs(run_id)` (`GET /v3/runs/{id}/logs`); `apps.logs` is
  `apps.logs(app_id)` (`GET /v3/apps/{id}/logs`). The table has no other name that the record uses. The record's "records" are the SDK's `Log`
  objects; its "line" on the wire is one NDJSON line (one JSON object and `\n`), the unit that `MAX_LINE` (16 MiB, `_transport.py:114`) limits.
  A "16 KiB line" is read as a record whose message is 16,384 bytes (the wire line is a little longer, 16,4xx bytes).
- Bounds, fixed here: the 32 MiB bound is 33,554,432 bytes and the 40 MiB bound 41,943,040 bytes of the `tracemalloc` peak of the whole
  process that iterates (`tracemalloc.start()` with 1 frame before the `Cluster` is built, `reset_peak()` just before the call, the peak read
  after the last record; the process also holds the `Cluster` and the interpreter objects, which count). The iteration keeps no record: it keeps
  the running number only.
- "Equal" for a line: the message is exactly the 12 digits of the number, one space and 86 `x` (99 characters), and the numbers are 1, 2, 3, ...
  with no gap, no repeat and no swap.
- 512 MiB is 536,870,912 bytes: the writer writes 5,368,710 lines of 100 bytes (536,871,000 bytes), the first whole line count above 512 MiB.
  2 MiB/s is 20,971.52 lines/s on an absolute schedule. "About 2 MiB/s" is judged as: the writer's own average between 1.8 and 2.2 MiB/s.

## What the contract promises at 2 MiB/s (said before the run)

`docs/api/v3.md` (the paragraph that starts "`/logs` reads the output Docker keeps"): `nca` keeps at most 50 MiB of log per container in
rotated `json-file` files that drop the oldest output first and `/logs` returns the newest output; lines of one stream keep their order; "a follow
that falls behind a container writing tens of megabytes a second can miss output when the files rotate". So the one named case of lost output is a
follower that falls behind a writer of tens of MB/s. 2 MiB/s is about a tenth of that and the document names no loss for it: a follower that reads
at least as fast as the container writes is promised every line, in order. A follower that is slower than the writer is not promised anything past
the retained window (10 MB files, 5 of them: about 287,972 of these lines, or about 14 s of this writer; measured by a calibration read, see the note).
The `json-file` line of one of these records is about 170 bytes (`{"log":"<99 chars>\n","stream":"stdout","time":"<30 chars>"}` and LF), so
5,368,710 lines make about 913 MB of log, 10 MB per file: the follow passes about 90 rotations, not about ten (observed from the inode of the
current file, once a second; a file lasts about 2.8 s, so none can be missed).

## Scripted part (`scripted.py`, `client.py`)

The endpoint of `helpers/shared/endpoint.py` runs in the checking process; each client runs in its own process (so that `tracemalloc` of the client
does not count the server), `NCA_SDK_SRC` selects the SDK. Each scenario is run on the three calls: `apps.logs(follow=True)`, `apps.logs()` and
`jobs.runs.logs()`.

- S1 gate: the server sends 3 records, then holds the answer until the client has its first record (the client sets a flag the server polls; the
  server gives up after 6 s). Expected: the first record is yielded less than 2 s after the call, the server saw the client's flag (not its own time
  out), the client then gets all 203 records in order and the stream ends (for the follow, the server ends the body 0.5 s after the last record).
- S2 bounded: 400,000 records (about 170 bytes each on the wire, about 68 MB) streamed in chunks of 200 lines, nothing stored by the client.
  Expected: 400,000 records in order, peak under 32 MiB, and the peak of this run not more than 4 MiB above the peak of a run of 40,000 records
  (memory does not grow with the log). Deliberate allocation: the same iteration that keeps every record of a 200,000-record stream (a list) must
  show a peak above 32 MiB (this shows that the measurement sees an allocation).
- S3 whole line: a record whose message is 16,384 bytes arrives equal, between two ordinary records: (a) the line in one write, (b) the line in
  writes of 7 bytes (each its own TLS record, no pause), (c) the line in HTTP chunks of 13 bytes each in writes of 5 bytes. Expected: 3 records, the
  middle one equal to the sent message, no exception. Extra: a record of 1 MiB and one whose wire line is exactly 16 MiB are yielded whole.
- S4 no line end: the server sends the head and then 64 MiB of `x` inside an NDJSON line that never ends (chunks of 64 KiB, then ends the body
  cleanly if the client is still there). Expected: the call raises exactly `TransportError` (not a subclass), the `tracemalloc` peak is under
  40 MiB, and the SDK read at most 16 MiB plus 1 MiB from the socket (`_Conn.received`; `MAX_LINE` is checked after each read, and the limit
  of 16 MiB counts body bytes), reported next to the number of bytes the server managed to send (socket buffers make this larger; not judged). The
  records before the long line are yielded first.

## Live part (`live_check.py`, `follow.py`)

Cluster of four Docker machines (controllers m1, m2, m4, worker m3) on `nca-99c364ed`, inner Docker `json-file`, the writer image of `image/`. The
client of `follow.py` runs on the WSL host, attached to a controller that is not the machine of the pod when there is one, in its own process.

- L1 follow: the follower opens `apps.logs("pyedge011", follow=True)` with the writer still waiting; the writer is started by a trigger sent when
  `logs()` has returned. Expected: the first record within 2 s of the call (taken before the call; includes the trigger and the writer's first
  line); every number from 1 to 5,368,710 once, in order: 0 gaps, 0 repeats, 0 swaps, 0 unequal messages, count 5,368,710 equal to the writer's own
  count; `tracemalloc` peak under 32 MiB; the writer's average between 1.8 and 2.2 MiB/s; the follower's progress (every 5 s) shows records arriving
  while the writer writes (the stream is open the whole time), and its lag behind the writer is reported. Host disk: `/mnt/c` free stays above
  40 GB at every sample (every 5 s; the writer is stopped when it falls below 41 GB). The container's log files stay at most 50 MiB (52,428,800 bytes)
  at every 5 s sample (the cap of the product, observed, not a sentence of this record).
- L2 retained log after the writer has ended: `apps.logs("pyedge011")` first record within 2 s of the call; the numbers ascend by 1 and the last is
  5,368,710; the count is what the files retain (reported; about 287,972); peak under 32 MiB. The same read keeping the records (deliberate
  allocation) must show a peak above 32 MiB.
- L3 run logs: a manual job prints 100 numbered lines, sleeps 40 s and prints 100 more. With the run `running`, `jobs.runs.logs(run_id, follow=True)`
  opened 3 s after the lines: the first record within 2 s of the call, while the run is still running (the second 100 lines have not been written);
  the 200 lines arrive in order (the stream ends when the container ends, or after 90 s). `jobs.runs.logs(run_id)` of the finished run afterwards
  has the same 200 lines.
- Values of a failed expectation are reported as they are. A follower that falls behind (lag above the retained window) and loses lines is a result
  of this run, not repaired by a second run, unless the harness itself failed.

## Negative control

A copy of the SDK with one change in `Stream.__next__` (`_transport.py`): the one read step reads the whole body to its end (`b"".join(...)` of
`self._reader.read(...)` until it returns `b""`) before the lines are split. It must fail: S1 (first record not within 2 s: the server's gate times out),
S2 (peak above 32 MiB), S4 (peak above 40 MiB, after 64 MiB were read), and the live follow (no first record within 2 s, and the `tracemalloc`
peak above 32 MiB inside the first minute; the follower is then cancelled and the writer stopped). The scripted part runs on the copy in full; the live
control is a follow of a second app (`pyedge011-c`) with the same writer, cancelled when the peak passes 32 MiB or after 90 s.

## Second attempt (written before the second run; binary `nca-2b0f1eaa`, SDK at `2b0f1eaa` after merging `origin/backlog/1.2.2`)

No expectation, bound, count or definition of "equal" changes: every line in order with the count equal to the lines written (5,368,710), a
`tracemalloc` peak under 32 MiB, the first record within 2 s of the call, the 16 KiB line whole, 64 MiB without a line end raising
`TransportError` with a peak under 40 MiB, the negative control exceeding the bound. Everything above stands as written.

What the contract promises at this rate (`docs/api/v3.md:81`, the `/logs` paragraph as changed by #387): at most 50 MiB per container in rotated
files; "a follow can miss output when it falls behind the container by more than one file" (Docker's own reader skips the files in between when
the container's log has rotated more than once since it ended the file it read); one file is 10 MB of Docker's log; "for 100-byte lines at 2
MiB/s, about 59,000 lines or 2.8 seconds"; the lines on their way let the client fall "somewhat further behind than that (about twice as far was
measured)"; and "a follow that reads more slowly than the container writes for longer than that loses output". So at 2 MiB/s (20,971.52 lines/s)
the document promises every line, in order, to a follow that keeps up with the writer, and promises nothing to one that reads more slowly for
longer than about 5.6 s (twice 2.8 s). The measured claim of #387 is that the SDK reads 1.83 to 1.95 times faster with `tracemalloc` on than before;
whether that is fast enough here (the first attempt's reader ran at 9.7k to 20.6k lines/s against 20.97k written, at load 10 to 25) is what
this run measures; a lost line is reported as it is, with the reader's and the writer's rates.

Changes of the harness, each only where the fixed product differs from what the script assumed, none of them an expectation:
- `mutate.py`: the first attempt's mutation replaced `data = self._reader.read(deadline)` in `Stream.__next__`; at `2b0f1eaa` that step is
  `more = self._reader.read_into(pending, deadline)` (`_transport.py:899`, it appends what has arrived to `pending`). The same idea is ported:
  the copy repeats `read_into` until the body ends (the whole body is in `pending` before any line is split); the `MAX_LINE` check stays where it is.
- `run.sh`: new raw data goes under `evidence/assets/PYEDGE-011/rerun/`; `NCA_BIN` defaults to `~/nca123/rel/nca-2b0f1eaa`; before each counted part
  the script waits until the 1-minute load average is below 8 (every 30 s, up to 30 minutes, then runs anyway and says so).
- `client.py` patches `_Conn.__init__` and reads `_Conn.received`: both exist at `2b0f1eaa` (`_transport.py:451`, `:459`), unchanged.
