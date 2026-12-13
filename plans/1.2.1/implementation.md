# Implementation and release gates

[1.2.1 plan](README.md) · [Admin API v3](../../docs/api/v3.md) · [1.2.0 gates](../1.2.0/implementation.md)

## Release decision

- Branch `release/1.2.1` from `release/1.2.0`. Version `1.2.1` in `daemon/Cargo.toml`, `sdk/python/pyproject.toml`, `_version.py`, `scripts/ci/sdk_package_check.py` and `aws-handler/Dockerfile`.
- Admin API stays v3. Every change is an added route, event or field.
- 1.2.1 adds log commands and a view section that a 1.2.0 daemon cannot read. Change `v2::daemon_version_compatible` to require the identical version string and reword `daemon_version_error` to `(same version required)`. Upgrade by stopping every daemon, installing 1.2.1 and starting them. State needs no conversion: the new tables are additive.
- New pinned crates, added by the integrator only: `p12-keystore = "=0.4.2"` (PFX) and `pkcs8 = "=0.11.0"` with its PEM and encryption features (encrypted PKCS#8 keys). Enable `verify` on `x509-parser = "=0.18.1"`. Everything else uses `rustls`, `ring`, `x509-parser` and `rustls-native-certs` already in the lock.

## Wire

| Operation | Method and path | Access | Retry |
|---|---|---|---|
| Add | `POST /v3/certificates` | Admin | Repeatable (`Idempotency-Key`) |
| List | `GET /v3/certificates` | Read, custom role `certificates.read` | read, paginated |
| Get | `GET /v3/certificates/{id}` | Read, custom role `certificates.read` | read |
| Remove | `DELETE /v3/certificates/{id}?force=true` | Admin | Repeatable |

Deploy keys, infrastructure keys, responder attempts and join tokens get `403` on all four. Add `Collection::Certificates` to `auth/roles.rs` with read only, like `Registries`.

```json
POST /v3/certificates
{"files": ["<base64 of file 1>", "<base64 of file 2>"], "password": "optional"}

201 (200 when the identical certificate is already stored)
{"id": "3fa91c02d4e7", "domains": ["*.mapfre.es", "mapfre.es"], "issuer": "DigiCert Inc",
 "key_type": "rsa-2048", "not_before": 1765238400000, "expires_at": 1814140800000,
 "created_at": 1765622400000, "routes": ["portal.mapfre.es/"], "replaced": ["a41b77c09e12"]}
```

`replaced` appears only in the add answer. `DELETE` answers `{"removed": true}`, or `false` for an unknown ID. A refused removal is `409 conflict` with `details.routes`. The Python transport passes `redact=[password]`.

## Parse and validate: `daemon/src/certificates/parse.rs`

```rust
pub struct Parsed {
    pub chain_pem: String,      // leaf first, then intermediates in order; no self-signed certificate
    pub key_pkcs8_pem: String,  // unencrypted PKCS#8; sealed before it leaves the handler
    pub meta: CertificateMeta,
}
pub fn parse(files: &[Vec<u8>], password: Option<&str>, now: Millis) -> Result<Parsed>;
```

1. Classify each file by content: PEM blocks (`CERTIFICATE`, `PRIVATE KEY`, `RSA PRIVATE KEY`, `EC PRIVATE KEY`, `ENCRYPTED PRIVATE KEY`), else DER X.509, else DER PKCS#8, else PKCS#12 through `p12-keystore`. Anything else is `file <n> is not a certificate, key or PFX bundle`.
2. Pool all certificates and keys. The leaf is the certificate that is no other pooled certificate's issuer and whose public key equals the key's (`rustls::crypto::ring::sign::any_supported_type(..).public_key()` against the leaf's SPKI).
3. Order the chain by issuer and subject and verify each signature with `x509-parser`. The chain is complete when it ends at a pooled self-signed certificate, at a certificate whose issuer is in `rustls-native-certs`, or at a pooled CA certificate (`basicConstraints` CA) other than the leaf.
4. Apply the checks and messages of the [README table](README.md#checks-at-add). `domains` are the DNS subject alternative names, lowercased, deduplicated and sorted. IP names are ignored. The common name is never used.
5. `id` is the first 12 lowercase hex characters of SHA-256 over the leaf DER.

## State

```sql
CREATE TABLE IF NOT EXISTS certificate (
    id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL UNIQUE,   -- SHA-256 of the leaf DER
    domains TEXT NOT NULL,                                   -- JSON array, sorted
    issuer TEXT NOT NULL, key_type TEXT NOT NULL,
    not_before INTEGER NOT NULL, not_after INTEGER NOT NULL, created_at INTEGER NOT NULL,
    chain TEXT NOT NULL,                                     -- PEM, public
    key BLOB NOT NULL,                                       -- PKCS#8 PEM sealed with the data key
    warned INTEGER                                           -- smallest day threshold already announced
);
```

```rust
Command::PutCertificate { row: CertificateRow }        // row.key is already sealed
Command::DeleteCertificate { id: String, force: bool }
Command::CertificateExpiry { id: String, days: u32 }   // proposed by the leader task
Outcome::Certificate { id: String, created: bool, replaced: Vec<String> }
```

| Command | `apply` in `state/certificates.rs` |
|---|---|
| `PutCertificate` | Same `fingerprint` stored: `created: false`, nothing changes. `not_after <= Entry.at`: `invalid`. More than 1,000 rows: `invalid`. Otherwise delete rows whose `domains` equal the new row's, insert, emit `certificate.added`. |
| `DeleteCertificate` | Unknown: `not_found`. Without `force`, list every `https=true` route whose selected certificate is this one and for which no other row covers the domain: nonempty is `conflict`. Delete and emit `certificate.removed`. |
| `CertificateExpiry` | Ignore unless the row exists, `days < warned` (or `warned` is null) and `not_after - Entry.at <= days * 86_400_000`. Set `warned = days`. Emit `certificate.expiring` for 30, 14, 7 and 1, `certificate.expired` for 0. |

The table is part of `state.db`, so snapshots, backup and restore carry it with no extra code. Keys stay sealed with the data key the restore authority recovers.

## Selection: `daemon/src/certificates/select.rs`

```rust
/// Exact name before wildcard, then greater `not_after`, then smaller `id`.
pub fn select<'a>(domain: &str, stored: &'a [CertificateMeta]) -> Option<&'a CertificateMeta>;
```

A wildcard `*.rest` matches `label.rest` for exactly one label. This one function serves `apply`, the `routes` field of reads, the view builder and the ingress renderer.

## View and key delivery

```rust
// View, ingress machines only; part of `sections_hash`
#[serde(default, skip_serializing_if = "Vec::is_empty")]
pub certificates: Vec<ViewCertificate>,   // only certificates selected by a route in this view
pub struct ViewCertificate { pub id: String, pub domains: Vec<String>, pub not_after: Millis, pub chain: String }
// ResolvedRoute
pub certificate: Option<String>,          // selected ID, set by net::routes_from_view
```

Workers hold no data key, so the key travels the way assignment secrets do ([`machine/secrets.rs`](../../daemon/src/machine/secrets.rs), [`api/peer.rs`](../../daemon/src/api/peer.rs)).

- `POST /peer/v1/ingress-certificate-keys` with `{"ids": [...]}` answers `{"keys": {"<id>": "<PKCS#8 PEM>"}}`. A voter serves it after a read barrier, only when the calling machine is an ingress machine in committed state and every ID is selected by a route in that machine's view. Anything else is `403`.
- The ingress machine caches each key sealed with its `secret_cache_key` in `local.db`: `ingress_certificate_key (id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL)`. It deletes rows whose ID left the view. A daemon restart with no reachable voter still serves from the cache.

## Proxy: `daemon/src/proxy/mod.rs`

```rust
async fn load(&self, routes: &[ResolvedRoute], certificates: &[LoadedCertificate]) -> Result<()>;
pub struct LoadedCertificate { pub id: String, pub chain_pem: String, pub key_pem: String }
```

1. Write `caddy_dir()/certs/<id>/fullchain.pem` (0644) and `key.pem` (0600) in a 0700 directory, each by temporary file and rename. Skip files that already hold the same bytes.
2. Mount `caddy_dir()/certs` read-only at `/certs` in `caddy_spec`. `replace_outdated` must treat the mount set as part of the spec, so the upgrade recreates the container once.
3. Render, then post. For each certificate selected by a route, sorted by ID:

```json
{"apps": {
  "tls": {"certificates": {"load_files": [
    {"certificate": "/certs/3fa91c02d4e7/fullchain.pem", "key": "/certs/3fa91c02d4e7/key.pem",
     "tags": ["nca:3fa91c02d4e7"]}]}},
  "http": {"servers": {"nca_https": {
    "automatic_https": {"disable_redirects": true, "skip_certificates": ["portal.mapfre.es"]},
    "tls_connection_policies": [
      {"match": {"sni": ["portal.mapfre.es"]},
       "certificate_selection": {"any_tag": ["nca:3fa91c02d4e7"]}},
      {}]}}}}}
```

4. A domain with a selected certificate is left out of the `acme` policy subjects. With no stored certificate in use, the rendered config is byte-identical to 1.2.0.
5. After a successful load, delete `certs/<id>` directories no longer referenced.

The key never enters the Caddy config, so `GET :2019/config` and the `--resume` autosave hold paths only. Key files have the same exposure as the ACME keys Caddy already keeps under `caddy_dir()/data`. The first step of this package is to post this exact shape to `caddy:2.10.2` and confirm a handshake returns the loaded leaf.

## Events and the leader task

Add to `event_type` current: `certificate.added`, `certificate.removed`, `certificate.expiring`, `certificate.expired`. Data is `{"id", "domains", "expires_at"}` plus `replaced` on added and `days_left` on expiring. `CertificateExpiryTask` in `leader.rs` runs hourly and proposes `CertificateExpiry` with the smallest threshold of `[30, 14, 7, 1, 0]` each certificate has reached and not announced.

## CLI and Python

```rust
// cli/args.rs
#[command(name = "cert", visible_alias = "certificate")]
pub enum CertCmd { Add { files: Vec<PathBuf> }, List, Get { id: String }, Remove { id: String, #[arg(long)] force: bool } }
```

`add` sends without a password first. On `invalid` at path `password` with none sent, it prompts on `/dev/tty` with echo off through `libc::tcsetattr`, or calls `read_stdin("certificate password")` when stdin is not a terminal, then retries once. Human output is the block in the [README](README.md#what-the-user-types). `--json` prints the wire object.

Python: `sdk/python/src/nabedra_container_apps/_certificates.py` with `CertificateCollection` modeled on [`_registries.py`](../../sdk/python/src/nabedra_container_apps/_registries.py), `Certificate` in `status.py`, `Cluster.certificates`, both exported from `__init__.py`. Validate before sending: 1 to 8 files, each 1 byte to 64 KiB, `password` a nonempty `str` or `None`, `id` 12 lowercase hex characters.

## Documentation

| File | Change |
|---|---|
| [`docs/api/v3.md`](../../docs/api/v3.md) | Certificates section, four rows in the routes table, four events, the same-version rule. |
| `docs/release-1.2.1.md` | What is new, the stop-all upgrade, the one-time proxy recreation. |
| [`README.md`](../../README.md), [`sdk/python/README.md`](../../sdk/python/README.md) | One short example each. |
| `../nabedra-docs/container-apps/certificates.mdx` (new) | The six background points of the [README](README.md#what-the-documentation-must-explain), then files, checks, matching, renewal, removal, expiry. |
| `../nabedra-docs/container-apps/networking.mdx` | Rewrite the `https=True` row and link the new page. |
| `.../reference/cli.mdx`, `reference/python.mdx`, `reference/events.mdx` | The four commands, the collection and model, the four events. |
| `.../security.mdx`, `troubleshooting.mdx` | Where the key is stored and who can read it. Each `add` message with its fix. |

Leave the docs-site edits uncommitted for review, as before.

## Evidence required to ship

Write these seven records as six-column rows under `docs/testing/1.2.1/` with `check.py` and `RUBRIC-FREEZE.sha256`, and freeze them before any product code. The 1.2.0 records stay frozen and their verdicts are not carried.

| Record | Required observation |
|---|---|
| VCERT-001 Upload | Every row of the accepted-files table yields the same `id` and `domains` for one key pair. Every row of the checks table is refused with its message and stores nothing. Control: a valid upload after each refusal succeeds. |
| VCERT-002 Serving | Three machines, two of them ingress and one of those a worker. After one `nca cert add`, a handshake to each ingress for an exact, a wildcard-covered and an uncovered domain returns the expected leaf fingerprint, and `https="internal"` and `https=False` routes are unchanged. Exact beats wildcard and later expiry wins. |
| VCERT-003 Renewal and removal | Under 20 requests per second, add a renewed certificate: every ingress serves the new leaf within 10 seconds, the old row is gone, and failed requests do not exceed those of the control (adding an unrelated route). Identical re-add changes nothing. Removal conflicts with the routes listed, then succeeds with `force`. |
| VCERT-004 Confidentiality and access | Search every API answer, event, daemon log, `GET :2019/config`, the autosave file and the view for the key bytes: found only in `certs/<id>/key.pem` (0600) and sealed stores. Read keys list and get only. Deploy, infrastructure and join credentials get `403`. A non-ingress machine and an unselected ID get `403` on the peer route. |
| VCERT-005 Expiry | With a controlled clock, each of the five events fires exactly once, including across a leader change and a restart. The expired certificate is still served. |
| VCERT-006 Recovery | Restart an ingress daemon with every voter unreachable: it keeps serving the uploaded certificate. Back up, restore into a new cluster and join an ingress machine: the same fingerprint is served. |
| PYV-007 Agreement | Python, CLI `--json` and direct HTTP return equal objects for add, list, get and remove, and equal error paths for a missing password, a wrong password and a conflict. |

Fixed tests, no others: `daemon/tests/v3_certificates.rs` with six tests (`accepts_every_format`, `rejects_bad_input`, `selection_and_render`, `renewal_and_removal`, `authorization_and_secrecy`, `expiry_events`) using a root, intermediate and leaves generated by `rcgen`, plus `sdk/python/tests/test_certificates.py`. The named live check is VCERT-002 followed by VCERT-003 on three Docker machines in WSL.

## Build in order

| Package | Deliverable | Depends on |
|---|---|---|
| P0 Contract | Version bump, same-version rule, crate pins, the shared types above in `types.rs`, the v3 section, the frozen rubric. Orchestrator and integrator. | |
| P1 Parse and select | `certificates/parse.rs`, `certificates/select.rs`. | P0 |
| P2 State and API | Table, three commands, the four routes, roles, events, the leader task, the view section, the peer key route. | P0, P1 |
| P3 Ingress | Key fetch and sealed cache, files, mount, render, `Proxy::load` signature. Starts with the Caddy shape check. | P0 |
| P4 Clients | `nca cert`, the password prompt, `CertificateCollection`, `Certificate`. | P0 |
| P5 Documentation | Every row of the documentation table. | P0 |
| P6 Evidence | The fixed tests, the live check and one evidence note per record. | P1 to P4 |

P1, P3, P4 and P5 run in parallel after P0. Each package is one PR into `release/1.2.1`. Merging to `main`, tagging and publishing need the user's go-ahead.

Execution rules, repeated verbatim in every agent brief: Fable 5.2 decides and orchestrates. Opus 5.5 at high effort implements product code only. Sonnet 5.5 at high effort writes and runs tests in its own clone. Haiku 5.5 waits on CI and commands. One fresh agent per package. At most two fix attempts per rubric record, then report the record as not passing. Done is `cargo fmt --all -- --check` and `cargo test --locked` green once, plus the named live check. Run the suite once and rerun only a test that failed, once. No rubric edit after the freeze. Build in WSL on the Linux filesystem with the shared cargo cache, and check free disk before writing gigabytes.
