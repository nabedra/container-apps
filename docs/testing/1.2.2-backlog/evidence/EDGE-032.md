# EDGE-032 Very long log lines delivered intact

Tree: branch `bl/EDGE-032` on `7f522bf9` (`backlog/1.2.2`). Product binary `~/nca123/rel/nca-a725db55`, `nca 1.2.2`, sha256 `e15c395479d302225695bd41b891a9a8bcac1b290eecea289d802db843a584c7`. SDK of this branch, Python 3.11 in the client container. Topology: the live fixture with four Docker machines (controllers m1, m2, m4, worker m3), not three; inner Docker 29.1.3 with the `json-file` log driver (`max-size 10m`, `max-file 2`, from the fixture image). Image `live/edge032:2` from the local `python:3.14-slim-trixie`. The pod ran on m1; the follow reads and the second no-follow reads went through m2. Load average beside the run: 2.9 at the start, 2.7 at the end (`assets/EDGE-032/run-2-uptime.txt`).

The container (`image/w.py`, bytes from `gen.py`) waits for a signal, then writes to stdout: a 16,384-byte line (S1), a 1,048,576-byte line (S2), 2,097,152 bytes with no newline (S3), 10,000 lines of 100 bytes (S4, the first one follows S3 on the same line), and 256 bytes of 0x80..0xFF, the 128 values twice (S5). Every line but S3 ends with LF. The total is 4,172,371 bytes, sha256 `2be25878...f471c`; the container reported the same value on stderr, and `apps.logs(stream="stderr")` returned that line. Text lines carry markers (`[S1]`, `[L00042]`, ...) and hex digits, so a dropped or repeated piece is visible. Each interface was read with `stream=stdout` and `pod_id` set: raw HTTP `GET /v3/apps/{id}/logs` (body bytes as received), `apps.logs` of the SDK, and `nca app logs --pod` run on a machine. The follow reads were open before the container wrote, and a `[PING]` line was written into the container's stdout 4 s after the data.

## What the documents say

`docs/api/v2.md` section 13.2 (logs), the whole text on the content of a line: "Each line is a Log (§9) with the stream it was written to and the time the container runtime recorded it. Best effort: lines may be lost when a pod or machine goes away." `docs/api/v3.md` line 9 keeps the v2 streaming rules and adds nothing on log lines. Neither document gives a piece size, a line limit, or a rule for bytes that are not UTF-8 (a `grep` for `16 KiB`, `65,536`, `UTF-8`, `lossy` and `U+FFFD` finds nothing about logs in `docs/`). The only statement is the SDK's own docstring of `Log` (`sdk/python/src/nabedra_container_apps/status.py:332`): "bytes the container wrote that are not UTF-8 read as U+FFFD". So the record's 16 KiB is not in v2.md or v3.md. The daemon measured 65,536 bytes (below). The two disagree; this note does not say which is right.

## Sentences of the criteria

