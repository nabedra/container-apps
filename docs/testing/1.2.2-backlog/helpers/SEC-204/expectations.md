# SEC-204 expectations (written before the first run; not changed afterwards)

Product binary `rel/nca-f9505e7c` (sha256 starts `bc55bdb1`), `daemon/src` and `sdk/python/src` identical to commit `f9505e7c`. Negative control: the same
source plus `secret-value-in-debug-log.patch` (one added line: `tracing::debug!(secret = %name, value = %body.value, "secret write")` in
`daemon/src/api/v2/secrets.rs`, after the idempotency key is read in `write()`), built with `bin/mutant`.

## How the record is read

The record's PASS text asks for an in-process 3-controller cluster with a fake runtime and a live run on three Docker machines. Decided for the whole run
(`briefs/INPROCESS.md`): the in-process part runs on the live cluster. The record's "3 voters and 2 members" is read as 3 controllers (the voters, one of
them the leader) and 2 workers (the members), five machines in one cluster; "three Docker machines" is read as the three controllers.

Names of 1.1 that the README table maps, and the readings of this record (the table of the README does not cover the last four):

| The record says | Read as |
|---|---|
| `/v2` routes | the `/v3` routes of `docs/api/v3.md`, with the rows of `docs/api/v2.md` that it keeps |
| the "cron" referencing a secret | a `Job` with `schedule`, with the secret in its `env` |
| registry passwords, "registry changes", a failing registry login | `PrivateImage(ref, credentials=Login(username, password=Secret(name)))`: a registry password is the value of a secret that a login names (and the password of the real registry); a registry change is a change of what a login uses (another username and secret, or a new value of that secret); a failing registry login is a deploy whose login the registry refuses |
| rotation | a second and a third `secrets.set` of one name (the SEC-022 row) |
| `registries.list()`, a "registry" listing, "usernames" in it | `/v3/registries` answers 404 on 1.2.2, so there is nothing to list: judged as 404 for admin and read, and as the login being shown in `apps.get` and revisions as a username and a secret reference |
| "handler" receiving `NCA_EVENT` | a `Job` with `on`, its run's log (the job prints `$NCA_EVENT`) |
| "`apps.deliveries`" | not used (no such call); handler deliveries are the runs of the handler job |
| "every token scope" | admin, read, infrastructure and deploy API keys (a join token is not an API key and sees no API) |
| the daemon logs "at debug level" | the daemon started with `NCA_LOG=debug` (the only level setting: `daemon/src/cli/mod.rs` `init_tracing`) through a systemd drop-in, and the CLI run with `NCA_LOG=debug` |
| "the metrics output" | `GET /v3/cluster/metrics`, `/v3/apps/{id}/metrics`, `/v3/machines/{id}/metrics` (JSON). The daemon has no Prometheus endpoint: `GET /metrics` on port 7400 is called and its answer kept |
| "every CLI command" | every command of `nca --help` except those named below |
| "unique random 32-byte strings" | 32 characters drawn from 82 printable ASCII characters that no JSON writer escapes, redrawn until the standard and URL-safe base64 of the value differ and the percent-encoded text differs from the raw text (so that those forms are different texts) |
| "forms" | raw, hex (lower and upper case), base64 (padded, unpadded, and the three alignments inside a longer stream), base64url (the same), URL-encoded (`quote` with no safe character, upper and lower case escapes, `quote_plus`), and as an addition the decimal byte array (how the replicated log writes bytes) |
| "the one-time issuance response of a token" | the stdout (CLI) or the answer (API, SDK) of the call that creates the credential: `nca init`, `nca machine invite`, `nca token create`, `POST /v3/tokens`, `POST /v3/machines:invite`. It is kept in a unit of its own, searched for every sentinel except its own token (and the parts of it), and it must hold its own token. The stderr of the same command and every other unit are searched for it |

Left out of the judgement, because release 1.2.3 replaces them: the routes and commands of `usage.query`, `usage.costs`, prices and price sheets
(`GET /v3/usage`, `POST /v3/usage:costs`, `GET/PUT/DELETE /v3/prices`, `nca usage`, `nca costs`, `nca prices`) are not called.

Not run as a command of the sweep, with the reason: `nca install` (it starts the fleet; its output is in the fleet log, not in the captured material), the
socket-only routes `POST /v3/local/leave` and `POST /v3/local/backup` over TCP (their commands `nca machine leave` and `nca cluster backup` are run through the socket).
`nca init`, `nca join`, `nca restart`, `nca stop`, `nca start`, `nca machine drain`, `nca machine remove`, `nca machine leave` and `nca uninstall` are run at their own
stage and are captured like the others.

