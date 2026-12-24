# The shared ACME fixture of 1.2.6

For VTLS-001, VTLS-002, VTLS-003 and VING-003. It records; it decides nothing.

Two containers on the machines' Docker network:

- `$ACME_PREFIX-pebble`: Pebble (pinned), exactly one profile, validation on, its own nonce errors (5%) and authz reuse (50%) at the defaults, no random validation sleep.
- `$ACME_PREFIX-gate` (`gate.py`, Python standard library): the DNS server, and the door in front of Pebble. Every request to the authority goes through it. It answers as `pebble:14000` and also as `acme-v02.api.letsencrypt.org:443`, for a product with no setting (1.2.5's Caddy). It never forwards `letsencrypt.org` or `zerossl.com`: Let's Encrypt's staging server and ZeroSSL do not exist here.

## Use

```bash
source docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh
export ACME_PREFIX=nca-128x-acme ACME_LIFETIME=360      # seconds; default 90 days
acme_start <docker network> <gate ip> <pebble ip> <work dir>   # needs docker, curl, openssl
acme_point <machine container>     # its resolver is the gate: before `nca init`, containers copy resolv.conf
acme_trust <machine container>     # gate's root into the system store and /etc/nca-acme-root.pem
...
acme_stop
```

| For | Do |
| --- | --- |
| 1.2.6 | in `/etc/nca/config.json`: `"acme_directory": "https://pebble:14000/dir"`, `"extra_acme_roots": ["/etc/nca-acme-root.pem"]` (keys as design B names them) |
| 1.2.5 | `acme_trust_caddy <machine>` after the Caddy container exists (appends the root inside it and restarts it). No config changes: Caddy goes to `acme-v02.api.letsencrypt.org`, which is the gate |
| A client that checks certificates | trusts only `<work dir>/issuer-root.pem` (new at every `acme_start`) |

## Set while it runs

```bash
acme_dns a.nca.test A 10.0.0.11 10.0.0.12   # or AAAA; no value removes the type
acme_dns a.nca.test CAA '0 issue other.example'
acme_nx a.nca.test                          # NXDOMAIN
acme_zone shop.test                         # another zone; nca.test is there
acme_negative_ttl 300                       # how long "does not exist" may be remembered (default 1 s)
acme_caa a.nca.test                         # the authority answers `caa` (Pebble reads no CAA record)
acme_ratelimit a.nca.test 600               # newOrder gets 429 rateLimited; without the number, no Retry-After
acme_clear a.nca.test                       # ends either
acme_ari off                                # renewalInfo leaves the directory, its path answers 404
acme_down; acme_up                          # the authority drops every connection
acme_close_port <machine> 80; acme_open_port <machine> 80   # a firewall against Pebble only
```

Names below a zone without a record are NXDOMAIN. The zone answers `NS` and `SOA` (server `ns1.<zone>`, the gate itself). All records have TTL 1. Names outside the zones go to Docker's resolver.

## Read the log

```bash
acme_log            # accounts; per domain orders, finalized orders (Pebble issued), validations with time, port, result
acme_log --json     # {"accounts":[..], "domains":{name:{orders,finalized,validations,refused,certificates,ari,errors,accounts}}}
```

- A validation counts per challenge that was tried (Pebble visits three times for one). Port is 80 for `http-01`, 443 for `tls-alpn-01`. A `caa` given by the gate is a failed validation too.
- `ari` entries carry the window the authority gave, `orders` their `replaces`.
- The raw files are `<work dir>/events.jsonl` (every account, order, challenge, finalize, error) and `pebble.log`.
- `acme_log` of a work dir that is still up only; copy what you need before `acme_stop`.
