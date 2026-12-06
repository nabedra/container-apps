# Supplementary daemon design races

These models cover rubric races outside the plan’s 115 explicit design-check clauses. Each directory runs through the daemon design workflow and has a positive reachability check for its critical interleavings. TLC checks bounded protocol designs. Simulator seeds, live timing, and production implementation evidence remain separate.

| Rubric | Module | Checked property |
| --- | --- | --- |
| COR-095 | [JobCancel](job-cancel/JobCancel.tla) | `COR095_CancelIsFinal`, `COR095_NoNewAttempt`, `COR095_CancelStopsContainer` |
| COR-110 | [WebhookEdit](webhook-edit/WebhookEdit.tla) | `COR110_DeliveryFollowsSubscription` |
| REC-024, COR-110, RES-020 | [WebhookProtocol](webhook-protocol/README.md) | Recovery fence, subscription revisions, and stamped retention |
| SEC-029 | [AuthorizationChange](authorization-change/AuthorizationChange.tla) | `SEC029_RevocationFencesRequests`, `SEC029_RevocationClosesStreams` |
| SEC-030 | [AuthorizationChange](authorization-change/AuthorizationChange.tla) | `SEC030_RoleChangesFenceRelay` |

## Job cancellation

Three possible runtime owners, a cancelling client and a separate reader, one run with two attempt IDs, one lost start reply, and one temporary runtime partition. A cancellation commits a durable terminal marker. Attempt proposals and reports test the marker during apply, and a launch ticket must share a serialization boundary with cancellation. The model represents that boundary atomically. An implementation needs a runtime-side fence and acknowledgement of any outstanding ticket before acknowledging cancellation, or equivalent serialization. A preflight followed by an unguarded Docker start leaves the race open. Retried cancellation delivers a terminate request when the owner is reachable. Local kill runs on a timer if the container still exists. Fairness covers terminate retry and the local timer. The two logical ticks check ordering only. The 10-second TERM-to-KILL and 15-second container deadline require simulator and live evidence, with the reachability assumptions verified separately.

The replay cases are a proposal committed after cancellation, a worker launching an already-issued ticket after cancellation, a queued start reply followed by terminal state resurrection, and a live container left behind when stop retry is missing. The `cancel_as_failure` control requires TLC to find a second attempt after an existing attempt is cancelled. Witnesses cover initial waiting cancellation, cancellation racing a pending retry, a late start report, and forced stop after a lost reply. The fence needs one run/attempt identity at apply and one runtime authorization step per attempted launch. Stop adds an idempotent runtime operation and a local timer. If outstanding remote fences cannot be resolved during a partition, feasibility of a deadline measured from invocation remains open.

## Subscription changes

Three potential leaders, an event publisher and subscription administrator, two receiver URLs, two representative event types, an exact or empty filter, and one outstanding event. The model permits one edit, deletion and recreation, one election, one lost response, and one receiver outage. It checks request authorization, receiver acceptance, cursor completion, and the subscription listing. The multi-event recovery and retention cases are in [WebhookProtocol](webhook-protocol/README.md).

The dispatcher authorizes requests against the current subscription revision. An already authorized request can reach its original destination after an edit or deletion. The state machine rejects the old response when its revision or worker epoch is stale. After a lost response and term change, the new worker can authorize the unread event again. The receiver uses ordinary HTTP, and receipt observations remain model history.

The mutants cover authorization and listing from cached settings, a stale cursor completion, and using an unavailable receiver receipt to advance the cursor. Witnesses cover backlogged delivery under an edit, filter exclusion, a delayed arrival after delete, and an actual repeat delivery after a lost response and election.
## Token revocation and role changes

Three voters, two members, two clients, one token or one custom role, one dropped refresh, and one endpoint partition are in scope. The model quantifies over each focusing endpoint, answering endpoint, and voter relay. It projects onto a single ingress and request/stream because authorization state for each ingress is independent in this design. A versioned role follows grant, reduce, re-grant, and deletion. The revocation is irreversible. The modeled permission is the scale write. Other authorization paths, quorum loss, storage restart, and physical propagation are outside this model.

The candidate commits an authorization revision and installs a minimum revision fence at the answering endpoint before reporting success, even if its ordinary applied view is behind. The endpoint must load that revision or use a quorum-derived result. Remote endpoints can use a stale cached revision only for a bounded lease. At the end of the modeled window they use a current authoritative revision while reachable. A stale refresh cannot reduce the local revision. The relay carries the credential and action identity so final apply can check the committed authorization revision. Active token streams subscribe to invalidations and retry expiration. The model adds weak fairness only to refresh retries and timers. Liveness checks eventual closure when reachable, with no bound in seconds. The logical age window distinguishes early and deadline request observations. It assumes authoritative fallback is available and does not prove a five-second window, latency under 50 writes per second per endpoint, or live stream shutdown within five seconds.

Mutants cover answering before installing the token fence, an overlong token or role cache lease, trusting authorization from a stale relay, retaining revoked streams, retaining a deleted role, and failing to honor a re-grant. Witnesses distinguish answering-endpoint revocation, remote revocation after loss, a relayed request crossing reduction, and re-grant or deletion observed on a member. The candidate adds a revision barrier per successful authorization change, an authorization check per applied relayed write, bounded authorization reads for stale endpoints, and invalidation/expiry tracking for active streams.


## Adoption boundary

The job and authorization models describe steady-state protocol changes. Their adoption requires compatible launch workers and authorization endpoints. The webhook protocol includes a guarded offline activation profile for daemon versions. Receivers continue to use ordinary HTTP.
