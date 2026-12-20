# PYCOR-024 expectations (written before the first run)

Record: one URL and one `nca_v1` key are enough to connect (`Cluster(endpoint, api_key=key)`). Binary `~/nca123/rel/nca-2b0f1eaa`
(sha256 starts `98e439d5`), by path. Branch `bl/PYCOR-024` from `backlog/1.2.2`. Cluster prefix `nca-bl-pycor024`, subnet `172.31.235`,
clone `t2`. The SDK under test is `sdk/python/src` of the clone (or `$NCA_SDK_SRC`).

## Reading of the record (names only)

- The README reading table has no row for this record and none is needed: `Cluster`, `tokens.create(scope="read")`, `status()` and `nca cluster status
  --json` all exist on 1.2.2. `ClusterStatus.id` is the cluster id; `nca --json cluster status` prints it as `id`.
- "`ca_certificate` (PEM text or DER bytes)": a JSON string cannot hold bytes. The SDK's own text (`_key.py`) and v2.md section 3.1 read DER as the
  standard base64 of the DER text, told from PEM by the `-----BEGIN` prefix. So "valid key with the CA as DER" is a key whose `ca_certificate` is the
  standard base64 of the DER of the CA, padded; one more key with the padding left out is tried and recorded beyond the record.
- "In-process with an audit hook": the process is a separate Python 3.14 child of the check; `sys.addaudithook` is called by the child's first
  statement, before `nabedra_container_apps` is imported. An event counts when its name starts with `socket.` or equals `open`. A window is the
  one statement being judged (`Cluster(...)`), closed before any text is formatted, because formatting a traceback itself opens source files.
  Every other audit event name that occurs in a window is recorded, not judged.
- "Live cluster of 3 controllers": three Docker machines `m1`, `m2`, `m4` (controllers, 3 voters) and the worker `m3` from `~/nca123/bin/live enroll`;
  the key printed by `nca init` is the one `live enroll` keeps. "Private CA that is not in any system store": the CA of the cluster; shown by a handshake
  with `ssl.create_default_context()` to a controller that fails verification, and by `openssl s_client` with the default store.
- "A process with an empty environment": the child of the live part is started `env -i /usr/bin/python3 <script>` (Python 3.14.4), no `-I`, no `PATH`,
  no `HOME`, no `LANG`. The key and the URL are read from the child's standard input (not argv, not environment). The child prints `len(os.environ)`.
  Which variables the interpreter needed is read from the fact that it started and ran.
- Keys: the 20 malformed keys are made up (seed 24, throwaway test CA of `helpers/shared/endpoint.py`) and are recorded in the assets as recipes (prefix,
  metadata JSON, secret length), not as text, because the repository's key scan refuses text of that shape. A key of the cluster exists only in memory of the
  check and of the child; the altered key is made in the child's memory and never leaves it.

## Scripted part S (in the child with the audit hook, normal environment)

