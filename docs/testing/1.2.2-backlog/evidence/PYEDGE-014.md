# PYEDGE-014: construction is lazy and the context manager closes

Python SDK 1.2.2 (admin API v3), `sdk/python/src` at commit `e97dd16524c3da5950ec0f02a39e31b44a227363` of branch `bl/PYEDGE-014` (the helpers and this note are committed on top; no product file changed). sha256 over the relative names and bytes of all `*.py` files of `sdk/python/src/nabedra_container_apps`: `b5d23a0006060545312509ed4b9899a9067f77a9f1ad0f8ab25767c2a12a3543`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu. No 1.1 name in the record needed translating; the reading table was not used.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYEDGE-014/run.sh` (check on the real SDK, then two patched copies). Logs: `assets/PYEDGE-014/run.log`, `audit.log` (one line per construction), `control/`, `control-exit/`. Scripted endpoint: `helpers/shared/endpoint.py`. Expectations were taken from the record.

## Observations (real package, `check.py` exit 0, `PASS: 0 failures`)

1. 100 constructions under `sys.addaudithook` (34 unreachable host, 33 wrong key, 33 valid key): 0 exceptions, 0 `socket.*` events, 0 `open` events. The hook is alive: it counted an `open()` made on purpose, and 7 `socket.*` events during the first call of B1. (Limit: the 34 unreachable-host constructions all used `unreachable.invalid:7400`, because of a modulo slip in the table; `192.0.2.1:7400` and `127.0.0.1:1` were written into the check but never used.)
2. Identity first: after `Cluster("https://cluster.example.com", ...)` the endpoint had 0 requests, 0 connections, 0 failed connections and 0 name lookups after 0.4 s, and the construction made 0 audit events. The first call (`status()`) logged `GET /v3/info` then `GET /v3/cluster/status`, on one connection, in that order; the only lookup was `("cluster.example.com", 443)`; after a second call there was still one `/v3/info`.
3. Failure at the first call: a key the endpoint rejects (`/v3/info` scripted as 401 `unauthenticated`) constructs quietly (0 requests, 0 connections) and the first call raised `AuthenticationError`, the only request being `GET /v3/info`. A closed local port constructs without error and the first call raised `TransportError` (`GET /v3/info: no answer ... after 5 attempt(s)`, 8.0 s with `timeout="2s"`).
4. `with outer as bound`: `bound is outer` is True and a call inside the block worked. A `KeyError("boom")` raised in the block came out as that same object (`caught is marker`, type exactly `KeyError`, args `('boom',)`, `__context__` and `__cause__` None).
5. After that block, each of 26 calls (cluster `status`, `resources`, `metrics`, `watch`; `apps`, `machines`, `machine_scale`, `secrets`, `certificates`, `volumes`, `jobs`, `jobs.runs`, `tokens`, `prices`, `webhooks`; the list is `calls()` in `check.py`) raised `TransportError`, and 0 requests reached the endpoint after the block. After a block that returned normally: the same, 26 of 26, 0 requests. A second `close()` raised nothing. `__exit__` called directly with `(KeyError, KeyError("x"), None)` and with `(None, None, None)` returned `None` (false) and left the cluster closed.
6. Close from another thread: a call blocked on a silent listener (one TCP connection accepted, nothing ever sent, so the call sat in the TLS handshake, still running after 0.55 s) ended with `TransportError: transport: the client is closed` 0.051 s after `close()` from a second thread. The same on the scripted endpoint answering `/v3/info` and then never answering `status` (stall of 30 s): `TransportError` 0.095 s after `close()`.

## Negative control

`run.sh` copies `sdk/python/src` to a temporary directory and patches the copy; the diff is at the top of each control log.

- Connects in `__init__`: `cluster.py` got a `socket.create_connection((host, port), timeout=0.2)` right after the transport is built (errors swallowed so that the check can run on). The same `check.py` (package tree sha256 `bbd75b531c0314b95a3e0bcda577b5b8f5e24ac81a1177ce8d5b2caa98101cd6`) exited 1 with 102 failures: 168 audit events over the 100 constructions (`FAIL A1 unreachable host unreachable.invalid:7400: 3 audit events: [('open', '.../encodings/idna.cpython-314.pyc' ...), ..., ('socket.getaddrinfo', ...)]`, `FAIL A2 wrong key 127.0.0.1:7401: 3 audit events: [('socket.getaddrinfo' ...), ('socket.__new__' ...), ('socket.connect' ...)]`), and `FAIL B1: construction was not silent: events 2, (requests, connections, failed, lookups) (0, 1, 1, 1)`, `FAIL B2`. The real package passes the same rows.
- `__exit__` returns True (an extra control, not required by the record): exit 1, 3 failures (`FAIL C1: the block's exception did not propagate unchanged: None`, `FAIL C4` twice with `__exit__` returned True). Package tree sha256 `978802749975f0fc117f2968f9918ae14cabd07e06605e45fdeebc38178c77df`.

## Not observed, and limits

- The record does not name how the unreachable-host failure looks, so `TransportError` was checked on a closed loopback port only, not on a name that does not resolve or an address that drops packets.
- "Resolves no name" was observed through the audit hook (`socket.getaddrinfo` counts as a `socket.*` event) for the unreachable and valid-key constructions, and through the patched resolver for the `cluster.example.com` row; `ep._conns` (the endpoint's private connection counter) was used for the "no connection" row.
- "Reads no file" is the `open` audit event only; reads through other primitives (`os.open`) were not hooked.
- The `watch` and `logs` streams were not closed mid-flight; only `watch` is in the 26-call list, after close.
- Timing of `close()` was taken once per variant (0.051 s and 0.095 s), on one machine.
- An earlier attempt was cut off and discarded: its B2 failure was a bug in the check (the endpoint's connection counter is not reset by `ep.clear()`), and its connect mutant made a full request and sat in retries for minutes. Both were fixed. The kept logs of the real package and of the connect control come from the next full run; its `check.py` differed from the committed one only in the C1 print line, which crashed when no exception propagates (seen in the `__exit__` control, which then failed through a traceback). That line was fixed and only the `__exit__` control was rerun (`run.sh exit`).

No product defect was found.
