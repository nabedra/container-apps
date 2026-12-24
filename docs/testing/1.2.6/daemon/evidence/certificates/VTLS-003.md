# VTLS-003: NCA says which DNS record or port is wrong

**PASS**, 2026-12-24. One complete run, attempt 1 of 2.

| | |
|---|---|
| Product | `release/1.2.6` at `71880554a`, `nca 1.2.6`. The run used `753929aa`, which adds only the check: `git diff 71880554a 753929aa -- daemon sdk` is empty |
| Control | the release build of 1.2.5, `5deee38c` |
| Machine | one AWS m7i.2xlarge (8 CPUs, 30 GB); each cluster is 3 machine containers with systemd. Control first, then the product, 06:45 to 08:03 UTC |
| Around the cluster | the shared ACME fixture (Pebble, a DNS server, a gate that answers `caa` and `rateLimited` and can drop connections), a webhook receiver, a web server at `198.51.100.4` |
| Expectations | [EXPECTED.md](../../helpers/VTLS-003/EXPECTED.md), committed before the run |
| Output | [check.txt](assets/VTLS-003/check.txt), [control.txt](assets/VTLS-003/control.txt), [shown.txt](assets/VTLS-003/shown.txt), [events.jsonl](assets/VTLS-003/events.jsonl), [validations.json](assets/VTLS-003/validations.json), [drive.log](assets/VTLS-003/drive.log), [drive-control.log](assets/VTLS-003/drive-control.log) |

## Each cause

The message was in the app's status and in `nca cert list` within the time shown; one signed `certificate.failed` event
with `domain`, `reason` and `next_try` was sent for each. All bounds: message and event within 60 s of the deploy;
certificate within 60 s of the repair for (a), (b) and (d), and by the shown `next_try` plus 60 s for the others.

| Cause | Message after | Event after | Certificate after the repair | The message |
|---|---|---|---|---|
| (a) no record | 0.3 s | under 0.1 s | 33 s | `a.nca.test has no DNS record. Point it at the public address of machine 0000000000000001` |
| (b) points outside | 3.5 s | 3.1 s | 37 s | `b.nca.test points at 198.51.100.4, which is not answering as this cluster` |
| (c) ports closed to the authority | 39.1 s | 38.1 s | 278 s; `next_try` was 273 s after it | `pebble can't reach 172.31.203.12 on port 80 or 443. Open them in your firewall` |
| (d) ports 80 and 443 held | 3.5 s | 3.2 s | 37 s | `another program on machine 0000000000000003 uses port 80` |
| (e) CAA record | 3.5 s | 1.7 s | 241 s; `next_try` 237 s | `the CAA record of e.nca.test doesn't allow pebble.letsencrypt.org` |
| (f) `rateLimited` | 3.5 s | 0.1 s | 179 s; `next_try` 175 s | `pebble allows 50 new certificates a week for limited.test. Next try: 2026-12-24 07:10 UTC. A wildcard certificate of your own avoids this` |
| (g) authority unreachable | 6.7 s | 4.1 s | 243 s; `next_try` 239 s | `this cluster can't reach pebble` |

## The other sentences

| Sentence | Observed |
|---|---|
| (d), port 80 only | certificate 6.3 s after the deploy; `nca machine get` says `another program (vtls-holder) uses port 80` |
| no domain has more than 5 failed validations in any 60 minutes | at most 4, over all domains |
| counted over one domain left failing for 70 minutes | `stuck.nca.test`, 71.0 min: failed validations at 06:52:12, 06:52:14, 06:57:15, 07:12:17 and, when the first was an hour old, 07:52:13. One event, no certificate |
| a second app answers every request of a steady 10 a second | 42,624 requests in 4,262 s, 0 failed, longest gap 0.10 s |
| an existing certificate keeps being served | one serial number for the whole run, 0 failed handshakes |
| negative control: 1.2.5 shows no reason for (a) to (c) | none in 63 to 66 s for each. It did try: the authority's log has failed validations for all three |

## How the words of the row were read

The readings in [READINGS.md](../../../READINGS.md), and two of this check, both written down before the run:

- A machine that knows only private addresses is named instead of an address, in (a), as the plan says.
- (f) names `limited.test`, the registered domain of `f.limited.test`: that is what the limit counts.

(d) runs last, in its own time window, because a machine with both ports held can change what other domains are told.

## Things to know

- (c) takes 39 of its 60 s: the tries on port 80 and on port 443 each end only after the authority's timeout.
- Short runs with some of the causes, made before to show that the check can read each value, are not attempts.

## Run it again

```sh
scripts/aws/check run VTLS-003 --ref check/VTLS-003    # the tool from origin/main; about 80 minutes
```
