# VDEL-001 Removed surfaces

**Verdict: FAIL** (proposed, by the scale), because one sentence is false as written: `cargo check --locked --all-targets` with no features does not pass (exit code 101, errors in two test targets). Date: 2026-12-13. Product: `release/1.2.2` at `a725db55`. Every other sentence was observed true, and the failure is in test targets that need the `integration-faults` feature, not in the product: the library and the binaries compile with no features, and `--all-targets` with no features also failed at the 1.2.1 head `48afba81`. See "The failing sentence" and "A contradiction for the orchestrator".

## What was observed

All outputs are under `assets/VDEL-001/`. The tree was `a725db55` plus the one test edit of the VIMG-001 note.

| Sentence of the pass criteria | Where | Result |
|---|---|---|
| `cargo check --locked --all-targets` passes with `integration-faults,legacy-v1` | [cargo-check-features.txt](assets/VDEL-001/cargo-check-features.txt) | pass, exit code 0 (warnings only, in four test targets) |
| `cargo check --locked --all-targets` passes with no features | [cargo-check-no-features.txt](assets/VDEL-001/cargo-check-no-features.txt) | **fail**, exit code 101 |
| (same, product code only) `cargo check --locked`, no features | [cargo-check-plain.txt](assets/VDEL-001/cargo-check-plain.txt) | pass, exit code 0 |
| A search of `daemon/src`, `sdk/python/src` and `aws-handler/aws_handler.py` for each removed name of sections 1 and 4 of the plan finds no definition and no use | [name-search.txt](assets/VDEL-001/name-search.txt), [definitions-checked.txt](assets/VDEL-001/definitions-checked.txt) | pass, see "The search" |
| A new cluster's `state.db` has no table `capacity_request`, `capacity_required` or `machine_idle_policy` | `daemon/tests/v3_machine_scale.rs`, test `removed_machine_autoscaling_has_no_state_or_wire_path`, step `[D1]` | pass, on each of the three nodes; control: `machine_scale`, `shortage` and `machine_idle_episode` are there |
| `GET`, `PUT` and `DELETE` on `/v3/registries` and `/v3/registries/x` answer `404` | `daemon/tests/v3_private_image.rs`, test `registries_collection_is_gone` | pass for the admin key (asserted), and the printed answers of the read key, a deploy key for `app/acme` and no key are 404 too, 6 of 6 each (`GET`, `PUT`, `DELETE` on both paths). Controls: `GET /v3/secrets` and `GET /v3/apps` answer 200 |
| `nca registry list` exits nonzero as an unknown command | [cli-registry-list.txt](assets/VDEL-001/cli-registry-list.txt) | pass: `error: unrecognized subcommand 'registry'`, exit code 2 (the same text and code as for `nca foo list`). The command list of `nca --help` has no `registry` |
| `import nabedra_container_apps` exposes neither `RegistryInfo` nor `Cluster.registries` | [python-handler.txt](assets/VDEL-001/python-handler.txt) | pass, see "Python" |
| The handler variables `MIN_MACHINES` and `MAX_MACHINES` (specification) | [python-handler.txt](assets/VDEL-001/python-handler.txt), [name-search.txt](assets/VDEL-001/name-search.txt) | pass: no match in `aws-handler/aws_handler.py`; the handler reads `INSTANCE_TYPES`, `SUBNETS`, `SUBNET_ZONES`, `LAUNCH_TEMPLATE`, `EFS` and `NCA_ATTEMPT_TIMEOUT_MS` only |
| A control-plane peer's `POST /peer/v1/propose` carrying the old capacity command or the old autoscaling resource is refused and changes no state | test `removed_machine_autoscaling_has_no_state_or_wire_path`, step `[D2]` | pass, see "Peer proposals" |
| The event type list holds none of the four removed names | same test, steps `[D3]`, `[D4]` | pass: `capacity.required`, `capacity.requested`, `capacity.available` and `capacity.failed` are in none of `event_type::ALL`, `CURRENT`, `LEGACY` (the test is built with `legacy-v1`, so `ALL` holds the legacy names too), and `GET /v3/events?types=<name>` answers `400 invalid` for each of the four |
| Control: `capacity.needed` and `machine.idle` are still emitted in the `v3_machine_scale` test | `daemon/tests/v3_machine_scale.rs`, tests `machine_scale_bounds_in_a_cluster`, `machine_scale_responder_rules_and_unbounded_control` | pass, see "The control clause" |
| Control: an app with a private image still pulls in the `v3_private_image` test | `daemon/tests/v3_private_image.rs`, tests `login_pull_and_rotation`, `aws_keys_pull`, `aws_role_pull` | pass, see "The control clause" |
| (specification) `machine.idle` has one emitter | [definitions-checked.txt](assets/VDEL-001/definitions-checked.txt) | one place calls `ctx.event(event_type::MACHINE_IDLE, ...)`: `daemon/src/state/shortage.rs:731` |

