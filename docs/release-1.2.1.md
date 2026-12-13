# 1.2.1: your own certificates

1.2.1 builds on the [1.2.0 beta candidate](release-1.2.md) and keeps admin API v3. Every change is an added route, event or field.

## What is new

A cluster can serve a certificate you already hold, such as an organization-validated certificate or one issued by a private CA. Until now a route could only use a certificate the cluster obtained itself, through ACME or Caddy's own CA.

```console
$ nca cert add mapfre.crt mapfre.key
Added certificate 3fa91c02d4e7
  covers    *.mapfre.es, mapfre.es
  issuer    DigiCert Inc
  expires   2027-06-28 (in 197 days)
  routes    portal.mapfre.es/ (was ACME)
```

```python
from nabedra_container_apps import Cluster

with Cluster.from_env() as cluster:
    cert = cluster.certificates.add("mapfre.crt", "mapfre.key")
    print(cert.id, cert.domains, cert.expires_at, cert.routes)
```

- `nca cert add/list/get/remove` (alias `nca certificate`) and `cluster.certificates` with `add`, `list`, `get` and `remove`. Pass every file you were given, in any order: PEM, DER, a PFX or PKCS#12 bundle with `password`, the chain file as well. The daemon checks the files before storing anything.
- Route declarations do not change. A route with `https=True` uses a stored certificate that covers its domain, and ACME otherwise. Adding a certificate moves matching routes to it without a deploy and without restarting pods.
- Renew by adding the new certificate. It replaces stored certificates for exactly the same names. Removing a certificate that a route depends on is refused unless forced.
- `certificate.added`, `certificate.removed`, `certificate.expiring` (30, 14, 7 and 1 days before expiry) and `certificate.expired` events. An expired certificate keeps being served.
- The private key is write-only. It is stored sealed in the cluster state and travels in backups like secrets.

See [admin API v3](api/v3.md#certificates) for the wire format and every check message.

## Upgrading from 1.2.0

Every daemon must now run the identical version, not only the same minor version. 1.2.1 writes state that a 1.2.0 daemon cannot read, so the two cannot run side by side and there is no rolling upgrade.

1. Stop the daemon on every machine.
2. Install 1.2.1 on every machine, and the 1.2.1 CLI and Python package on your computers.
3. Start the daemons.

State needs no conversion: the new tables are additive.

## The proxy container is recreated once

The Caddy proxy on each ingress machine gains a read-only mount at `/certs`, where the daemon writes the certificates in use. On the first start of 1.2.1 the daemon recreates the proxy container once to add the mount. This restarts the proxy, so do the upgrade in a maintenance window. After this, a certificate change is one proxy configuration load, like adding a route.
