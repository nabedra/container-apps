# Local daemon review

The campaign reviewed 21 concurrency, 19 coordination and 127 correctness records against their unchanged rubrics. The attempt ledger includes shared scenario observations and measured subcases. A successful subcase does not establish the full rubric.

- [Per-record observations and outstanding criteria](coverage.tsv)
- [Local attempts, measured times and enforced driver caps](attempts.tsv)
- [Grouped API, lifecycle, job, volume and metrics observations](bulk-observations.ndjson)
- [Separate real-Raft integration checks and their applicable scopes](integration-scopes.tsv)
- [Final retained-fleet attempts and targeted integration results](final-attempts.tsv)
- [Final phase traces, Docker events and measured runner timings](final-observations.ndjson)
- [Runtime inputs and source identities](runtime-inputs.json)
- [Reviewed integrated candidate and verified source replay](../laptop-review-candidate/)

The attempt paths refer to material under the local `/home/dev/nca-review-dec07` fixture directory. The linked per-record evidence files retain the narrow traces for reported counterexamples and substantial live observations. The grouped probe rows share the phase timeout and are not separate independent trials.

The clean stock baseline matches commit `773aa1b6068120b966e78ffa87f97745f909cc19` after line-ending normalization. The initial local fleets used that source with the prototype dispatch changes recorded in the source identity file. The integration suites were compiled from `e78e7e9` plus those dispatch changes. The reviewed integrated candidate came from a later known-compiling base with the separately archived changes.

The [dispatch runtime patch](dispatch-runtime.patch) applies to the clean `773aa1b` archive. The replay matched the retained runtime source file by file after newline normalization. The [runtime manifest](dispatch-runtime.sha256) covers `daemon/src`, `Cargo.toml` and `Cargo.lock` from the checkout root. Integration test files are tracked separately in the runtime inputs.
