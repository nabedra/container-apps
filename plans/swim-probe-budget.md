# Share SWIM probe slots and verify newer live evidence

In the hosted one-helper cases, every causal probe stayed within six messages while
the node-period aggregate exceeded six. Each member could start one regular probe and
two separate suspicion rechecks each period. In the covered crash case with 2,000 members
and 20% loss, 1,955 survivors held the target dead at incarnation zero and 44 still held
it alive at incarnation one after 88 periods. Those 44 correctly kept the newer evidence.
[Hosted fixtures](https://github.com/nabedra/container-apps/actions/runs/47726252398)

In measured seed 1301 with one helper, the 50-period window contained 232,869 pings,
248,454 acknowledgments, 124,033 helper requests and only eight join messages. Join
traffic therefore accounts for less than 0.0001 messages per node-period and cannot
explain the aggregate overage.

## Proposed scheduling

Give every member one existing probe start per period. Use three rotating preferred
classes for ordinary probes, suspicion rechecks and verification requests. An unused slot
goes to another ready class. Choose the oldest suspicion recheck or oldest verification
hint within its class. This preserves continuous ordinary coverage when there is no other
work, ordinary opportunities in sustained bursts, and opportunities for each ready class
independent of arrivals in the other classes. An overdue suspicion still needs a failed
recheck before the existing expiry handler can declare death. Direct probes, helper count,
timeout, acknowledgment validation, probe lifetime, suspicion timer and retransmit limits
are the existing rules. The production interval emits one new bounded probe. The traffic
fixture continues counting every send across 50 periods, including in-flight and join
traffic, and keeps attribution to each probe separately.

When a valid, older death is received for a member known alive at a newer incarnation,
mark that incarnation eligible for one prioritised ordinary probe. A stale report cannot
change the member record or directly clear, create or expire a suspicion. The verification
uses the local target address, normal direct and helper probes and the existing failure
and refutation path. Fresh evidence of failure can produce and disseminate a declaration at
the newer local incarnation. An ordinary or suspicion probe already in flight for that
target can serve the verification. Deduplicate hints by target and the local incarnation,
and bound queued hints per node. A newer contact or changed local record invalidates an
older queued task. Store at most one recent verification marker per known membership row.
A rejected stale or unauthenticated packet cannot publish liveness, allocation or voter
state. The wire is unchanged and old and upgraded peers exchange the same probe and
gossip messages. The scheduler lives only on each upgraded peer.

## Design review

The focused model uses two observers and one subject. The profiles cover two simultaneous
regular callers, an older death racing newer live evidence, a repeated lower-incarnation
hint, invalid authentication, a lost reply and a crash. It abstracts the direct and helper
path as a probe report. A positive or failed probe completion is separate from arrival of a
hint. The proof checks admission and class rotation. The hosted seed suite checks real
message attribution, aggregate load and timing. A directed differential must establish
that the same old report leaves a live newer subject alive and that fresh verification
of a genuinely failed subject permits a newer death. The same seed 1301 must rerun, with
no changes to its eligible crash target. The test retains the 20% seeded loss and no-gossip
control.

| Record | Property | Negative control |
|---|---|---|
| SCA-001 | `SCA001_OneProbeSlot` | Start a verification and ordinary probe in the same period. |
| SCA-001 and SCA-002 | `SCA001_OrdinaryProgress` | Always prefer rechecks over ready ordinary probes. |
| SCA-002 | `SCA002_VerificationProgress` | Leave a received stale-death mismatch unverified. |
| SEC-006 | `SEC006_StaleHintInert` | Demote the newer live member from an old death alone. |
| SEC-006 | `SEC006_HintRequiresAuthentication` | Admit a verification from an unauthenticated packet. |
| SEC-006 | `SEC006_OncePerIncarnation` | Admit duplicate work on an already observed incarnation. |

The current merge, authenticated wire decoder and consensus hint boundary remain the
authority for packet validity and state mutations. The model establishes no millisecond
bound and does not imply a bound for unbounded loss. Keep the existing refutation and
current acknowledgment paths for SCA-003. The causal control uses an actual death from a
temporarily cut observer, a genuine acknowledgment revealing the subject's incarnation
after healing and the delayed original death at a different observer. Both builds receive
the same genuine acknowledgment. Only the raised incarnation rejects the earlier death.

Hosted TLC exhausted the 49-state budget profile and 3,444-state repair profile with
zero states left on either queue. All six mutant/control pairs matched and both the live
newer-incarnation and verified-failure witnesses were reached, with no uncovered actions.
[Design result for `2d5b0df`](https://github.com/nabedra/container-apps/actions/runs/47727699458/job/146329730318)
