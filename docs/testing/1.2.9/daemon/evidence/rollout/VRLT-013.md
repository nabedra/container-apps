# VRLT-013 — Verified cutover preserves serving and data ownership

**PASS on 2026-12-26.** Small served while Resilient was built and verified on AWS. A deliberate verification failure kept all production traffic on Small. After recovery the traffic shift and drain completed with 1,981 successful HTTPS writes, 40 successful deploys and one unchanged writer.

## Dedicated two-zone routes, one authorized attempt

The [checker](../../helpers/VRLT-013/check.py) ran at `e2825e5da53b4bad894b672b76f610a019813098` on eight Ubuntu 24.04 `m7i.2xlarge` machines in us-east-1. One hosted the operator's HAProxy and independent SQLite writer, one ran Small, and a distinct Resilient cluster had one voting controller and one private ingress worker per zone across 1a, 1b and 1c. All seven NCA machines had binary SHA-256 `ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e` with the [local registry override for the inactive AWS responder](../../helpers/VRLT-013/builtin.patch). Both deployments used the same pinned app `sha256:725013ec6b0f3b2769829c6d75aac0772d83268c8e51ee9ccde6505e1b97f0df`. Local listener addresses supplied the test names' destinations. HTTPS checked the certificate against each hostname.

**Rejection and recovery.** Blocking only m8's approved SSM relay produced six rejected packets and a TLS connection failure. The other two workers retained TLS access. NCA reported exactly us-east-1b impaired. Verification failed before any shift. Small's session count rose from 331 to 518 while all three replacement weights and production totals stayed zero. The same writer retained all ten seeds and rows rose from 339 to 524. Removing the fault restored SSM TLS, direct HTTPS and readiness on all three workers, with all three votes available.

**Capacity and order.** Each test hostname had its own app with two ready pinned replicas in the selected zones. All 100 HTTPS reads per pair at 10/s returned the expected app stamp, original writer and seed. Each pair (1a/1b, 1b/1c and 1a/1c) received 50 sessions per selected ingress and zero through the third. The primary web app remained HTTPS-healthy with one ready replica per zone in all three observations. Both paths and the serving hostname on every ingress passed verification before the first production shift.

| Phase | Small writes | Resilient writes | Small / Resilient deploys |
| --- | ---: | ---: | ---: |
| Initial, build, rejection and verification | 1,000 | 0 | 20 / 0 |
| 25% to Resilient, 20 s | 151 | 49 | 2 / 2 |
| 50%, 20 s | 100 | 100 | 2 / 2 |
| 75%, 20 s | 50 | 150 | 2 / 2 |
| Drain | 0 | 80 | 0 / 2 |
| Resilient only, 30 s | 0 | 301 | 0 / 6 |

HAProxy held three active Small sessions when its weight went to zero. All 12 additional held HTTPS responses, including those three, finished with their original route and writer. The batch completed 7.999 s after drain began. Small fell to zero active sessions and its total stayed at 1,309 through the rollback window. Direct Small HTTPS still worked.

The [complete GET stream](assets/VRLT-013/round5-attempt1-requests-screened.jsonl.gz) dispatched 1,981 consecutive writes over 197.999 s (10.00005/s, largest interval 0.101 s). The [deploy stream](assets/VRLT-013/round5-attempt1-deployments-screened.jsonl.gz) submitted the pinned image with a changing stamp to separate app copies every 5 s over 194.999 s (largest interval 5.001 s). All 40 committed and reached Ready. Neither stream had a failure.

A second writer process exited 73 at the exclusive lock. The original process survived and the database had exactly one authority and one distinct write owner. The database and integrity-checked backup matched on all 1,991 rows, including 1,301 Small writes, 680 Resilient writes and ten originals. Reconstructing the expected keys, values and paths from the GET stream gave the same contents SHA-256 `327bd5464e75c03b7b72c76e4ae7a930f9eb325aa8d83761c7887fc49bec7116`.

The [screened observations](assets/VRLT-013/round5-attempt1-observations-screened.json) cover the operator-managed switch. Installer and managed load-balancer lifecycle checks are separate. The runner reported 285 s, six billed fleet minutes and $0.32. Read-only cleanup inventory found zero remaining record-tagged machines or volumes. This consumed the one authorized attempt. The reproduction command for this revision is

    scripts/aws/check run VRLT-013 --ref e2825e5da53b4bad894b672b76f610a019813098

## Historical results before the independent routes

