# PYCOR-032: expectations, written before the first run

Reading (README table, nothing else): `/v2` is `/v3`; `docs/api/v3.md` and, where it says so, v2.md. The record's
`tokens.create(scope, expires_in, max_uses, labels)` is `tokens.create(scope=, expires_in=, workloads=)` today and issues
`admin`, `read`, `infrastructure` and `deploy` keys only; join tokens come from `machines.invite(role=, labels=,
expires_in=, max_uses=)` alone (SEC-004 reading, v3.md "Routes and authorization"). `max_uses` and `labels` no longer
exist on `tokens.create`, so "max_uses with a scope that is not a join scope" and "labels with a scope other than
join-as-worker" cannot be written as a call any more: only the invite form of the labels rule exists
(`machines.invite(role="controller", labels=...)`), and the other is not covered. A join scope given to `tokens.create`
is refused locally (the SPEC names `join` and `join-control-plane` as refused; today `join-as-worker` and
`join-as-controller` are refused there too). This is the only reading applied.

## Scripted part (endpoint.py, test CA, 127.0.0.1; no daemon)

The endpoint keeps issuances: `POST /v3/tokens` and `POST /v3/machines:invite` mint an inactive token (new id and value per
Idempotency-Key, the same issuance for a repeated key), `POST /v3/tokens/{id}:confirm` makes it active, and a bearer value
works (200 on `GET /v3/cluster/status`) only when its token is active; an inactive value gets `401 unauthenticated`.

S1 baseline (`tokens.create(scope="read")`, `machines.invite()`), no fault: the log is `GET /v3/info`, issue request,
confirm request, in that order; the confirm path is `/v3/tokens/<id>:confirm` with `<id>` the id of the issue answer and of
the returned Token; exactly 1 issue and 1 confirm; the Token has `id`, `scope`, `value`, `expires_at`, `uses_left`
(`bootstrap` for the invite only); the value works (read key: status 200; invite: the server shows the token active).
S2 delayed answer: the issue answer is sent as headers, then the body 0.6 s later: the confirm request reaches the endpoint at
least 0.55 s after the issue request.
S3 cut once, 3 points (headers only; half the body; the whole body without the final chunk), both calls: the SDK retries
inside the call (same Idempotency-Key, 2 issue requests), the call returns a Token, the server minted 1 issuance, 1 confirm
naming the returned id, the value works.
S4 cut on every attempt, 3 points, both calls: the exception class is exactly `TransportError` (not `UnknownOutcomeError`,
not a subclass), 5 issue requests with one Idempotency-Key, 0 confirm requests, the server shows the issuance inactive;
for the read key the value of that issuance as `api_key` gives exactly `AuthenticationError`. A second call (no fault) returns
a Token with a different id, 1 confirm naming it, its value works, and the server has exactly 1 active token from the pair.
S5 12 invalid combinations, each `ValidationError` (exact class), 0 requests in the log of the endpoint and 0 connections:
1 `tokens.create(scope="join")`; 2 `scope="join-control-plane"`; 3 `scope="join-as-worker"`; 4 `scope="join-as-controller"`;
5 `scope="owner"`; 6 `machines.invite(role="controller", labels={"zone": "a"})`; 7 `tokens.create(scope="admin", expires_in=0)`;
8 `tokens.create(scope="read", expires_in="-5m")`; 9 `machines.invite(expires_in=0)`; 10 `machines.invite(max_uses=0)`;
11 `machines.invite(max_uses=-1)`; 12 `machines.invite(role="admin")`.

## Live part (3 controllers m1, m2, m4 and worker m3 on `nca-99c364ed`; a recording proxy on the host)

The proxy is a TLS-terminating, record-aware proxy (endpoint.py with function answers): it forwards every request to the
daemon over TLS verified against the cluster CA with the admin key substituted, and answers the SDK with the daemon's
answer, except for the issue request (`POST /v3/tokens`, `POST /v3/machines:invite`), whose answer it may cut (hang up
without TLS close_notify) at one of 3 points chosen by call number n (0-based) as n mod 3: 0 headers only, 1 half the body,
2 the whole body without the final chunk (the issue answer is re-framed chunked so a final chunk exists). It keeps the value
of every issue answer in memory only. Counting is by `tokens.list()` read directly from the daemon before and after each call.

L1, the SDK retries inside the call (the proxy cuts the first answer of each Idempotency-Key once), 10 `tokens.create(scope=
"read")` then 10 `machines.invite()`. The SDK itself retries inside the call (record and `_transport.py`: 5 attempts, same
key, repeatable write), so the caller does not call again. Expected per call: no exception; 2 issue requests with one key (the
first cut, the second whole); the daemon replays the original issuance (`docs/api/v2.md` 6.1), so the value captured from
the cut answer equals the returned value; exactly 1 confirm, naming the returned id, sent after the second issue request;
`tokens.list()` has exactly 1 new id and it is the returned id, with `value` and `bootstrap` `None`; the scope listed is the
requested one. Judgement of the captured value in L1: the SDK's own deduplicated retry confirmed that very issuance, so the
captured value is the confirmed token's: it must work as `api_key` (a read key: `cluster.status()` succeeds against the
daemon). The record's "a captured value fails with AuthenticationError" is not expected in L1. If the captured value differed
from the returned one (a second issuance), it would have to fail with `AuthenticationError`, and the list delta must still be 1.
For an invite there is no way to send `ncaj_...` as an `api_key` (the SDK refuses it locally): its usability is read as
active in `tokens.list()` with scope `join-as-worker`, uses_left 1, and the confirm answered 200.

L2, the caller calls again (the proxy cuts every answer of the first call's key), 10 `tokens.create(scope="read")` then 10
`machines.invite()`: this is the record's "a value captured from a cut answer fails". Expected: the first call raises exactly
`TransportError` after 5 issue requests (one key, all cut), 0 confirm requests, `tokens.list()` delta 0 (the issuance is
inactive); for `tokens.create` the captured value as `api_key` gives exactly `AuthenticationError` (an invite's value cannot
be tried as an `api_key`; only its absence from the list is observed). The second call, no fault, returns a Token with a new
id, exactly 1 confirm naming it, `tokens.list()` delta exactly 1 (the pair adds 1), its value works (read key) or is active
(invite). Unconfirmed issuances are not listed; their deletion after 5 minutes (v2.md 11.6) is not observed.

Counts: L1 and L2 are 10 + 10 calls each. L1 is the record's "cuts the first answer once"; L2 is added because L1 cannot
show the captured-value sentence (the retry inside the call confirms that issuance).

## Negative control

An SDK copy (`cp -rL`, patched copy only) whose `issue()` never sends the confirm. The same `check.py` on the copy must exit
non-zero: S1 and S3 and the live parts return tokens whose value fails as `api_key` (`AuthenticationError`), and the
confirm counts are 0 where 1 is expected. The real package must exit 0.

## Bounds

No timing bound but: S2 gap at least 0.55 s. Load average recorded at the start and end (`uptime`).