Cases (made with `sdk/python/tests/support/keys.py::make_key` over the test CA of an `Endpoint`, `Cluster(url, api_key=...)` with the endpoint's valid URL):

| id | malformed in |
|---|---|
| M01 | two parts: `nca_v1.<meta>` (secret part missing) |
| M02 | four parts (an extra `.part`) |
| M03 | prefix `nca_v0` |
| M04 | prefix `nca_v2` |
| M05 | metadata part is not base64url (has `!` and `*`) |
| M06 | secret part is not base64url (has `*`) |
| M07 | metadata decodes to text that is not JSON |
| M08 | metadata is JSON but an array, not an object |
| M09 | `version` is 2 |
| M10 | `cluster_id` missing |
| M11 | `cluster_id` empty string |
| M12 | `token_id` missing |
| M13 | `token_id` empty string |
| M14 | `ca_certificate` missing |
| M15 | `ca_certificate` empty string |
| M16 | `ca_certificate` has a PEM frame around text that is not a certificate |
| M17 | `ca_certificate` is the base64 of 64 random bytes (not a DER certificate) |
| M18 | secret part empty (`nca_v1.<meta>.`) |
| M19 | `api_key=None` |
| M20 | `api_key=12345` (an int) |

Beyond the 20 (recorded, judged the same way, named X01 to X06): X01 `version` is the string `"1"`; X02 `version` is `true`; X03 `api_key` is the key as `bytes`;
X04 `api_key=""`; X05 a one part text `nca_v1`; X06 the key with a non-ASCII character appended to the secret.

- S1 (each of M01 to M20, then X01 to X06): `Cluster(...)` raises exactly the class `ValidationError` (`type(e).__name__ == "ValidationError"` and
  `isinstance` of the SDK's class); the window holds 0 events named `socket.*` or `open` (20 of 20 and 6 of 6).
- S2 (same cases): the strings that must be absent are, for a made-up text key, the whole key, the secret part, the metadata part, the decoded metadata
  JSON text, the cluster id and the token id of the case, the first 40 characters of the CA's base64 body, and the hex of the secret bytes; 0 of them occur
  in `str(e)`, `repr(e)`, `e.args`, `repr(e.__dict__)`, the full formatted traceback of `e` (with its `__cause__` and `__context__` chain, `format_exception`),
  and the `f_locals` of every frame of that traceback whose file lies under the SDK directory (the SDK clears them; the caller's own frame is not judged). For
  M19, M20 and X03 (no text) the strings are the repr of the value. 0 occurrences in 26 of 26 cases. `e.__context__` is `None` or itself free of those strings.
- S3 valid keys: a valid key with the CA as PEM, one with the CA as padded base64 DER (the record's two forms) are accepted: `Cluster(...)` returns, 0 events in its window,
  for 2 of 2 (and the unpadded DER form: recorded beyond the record, expected accepted).
- S4 the hook sees events of a good key: a good key's first call, `cluster.status()` against the scripted endpoint, has at least 1 `socket.connect` event and at
  least 1 `socket.*` event in all, and the SDK import (the child's `import nabedra_container_apps`, after the hook) has at least 1 `open` event; a canary
  `open(os.devnull)` inside a window is counted as 1 `open` event. These show that the same counter is not blind.
- S5 the server decides: the scripted endpoint answers `401 unauthenticated` to every `GET /v3/cluster/status`. `Cluster(url, api_key=good_key_for_that_endpoint)` returns with 0 events
  (also for a key that the endpoint will refuse), and `status()` then raises exactly `AuthenticationError`: construction does not test authorisation.
- S6 whole key as bearer: every request in the endpoint's log for the good key (the `GET /v3/info` handshake and `GET /v3/cluster/status`) carries
  `Authorization` exactly `Bearer <the key>` (compared in the parent; reported as counts equal / not equal).
- S7 trusts only that CA: the key made over endpoint 1's CA, used against endpoint 2's URL (whose certificate is signed by a second CA), raises
  exactly `TransportError` at the first call; endpoint 2's log holds 0 requests and the key was never sent. The same in the other direction. (2 of 2.)

## Live part L (3 controllers, private CA, empty environment)

Setup: `live prepare` and `live enroll` on the binary above; the admin key is the one `nca init` printed. The leader is read from `nca --json cluster status`
before the calls. A `read` key is issued by `Cluster.tokens.create(scope="read")` through `m1` (admin key, parent process); the parent is a normal process.
The expected cluster id is `id` of `nca --json cluster status` run on `m1` (the CLI's own output).

For each of the three controllers (leader, follower, follower), and for each of the two keys (admin, read), a new child `env -i /usr/bin/python3 child_live.py <sdk dir>` is
started. Its standard input holds the endpoint and the key. It installs the audit hook, imports the SDK, and runs `Cluster(url, api_key=key).status()`.
- L1: the child's `len(os.environ)` is 0, and none of `HOME`, `NCA_*`, `SSL_*`, `PATH` is set. The child ran, so the interpreter needed no variable. 6 of 6.
- L2: `status()` returns and `status.id` equals the cluster id printed by `nca cluster status --json`, 6 of 6 (3 controllers x 2 keys).
- L3: in the window of `Cluster(...)` plus `status()` the child opened no file other than Python module files (suffix `.py`, `.pyc`, `.so`) under the interpreter's own
  library tree or the SDK directory; in particular no path containing `.config`, `nca`, `.pem`, `.crt` or `ca-certificates` outside the SDK directory, and 0 of
  the events is `open` of a path that is not a module file. 6 of 6. The `socket.connect` events go to the one controller address and port 7400 only (the list is recorded).
- L4: the cluster CA is not in a system store: in the same child, `ssl.create_default_context()` and a handshake to the same controller raises
  `ssl.SSLCertVerificationError`, 3 of 3 (once per controller, admin run); and `openssl s_client -connect <controller>:7400` without `-CAfile` in the default store ends with
  a verify return code other than 0. (This shows that the success of L2 comes from the CA in the key.)
- L5 beyond the record, in each child after the 2 judged calls: the same key with the last character of its secret changed to another base64url character, in memory only:
  `Cluster(...)` returns with 0 events, and its `status()` raises exactly `AuthenticationError`. (3 of 3, for the admin key.)
- L6 beyond the record: a key of the cluster and a controller URL of the cluster: the child's `Cluster(...)` with `api_key=None` raises `ValidationError` with
  0 events, in the same empty environment (1 of 1).

## Negative control

Two copies (`cp -rL`) of `sdk/python/src`, each patched by `mutate.py`:
- `mut-ca-arg`: `Cluster.__init__` takes a required keyword `ca` ("a build that also requires a CA argument").
- `mut-home`: `Transport.__init__` trusts the PEM file `$HOME/.config/nca/ca.pem` read through `os.environ["HOME"]`, and not the CA of the key ("a build that reads
  ~/.config/nca"; `os.environ["HOME"]` and not `expanduser`, because with an empty environment `expanduser` falls back to the password file and would still find a
  file in the real home).
The same `check.py` runs on each, on the same cluster. Expected: both fail the empty-environment live expectations L1/L2 for at least the 6 of 6 calls (`TypeError` for the
first, `KeyError` for the second), exit code 1. Also expected: `mut-home` passes L2 when its child gets a made-up `HOME` with `.config/nca/ca.pem` holding the cluster CA
(public text), 6 of 6, which shows that the failure is the empty environment and not the mutant breaking the call. `mut-ca-arg` has no such confirmation (it needs the
argument). `git diff` of the clone after the control is empty.

## What counts

PASS needs S1 to S7 and L1 to L4 to hold as written, the control to fail as expected. L5, L6, the X cases and the unpadded DER key are beyond the record: if one fails it
is reported as a finding, and the record's sentences are judged on S1 to S7, L1 to L4 and the control.

## Change after the first run (harness definition, not the product)

The first full run (kept in `evidence/assets/PYCOR-024/first-run/`) held 15 of 16 expectations on the product; L1 failed as written because `len(os.environ)` was 1 in
every child: the interpreter itself adds `LC_CTYPE` to `os.environ` at start (PEP 538, C locale coercion) when it is given an empty block. The harness had started
the child with `env -i` and an empty block, so the failure was in what L1 measured, not in what the SDK was given. For the rerun (all parts, once) `child_live.py` reads
the block the kernel gave the process (`/proc/self/environ`, expected 0 bytes), records the name the interpreter added, and removes it from `os.environ` before the SDK is
imported; L1 then asks for a 0 byte block and an empty `os.environ` at the SDK's use. The answer to "which variables did the interpreter need" is: none to start; it added
`LC_CTYPE` on its own. H1 (control confirmation) is read the same way (`HOME` only). No other expectation, count or bound changed.
