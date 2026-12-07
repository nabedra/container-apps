# EDGE-025 Token with zero uses or past expiry refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: PASS
- Source: [`tokens_create` in admin.rs](../../../../../daemon/src/api/admin.rs#L2506), [`parse_duration` in types.rs](../../../../../daemon/src/types.rs#L1593), [`token` in mod.rs](../../../../../daemon/src/cli/mod.rs#L1274).
- Verification: At e345f35 the three-voter check verified the required invalid input messages, unchanged token list and event stream, and a visible one-use token with a 1s TTL. The original-handler control accepted zero and changed the token list. The native one-machine CLI rejected `nca token create --scope join --max-uses 0` without returning a credential. [Hosted API and original handler](https://github.com/nabedra/container-apps/actions/runs/47747364191/job/146392145532) [Native CLI](https://github.com/nabedra/container-apps/actions/runs/47747364191/job/146392145108)
- Performance: N/A. The one-second token TTL is an input boundary.
- Outstanding: none