Sentinels (all in memory, none committed): 9 canaries that are secret values: `K1` (secret `k1`, referenced by an app, two more apps and the scheduled job),
`K2a`, `K2b`, `K2c` (secret `k2`: its first value and the values of two rotations), `K3` (`k3`, referenced by the scheduled job and the manual job), `RP1` and
`RP2` (the passwords of the two logins of the private registry, held by the secrets `rp1` and `rp2`), `WP` (a wrong registry password, held by `rp-wp` and,
for a while, by `rp1`), `HS` (the webhook signing secret, `hook-key`); 4 literals that a failing deploy carries (`LC1` to `LC4`); 4 throwaway secret values
(`X1` to `X4`, written by the sweep and by the CLI and the SDK); `MB`, the value inside a malformed secret write that is refused; `BK`, a made-up API key sent in one call; the admin key of `nca init` (`A0`), `A1` admin, `RD1` read, `I1` infrastructure and `D1` deploy
API keys; join tokens `JC1`, `JC2` (controllers), `JW1`, `JW2` (workers); every key and invitation the sweeps and the CLI sweep issue. For a join token the
bearer and its secret part are searched as well, for an API key its last segment (the middle segment is the cluster's public certificate and addresses).
The three credential prefixes (`nca_v1.`, `ncaj_`, `nca_tok_`) are counted and listed, not judged.

## Expectations

Each is a line of `checks.json`. Product run: all hold. A line that is only a `note` is an observation, not an expectation.

1. Topology: 3 controllers and 2 workers, all active, a leader, 3 voters; every daemon logs at debug level (at least one `DEBUG` line in each journal before the scenario).
2. Scenario: at least 60 HTTP requests of the scenario phase (SDK and raw), made of: secret writes answered 200 with exactly the keys `name`, `version`, `updated_at`
   (3 secrets, 2 registry passwords, the webhook secret and the wrong password, through the three controllers and the CLI); a deploy of 2 apps, an aux app, a scheduled
   job, a manual job, an event handler and a webhook that reference the secrets; two rotations of `k2` (version 3 at the end) with the apps rolled to each value; a registry
   change (an app moves to the other login); 4 deploys that fail validation, each carrying one canary literal (`LC1` to `LC4`), refused 400 `invalid`, nothing committed;
   a failing registry login (login secret `rp-wp`) refused 400 `invalid`; a pull forced with a wrong registry password; webhook deliveries.
3. Forced pull: an app on m5 with its own image runs, is stopped, its image is removed from m5, the secret its login names is set to the wrong password, the app is started:
   the registry's log shows at least one authentication failure after that and the pod is not ready. Then the secret is set to the right password again (observed, not judged).
4. Positive control: `printenv K1` and `printenv K2` in the pod of each of the three referencing apps give the canary (K1 and K2a before the rotations); `printenv K3` in the pod of
   the running manual job gives K3; `printenv K3` on the machine of an app that does not reference `k3` gives nothing.
5. Metadata only: the answers of `GET /v3/secrets` and `/v3/secrets/{name}` have only the keys `name`, `version`, `updated_at` for every key that may read them; admin and read
   see the same list; `cluster.secrets` has the public surface `get`, `list`, `remove`, `set` and `SecretInfo` the fields `id`, `updated_at`, `version`; the login in
   `apps.get` and in each revision's spec is `{"secret": name}`; every `/v3/registries` call answers 404.
6. Routes: every route of the table (the `/v3` routes of the record's "every `/v2` route", minus usage and prices) is called with an admin key and with a read key in sweep 1 and
   again in sweep 2, and every answer is kept as a unit; the ledger has at least twice the number of table rows plus 4 requests in sweep 1. The statuses are recorded; answers of
   500 or more are listed as an observation.
7. CLI: every command of the sweep runs with and without `--json` and its stdout and stderr are kept; none exits 2 (a command line the parser rejects).
8. Restart: each of the 5 daemons is restarted once with `nca restart`; after each the cluster has 5 active machines and a leader; the apps run again with their secrets; a webhook
   delivery after the restarts arrives and verifies; the secret listing after the restarts has the same names and versions; sweep 2 is made after them.
9. Webhook: at least 20 requests to the cluster webhook are kept whole (request line with the URL, every header, body) and every one verifies against the signing secret; handler: at least 3 runs
   and the logs of each are kept.
10. Events: the three controllers return the same event ids; `cluster.watch` from cursor 0 is read live on each controller from the start and replayed on each at the end; all are kept.
11. Error bodies: at least 10 answers of status 400 or more and at least 4 different statuses are kept (the script makes the calls that give real error bodies of kinds the
    sweeps do not reach: no key and a wrong key, a delete of a secret that apps reference, a request with API version 2 and with a `/v2` path, a malformed secret write; a call without a key and one with a
    wrong key are expected to be 401).
12. SCAN: 0 occurrences of any sentinel, in any of the forms, in any unit of the captured material (HTTP answers with headers, the SDK's own inbound bytes per connection, SDK objects and
    exceptions, events, webhook requests, handler and job and app logs, CLI stdout and stderr, the journal of each machine), except for each one-time issuance response, which must hold its own token and no other sentinel.
13. Positive control of the scan: 8 plants (raw, hex, base64, base64url, URL-encoded, decimal byte array; two forms twice) in units of their own are each found and only for the canary planted.
14. The evidence files of the run hold no sentinel in any form.

## Control (the mutant)

The same script on the mutant. Predicted before the run: every canary the daemon was given by a secret write (`K1`, `K2a`, `K2b`, `K2c`, `K3`, `RP1`, `RP2`, `WP`, `HS`, `X1` to `X4`) is found in
raw form in the journal of the controller that received the write (the one the script names for it) and in the output of `nca logs` of m1 where m1 took it; no other sentinel (not `LC1` to `LC4`, not `MB`, no
key, no token) is found; no other kind of unit holds a hit. The control run fails expectation 12 and the run exits 0 only when that is how it failed.

## Bounds

No number of the record is changed. No time bound is claimed; `uptime` is recorded at the start, at several points and at the end of each run.
