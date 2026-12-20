# PYCOR-004: expectations, written before the first run

Record: one `Cluster` is safe to share between threads. SDK: `sdk/python/src` of the clone (the tree that has the
resend of #354: a request on a reused connection that dies before any answer byte is sent again once, at no cost).
Reading table of the README: `apps.deploy` is `cluster.deploy(App(...))`, `crons.runs` is `jobs.runs`; nothing else
in the record needs a reading.

## What the transport does (read before writing this file; `_transport.py` of the clone)

- `Transport._idle` is a list of idle kept-alive connections. `_take_conn` pops one (or connects), `_give_back` appends
  it again after the whole answer was read. `Transport._lock` guards only that list (and `close`, `_poison`). A
  connection belongs to exactly one call from the pop until the give-back: the request is written and the answer read
  by the one thread that holds it. Streams (`watch`, `logs(follow=True)`) never use the pool: each has its own
  connection (`Connection: close`). The one handshake (`GET /v3/info`) is behind `_handshake_lock`.
- A call retries inside itself (5 attempts, back-off 0.5, 1, 2, 4 s plus 0 to 20 %); a repeatable write carries one
  `Idempotency-Key` for all attempts. #354: an attempt on a reused connection that fails before any answer byte is
  resent once on a new connection and is not counted as an attempt.
- Consequence for the control: the pool lock protects the list, not the exchange. `list.pop()` and `list.append()` are
  atomic, and a connection that was popped is held by one thread only, so removing `Transport._lock` from
  `_take_conn` and `_give_back` leaves the exclusive hand-over in place. The one thing it can add is an `IndexError`
  in `self._idle.pop() if self._idle else None` when two threads pass the test together (a crash, not a wrong answer).
  A copy without that lock therefore cannot show a mismatch, and it is not built. The control that does show the
  failure the record names is a copy that shares ONE connection between all threads (no exclusive hand-over), see
  below.

## Definitions (fixed before the run)

- Call: one public method call of the shared object by one thread (`secrets.list()` is one call and is 3 requests).
- Own marker: each call kind has a value that only that call can know. `apps.get(id)`: the id and the `MARK` in the
  stored env. `deploy`: the `MARK` the thread put in its own app's env, and the id of its app. `secrets.list()`: one
  name prefix for all 250 names. `status`: the cluster id (and, scripted, a number the server minted for that request).
- Mismatch: a call returned an answer without its own marker, or with the marker of another call; a `secrets.list()`
  that is not exactly 250 distinct names of the one list expected; a `deploy` receipt that does not name the thread's own
  app, or whose stored marker (read back) is not the marker sent.
- Missing answer: a call that began and neither returned nor raised before its bound, or before its part was abandoned.
- Exception: anything a call raised. Counted apart: subclasses of `ContainerAppsError`, and everything else.
- Bound of a call: 30 s scripted, 90 s live (a call under a reset waits at most 0.5 + 1 s of back-off, and a deploy
  commits through Raft). If a call is still running when its bound passes, the stacks of ALL threads are written to a
  file once and the call is counted in `bound_exceeded`.

## S: scripted (10,000 calls, 20 seeds)

A fresh `Endpoint` (`helpers/shared/endpoint.py`, test CA, request log) and a fresh `Cluster` per seed; 16 threads share
that one `Cluster` and take the 500 planned calls of the seed in turn. Seeds 0 to 19. The server answers every request
after a delay drawn uniformly from 0 to 50 ms by `random.Random(seed)`. The plan of a seed is drawn by
`random.Random(1000 + seed)`: `apps.get` 40 %, `deploy` 20 %, `secrets.list` 20 %, `status` 20 %.

- `apps.get("a<seed>-<n>")`: the server answers an `App` (made with the SDK's own `App(...).to_dict()`) with the id of
  the path, `env = {"MARK": "mk-<id>"}` and `version = n`. Expected: `id`, `MARK` and `version` of the call.
- `cluster.deploy(App("d<seed>-<n>", image=..., env={"MARK": "mk-d<seed>-<n>"}, scale=0))`: the server reads the body and
  answers a receipt with `id = "d-" + MARK`, `resource_id = app_id = the id in the body`, `revision = 1000 + n`,
  `action = "updated"`, one change naming that id. Expected: all of it, for the call's own `n`.
- `secrets.list()`: page 1 of a list gets a mark `L<seed>x<k>` (k from a counter), pages of 100, 100 and 50 names
  `<mark>-000` to `<mark>-249`, with the mark in `next_page_token`. Expected: exactly the 250 names of ONE mark, in order,
  distinct.
- `status()`: the server answers `name = "st-<k>"` (k minted per request), the cluster id. Expected: cluster id as the
  key's, and at the end each `st-<k>` of the server's log was received once (two calls never got the same one).

Per seed, to pass: 0 mismatches, 0 missing answers, 0 exceptions of any class, 0 calls past the bound; the server log
holds exactly `1 + #get + #deploy + 3 * #list + #status` requests (one handshake `GET /v3/info`, no retry, no merged or
lost request), every logged request complete (the server's `failed` list is empty, each POST body parses as JSON with
the length it announced). The whole of a seed must end within 120 s: otherwise the seed is abandoned, the stacks of all
threads are written, every call still open counts as missing, and the `Cluster` is closed. Total to pass: 20 seeds,
10,000 calls, mismatches 0, missing 0, exceptions 0.

Control (S-control): the same check, same seeds and bounds, with `NCA_SDK_SRC` pointing at a copy of the SDK in which
`_take_conn` returns ONE connection that all threads use at once and `_give_back` does nothing (the pool's exclusive
hand-over is gone); each raw `send` and `recv` of that shared connection is made under one mutex only so that the TLS
object is not entered by two threads at once (a crash of the interpreter would show nothing). The control must fail
the check by showing at least 1 mismatch. Missing answers and exceptions on the control are reported and are not the
criterion. The control runs against the scripted endpoint only.

## L: live (3 controllers and a worker, binary `nca-99c364ed`)

`Cluster` of the SDK on the WSL host, endpoint `https://172.31.235.12:7400` (m2). Its address is reached through a plain
TCP relay (`relay.py`, a separate process; it carries the TLS bytes untouched and holds no key): `socket.getaddrinfo` of
the test process maps exactly that host and port to the relay's loopback port, so that the name checked in the
certificate stays the machine's address. A reset is made by the connection's own thread (SO_LINGER 0, then close, so
the kernel sends an RST on both sides). The relay delays every chunk from the daemon by 20 ms (to give the in-flight
window a width). Setup, verification and the reference watch go straight to m4 with a second `Cluster`.

Setup: 250 secrets `pycor004-s000` to `pycor004-s249`; 4 apps `pycor004-m0` to `-m3` (scale 0) with `MARK` = `<tag>-m<k>`;
2 jobs `pycor004-j0`, `-j1` (each runs once at setup and logs `<tag>-job-<k>`); one app `pycor004-log` (scale 1) that
writes `pycor004-log <i>` once per second. The 16 thread apps `pycor004-t00` to `-t15` (scale 0) are created by the
threads' own first deploys.

Main phase: 16 threads, one shared `Cluster`, 300 s. Each thread loops until 300 s have passed: think time uniform
0.5 to 2.5 s (a draw of `random.Random(10000 + thread)`), then a call drawn from `status` 30 %, `apps.get` of one of
the 4 apps 35 %, `secrets.list()` 25 %, `deploy` of its own app 10 % (marker `<tag>-t<ii>-d<nnnn>`, scale 0), each
checked as in the definitions: `status`: `id` is the cluster id, 3 voters, 4 machines; `apps.get(m<k>)`: `id`, `env`
equal to `{"MARK": <tag>-m<k>}`; `secrets.list()`: exactly the 250 names set at setup, each once; `deploy`: the receipt
names the thread's own app (`resource_id` is `app/<id>` as the daemon writes it, `app_id` is `None` in a one-app receipt,
one change of kind `app` with the bare id), `action` is `created` for the thread's first and `updated` after, its `id` differs from every other receipt's, its `revision` is above the thread's
previous one; then `apps.get` of the own app on the same `Cluster` shows `env == {"MARK": <that marker>}`. After the
main phase the same marker of each thread app is read through the second `Cluster` (m4), and the history of each thread app
must hold as many revisions as the thread had deploy calls that returned (one more or fewer is allowed for each call that
raised: it may or may not have committed).

Resets: the relay resets every connection it holds (both sides, TCP RST) twice: the first at 100 s and the second at
200 s into the main phase, each when at least 2 connections are waiting for an answer (up to 30 s of waiting; then it
resets anyway and says so). To pass, at each reset: at least 1 relayed connection reset, and at least 1 call (counted from
the per-call table, started before the reset instant and ended after it) in flight. After a reset, each call returns its
own answer or raises a `ContainerAppsError`; the numbers of the second kind are reported.

Pass of the main phase: at least 2,000 calls made in the 300 s; 0 mismatches; 0 exceptions that are not `ContainerAppsError`;
0 calls past the bound (90 s); every thread ends within 150 s of the end of the phase; the checks of the history, the stored
markers and the 250 secrets after the phase hold.

Extras, beside the calls, on the same `Cluster`, in 3 more threads for the whole phase:
- `jobs.runs`: every second `runs.get` of each of the 2 runs (`id`, `job_id`, `state == succeeded`), `runs.list(job)` of
  each job (exactly its run, once), `runs.logs(run)` (every line has the run's `run_id` and the job's marker, as many lines
  as setup read). Any difference is a mismatch.
- `Watch`: `cluster.watch(events=["app.*"])`, read to the end of the phase; a reference `Watch` of the same filter on m4.
  Expected: cursors strictly increasing with no repeat; every event's `app_id` is one of ours; and after the phase,
  the cursors of the shared one are exactly the cursors of the reference one between the first cursor both saw and the
  last cursor both saw. If the watch raises, it is reopened with `cursor=` its last cursor (counted).
  Also: each deploy receipt of a thread (its `revision`) has an `app.created` or `app.updated` event of that thread's
  app with `data.revision` equal to it in the shared Watch.
- Log follow: `apps.logs("pycor004-log", follow=True, tail=0)`; each line is `pycor004-log <i>` of that app; `i` strictly
  increasing within the stream and across a reopening after a break (`TransportError` of a reset is the documented
  end of a log stream; it is reopened and counted). Gaps in `i` are counted and not judged.
Per call bounds of the extras: 90 s for a `runs` call and for the next event, 30 s for the next log line.

Deadlock watch: a monitor thread looks every 0.25 s at what is in flight; a call past its bound makes it write the
stacks of all threads (`faulthandler.dump_traceback(all_threads=True)`) to a file, once per call, and count it.

## Rerun of the live part (written before it; the first full run is kept)

The first full run passed every expectation above. Reading its relay log showed a fault of the harness: the relay
forwarded an answer it already held when the reset command arrived, so for the in-flight calls of the second reset the
reset did not cut the exchange (the calls took 22 and 70 ms, no retry). The expectation "calls in flight when the
connections are reset" was met by the call table, but not shown to be a cut. The relay is changed so that a chunk read
on either side and not yet passed on at the reset is dropped (and counted), and a connection is "busy" only while a
request was sent and no answer byte passed on. The live part is run once more, on a fresh cluster, with the same
expectations and one added line of the report that is also a criterion: at each reset at least 1 connection is busy in
that sense (a request sent, its answer dropped); the new connections opened within 2 s after the reset are reported.
Both runs are kept in the assets (`run-1` and `run-2`). The scripted part and the control are not rerun.

## Not claimed

- `status` has no per-call marker the client can choose live; it is judged by cluster id, voters and machines.
- The relay is a TCP relay: the reset is a TCP RST on both sides, not a TLS alert.
- The live part does not run the control (the control runs only on the scripted endpoint).
