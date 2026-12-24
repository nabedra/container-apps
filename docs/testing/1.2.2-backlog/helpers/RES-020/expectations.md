# RES-020 expectations (written before the first run)

Record text: `python3 ~/nca123/bin/show.py RES-020` (binding).

## Reading of the record

| The record says | Read as | In a table? |
|---|---|---|
| "Simulated cluster of 3 voters" | A live cluster of 3 Docker machines, all three controllers (`cluster status`: 3 `voter_ids`). No worker: no pod is needed. The in-process harness does not run on 1.2. | the run's own rule, not the README table |
| "retention and housekeeping shortened through the daemon's configuration to 30 s and 1 s" | `/etc/nca/config.json` of every machine holds `event_retention` = 30 s and `housekeeping_interval` = 1 s, written before `nca install` starts the daemon for the first time. Nothing else is set there. The release binary is used unchanged. | no table |
| "one receiver down 90 s" | Two cluster webhooks, `res020-up` and `res020-down`, subscribed to the same event types, each with its own HTTPS receiver in the client container of the cluster's network. The process of the `down` receiver is killed (connections refused) just before the events start and started again 90 s later. | no table |
| "10,000 events in 60 s" | Events of real operations: 500 deploys (through the 3 controllers in turn, order drawn by the seed), each changing one `env` value of 20 apps at `scale=0`, which commits one `app.updated` per app: 10,000 events. The deploys are spread evenly over 57 s. Counted from the event log by stamped time: at least 10,000 events in the 60 s from the first deploy. An earlier reading spoke of "about 10,000 live writes"; the record counts events, not writes. | no table |
| "no event at or after the down receiver's cursor" | The cursor is the last resolved acknowledgement (`webhook_cursor.seq` of the voters' state), the first unread event is one greater (the record's SPEC says the same). Every event id from there to the last event of the run must be in the list the `down` receiver got, with the same type, time and data as the event log. | no table |
| "is lost" | The event log "read before the trim": the whole log read from each of the 3 controllers (`GET /v3/events`, no cursor) about 7 s before the receiver returns (the down webhook's cursor holds it), and a reader that follows the log from the start to the end by `cursor`. | no table |
| "within 10 s of its catch-up the oldest event is at most 32 s old" | Catch-up is the first moment, after the receiver is back, at which a voter's committed state has the `down` cursor at or past the newest event number (`event_seq`). Age is the sample's clock time (taken after the query, the same kernel clock as the daemons) minus the stamped time of the oldest event left. Each voter is sampled about twice a second from its `state.db`. Required on each voter: a sample with age at most 32.0 s no later than 10 s after the catch-up, and every sample from 10 s after the catch-up to the end of the observation (45 s after it) at most 32.0 s. After the 10,000 events one more event a second is made (one deploy of one further app) until the end, so that the log is not simply empty at catch-up. | no table |
| "voters' event logs match at a common index" | `state.db` of each controller read in one read transaction: applied log index, floor, cursors and every event row. Two full comparisons at an equal applied index (one while the receiver is down, one after catch-up and trimming), retried until the three indexes are equal; and every pair of periodic samples with an equal applied index must agree on floor, event count, first, last and cursors. | no table |
| "Evidence: commit, seeds, command, Actions URL" | Commit, seed 20261223, command. No Actions URL: the record bounds a time, so the run is made on the laptop. | no table |

The record names no negative control; none is run.

Release 1.2.3: no sentence of this record is about usage, prices or costs.

## Fixed before the run

Seed 20261223 (`random.Random`): the controller of every deploy, and the env values.

Required rows (the check exits non-zero if one fails):

1. 3 voters; `config.json` of every controller holds the two values.
2. At least 10,000 events stamped within 60 s of the first deploy.
3. The `down` receiver is down at least 90 s and gets nothing in that time.
4. Just before the receiver returns, every voter still holds the first unread event of `down`, and its oldest event is older than 32 s ("whatever their age").
5. In every sample of every voter: the retained events have no hole, the floor is at most each webhook's cursor plus one, and if there is an unread event for a webhook, the first one is retained.
6. No event lost: as above. No dead letter and no failed delivery.
7. The age bound after catch-up, as above.
8. Trimming really happens: at the end every voter's floor is above the last event of the 10,000.
9. The voters' logs match, as above.

A `503` that names no leader is retried for up to 30 s with the same request and counted.
The counted part starts under `~/nca123/locks/timed.lock`, after the 1-minute load is below 8 (30 minutes at most).
