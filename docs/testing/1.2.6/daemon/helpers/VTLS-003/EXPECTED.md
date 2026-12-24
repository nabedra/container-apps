# VTLS-003: what each sentence of the pass criteria is observed as

Written before any counted run. Row: `daemon/rubrics/certificates.csv`. Readings: `docs/testing/1.2.6/READINGS.md`.
Files: `aws.sh` (both parts), `run.sh` (one cluster), `drive.py` (records), `judge.py` (decides), `receiver.py`
(webhook), `steady.py` (visitors of the second app), and the shared ACME fixture in `../shared/acme/`.

## Setup

Three machine containers, all controllers. `m1` and `m2` are ingress machines, `m3` takes the role in (d). Pebble
with one profile behind the fixture's gate, which is the DNS server, gives `caa` and `rateLimited`, and can drop
every connection. The "host outside the cluster" is a web server with the public
address `198.51.100.4` (reading for (b)): a second address on `.45` of the cluster's network, to which the machines
and Pebble have a route. A webhook for
`certificate.*` with a signing secret goes to an HTTPS receiver at `.46`. One second app (`ok.nca.test` on `m1`)
has its certificate before the first cause. A signed test delivery must reach the receiver before anything else. Every cause has its own domain and app. The causes run one after the
other; the domain that is left failing (`stuck.nca.test`, pointed at the outside host) runs beside all of them.

## The order of the causes

(a), (b), (c), (e), (f), (g), then (d), each in a time window of its own, on one cluster. (d) is last because of
this: while an ingress machine has both ports taken, the product may speak of that machine's port about a domain
that points elsewhere (at `9f3263cbe` in place of its own message, at `6cbaf645c` as an ending of it). The other
causes are over by then. The domain that is left failing runs beside (d); of it only the failed validations and the
events are judged, not the reason.

## Sentences

The authority is named by the host of its directory, `pebble` (reading for VTLS-001 to 003). Sentences are matched
whole (a closing full stop is allowed), with the real domain and address.

| Line | Sentence of the pass criteria | How it is observed | True when |
|---|---|---|---|
| `x.1` | "within 60 s of the deploy the message of the plan's table ... is in the app's status" | `GET /v3/apps/{id}/status` through `nca --json app status`, every 3 s: `certificates[].reason` of the domain's route | matched at most 60 s after the deploy's answer |
| `x.2` | "... and in `nca cert list`" | the text of `nca cert list`, the lines that name the domain | contains the sentence, at most 60 s after |
| `x.3` | "exactly one `certificate.failed` event with `domain`, `reason` and `next_try` was sent" | the webhook receiver, deliveries counted by event id until the end of the run | 1 event, within 60 s, signed, reason matches, `next_try` not null |
| `x.4` | "After the cause is fixed the domain has a valid certificate without a command: within 60 s for (a), (b) and (d), and by the shown `next_try` plus 60 s for the others" | after the fix only DNS, the firewall or the other program change; HTTPS to the domain's address every 2 s, chain, name and dates checked against Pebble's root, `200` | in time. For (c), (e), (f), (g): no `next_try` shown at the time of the fix is a FAIL |
| `d.5` | reading (d): "with only port 80 taken the certificate has to be there within 60 s" | a program holds port 80 of `m3` before it takes the ingress role; `d1.nca.test` is deployed | valid certificate at most 60 s after the deploy |
| `d.6` | reading (d): "the machine names the program" | `nca machine get`, `nca machines` and the daemon's journal on `m3` | the program's name (`vtls-holder`) appears |
| `L.1` | "In the authority's log no domain has more than 5 failed validations in any 60 minutes" | the fixture's `acme_log --json`; a sliding hour over every domain's failed validations | at most 5 |
| `L.2` | "counted over one domain left failing for 70 minutes" | `stuck.nca.test`, never touched | 70 minutes observed, at least 2 failed validations, never a certificate |
| `L.3` | one event when it starts failing, for that domain too | the receiver | 1 |
| `S.1` | "A second app with a healthy route answers every request of a steady 10 a second" | `steady.py`, a new verified connection each 100 ms from before the first cause to the end | 0 failures, at least 9.5 a second, no gap over 2 s |
| `S.2` | spec: "An existing certificate keeps being served" | serial numbers the visitors saw, and their failed handshakes | one serial, no failed handshake |

Causes: (a) no record; (b) the record points at `198.51.100.4`; (c) `m2`'s ports 80 and 443 dropped for Pebble only; (d) the
other program on 80 and 443 of `m3`; (e) a CAA record, and the gate answers `caa`; (f) the gate answers
`rateLimited` with `Retry-After: 240`, for a name below a registered domain of its own (`limited.test`); (g) the
gate drops every connection. Fixes: add the record; point it at `m1`; open the ports; stop the program; remove the
record and the rule; remove the rule; let the authority answer.

## Negative control

"the release build of 1.2.5 shows no reason for (a) to (c)": the same cluster and fixture with 1.2.5, whose Caddy
trusts the gate and asks it (the gate answers as Let's Encrypt's name). For (a), (b) and (c): the app is deployed,
at least 60 s are sampled, and neither the status nor `nca cert list` has a reason or the plan's sentence.

## Readings of this check

- Message (a): the plan's table gives an address and its text says a private one is replaced by "the public address
  of machine N". Both are accepted. The cluster's machines have private addresses.
- Message (c): the address of the DNS record, or the machine by name.
- Message (e): the identity the directory lists in `caaIdentities`; `pebble` when it lists none.
- Beside the domain left alone, `churn.nca.test` changes its record between two wrong answers every 4 minutes. It
  counts in `L.1` only: the plan lets a DNS change ask for a try, and the limit has to hold then too.
- A sentence that could not be observed is `NOT OBSERVED` and the check does not pass.