`cargo fmt --all -- --check`: exit code 0. `python3 docs/testing/1.2.2/check.py`: `daemon: 0/7 PASS`, `Freeze and status checks passed.`, exit code 0 ([fmt-and-check-py.txt](assets/VDEL-001/fmt-and-check-py.txt)).

## The failing sentence

`~/nca122/bin/cg check --locked --all-targets` with no features, from `daemon/`, once: exit code 101.

```
error[E0609]: no field `fake_block_devices` on type `&mut NodeConfig`   --> tests/support/v2_usage.rs:144:15
error[E0609]: no field `fake_block_devices` on type `NodeConfig`        --> tests/support/v2_volumes.rs:227:15
error[E0609]: no field `fake_block_devices` on type `&mut NodeConfig`   --> tests/support/v2_volumes.rs:305:13
error: could not compile `nabedra-container-apps` (test "v2_usage") due to 3 previous errors
error: could not compile `nabedra-container-apps` (test "v2_volume_provisioning") due to 2 previous errors
```

- Expected: exit code 0 with no features. Observed: 101.
- Where: test support code, not product code. `NodeConfig.fake_block_devices` (`daemon/src/lib.rs`, around line 365) exists only with the `integration-faults` feature (`#[cfg(feature = "integration-faults")]`), and `daemon/tests/support/v2_usage.rs` and `v2_volumes.rs` set it with no `cfg` gate on the feature (for example `v2_usage.rs:144`, inside `if cfg.fake_disks`). Those support files were last changed on 2026-12-11 (`b067f6e9`, part of the 1.2.1 head).
- Cargo stops at the first failing targets, so this run lists those two only. Other test targets that need the feature may fail the same way; the run does not show.
- The product with no features compiles: `~/nca122/bin/cg check --locked` (library and binaries) finished with exit code 0, which is the plain-build check the rules file asks for.
- Old or new: at the 1.2.1 head `48afba81`, in a temporary git worktree with the same `target` directory (removed afterwards), the same command failed with exit code 101 as well, with different errors in the test target `gap_deploy`: `no method named fixture_committed_deploy_entries found for reference &RaftHandle` at `tests/gap_deploy.rs:1329`, `1342`, `1372`, `1385`; that method exists only with the feature too ([cargo-check-no-features-at-1.2.1.txt](assets/VDEL-001/cargo-check-no-features-at-1.2.1.txt)). So the condition is not new in 1.2.2: test targets did not compile without the features before it either.

## A contradiction for the orchestrator

The rules file says that test targets compile only with `--features integration-faults,legacy-v1` and that "the plain build (`cg check --locked`) must compile". The record asks for `cargo check --locked --all-targets` with no features to pass. The two cannot both hold. The record is frozen, so this note reports it as observed: the sentence is false as written, and the plain build the rules file asks for passes. Whether the sentence is read as the product check (pass) or as written (fail) is the orchestrator's decision. Nothing was changed in product code or test support code to make it pass.

## The search

`name-search.txt` holds each command and its output: `grep -rnw` (whole identifier) or `grep -rnF` (fixed string) over `daemon/src sdk/python/src aws-handler/aws_handler.py`, with `rc=1` meaning no match. The names come from the specification of the record and from sections 1 and 4 of `plans/1.2.2/implementation.md`:

- Machine autoscaling: `MachineAutoscaling`, `Kind::Autoscaling`, `Blueprint.autoscaling`, `Command::Capacity`, `CapacityCommand`, `CapacityRequestRow`, `capacity_request`, `capacity_required`, `machine_idle_policy`, `capacity.required`, `capacity.requested`, `capacity.available`, `capacity.failed`, `IdleObservation`, `IdleInputs`, `idle_inputs`, `sync_policy`, `delete_policy`, `machine_autoscaling`, `capacity_requests`, `fulfil_by_token`, `capacity_interval`, `Collection::Autoscaling`, `/v1/autoscaling`, `MIN_MACHINES`, `MAX_MACHINES`.
- Registries: `Kind::Registry`, `RegistryCredentials`, `RegistryLoginRow`, `RegistryCmd`, `RegistryInfo`, `SecretWrite.registry`, `nca.registry/`, `Blueprint.registries`, `view.registries`, `registry_auth_for_image`, `Collection::Registries`, `/v3/registries`, `_registries`, `registries`.
- Words that can also appear in other code, searched whole-word and by substring, case-insensitive: `Autoscaling`, `autoscaling`, `Registry`, `registry`, `autoscal`, `registr`, `Capacity(`.

No match (`rc=1`) for every name except the following. Every match was read; none is a definition or a use of a removed name:

| Search | Hits | Why they are not removed names |
|---|---|---|
| `Autoscaling`, `autoscaling`, `autoscal` | `daemon/src/types.rs:2102` `pub struct Autoscaling` and its uses, `Pod.autoscaling`, `p.autoscaling`, `autoscaling_inputs` and the like; comments; `specs.py` rule classes | This is the pod autoscaling policy of an app ("Pod autoscaling policy (`Pod.autoscaling`)"), which 1.2.2 keeps. It is not `MachineAutoscaling`, `Kind::Autoscaling` or `Blueprint.autoscaling`: `struct Blueprint` has fields `cells, apps, connections, routes, volumes, webhooks, jobs, crons` only, and `enum Kind` is `Cell, App, Pod, Connection, Route, Volume, Job, Cron, Webhook, Role, Cluster` ([definitions-checked.txt](assets/VDEL-001/definitions-checked.txt)). Three comments name the old document path `machines/autoscaling.md` (`state/shortage.rs:2`, `scheduler/mod.rs:893`, `types.rs:1044`); that is a file name in a comment |
| `Registry`, `registry`, `registr` | `daemon/src/docker.rs` `X-Registry-Auth` header and `registry_auth_header`; `RegistryAuth` (`types.rs`, "A pull login after its secret is opened"), `RegistryScope`, `WorkerRegistryAuth`; `WorkerSecrets.registry` (`state/secrets.rs:505`, read in `machine/reconciler.rs` and `api/peer.rs`); `fn registry()` in `raft/net.rs:240`; many comments and error texts about an image registry; `x509_parser::oid_registry`; "registration" | These belong to the private-image pull path, which 1.2.2 adds: a worker's pull login (`WorkerSecrets.registry`: "the login a worker pulls the allocation's image with"), and Docker's `X-Registry-Auth`. `fn registry()` is the map of connection pools of a process, unrelated. `SecretWrite` has the fields `digest` and `rotate` only ([definitions-checked.txt](assets/VDEL-001/definitions-checked.txt)); `Collection` has no `Registries`; the Python package has no file whose name holds `registr` |
| `capacity.` events and `Capacity` identifiers | `capacity.needed` (the retained event), `CapacityTask` (`state/shortage.rs`, the leader task of the new floor and pending episodes), `types::Capacity` (CPU, memory, disk of a pod or machine), `capacity_grace`, `capacity_repeat`, `capacity_timings`, `capacity_v2` (the name of that leader task), `measured_capacity`, `G05_NoOverCapacity`, `Vec::with_capacity` | None is `Command::Capacity`, `CapacityCommand`, `CapacityRequestRow`, a table, or one of the four removed event names. `enum Command` has no `Capacity` variant (`Command::Capacity` and `Capacity(` have no match) |
| `fn due`, `qualified`, `candidate`, `observe`, `sync_policy`, `delete_policy`, `idle_inputs`, `IdleObservation`, `IdleInputs` in `state/idle_episodes.rs` | Only `pub(super) fn activate` (the activation of idle episodes, which the plan keeps) | The policy half named in the plan is gone |

The type list in `daemon/src/types.rs` (`event_type::names!`) names `capacity.needed` as its only `capacity.*` event, and `machine.idle` once.

