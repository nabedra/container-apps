# VIMG-001 Private images

**Verdict: PASS** (proposed), after one fix attempt. Date: 2026-12-13. Product: `release/1.2.2` at `a725db55`. Every sentence of the pass criteria was observed true in the run at `a725db55`.

## History

1. First run at `8115600a`: `test result: FAILED. 5 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 17.71s` ([test-run.log](assets/VIMG-001/test-run.log)). `no_secret_leaks` failed at its last step, the control "an app with a plain string image pulls with no credentials": every deploy with a string `image` was refused, `400 invalid`, `resources[0].image: required`. Cause: `split_image` in `daemon/src/v3.rs` took `image` out of the pod map before checking its shape and did not put a string back.
2. Fix attempt 1 (of 2), merged as PR #119 (`5b75ebce`, "Keep a string image in a v3 app or job declaration"): a string `image` is put back unchanged, an object is split into `image` and `image_credentials` as before, and any other value is refused as `invalid` at `image`.
3. Second run at `a725db55` (head of `release/1.2.2`, with PR #119 and PR #120): `test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 18.41s` ([test-run-a725db55.log](assets/VIMG-001/test-run-a725db55.log)). The whole file was run once and nothing failed, so no test was rerun.

Command, from `daemon/`, both runs:

```
~/nca122/bin/cg test --locked --features integration-faults,legacy-v1 --test v3_private_image -- --nocapture --test-threads=1
```

Nothing was run against AWS: the ECR endpoint and the instance metadata service are two small HTTP servers inside the test file, and every key, token and password is made up.

## What was observed (run at `a725db55`)

| Part of the pass criteria | Where | Result |
|---|---|---|
| `login`: the pull on a worker carries the username and the secret's value | `daemon/tests/v3_private_image.rs`, test `login_pull_and_rotation` | pass |
| `aws_iam` with keys on an ECR host: the fake ECR gets one `GetAuthorizationToken` call, and the test itself verifies its SigV4 signature from the specification (canonical request, string to sign, derived key, with `ring`; the product's signing function is not used) | test `aws_keys_pull` | pass |
| The worker pull carries username `AWS` and the token's password | test `aws_keys_pull` | pass |
| What the worker received and stored holds no AWS key: its sealed `worker_secret_cache` rows (opened with the worker's own key), its whole data directory, its stored view and the view built for it were searched for the secret key and the access key ID | test `aws_keys_pull` | pass |
| `aws_iam` with no keys: the worker asks the fake metadata service for a token, the role name and the role credentials, in that order, with the session token on the last two | test `aws_role_pull` | pass |
| The worker's ECR call is signed (verified by the test) with the role credentials, and the session token header is sent and signed | test `aws_role_pull` | pass |
| No controller makes an ECR call for that pull | test `aws_role_pull` | pass, see "Seen at deploy time" |
| A second pull within the token's life makes no new ECR call (keys and role) | tests `aws_keys_pull`, `aws_role_pull` | pass |
| With a token 20 minutes from expiry (the fake sets `expiresAt`), a pull makes a new call (keys: the deploy fetched one and the pull another, a later pull another again; role: one new worker call per pull) | tests `aws_keys_pull`, `aws_role_pull` | pass |
| New values for the login secret and for the AWS secret key, then a new pod: the pull uses the new values (the new key's signature verifies; the registry accepts only the new password), no deploy ran (app `version`, history length and event types unchanged), the existing pods keep their IDs and generation, and the fake runtime saw one container created and none stopped or removed | tests `login_pull_and_rotation`, `aws_keys_pull` | pass |
| `aws_iam` on `ghcr.io` is `invalid` | test `refusals_and_scope` | pass, `400 invalid` at `resources[0].image.credentials` |
| A literal `secret_key` or `password` is `invalid` at its path | test `refusals_and_scope` | pass, paths `...image.credentials.secret_key` and `...image.credentials.password`; the literal is not echoed; nothing was stored |
| Deleting a secret that a declaration's credentials name is `conflict` | test `refusals_and_scope` | pass, `409 conflict`; an unreferenced secret deletes (control) |
| A deploy token for the app: changing only `ref` succeeds; changing `credentials` is `403` | test `refusals_and_scope` | pass for a changed username, a changed secret, removed credentials, and ref plus username together; each refusal left the app unchanged |
| No secret value appears in any answer of deploy, preview, app get, status, pods, history, deployments, secrets list, apps list, machines, cluster status, the event page, the event stream, in the daemon logs, or in the serialized and `Debug` view of each machine and the worker's stored view, for the login password, the AWS secret key, the ECR passwords and the role secrets and session tokens | test `no_secret_leaks` (35111 bytes of answers, 21046519 bytes of daemon log) | pass |
| Control: the same search finds a password planted in the answers and one planted in the log | test `no_secret_leaks` | pass |
| Control: an app with a plain string image pulls with no credentials | test `no_secret_leaks`, last step | pass (failed at `8115600a`): `POST /v3/deploy` of `{"kind":"app","spec":{"id":"plain","image":"fixtures/plain:1",...}}` with `image` a JSON string was accepted, the worker pulled `fixtures/plain`, every one of its pulls carried no credentials (`auth` none) and was accepted |

## Changes to the test after the fix

- `registries_collection_is_gone` deployed its app as `{"ref": "fixtures/plain:1"}` only to go around the defect. It now declares `"image": "fixtures/plain:1"`, a plain string (the test passes; `registries_collection_is_gone` is also an observation for VDEL-001).
- `no_secret_leaks` already deployed its control as a plain string and needed no edit. The apps of the other tests use the object form because they declare credentials, and `dropped["image"]` in `refusals_and_scope` is an object on purpose (a `ref` with the credentials removed). Nothing was weakened.

## Seen at deploy time

The API node (node 0, the one controller) resolves the image to a digest when a deploy arrives, with the same credentials, so it makes ECR calls the worker pull does not.

- Keys: one ECR call in total, made by the controller at deploy; the worker made none. It cached the token and the worker's pull used the password the controller's voter delivered. The call verified against the secret key.
- Role: the controller made one ECR call during the deploy (signed with the controller's own role credentials from its own metadata service). The worker then made its own call, signed with its own role credentials and session token, and pulled. After the deploy returned the controller made no ECR call, and none at or around the pull. The sentence "no controller makes an ECR call for that pull" is judged on the pull itself.

The run at `a725db55` printed the same: `keys: the single ECR call came from node 0 (controller is node 0, worker is node 1)` and `role deploy: 1 ECR call(s) during the deploy, from nodes [0]; controller is node 0`.

## What the simulation cannot show

- The registry and Docker are the recording fake runtime; "the registry accepted the pull" means the fake's login check passed.
- All daemons run in one process, so the log capture is process-wide: "each daemon's log" is one combined log of the controller and the worker.
- The two roles return the same ECR password, because the fake registry takes one login per host. Which daemon called ECR is read from which daemon's own endpoint received the call.
- A worker restart's behaviour with a cached login was not tried here.

## Limits

- Before the run at `8115600a` the test file had three mistakes of mine: apps declared with plain string images (this hit the defect above), one credential-type change in the deploy token test that is refused as `invalid` before the token is checked, and an unused field. They were fixed in the test.
- `daemon/tests/support/fakes.rs` gained `FakeWorld::evict_images`, which empties a machine's image store so a second pod there pulls again. Without it the fake never pulls twice on the same machine.
- `daemon/tests/v3_certificates.rs` was edited (compiled only, not run): its comparison case used the removed `registries.read` collection and now uses `events.read` on `GET /v3/events`.
- No fix other than PR #119 was needed, so the second fix attempt was not used.