1. "A line of up to 16 KiB arrives as one line, byte for byte." S1 (16,384 bytes) is one message, equal to what was written, in all 9 reads (http, sdk, cli; no follow through m1 and m2, follow through m2).
2. "A longer line, or output with no newline at all, arrives as consecutive pieces of at most 16 KiB" and "no piece exceeds 16 KiB": observed false in all 9 reads. Pieces are up to 65,536 bytes. S2 arrived as 16 messages of 65,536 bytes plus 1 empty message (17); S3 plus the first short line arrived as 32 messages of 65,536 plus the 100-byte tail (33). 48 messages exceed 16 KiB, none exceeds 65,536. The size histogram of every read is `{0: 1, 100: 10000, 768: 1, 16384: 1, 65536: 48}`. The empty message after S2 is what a line of an exact multiple of 65,536 bytes leaves behind (`daemon/src/docker.rs:264`, `:330`); S1 and S4 left none.
3. "whose concatenation equals what the container wrote, with no byte dropped or duplicated": observed true for everything before the invalid bytes. A message shorter than the longest message ends a line, so LF is put back after it; the first 4,172,114 bytes (S1 to S4) have sha256 `8fc46ec4...316f7` in all 9 reads, equal to the written bytes. The same holds without any LF handling (the messages joined equal the written bytes with LF removed). Not true for the whole stream, because of S5 (sentence 5).
4. "`follow=True` delivers the same bytes as a read without it": observed true. For each interface the follow read and the no-follow read through the same machine reassemble to the same sha256 `a8b6e596...fddf834` (4,172,883 bytes), and the 3 interfaces return the same 10,052 messages.
5. "Bytes that are not valid UTF-8 are passed through unchanged": observed false. The 256 bytes arrive as 256 U+FFFD characters (one message of 768 bytes), equal to the UTF-8 replacement of the written bytes. Raw HTTP: the NDJSON body is valid UTF-8 and holds 256 raw `EF BF BD` sequences, no `�` escape. The bytes were already gone before the daemon: `docker logs` on m1 returns the same sha256 `a8b6e596...fddf834` as the API, and Docker's `json-file` log (`/var/lib/docker/containers/.../*-json.log`) holds 256 `�` escapes. The only level where the original bytes can be compared is the container's own write (its reported sha256, equal to `gen.py`'s). A JSON string cannot carry them in any case. "and never end the stream": observed true, see 7.
6. Pass criterion "the 16 KiB line arrives as one line and no piece exceeds 16 KiB": the first half true, the second false (sentence 2).
7. "the follow stream stays open after the invalid bytes and counts 10,000 short lines": observed true in 3 of 3 follow reads: 10,000 short lines, exact and in order, then S5, then the `[PING]` line written 4 s later (http and sdk stopped at it; the cli was still running when `timeout 75` cut it, exit 124).
8. "a read without follow and a follow read made through another machine, each reassembled, have the SHA-256 of the written bytes": observed false only through S5. Without S5 both hashes equal the written bytes' (sentence 3); with S5 each is `a8b6e596...fddf834`, not `2be25878...f471c`.

## Negative control

The record names none. Run on the SDK no-follow read through m2: the same hash comparison over the first 4,172,114 bytes (S1 to S4) matches the written bytes (`8fc46ec4...316f7`); with one byte dropped from the middle it gives `2da2a10c...2fb4` and fails. With one short line (`[L05000]`) removed the line check reports 9,999 of 10,000. This shows the comparison can fail; it is not a mutant of the daemon.

## Not observed

The record says 3 VMs; the fixture has 4. The 256 bytes are the 128 values 0x80..0xFF twice, since a range of 128 values cannot hold 256 distinct bytes; they end with LF. A line of exactly 16,384 bytes plus LF was written; lines of 16,383 or 16,385 bytes were not. Pieces were not compared with the `tail` option. A written line with a CR was not tried. The daemon was not mutated. Run 1 failed in my raw HTTP follow reader (a 5 s socket timeout left the connection unusable) and wrote an empty file; the reader was changed and the whole check run once more on a new app. Run 2 is the evidence; `assets/EDGE-032/run-1-check.log` is the failed one.

## Rerun

    export LIVE_PREFIX=nca-bl-edge032 LIVE_SUBNET_PREFIX=172.31.246 LIVE_CLONE=t8
    bash docs/testing/1.2.2-backlog/helpers/EDGE-032/run.sh
    ~/nca123/bin/live clean

Logs: `assets/EDGE-032/run-2-check.log` (every check line), `run-2-summary.json` (sizes, hashes, exit codes per read), `stderr-read.ndjson`, `cli-text-sample.txt`.

## Verdict

PARTIAL_PASS. No byte of valid UTF-8 is lost, duplicated or reordered, a 16 KiB line arrives whole, follow equals no-follow on all three interfaces, and the stream survives invalid bytes. Two sentences do not hold:

- Invalid bytes are not passed through. Docker's `json-file` driver replaces them before the daemon reads the log, and the API's JSON strings could not carry them.
- Pieces are 64 KiB, not 16 KiB. This is kept: a smaller piece would split log lines of 16 to 64 KiB that arrive whole today, and the record could not pass either way.

One defect was found: a line whose length is an exact multiple of 64 KiB is followed by an empty line the container never wrote. It was fixed after this run, in #167. A temporary unit test of the line assembler showed the change; this check was not rerun, because the verdict does not depend on it.