## Python

The script is in `assets/VDEL-001/python-handler.txt`: `python3 -I`, with `sdk/python/src` on the path.

- `hasattr(nabedra_container_apps, 'RegistryInfo')`: `False`; `'RegistryInfo' in __all__`: `False`; no name with `egistr` in `dir(module)`.
- `from nabedra_container_apps import RegistryInfo`: `ImportError: cannot import name 'RegistryInfo'`; `import nabedra_container_apps._registries`: `ModuleNotFoundError`.
- `Cluster` sets these attributes: `apps`, `machines`, `machine_scale`, `secrets`, `certificates`, `volumes`, `jobs`, `tokens`, `usage`, `prices`, `webhooks`. No `registries`, and the word `registr` does not occur in the class source. Control: `MachineScale` is exported and `machine_scale` is set. (`Cluster` needs a real `nca_v1` key with a CA certificate to be built, so the attributes are read from the source of `Cluster.__init__` and the class.)

## Peer proposals

Step `[D2]` of the test posts to `/peer/v1/propose` on the leader with the client certificate of a follower (the control-plane peer identity). Four proposals, each refused as `invalid` (the test asserts the code):

- the old capacity command, acknowledge: `json: command.type: unknown variant 'capacity', expected one of 'activate_lifecycle_events', ...`
- the old capacity command, shrink: the same refusal;
- the old autoscaling resource as `put_resource` of kind `autoscaling`: `json: command: unknown variant 'autoscaling', expected one of 'cell', 'app', 'pod', 'connection', 'route', 'volume', 'job', 'cron', 'webhook', 'role', 'cluster'`;
- the old autoscaling resource in an `apply_blueprint`: `json: command: unknown field 'autoscaling', expected one of 'cells', 'apps', 'connections', 'routes', 'volumes', 'webhooks', 'jobs', 'crons'`.

The state held no change: the rows of the content tables (`resource`, `revision`, `decl`, `revision_v2`, `token`, `app_decl`, `deployment` and the like) of the leader were equal before and after the four proposals, and no row of `resource`, `decl` or `revision_v2` on any of the three nodes held `autoscaling`. Control: a command that exists, `set_cluster_config` for `capacity_grace`, sent the same way, was accepted, so the refusals concern the payload. Full text: [v3_machine_scale-run.log](assets/VDEL-001/v3_machine_scale-run.log), lines starting `[D2]`.

## The control clause

Both files were run once at `a725db55` with `--features integration-faults,legacy-v1`.

- `v3_machine_scale`, command `~/nca122/bin/cg test --locked --features integration-faults,legacy-v1 --test v3_machine_scale -- --nocapture --test-threads=3`: `test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 142.48s` ([log](assets/VDEL-001/v3_machine_scale-run.log)). `machine_scale_bounds_in_a_cluster` observes `capacity.needed` (`[S1]` the floor event with `reason` `min`, `[S4]` the pending event) and `machine.idle` (`[S6]`, machine `0000000000000004`), and `machine_scale_responder_rules_and_unbounded_control` observes `capacity.needed` with `reason` `pending` and `room` null. The third test is `removed_machine_autoscaling_has_no_state_or_wire_path`.
- `v3_private_image`: `test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 18.41s` ([VIMG-001 log](../private_images/assets/VIMG-001/test-run-a725db55.log)). `login_pull_and_rotation`, `aws_keys_pull` and `aws_role_pull` deploy apps with private images, and the workers pulled with the declared credentials; `no_secret_leaks` pulled an app with a plain string image with no credentials.

## Limits

- Everything ran with the fake container runtime and loopback networking; no machine was booted and no AWS call was made.
- `nca registry list` was run on the release build `/home/dev/nca122/rel/nca-a725db55` (`nca 1.2.2`), built from this commit; the build itself was not repeated here.
- The default build (`cg check --locked`) was checked, not run. The statement "absent from the default build and from a build with `legacy-v1`" is observed by the search of the sources, by the compile of both builds, and by the tests for the `legacy-v1` build only; no test ran against a build without `legacy-v1`.
- The search is textual. A removed concept renamed to another name would not show.
- The first run of the no-feature check is the only one: the 101 result was not repeated.
