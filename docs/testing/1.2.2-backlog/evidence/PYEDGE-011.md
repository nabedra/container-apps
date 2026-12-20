# PYEDGE-011: long log streams in bounded memory

Second and last attempt. Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYEDGE-011` after merging `origin/backlog/1.2.2` (`c405ce67`); its git tree id, `00023e3f4827141acbd919a65d92991bd31fd9e2`, is the same as that of `sdk/python/src` at `2b0f1eaa` (the commit the binary was built from), and `daemon/src` does not differ between `2b0f1eaa` and the branch. The checking commit was `751580cd` (helpers only) before any run; `git diff` of `sdk` and `daemon` was empty after every run. Daemon: `~/nca123/rel/nca-2b0f1eaa`, `nca 1.2.2`, sha256 begins `98e439d5fe407ab1` (read on machine m1 of the cluster by the check). Python 3.14.4 and OpenSSL 3.5.5 on the WSL host. Live topology: 4 Docker machines (controllers m1, m2, m4, worker m3), inner Docker `json-file`; the writer pod ran on m1 and the reader was attached to m2. The container's `HostConfig.LogConfig` was `{"Type":"json-file","Config":{"max-file":"5","max-size":"10m"}}` (`daemon/src/docker.rs:50-51`, `:75`).

Expectations: `helpers/PYEDGE-011/expectations.md`, written before the runs; its section "Second attempt" says that no expectation, bound or definition changed and lists the three changes of the harness (below). Raw output of this attempt: `assets/PYEDGE-011/rerun/{scripted,live,control-scripted,control-live}/` (`run.log`, `*.json`, `progress-*.tsv`, `samples.tsv`, `writer-progress.txt`, `mutant.diff`). The first attempt's data stays in `assets/PYEDGE-011/{scripted,live,control-scripted,control-live}/`.

Rerun: `bash helpers/PYEDGE-011/run.sh scripted`, then (cluster up with `live prepare`, `live enroll`, `helpers/PYEDGE-011/image.sh`) `run.sh live`, then `run.sh control-scripted` and `run.sh control-live`. Environment: `LIVE_PREFIX=nca-bl-pyedge011 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t12 NCA_BIN=~/nca123/rel/nca-2b0f1eaa`. The control run builds a copy of the SDK (`mutate.py`), no Rust build.

## Reading

README reading table: `/v2` is `/v3`; `crons.runs.logs` is `jobs.runs.logs(run_id)`. Nothing else in the table applies. The record's three calls are `apps.logs(follow=True)`, `apps.logs()` and `jobs.runs.logs()`. The unit the SDK limits is one NDJSON line on the wire (`MAX_LINE`, `_transport.py:114`, 16 MiB). The record's "about ten rotations" is not what the setup makes (a 100-byte line is about 170 bytes of `json-file` log): the follow passed 91 rotations (inode of the current file, 1 s samples).

## What the contract promises at 2 MiB/s (said before the run)

`docs/api/v3.md:81` (the `/logs` paragraph as changed by #387): at most 50 MiB of log per container in rotated files; "a follow can miss output when it falls behind the container by more than one file" (Docker's reader skips the files in between when the log rotated more than once since it ended the file it read); for 100-byte lines at 2 MiB/s one file is about 59,000 lines or 2.8 s; the client may fall about twice as far behind (measured) before output is lost; "a follow that reads more slowly than the container writes for longer than that loses output". So for 20,971.52 lines/s the document promises every line in order to a follow that keeps up with the writer, and nothing to one that reads more slowly for longer than about 5.6 s. #387 states that the SDK reads 1.83 to 1.95 times faster with `tracemalloc` on than before; whether that suffices on this host is what the live part measures.

## Changes of the harness (each listed before the run; none is an expectation)

- `mutate.py`: the first attempt's mutation replaced `data = self._reader.read(deadline)`; at `2b0f1eaa` the step is `more = self._reader.read_into(pending, deadline)` (`_transport.py:899`). Ported to the same idea: the copy repeats `read_into` until the body ends, so the whole body is in `pending` before any line is split; the `MAX_LINE` check (`:892`) stays where it is (`assets/PYEDGE-011/rerun/control-scripted/mutant.diff`, 3 lines).
- `run.sh`: new data goes under `assets/PYEDGE-011/rerun/`; `NCA_BIN` defaults to `nca-2b0f1eaa`; before each counted part it waits until the 1-minute load average is below 8.
- `client.py` needed no change (`_Conn.__init__` and `_Conn.received` exist at `_transport.py:451`, `:459`).

## Scripted part (`scripted.py`, `client.py`, `wire.py`)

Scripted HTTPS endpoint (`helpers/shared/endpoint.py`, test CA), one client process per scenario, the calls `apps.logs(follow=True)`, `apps.logs()` and `jobs.runs.logs()`, each scenario 3 times. 57 of 57 expectation lines held (`rerun/scripted/run.log`). Load average 2.33 at the start (15:12:34), 3.88 at the end.

- S1, first record before the rest: the first record was yielded 0.057 s (`apps.logs(follow=True)`), 0.053 s (`apps.logs`) and 0.054 s (`jobs.runs.logs`) after the call; the server's gate waited 0.005 s (not its 6 s); then 203 of 203 records in order. True.
- S2, bounded memory: 400,000 records in order, 73.6 MB on the wire (84.0 MB the run form), nothing kept: `tracemalloc` peak 0.38 MiB in all 3 calls; the same peak (0.38 MiB) with 40,000 records. Keeping every record of a 200,000-record stream: 65.15, 65.14 and 73.35 MiB (the measurement sees an allocation). True.
- S3, whole line: a message of exactly 16,384 bytes (wire line 16,468 bytes; 16,494 for the run form) arrived equal between two ordinary records when sent in one write, in writes of 7 bytes, and in HTTP chunks of 13 bytes written 5 bytes at a time: 9 of 9. A 1 MiB message and a wire line of exactly 16 MiB arrived whole, 6 of 6. True.
- S4, no line end: 2 ordinary records, then a line that never ends (64 MiB of body offered): exactly `TransportError` ("sent a line that is too long") in 3 of 3, after the 2 records; `tracemalloc` peak 18.05 MiB (limit 40); the SDK read 16.02 MiB from the socket and closed it (the server's `sendall` got 20.5 to 21.4 MB into the socket buffers before the reset; not judged). Extra: a line of 16 MiB + 256 KiB that does end raises `TransportError` too (peak 17.85 MiB, 16.06 MiB read). True. "No more than 16 MiB plus the buffer": peak 18.05 MiB, 16 MiB plus 2.05 MiB.

## Live part

Writer (`helpers/PYEDGE-011/image/w.py`): 5,368,710 lines of 100 bytes (12 digits, space, 86 `x`, LF; 536,871,000 bytes, the first whole line count above 512 MiB) at 20,971.52 lines/s on an absolute schedule; its own count is in `/tmp/written`. The reader is `follow.py` in its own process on the WSL host: `tracemalloc` on, `reset_peak()` just before the call, nothing kept, every message compared with the expected string. The writer starts on a trigger sent when `logs()` has returned.

Product run, 15:32:31 to 15:37:10 (`uptime` load 6.47 at the start, 8.37 at the end of the follow; 8.1 to 12.1 in the 5 s samples in between); `/mnt/c` free 61.9 GB at the start, minimum 61.5 GB; log files of the container at most 47.64 MiB (cap 50 MiB, 5 files); `rerun/live/run.log`.

| Sentence | Observed |
|---|---|
| A container writes 512 MiB of 100-byte numbered lines at about 2 MiB/s | true: 5,368,710 lines, 512.0 MiB in 256.1 s from the trigger: 1.999 MiB/s, 20,964 lines/s (the writer's rate) |
| Every line is yielded in order (count equals the lines written) | true: 5,368,710 yielded, 5,368,710 written; first number 1, last 5,368,710, 0 gaps, 0 repeats, 0 swaps, 0 unequal messages, nothing raised |
| `tracemalloc` peak under 32 MiB | true: 508,758 bytes (0.49 MiB) over 5,368,710 records (536.9 MB of stream) |
| First record within 2 s of the call | true: `logs()` returned after 0.025 s, first record at 0.069 s |
| Disk: `/mnt/c` stays above 40 GB | true: 61.5 GB minimum |

The reader's rate: 5,368,710 lines in 256.43 s from the call to the last record, 20,937 lines/s (1.997 MiB/s of line text); in 20 s windows (`progress-follow.tsv`) between 20,599 and 21,284 lines/s, never below the writer's 20,964 by more than 1.8 %. It ended 0.33 s after the writer's last line (writer done at 257.1 s from the trigger). The reader is held back by the writer, so these rates say that the follow kept up, not how much faster it could read. The largest lag, writer count minus the follower's count at a 5 s sample, was 21,333 lines (about 1.0 s of the writer, less than the 59,000 lines of one file); the many negative lags in the table are the writer's own count being read from a file that the writer saves about every 5 s, so it is older than the follower's. The follow passed 91 rotations (the first attempt: 91). Lines lost: none; no line was lost anywhere.

L2, `apps.logs()` after the writer ended: first record 0.035 s after the call, 247,642 records from 5,121,069 to 5,368,710 ascending by 1, 0 gaps, peak 0.48 MiB in 10.64 s; keeping every record in the same read: peak 94.42 MiB. True.

L3, `jobs.runs.logs(run_id, follow=True)` of a run that printed 100 lines, sleeps 40 s and prints 100 more, opened after the first 100: first record 0.071 s after the call with the run `running`, 200 lines in order in 36.9 s, the run `succeeded`, and `jobs.runs.logs(run_id)` of the finished run has the same 200 lines. True.

## Negative control (`mutate.py`)

A copy of the SDK (`~/nca123/rel/mut-PYEDGE-011`, patch only in the copy, removed after) whose read step reads the body to its end before any line is split (`rerun/control-scripted/mutant.diff`). Both control runs failed in the way the record names; the product tree was not changed (`git diff sdk daemon` empty).

- Scripted (load 7.10 at its end): 21 of 57 expectation lines fail, 36 hold. S1 in all 3 calls: first record after 6.55, 6.06 and 6.06 s (the server's 6 s gate ran out). S2: peak 214.40, 211.48 and 244.90 MiB (limit 32), 21.97 against 214.40 MiB for 40,000 against 400,000 records (the peak grows with the log). S4: peak 136.08, 128.97 and 128.97 MiB (limit 40), 64.01 MiB read from the socket, the server sent all 67,108,934 bytes; S4x (16.25 MiB line) raised nothing. S3 still passes (whole lines), as it must.
- Live (load 7.97 at the start, 16.39 at the end of the follow), `rerun/control-live/run.log`: the follow had no record in 9.04 s and was stopped by the script's bound at a `tracemalloc` peak of 35,059,442 bytes (33.44 MiB; limit 32), with the writer at 213,749 lines; `apps.logs()` of the retained log: first record 12.21 s after the call (limit 2), peak 133.00 MiB (limit 32). 5 lines fail. The line "ascends to the last number" holds in the control (213,749 records from 1 to 213,749): the mutant reads whole, it does not lose anything.

## Reruns

None. Nothing failed in the harness; no part was run twice. The only edit of the harness after the first attempt is the list above.

## Not observed or not covered

- A reader that is slower than the writer was not run in this attempt, so the document's claim that a follow that reads more slowly for longer than about 5.6 s loses output (whole files of 10 MB) is not observed here; the first attempt observed it on the old SDK (below).
- The reader was bounded by the writer: how fast the new SDK can read a follow on this host (more than 20,937 lines/s) was not measured.
- A 16 KiB line from a container: observed through the scripted endpoint only (as the record says); the daemon cuts container lines over 65,536 bytes (`LOG_LINE_MAX`) and that was not tried.
- Python 3.14 only (3.11 to 3.13 not run).
- The server's side of S4 (how much it could send) is socket-buffer dependent and only reported.
- Load: the live follow ran at load 8.1 to 12.1 (start 6.47, below the rule's 8); the control follow started at 7.97. No bound in time was missed.

## Verdict (for the orchestrator to decide)

Every sentence of the record was observed true in this attempt, the control fails as named. 57 of 57 scripted lines, the live follow 5,368,710 of 5,368,710 lines in order at 1.999 MiB/s, peak 0.49 MiB, first record 0.069 s.

## Product defects and mismatches

None found in this attempt. `docs/api/v3.md:81` now describes the loss of a follow that falls behind by more than one file; this run had no follow that fell behind, so that sentence was not tested.

## First attempt, on `nca-99c364ed` and the SDK of `730035b0` (history)

The scripted part held (57 of 57; S4 peak 16.42 MiB). The live part failed one sentence: `apps.logs(follow=True)` yielded 4,426,910 of 5,368,710 lines (941,800 lost in 14 gaps, each one or two whole 10 MB files, 17.5 %; the others in order and equal), peak 0.40 MiB, first record 0.114 s; the reader ran at 9.7k to 20.6k lines/s against the writer's 20.97k lines/s at load 10 to 25 and its lag grew to 1,061,790 lines. The same SDK read the retained log at 21.1k records/s with `tracemalloc` at load about 11. The control failed as named (scripted 21 of 57, live peak 36.42 MiB with no first record in 8.2 s). Raw data: `assets/PYEDGE-011/{scripted,live,control-scripted,control-live}/`. The product change between the attempts is #387 (a cheaper follow per line, `_transport.py`, `_json.py`, `status.py`, `_units.py`) and the rewritten `/logs` paragraph of `docs/api/v3.md`.

## Verdict

PASS on the second attempt. On the first attempt `apps.logs(follow=True)` lost 941,800 of 5,368,710 lines at 2 MiB/s, because the reader was slower than the writer; #387 made the follow cheaper per line. On `nca-2b0f1eaa` and its SDK the container wrote 5,368,710 lines of 100 bytes at 1.999 MiB/s and the follow yielded every one in order, with no gap, repeat or swap, through 91 rotations of the log file. The `tracemalloc` peak was 0.49 MiB and the first record came after 0.069 s. On the scripted endpoint the 16 KiB line arrived whole in 9 of 9, and 64 MiB without a line end raised `TransportError` in 3 of 3 with a peak of 18.05 MiB. The control that reads the whole body before splitting it exceeds both bounds.

Not observed: a reader slower than the writer on the fixed SDK, which `docs/api/v3.md` says can lose whole files, and the reader's highest rate.
