# SEC-039 expectations (written before the first counted run, not changed after)

Record: "Webhook deliveries are signed and verifiable". Read on 1.2.2 with the reading table: `webhooks.deploy(Webhook(name, ...))`
is `cluster.deploy(Webhook(id, url=, events=, secret=Secret(...)))` (the webhook's `name` is its `id`); `webhooks.test(name)` is
`cluster.webhooks.test(id)`. The scheme is the one of `docs/api/v2.md` section 14 (v3.md keeps it): header
`X-NCA-Signature: t=<unix ms>,v1=<hex>`, `v1 = HMAC-SHA256(key = UTF-8 bytes of the secret value, msg = ASCII(t) + "." + raw body)`;
`webhook.verify(body, headers, *, secret, max_skew="5m")` raises `AuthenticationError` for a bad signature or `|now - t| > max_skew`.

Not covered by the reading table: (1) the "simulated cluster of 3 voters" is run on the live cluster with its 3 controllers, as decided
for records that name a simulated or in-process cluster; the leader (which delivers) is named in the data; the events are made through
all three controllers. (2) The v3 webhook URL must be `https`, so the capture receiver is an HTTPS server in the client container with a
throwaway test CA that the machines trust (no TLS check of the product is changed). (3) "Actions run URL" is not part of this run (no
workflow is dispatched); the evidence names the commit, the seed and the capture instead. (4) The "forced 500 answers" and "capture
receiver that logs raw requests" have no table: they are the receiver of this record (`receiver.py`).

Left out because release 1.2.3 replaces them: no sentence of this record is about `usage.query`, `usage.costs`, prices or price sheets.

## Run

One seed, 20261221, `random.Random(seed)`: the 20 delivery ranks (0-based, in delivery order, of 200) whose first request is answered
500, then for each of the 200 events the controller (m1, m2 or m4) that takes the call and a sleep of 0 to 30 ms before it. The plan is
in the raw data. One webhook `sec039` (events `app.updated`, secret value the plain test text of `plan.py`, URL `/hook` on the
receiver). The app `sec039-app` has `scale=0` (no pod); it is created before the webhook, so that the webhook (which starts at the event
head) is sent only the 200 updates, each a change of `env.N`, that make one `app.updated` each. After all 200 are `delivered` in the
delivery records, one `webhooks.test`. The receiver answers 200 except the first request of the 20 forced events (500, which the
daemon retries). Expected requests at the receiver: 200 + 20 + 1 = 221, of which 20 answered 500.

After the last capture the run waits until it is 301 s old, and only then judges (no clock is changed). The judgement is
`check.py`, with the SDK `sdk/python/src` of the tree. Every group must hold; each count below is an equality, not a bound:

- N: 200 distinct events, 221 requests, 1 `webhook.test` with id 0, 20 answers of 500, 20 events with exactly 2 requests (the 500 first),
  their delivery ranks are the plan's, events arrive in order, the delivery records show 200 `delivered`, 20 with `attempts` 2 and 180
  with 1, all three controllers took event calls in the plan's order.
- I: an independent HMAC (written in `check.py` with `hmac`/`hashlib` from the lines of v2.md section 14) over `t.` and the raw body bytes
  captured equals `v1` on 221 of 221 requests, every request has exactly one `t` and one `v1`.
- A: `webhook.verify` returns the Event (id equal to the delivery's event id) on 221 of 221, offline with `max_skew="3650d"` and at the
  moment of receipt with the default `max_skew` (the receiver's own call, logged).
- W: with another secret `verify` raises exactly `AuthenticationError` on 221 of 221.
- T: one changed body byte (a seeded position, the first and the last byte, XOR 1) raises exactly `AuthenticationError`, 663 of 663 (max_skew 3650d, so only the MAC can refuse).
- S: a changed timestamp (+1 ms, -1 ms, +1000 ms, `v1` kept, max_skew 3650d) raises exactly `AuthenticationError`, 663 of 663.
- P1: with the default `max_skew` and every capture older than 300 s, `verify` raises exactly `AuthenticationError` on 221 of 221, and the same
  captures are accepted with `max_skew="3650d"` (so only the age refuses).
- P2: the capture with `t` renewed to now and `v1` kept raises exactly `AuthenticationError` on 221 of 221 (the signature does not cover a
  renewed timestamp).
- D: for each of the 20 redelivered events: statuses 500 then 200, the second request's `t` strictly greater than the first's, the bodies
  byte-equal, the `v1` values different, both signatures verify, and the second request was accepted at receipt with the default `max_skew`.

## Negative control

One debug daemon, `mut-SEC-039`, built from the same commit with `signing-mutants.patch` (`deliver_event`): a webhook whose URL path
contains `m-nots` is signed over the body only (header still `t=...,v1=...`); a path containing `m-reser` is signed over
`serde_json::to_vec_pretty(event)` while the compact bytes are sent. Webhooks `sec039-nots` (`/m-nots/hook`) and `sec039-reser`
(`/m-reser/hook`), the same 200 events and one test each, the same receiver and the same `check.py`, judged three times:

1. `sec039-reser` with the SDK of the tree: the record says verify must reject; expected FAIL of A (0 of 221 accepted) and of I.
2. `sec039-nots` with the SDK of the tree: expected FAIL of A and I (the receiver of the real scheme cannot verify a signature without the timestamp).
3. `sec039-nots` with a copy of the SDK whose verifier is changed to the matching scheme (HMAC over the body only, `cp -rL` copy, the tree
   untouched): expected A holds, and S and P2 FAIL (a changed or renewed timestamp is accepted, so a captured delivery can be replayed
   after `max_skew` by renewing `t`). This is the "replay check fails" of the record.
