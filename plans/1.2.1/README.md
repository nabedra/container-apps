# Nabedra Container Apps 1.2.1: your own certificates

**Proposed plan, not yet accepted.** 1.2.0 can only serve certificates it obtains itself (ACME or Caddy's own CA). 1.2.1 adds a `certificates` collection so a cluster can serve a certificate the user already holds, such as an organization-validated or privately issued one. [Implementation and release gates](implementation.md) holds the wire, state, proxy and test contract.

## What the user types

```console
$ nca cert add mapfre.crt mapfre.key
Added certificate 3fa91c02d4e7
  covers    *.mapfre.es, mapfre.es
  issuer    DigiCert Inc
  expires   2027-06-28 (in 197 days)
  routes    portal.mapfre.es/ (was ACME)
```

```python
from nabedra_container_apps import App, Cluster

with Cluster.from_env() as cluster:
    cert = cluster.certificates.add("mapfre.crt", "mapfre.key")
    print(cert.id, cert.domains, cert.expires_at, cert.routes)
    cluster.deploy(App("portal", image="ghcr.io/acme/portal:2", routes=["portal.mapfre.es"]))
```

No name, no flags, no route option. The route declaration stays as it is in 1.2.0.

## The four operations

| Python (`cluster.certificates`) | CLI | Effect |
|---|---|---|
| `add(*files, password=None) -> Certificate` | `nca cert add <files...>` | Check, store and start serving. |
| `list() -> list[Certificate]` | `nca cert list` | Every stored certificate. |
| `get(id) -> Certificate` | `nca cert get <id>` | One certificate. `NotFoundError` when absent. |
| `remove(id, *, force=False) -> None` | `nca cert remove <id> [--force]` | Delete. Refused while a route depends on it, unless forced. |

`nca certificate` is an alias of `nca cert`. Each file argument in Python is a path (`str` or `os.PathLike`) or the file's contents (`bytes`).

```python
@dataclass(frozen=True)
class Certificate:
    id: str                 # first 12 hex characters of the SHA-256 of the leaf certificate
    domains: tuple[str, ...]  # DNS names the certificate covers, sorted; may include "*.example.com"
    issuer: str             # organization of the issuer, or its common name
    key_type: str           # "rsa-2048", "rsa-3072", "rsa-4096", "ecdsa-p256", "ecdsa-p384", "ed25519"
    not_before: datetime
    expires_at: datetime
    created_at: datetime
    routes: tuple[str, ...]   # route IDs served with it now, such as "portal.mapfre.es/"
```

The private key is write-only. No read, event, log line, error or backup listing returns it.

## Files `add` accepts

Pass every file you were given, in any order. The daemon decides what each one is from its contents, never from its extension.

| What the user holds | Call |
|---|---|
| Certificate and key in two files (`.crt`/`.pem` + `.key`) | `add("site.crt", "site.key")` |
| The CA's chain file as well | `add("site.crt", "chain.crt", "site.key")` |
| One PEM file with certificate, chain and key pasted together | `add("site.pem")` |
| One PFX / PKCS#12 bundle (`.pfx`, `.p12`) | `add("site.pfx", password="...")` |
| DER-encoded certificate (`.cer`, `.der`) and a key | `add("site.cer", "site.key")` |

Up to 8 files of at most 64 KiB each. Key encodings: PKCS#8, PKCS#1 (`RSA PRIVATE KEY`), SEC1 (`EC PRIVATE KEY`), and encrypted PKCS#8 or PFX with `password`.

The CLI asks `Password for site.pfx:` without echo when a file is encrypted and stdin is a terminal. With piped stdin it reads the password from stdin. A password never goes on the command line.

## Checks at `add`

Nothing is stored unless every check passes. Each failure is `InvalidError` with one of these messages.

| Condition | Message |
|---|---|
| No certificate, or no key | `no certificate found in the files` / `no private key found: a certificate needs the key it was requested with` |
| Two leaf certificates or two keys | `the files hold 2 certificates for different names: add them one at a time` |
| Key does not belong to the leaf | `the private key does not match the certificate for <first name>` |
| Encrypted file, no password | `<file> is encrypted: a password is required` (path `password`) |
| Wrong password | `wrong password for <file>` (path `password`) |
| The leaf's issuer is neither in the files nor a public root | `the chain is incomplete: missing the certificate of "<issuer>". Ask your CA for the full chain file` |
| Past `not_after` | `the certificate expired on <date>` |
| Not yet valid | `the certificate is not valid until <date>` |
| No DNS names | `the certificate covers no domain names` |
| RSA under 2048 bits, or another key type | `unsupported key: <type>` |
| Legacy OpenSSL-encrypted PEM key (`Proc-Type: 4,ENCRYPTED`) | `this key uses legacy OpenSSL encryption: convert it with "openssl pkcs8 -topk8"` |

A self-signed root in the files is accepted and never served. A certificate issued by a private CA passes when its intermediate is included.

## Which certificate a route gets

A route with `https=True` (the default) uses a stored certificate when one covers its domain, and ACME otherwise. `https="internal"` and `https=False` are unchanged and never use a stored certificate.

- `*.example.com` covers `a.example.com`. It does not cover `example.com` or `a.b.example.com`.
- When several stored certificates cover a domain: an exact name beats a wildcard, then the later `expires_at` wins, then the smaller `id`.
- The choice follows the stored set at once. Adding a certificate moves matching routes to it without a deploy and without restarting pods.
- Route domains stay exact host names. A wildcard certificate does not create a wildcard route.

## Renewal, removal and expiry

**Renewal is another `add`.** A new certificate replaces the stored certificates that cover exactly the same set of names. A certificate with a different set of names is kept beside it, so a specific certificate for `pay.example.com` survives adding `*.example.com`. Adding identical files again changes nothing and returns the stored certificate.

**Removal** is refused with `ConflictError` listing the routes when the certificate is the only stored one covering a route's domain. Those routes would fall back to ACME, which fails for a domain the public internet cannot reach. `force=True` removes it anyway.

**Expiry** never changes which certificate serves. An expired certificate keeps being served, as nothing else was chosen by the user. The cluster emits `certificate.expiring` at 30, 14, 7 and 1 days before `expires_at` and `certificate.expired` at expiry, each once.

## What the documentation must explain

The public page `certificates.mdx` carries this background, in this order, ahead of the reference.

1. **When you need this.** `https=True` already gives a free, auto-renewed public certificate. Add your own when policy requires a specific CA or validation level, or when the domain is internal and a private CA issued the certificate.
2. **A certificate is two things.** The certificate file is public. The private key was created by whoever requested the certificate and the CA never had it. HTTPS needs both.
3. **What the files are.** PEM is text starting with `-----BEGIN`. DER is the same data in binary. PFX or PKCS#12 is one password-protected file holding certificate, chain and key, usually exported from Windows, IIS or Azure. The chain or intermediate file links your certificate to the CA's root.
4. **Kinds of certificate**, by the questions they answer: who trusts the issuer (public CA, private CA, self-signed), what the CA verified (domain, organization, extended), which names are covered (single, wildcard, several names).
5. **Validity is shrinking.** Publicly trusted certificates last at most 200 days from March 2026, 100 days from March 2027 and 47 days from March 2029. Subscribe to `certificate.expiring`.
6. **Several ingress machines** all receive the certificate. DNS and load balancing across them remain the user's.

## Changed since the design discussion

| Earlier statement | Plan |
|---|---|
| A new certificate replaces any stored one whose names it fully covers | It replaces only an identical set of names. Full coverage would delete a specific certificate when a wildcard arrives. |
| IDs of 8 characters | 12 characters. |
| Rotation was an open conflict with "an ingress reload never drops a request" | A certificate change is one config-changing proxy load, the same class as adding a route. Pod changes still never reload the proxy. |

## Scope beyond 1.2.1

| Next capability | Decision required before shipping |
|---|---|
| Custom ACME issuer (`directory`, external account binding, private root) | Cluster-wide or per route, where the binding secret lives, and how several ingress machines share one order. |
| `nca cert request <domain>` | The cluster creates the key and prints a signing request. Needs a durable "waiting for the CA" record and its expiry. |
| Wildcard routes | Route ownership and conflict rules for overlapping names. |
| Client certificates (mutual TLS) on routes | Trust store per route, revocation and header forwarding. |
