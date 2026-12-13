# VLIFE-002 runtime overrides

All 20 seeds passed in each commit order. An override committed at 11:30 extended the original 12:00 deadline to 13:00, and the old timer returned `ignored`. The app kept the same pod IDs, declaration, desired revision and generation. A four-hour redeploy preserved the three-hour override. In the opposite order, the live expiry task stopped the app at 12:00 and the later override returned `conflict`, with three initial pod creations and zero replacements before explicit start. The new activation began at 12:01 with the declared two-hour default and ignored the replayed command for the first activation. The slowest observed expiry across the 20 timer-first deliveries took 932 ms against a two-interval limit of 2 s.

Separate cases verified a four-hour declaration takes effect in the absence of an override, a three-hour override set while pending leaves the clock null until first execution, and an explicit null survives redeploy and passes the original deadline plus two timer intervals without an expiry proposal. Shortening below elapsed time stopped the app once, observed in 8 ms. The scoped deploy token could read the app but received `forbidden` from the lifecycle route. Its attempt changed no app status, desired revision, activation or pods and recorded no app lifecycle command in Raft.

Removing the deadline check in an isolated source copy caused seed 0's 12:00 timer to stop the extended activation. The command returned `done` where the fixture required `ignored`.

- [Fixture, clock injection and delivery method](../../helpers/lifecycle/README.md)
- [Baseline seed, request, ordered commit, status and pod histories](assets/VLIFE-002/clock-baseline.jsonl)
- [Negative-control trace](assets/VLIFE-002/clock-controls.jsonl)
- [Build and environment provenance](assets/VLIFE-001/clock-provenance.txt)

## Earlier Docker smoke

Using the four-node WSL Docker fixture through a follower, the SDK extended a live four-minute declaration to five minutes measured from the first running instant. Explicit null cleared the deadline and survived an identical redeploy. The declaration still read four minutes, and the pod ID and generation were unchanged. Shortening to one second after that deadline had already elapsed suspended the app with reason `max_runtime`. The server refused a later extension. Explicit start restored the declared four-minute default.

- [SDK smoke and linked raw results](VLIFE-001.md)