**PARTIAL_PASS after the final owner-authorized live check.** Real AWS Small and Resilient ran the same pinned app. The failed-verification control passed, and restoring the failed dependency recovered all three ingress workers' approved connectivity. The Small request/deploy streams continued with zero failures. The second of three pre-shift capacity-pair rollouts did not reach Ready in 180 s. Weighted traffic shift, old-connection drain, and the final database/backup audit remain unobserved.

## Earlier authorized round summary

**BLOCKED after the authorized additional round.** The private-peer runner was repaired, and the final real AWS fixture was established. Small's initial pinned app did not reach Ready within its 180 s wait. The cutover, failure control and traffic/deployment streams were never started. Both authorized attempts are recorded below, and both fleets were cleaned up.

## Historical preflight

**BLOCKED.** The required real-AWS positive cutover and the failed-verification control need a live fixture outside the current runner's provisioned topology and permissions. This is a read-only preflight of the fixture, with no AWS API invocation, installer execution or resource creation. No product attempt was made.

## Observation

- Revision `f42e32d2eb0f698cc565d8fa4340594338da2e27`. Ubuntu 26.04.1 LTS, Python 3.14.4 in a separate Linux checkout. No NCA binary built or executed, so no binary hash, remote machines or live measurements.
- `scripts/aws/setup.yaml` defines three subnets with public IPv4 assignment and a default route to an internet gateway. `scripts/aws/check` assigns machines to those subnets and restricts helper mode to one controller. The `TesterPolicy` allows `cloudformation:DescribeStacks` on the test stack only. None of the four runner roles grant CloudFormation creation, ELB creation or target registration, DNS changes, private subnet or NAT gateway creation.
- In contrast `aws-handler/stacks/small.yaml` defines a single public subnet. `aws-handler/stacks/resilient.yaml` defines three public/private pairs, three zonal NAT gateways, `Front` (public application NLB) and `Api` (internal NLB). Existing-network inputs still require private subnets, the external ingress target group and approved egress. The runner cannot provision those prerequisites for either the installer or an operator-provisioned Resilient cluster.
- [Raw preflight](assets/VRLT-013/preflight.log). Exit 2 signifies the absent live fixture. The preflight resource scanner only recognizes resources with `Type` immediately following their logical name. Consequently the raw output omits `Front`, whose `Condition` precedes `Type`; direct source inspection shows the public NLB at `aws-handler/stacks/resilient.yaml:212–221` and the internal NLB at lines 229–236. The static review does not establish actual account permissions beyond the versioned runner policy.

## Frozen criteria

| Required observation | Evidence |
| --- | --- |
| Small pinned app and persistent owner on real AWS; build Resilient alongside it | Unobserved. No AWS resources provisioned. |
| Verify both paths, shift traffic and drain the old path in order | Unobserved. No shared traffic-manager fixture or private-network path. |
| HTTPS at 10 GET/s during migration; repeat deploys every 5 s; zero request/deploy failures | Unobserved; no requests or deploys issued. |
| Written data remains present; at most one writer | Unobserved; no persistent writer, write history or stored data to inspect. |
| Negative control: fail replacement verification before shifting, original route and data owner remain | Unobserved. No live verification exercised. |

## Repeat and next check

