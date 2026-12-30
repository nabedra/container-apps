# VBOX-002 · every sentence observed

On 2026-12-30 one numbered command ran through a killed client, a leader
change and a signed update. Its output came back complete and in order each
time. It ran on one EC2 machine at `4f7946e54`, whose product code is that
of `63f97d169`. This was attempt 1 of 3 in this round. The status table
holds the verdict.

[Output, times, hashes and source requests](assets/VBOX-002/second.txt) ·
[Fixture and commands](../../helpers/VBOX-002/README.md)

Three controllers (1, 2, 3) and one worker (4), each a Docker machine with
its own systemd and the real daemon, network and engine.

| Time (UTC) | What happened | Read next through | From byte | To byte |
| --- | --- | --- | ---: | ---: |
| 03:06:48.9 | The command started through controller 1, the leader. Its client was killed (SIGKILL) with the stream open after 180 bytes. | 2 | 180 | 720 |
| 03:06:52.9 | The leader's daemon stopped. Controller 3 led after 3.5 s. | 3 | 720 | 1,539 |
| 03:06:57 to 03:07:05 | A signed update from 1.3.0 to 1.3.1 restarted all four daemons, the worker's at 03:07:04.4. | 1 | 1,539 | 3,240 |
| 03:07:06.8 | The command ended with 17. | 2, a fresh client | 0 | 3,240 |

- **The command.** It wrote 360 numbered lines in 18.0 s, odd ones to stdout
  and even ones to stderr, each flushed. The longest pause between two
  pieces of output was 51 ms, so neither the leader change nor the update
  held it up.
- **Resumed output.** Each reader started at the last acknowledged offset. The
  joined 3,240 bytes and the stream of every byte equal the expected
  transcript. There are 0 gaps and 0 repeated bytes, and the exit code is 17.
  Before each resume the command had already written 360, 639 and 1,458
  bytes that no client had read.
- **One execution.** The guest's start marker is there once. The engine kept
  its process and start time across the update.
- **Lists.** The command was the only one listed, running three times and
  then ended with 17 and 3,240 bytes.
- **Fresh client.** Reading from zero through controller 2 after the end gave
  the same bytes, streams and exit code.
- **17 MiB.** The second command's history starts at byte 1,048,576 and ends
  at 17,825,792. A reader that asked for byte zero was told that the output
  was cut and got exactly the last 16,777,216 bytes, at their true offsets.
  Every block has its own number, so an older one would show.
- **Negative control.** While the command ran, a client that started again at
  zero received the 720 acknowledged bytes again. That is 80 repeated lines.
- **The update.** Every machine fetched the new program. The leader and the
  worker fetched the manifest and its signature. Afterwards all four running
  daemons had the hash of the 1.3.1 file.

## What stopped it before

On 2026-12-29 at `ead859b76` the worker said ready and the first create
returned HTTP 409. `/dev/net/tun` was 0600 root in the Docker machines, so
the engine's own user could not open it. `8d5278bfb` gives each engine its
own device nodes. This run set `/dev/net/tun` to 0600 root and left the group
of `/dev/kvm` without a name on the worker, so it depends on that repair.
[Output of that run](assets/VBOX-002/run.txt)

Two rehearsals came first and are not results. One tried the leader change
and the update without a judged command, the other the readers without a
leader change or an update.

## Machine

One m8i.2xlarge with nested KVM (Intel Xeon 6975P-C, 8 vCPUs, 32 GB), Linux
7.0.0-1021-aws, Docker 29.1.3. The machines in it had 4 CPUs and 5 GiB each
and systemd 257, the worker 16 GiB of XFS. The guest had 1 CPU, 1 GiB and a
2 GiB disk. Both versions were built from the same commit, with a temporary
release key, without link-time optimization, and with 1.3.1 only as the
version number of the second. The check took 73 s, the machine 8.5 minutes
and $0.07. It ended, with no disk or object left.
