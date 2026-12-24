# VTLS-002: what is observed, and what counts as true

Written before the first counted run. The row in [certificates.csv](../../rubrics/certificates.csv) is frozen.

## The run

| Part | What it is |
| --- | --- |
| Cluster | 3 machine containers, all controllers and ingress, from the 1.2.5 shared fixture. Each machine's resolver is the shared ACME fixture's DNS |
| Authority | The shared ACME fixture: Pebble with one profile of 360 s, validation on, and the gate in front of it |
| [tap.py](tap.py) | Between NCA (`acme_directory`) and the gate. Records each order with its `replaces`, each finalize, certificate and renewal window, with the time. Sets the ARI window, turns ARI off, holds a finalize while the leader is killed |
| [client.py](client.py) | 5 new TLS connections a second to each machine for each of `a.nca.test` and `b.nca.test`, chain, name and dates verified against Pebble's root only |
| [scenario.py](scenario.py) | One renewal left alone; one with the leader killed; one with a machine off; then ARI off until each domain has renewed two certificates that had no window |
| [judge.py](judge.py) | One line a sentence: `PASS`, `FAIL` or `NOT OBSERVED`. Exit 0 only for six `PASS` |

Both domains point at all three machines, as a user's would. So the authority may visit a machine that is off; renewals have to get through that.

## The sentences

| | The row | Observed as | True when |
| --- | --- | --- | --- |
| 1 | Each domain's certificate is replaced at least 3 times, each time before its end | The serial numbers the client is shown, in the order they first appear | At least 3 replacements for each domain, each successor first seen before the end of the one before, and the newest never ran out |
| 2 | No handshake fails and none presents an expired certificate, except on a machine that the check has switched off | Every line of the client, from the first moment all machines served both domains | 0 failed or expired; refused or silent connections are counted apart in the line. Excused: the switched-off machine, from when the check begins to stop it until its daemon is active again, and a connection begun in that time that never got an answer. Those the client gives up after the daemon is back are listed below the line, each with when it was begun. At least 4.5 handshakes a second for each machine and domain and no gap over 3 s, else `NOT OBSERVED` |
| 3 | The leader is killed with SIGKILL after the order was created and before it was finalized: the renewal finishes under another leader before the old certificate ends | The tap holds the renewal's finalize; `kill -9` of the leader's daemon; the held request is thrown away; the daemon is started again once another leads. The leader is asked every 0.5 s | The order was recorded before the kill and no finalize reached the authority before it; a new certificate was issued, another machine led at its finalize, and it was served before the old one ended. If the kill did not fall there, `NOT OBSERVED` |
| 4 | One ingress machine is off during a whole renewal; at most 10 s after its daemon is back it presents the newest certificate | `docker kill` of a machine that does not lead, while both certificates are young; started again once both domains were renewed. "Back" is systemd's `ActiveEnterTimestamp` of `nca` | For at least one domain the order and the certificate both fell between off and on. For each domain the newest certificate is presented within 10 s of "back", and nothing older or failing after 10 s |
| 5 | With ARI on, each renewal order carries `replaces` with the right certificate, and starts inside the suggested window. With ARI off, between 20% and 50% of the lifetime left | Every order for a domain that already had a certificate, against that certificate and the window last given for it | With a window: `replaces` is its ARI id and the order starts within the window (2 s of slack for whole seconds). Without: 20% to 50% left. At least one of each kind for each domain |
| 6 | No private key appears in a log, event, error or API answer | Journals of `nca*` and logs of containers on all machines, every event, the certificate, app and cluster answers including a refused removal | No PEM, DER (base64 or hex), JWK `d` or printed byte list of a key, and none of the bytes of a key found in the ingress's own files. Those files stay on the test machine |
| Control | A build that never renews fails (1) | The same run with [control.patch](control.patch) (a certificate that is there is never due, written by [control.sh](control.sh)) and certificates of 120 s | `(1) FAIL` |

## Readings

| The row says | Read as |
| --- | --- |
| "5 new TLS connections a second to each running ingress machine for 2 domains" | 5 a second for each machine and each domain, 30 in all: the stricter of the two |
| "the suggested window" | The window the client was given. Pebble's own, for a certificate of minutes, is too wide to tell following it from ignoring it, so the tap gives 62% to 72% of the lifetime. The fallback of a third or a half left starts before it |
| "except on a machine that the check has switched off" | It is switched off until its daemon is back. From then on each connection that is refused, silent or fails counts, within the 10 s of sentence 4 as well: each one begun from then on whatever happens to it, and each one begun earlier that is refused or fails from then on. One begun while the machine was off that never got an answer belongs to the time it was off. In the client's words that is `TimeoutError: timed out`, a connection nothing took; one that was taken and then got nothing is a failure. [READINGS.md](../../../READINGS.md) settles it, after a trial and before the counted run |

## Not in the check

Uploaded and internal certificates, lifetimes of days, and Let's Encrypt itself (VTLS-004).

## The stand-in

[standin/selftest.sh](standin/selftest.sh) runs the client, tap, scenario and judge against three listeners and a small ACME client, with a real Pebble and certificates of 60 s. It is no evidence about NCA: it shows that each sentence can fail.

## The trial before the counted run

On the final commit `71880554a`, on the machine type of the counted run, one ingress machine was switched off and on three times. Each time 4 connections, begun 3.1 to 3.3 s before the machine was started, were given up by the client 0.04 to 0.26 s after `nca` was active. None was refused after that, and all 124 begun later on that machine succeeded. The client waits 4 s, so some connections of the off time are still waiting when a machine is back within a second. The reading above was settled then, after the trial had been seen.

With nothing wrong the stand-in passes also when its machine answers nobody while off, and sentence 2 lists those connections. It fails sentence 2 when the returned machine refuses, stays silent or serves a wrong certificate on connections begun after its daemon is back, and when it refuses, drops or leaves unserved ones begun before.

## Shaken out on 2026-12-24

The stand-in: with nothing wrong, six `PASS`. Each fault made its sentence fail: never renews and renews late (1), a certificate nobody trusts for one second and renews late (2), renews late and an order nobody takes over (3), a returned machine that keeps the old certificate for 14 s (4), no `replaces`, ARI ignored and a late fallback (5), a logged key (6).

The cluster parts (machines, fixtures, tap, deploy, kill, off, on, collecting) ran once on AWS against the release before 1.2.6, which orders no certificate through the tap. No sentence was judged there.

With the product of 1.2.6 (commit `29edcf03`), one smoke run on AWS saw every field: orders with `replaces`, finalizes, certificates, the given window, the held finalize, the leader killed, a machine off and on, ARI off, and two stored keys to look for. The control build failed sentence 1 there: 0 replacements. No sentence of the product was judged.