From the record revision, run the preflight on an isolated Linux checkout:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-013/preflight.py .
```

The full check needs an authorized disposable live AWS fixture with the budget and cleanup gates extended to cover both layouts, load balancers, private-zone networking and traffic management, a trusted runner able to reach both admin endpoints, domains/certificates, approved outbound access, pinned application image, and a persistent data store with exclusive write ownership. Use the actual signed release, or matching clean `PreparedAmi` for each installer as documented in [the installers](../../../../../../aws-handler/stacks/README.md).

The owner-facing journey specifies an operator-run switch. Exercise that sequence using the chosen traffic manager and deployment entry points:

1. Start Small with the pinned image and persistent data owner. Save its cluster ID, original owner identity, image digest and initial records. Begin timestamped HTTPS requests to the serving domain at 10 GET/s and repeat deployments every 5 s; keep counters and timestamps throughout the overlap, migration and drain.
2. Build Resilient alongside Small. Verify distinct cluster IDs, one voting controller and one ready ingress worker per zone, approved outbound access and HTTPS under a separate test domain. Deploy the same image digest and verify the capacity and dependency checks while Small continues serving.
3. Run the negative control before switching production traffic. Deliberately break a replacement-path verification condition, record the failed check and verify routing still targets the original path, its request/deploy stream keeps succeeding, and the original data owner continues to be authoritative with the original records intact. Repair the fixture for the successful sequence.
4. Verify the replacement again. Keep one data owner. For a shared database retain a single write authority; for a disk transfer stop writes, fence the former writer, verify restored records and only then authorize the new writer. Save write-authorization events and verify that no intervals overlap and all required records survive.
5. Shift the serving domain gradually to Resilient, check routes and deployments on both paths and let the old connections drain before retiring Small. Continue the streams through the switch and drain, record the traffic-manager chronology, and count every request and deployment outcome. Check zero failures, record count/hash and the data-owner history. Preserve original resources until the rollback window ends and remove only resources owned by the disposable fixture.

These are live observations still required by the frozen criteria, with supporting checks from the [migration journey](../../../../../product/JOURNEYS.md). The preflight records only why the existing runner cannot supply them.

## Authorized additional round, attempt 1 of 2 (2026-12-26)

**BLOCKED.** The live runner accepted the new operator-managed fixture but failed while preparing private peers, before its record command began. No frozen sentence was observed. Both GitHub builds succeeded at revision `e288fe35c`, and the runner reported eight timed `m7i.2xlarge` machines for one minute ($0.08). It exited `machine`, with reason `could not prepare private peers`. The screened [runner results and binary hashes](assets/VRLT-013/round2-attempt1-runner-screened.json) and [machine diagnostics](assets/VRLT-013/round2-attempt1-machine-selected.txt) retain the relevant observations. A read-only post-run check found zero allocated record-tagged machines and zero remaining tagged volumes.

The first private peer received the signed Ubuntu packages, including Docker and jq, from the runner. Its `scripts/run/host.sh` then failed with `PermissionError` while `sudo python3` tried to rewrite an unprivileged user's pre-existing temporary Docker configuration in sticky `/tmp`. The main host logged the same failure. The runner stopped before the migration checker could inventory the fleet, install the pinned app, start Small or issue requests. The underlying bug was in fixture preparation. The next check is the same live operator-managed cutover after the runner's temporary file is opened by its owner.

## Authorized additional round, attempt 2 of 2 (2026-12-26)

**BLOCKED.** The operator-managed checker ran on real AWS at revision `cd1e8cdb940f06f5b83ed3e79dc8126366447451`. The tested executable SHA-256 was `ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e`. The build's fixture override pinned the inactive AWS responder to a local registry. Eight Ubuntu 24.04 `m7i.2xlarge` machines were allocated for about five minutes ($0.29). Real IMDS and EC2 inventory confirmed one no-public-IPv4 worker per zone across `us-east-1a`, `us-east-1b` and `us-east-1c`. All seven NCA machines had the same executable and pinned app image. The registry served the manifest digest verified by the checker, `sha256:21970d2e1effab497d161cce1e997a0bdde35d96c36085f7c50fa6dfd54d76b1`.

The independently durable SQLite writer on m1 held its exclusive process lock, returned the original seed and rejected an actual second writer process with exit 73. The actual Ubuntu HAProxy binary accepted the production, replacement and fixed SSM TLS-passthrough configuration. Small had one real voting machine with ingress and its AWS identity matched EC2 inventory. The initial pinned app's `c.deploy(...).wait_ready(timeout="180s")` then raised `DeploymentError`, through the SDK's wait-expiration branch at `_common.py:326`. The timestamps on the singleton observation and stop differ by 180.041 s. Its deployment status text and pod health were not captured, so the cause of the initial app readiness failure is undetermined. The record's starting condition was absent, and no cutover behavior was observed. Neither the timed HTTPS request file nor the repeated deploy file was produced. [Screened runner and checker observations](assets/VRLT-013/round2-attempt2-observations-screened.json).

| Frozen required observation | Final additional-round result |
| --- | --- |
| Real AWS, Small running the pinned app with one persistent owner, build Resilient alongside it | Actual private AWS topology, manifests, exclusive durable writer and Small machine verified. The pinned app never reached Ready in its 180 s wait. Resilient was not built. |
| Verify both paths, shift traffic and drain the old path in order | HAProxy config parsed. The sequence did not begin. |
| HTTPS at 10 GET/s, deployments every 5 s; zero request/deploy failures during the switch | Timed streams never started and no stream artifacts were present. |
| Written data remains present; at most one writer through cutover | Initial seed and one writer lock observed with a second writer rejected, but persistence and exclusivity during the unstarted cutover remain unobserved. |
| Negative control: fail replacement verification before shifting, keep original path and the data owner | No replacement verification was run. |

The runner reported `failed` (command exit 1), with 261 s in the machine result. Read-only cleanup checks eventually observed zero remaining allocated record machines and zero tagged volumes. Both additional attempts have now been used. The checker and runner can be reproduced from the tested revision with:

```sh
scripts/aws/check run VRLT-013 --ref cd1e8cdb940f06f5b83ed3e79dc8126366447451
```

A future authorized check first needs sanitized initial deployment state, target and pod-reason diagnostics, and evidence of the app's dependency reachability from the Small workload. Once that starting condition is established, the frozen operator-managed migration still needs the entire continuous request/deployment sequence, real failed candidate verification, recovery, weighted shift, drain and single-owner data audit. No additional attempt was dispatched.

## Fresh authorized round, attempt 1 of 2 (2026-12-26)

**BLOCKED.** The checker ran at revision 1eeae227b752b11713a4bd1ba0dd5d21a387fe6b with the product binary SHA-256 ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e. Eight Ubuntu 24.04 m7i.2xlarge machines were allocated for six minutes ($0.31). The private workers, same binary and pinned image digest sha256:50fe4474a56a443893a1e6f1ef68d719d280c9cc56fe0a6c2db42d1f08aeee75 were verified. The original seed and exclusive writer were intact, with a second writer refused (exit 73). Every NCA host and a regular Docker container of the pinned image on each host read the original writer successfully.

The one-machine Small cluster committed its app and started the pinned container. The deployment still reported rolling_out at the SDK's 180 s wait deadline: desired 1, running 1, ready 0, pending 0. Direct curl from the NCA host to the actual pod returned 200 from both the app's local readiness endpoint and actual writer-backed health endpoint. The original writer's host endpoint also returned 200. This time the diagnostic identified the fixture defect. The product's app health declaration materializes HTTP checks as GET <health>?probe=ready and GET <health>?probe=live (daemon/src/state/deploy.rs, function probes). The fixture matched the complete request target against /ready and forwarded the unmatched query-bearing target to the writer, which accepted only its exact /health path and /record/… . Thus the daemon's readiness/liveness request followed a different fixture branch from the successful direct curl. The prior fixture's exact /health handling had the same defect. The next check must split the HTTP path from its query and directly verify the daemon's actual probe targets.

The migration sequence, negative control, 10 GET/s writes, repeated deploys and final data audit never started. The runner reported command exit 1 and 262 s in the result. A read-only post-run inventory confirmed zero remaining record-tagged machines and volumes. [Screened runner and checker observations](assets/VRLT-013/round3-attempt1-observations-screened.json).

## Fresh authorized round, attempt 2 of 2 (2026-12-26)

**PARTIAL_PASS.** Revision f91cb5fd8195ea2be5a5030f4f841d869311e45f ran product binary SHA-256 ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e on eight Ubuntu 24.04 m7i.2xlarge machines in three real AWS zones. The pinned app manifest was sha256:2e177a8920584ae99d1ba654d3caf85598238da559bd2644be9519ecdffa51de on all seven actual NCA hosts. The Small cluster was serving direct and traffic-manager HTTPS against one actual durable writer, with all ten seed rows and the second writer refused (exit 73). Its one pinned NCA pod was Ready, and both actual query-bearing readiness and liveness targets returned HTTP 200.

The following chronology is relative to that verified Small HTTPS observation. Streams began immediately after it.

| Elapsed | Live observation |
| --- | --- |
| 0 s | Small pinned app ready and original writer verified through both HTTPS paths. |
| 28.889 s | Distinct Resilient cluster enrolled, with one actual voting controller and one private ingress worker per zone. |
| 30.127 s | Resilient deployed the identical pinned app. |
| 31.2 s | HTTPS stream began marking requests as negative-phase, after initial candidate HTTPS and all replacement health and zone checks had succeeded. |
| 52.280 s | The negative verification assertion stopped the check. The zone policy reported us-east-1b impaired, Ready web counts of 1/0/2 across a/b/c and votes 3/3. Production still targeted only Small, and the original writer remained authoritative. |
| 52.295 s | Failed checker result recorded, with candidate shift and drain unreached. |

The checker removed m8's approved SSM endpoint host mapping, recorded the original owner's snapshot, then took direct worker probes. These immediate probes returned SSM HTTP 400 on all three workers and healthy ingress/direct HTTPS. It then waited for the authoritative impaired-zone state. The latter was observed, but the code judged replacement verification from the earlier all-healthy probe sample. Therefore its verification gate still said true and the assertion failed. Production remained HTTPS-healthy, Small's weight was 3 with all three replacement weights 0 and zero replacement production connections. The durable owner and all ten seed records were unchanged; the recorded row count grew from 324 to 533 during this window. These facts show that the product reported the actual zone impairment and the original path continued serving during the attempted rejection. They leave the complete operator negative-control verification unproved because the immediate dependency probe had not yet reported the injected failure.

The 523 actual HTTPS write requests (contiguous sequence 0–522) all succeeded against Small. They span 52.199 s at the scheduled 10/s cadence, with maximum dispatch interval 0.101 s, dispatch lag 0.001 s and request elapsed time 0.053 s. By phase, 151 ran before the build, 161 during it and 211 during the attempted negative control. The 11 actual repeated deploys (sequence 0–10) all committed and reached Ready. Maximum dispatch interval 5.001 s, dispatch lag 0.001 s and deploy-to-ready elapsed time 1.030 s. There were 4 initial, 3 build-phase and 4 negative-phase deploys. The final observed 533 database rows equal 10 original seeds plus 523 successful writes, under one writer. The full row-by-row backup audit was unreached.

The runner reported failed (command exit 1), with 145 s in the machine result and four allocated minutes ($0.19). Read-only post-run inventory confirmed zero remaining record-tagged machines and volumes. The [screened observations](assets/VRLT-013/round3-attempt2-observations-screened.json), [all timed HTTPS writes](assets/VRLT-013/round3-attempt2-requests-screened.jsonl.gz) and [all repeated deploys](assets/VRLT-013/round3-attempt2-deployments-screened.jsonl.gz) preserve the raw checker results and complete recorded streams.

The frozen positive verification, weighted shift, connection drain, post-shift traffic/deploy streams and final persistence audit remain unobserved. The owner authorized one further attempt to observe deliberately failed dependency and impaired policy together with fresh probes before judging verification, then restore and verify the replacement before changing traffic.

## Owner-authorized extra attempt (2026-12-26)

**PARTIAL_PASS.** The final authorized run tested revision 65bed52b45cde740ece0e49a0b68ff4d56c895b1 and product binary SHA-256 ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e. Eight Ubuntu 24.04 m7i.2xlarge machines in three real AWS zones carried the operator-managed fixture. All seven NCA machines ran the same binary and pinned image digest sha256:16b785c598bbbdee9ce6d076c46264bc8cbe850b4691c5e1af8e2a829da59c3e. The writer rejected a second process (exit 73); the pinned Small app was Ready with one authority and the ten original seed rows, direct HTTPS and HAProxy production HTTPS. All actual hosts, regular pinned-image containers and the real NCA Small pod verified connectivity to the original writer.

The additional check deliberately rejected only private worker m8's approved SSM relay address on TCP/443, using a dedicated nftables output table. The other workers, writer endpoint and ingress traffic were unaffected. The product and fresh direct probes were observed together. The following chronology is relative to verified initial Small HTTPS.

| Elapsed | Live observation |
| --- | --- |
| 0 s | Small app Ready, direct and traffic-manager HTTPS verified on original writer. |
| 28.988 s | Distinct Resilient cluster enrolled with three real voting controllers and one private ingress worker per zone. |
| 30.202 s | Resilient deployed the identical pinned app. |
| 31.951 s | Targeted rejection of m8's fixed SSM TLS relay installed. |
| 32.780 s | Fresh m8 SSM probe failed (curl exit 7, HTTP 000); healthy survivors still passed. |
| 38.597 s | Same fresh dependency failure and sole impaired product zone us-east-1b observed together. |
| 49.676–49.972 s | Second sample still showed the same fault and impairment. Failed replacement verification gate passed. |
| 50.227 s | Owned fault rule removed. |
| 56.910 s | Fresh HTTP 400 SSM TLS responses, direct HTTPS and readiness on all three private ingress workers, and no impaired zone in the product view. |
| 70.024–90.989 s | First two-zone capacity test with the m6 zone excluded. Exactly two Ready pinned replicas in us-east-1a/b served 100/100 candidate HTTPS GETs at 10/s with excluded ingress weight 0. |
| 273.503 s | Second pair rollout diagnostics showed desired 2, ready 2, running 2, pending 1 and deployment rolling_out after the 180 s wait. |
| 282.088 s | Check stopped with DeploymentError. |

The deliberate negative control completed successfully. m8's rejected TLS relay produced six matched rejected packets and direct curl exit 7/HTTP 000. Both healthy workers retained SSM TLS HTTP 400, ingress readiness and writer-backed HTTPS. The product's impaired zone was exactly us-east-1b, with votes available/total 3/3. Verification was false. Production remained HTTPS-healthy. Small's HAProxy weight was 3 throughout the control, and its session total grew 315→503; the three Resilient production weights and session totals were 0 both before and after the rejection. The original authority, unique write owner and ten original records were unchanged; durable rows grew 323→510. After the dedicated fault was removed, fresh probes and the product zone policy agreed that all ingress dependencies had recovered. These facts observe the frozen failed-verification requirement.

The second capacity rollout required the m6 and m8 workers, excluding m7. The existing pinned Ready replicas stayed on m7 and m8, each returning HTTP 200 on readiness, liveness and writer health; a further pinned pod remained unplaced and pending. The diagnostic categories included cpu and memory, a generic no-placement message that does not establish resource exhaustion. The source explains the placement conflict. The scheduler records a healthy zone for each currently active instance ([scheduler/mod.rs, lines 295–305](../../../../../../daemon/src/scheduler/mod.rs#L295-L305)). It makes that zone mandatory for a rollout instance and filters other zones out before checking label and resource fit ([scheduler/mod.rs, lines 386–432](../../../../../../daemon/src/scheduler/mod.rs#L386-L432)). The first pair used the m7 worker in us-east-1a. The second pair changed the selector to exclude m7 and use m6 in us-east-1c instead. With only one worker per zone, the mandatory original zone had no matching replacement. The protected retirement rule also requires a ready replacement in the original healthy zone or another eligible ready instance that still covers that zone ([state/zones.rs, lines 299–354](../../../../../../daemon/src/state/zones.rs#L299-L354)). These restrictions account for the original ready pod staying in place and the replacement remaining unplaced. The checker stopped before full three-zone placement verification and before any weighted production shift. The remaining two capacity pairs, drain of old production connections, post-shift HTTPS and deployments, and final row-by-row backup audit were unobserved.

All 2,736 contiguous timed HTTPS writes (sequence 0–2735) succeeded via Small. Dispatch span 273.499 s, maximum interval 0.101 s, maximum lag 0.001 s and maximum observed request elapsed time 0.055 s. Phase counts were 151 initial, 162 building, 190 negative and 2,233 verifying. The 55 contiguous timed deploys (sequence 0–54) all committed and reached Ready on Small. Dispatch span 269.999 s, maximum interval 5.001 s, maximum lag 0.001 s and maximum deployment elapsed time 12.073 s. Phase counts were 3 initial, 4 building, 4 negative and 44 verifying. These measured streams ended when the separate capacity rollout timed out; they provide no post-shift outcome.

| Frozen criterion | Extra-attempt observation |
| --- | --- |
| Small running a pinned app and one persistent owner, build Resilient alongside it on real AWS | Observed, including same pinned image and distinct three-zone voting cluster. |
| Verify both paths, shift traffic and drain the old path in order | Both paths served and failed dependency recovered. First capacity pair passed; second pre-shift rollout timed out. Shift and drain unobserved. |
| HTTPS at 10 GET/s, deployments every 5 s; zero request or deploy failures throughout switch | 2,736/2,736 writes and 55/55 repeated deploys succeeded throughout build, negative control and attempted pre-shift verification. Shift stream unobserved. |
| Written data remains present with at most one writer | One original authority, seeds and increasing writes during build and rejected verification; final cross-path database and backup audit unobserved. |
| Deliberately fail replacement verification, keep old path and original data owner | Observed, including fresh positive controls on unaffected workers, product's sole impaired-zone result, verification false, zero replacement production traffic, unchanged original authority and increased rows. |

The runner exited 1, reporting 367 s in its result, seven allocated minutes at $0.39. Read-only cleanup inventory verified zero remaining record-tagged hosts and volumes. The [screened observations](assets/VRLT-013/round4-attempt1-observations-screened.json), [complete timed HTTPS writes](assets/VRLT-013/round4-attempt1-requests-screened.jsonl.gz) and [complete repeated deploy stream](assets/VRLT-013/round4-attempt1-deployments-screened.jsonl.gz) preserve the final attempt. The only approved extra attempt has been used. Reproduction command for this attempt:

    scripts/aws/check run VRLT-013 --ref 65bed52b45cde740ece0e49a0b68ff4d56c895b1
