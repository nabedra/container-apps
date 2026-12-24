# VTLS-004: it works with the real Let's Encrypt

Product: `release/1.2.6` at `fab6016a3`. Names below were read from that commit (`daemon/src`, `docs/api/v3.md`).

## The parts

| File | Runs on | Does |
|---|---|---|
| `run.sh` | the laptop (WSL) | starts the machine and the client, makes and removes the DNS records, judges the sentences |
| `dns.py` | the laptop | Cloudflare: only `.testing.nabedra.com` in `nabedra.com`, only its own records, "DNS only" |
| `aws.sh` | an AWS machine the internet reaches (`public: yes`, `keep: 6`) | `nca setup`, one deploy, what the machine sees |
| `client.sh` | a GitHub runner (`record.yml`), another network | asks `https://NAME/` once a second |

The token stays on the laptop and goes to Cloudflare only. The machine gets the names and the authority through the
run's folder of the bucket.

## The settings the product gets

`/etc/nca/config.json` before `nca setup`, nothing else: production `{"acme_profile": "shortlived"}`; staging adds
`acme_directory` of Let's Encrypt's staging. The record's "nothing but the route and its DNS record" is about what a
user does: the profile is what sentence (2) itself asks for.

## Names read in the product

| What | Name |
|---|---|
| Configuration | `acme_directory`, `acme_profile` (`NodeConfig`, v3 "Automatic certificates") |
| App status | `certificates[]` with `route`, `kind`, `state`, `reason`, `expires_at`, `next_try` |
| Events | `certificate.issued` (`domain`, `expires_at`, `renewed`), `certificate.failed` (`domain`, `reason`, `next_try`) |
| Journal | `a certificate was issued`, `the certificate authority refused an order`. A failed check writes no line |
| The product's table | `/var/lib/nca/state.db`, `automatic_certificate`: `checks` (checks asked in the last hour; a success takes its own out), `renew_at`, `window_start`, `window_end`, `not_after`. Read only, no key column |
| Ingress | units `nca-ingress*`, ports 80 and 443 on every address |

## The sentences

| Sentence of the pass criteria | How it is observed | True when |
|---|---|---|
| One AWS machine with a public address, `nca setup` and one deploy, the DNS record made through Cloudflare | `aws.sh` runs `nca setup` and one `nca deploy` that declares app `web` with the route NAME and app `elsewhere` with the route OTHER; `run.sh` makes both A records with `dns.py` | the log shows one setup, one deploy, and no other command before the certificate |
| (1) Within 60 s of the deploy a client on another network, with only its system's roots, gets `200` over HTTPS | `client.sh` polls from before the deploy with plain `curl`; `openssl s_client -CApath /etc/ssl/certs` then says verify code 0. Time: the client's first `200` minus the machine's `deploy answered`, both NTP clocks | at most 60 s, verify 0, production |
| (2) A certificate of Let's Encrypt's short-lived profile is replaced by a new one without a command | day one: the served certificate lasts 100 to 168 h (`shortlived` is 160 h; the default is 90 days) and names Let's Encrypt. The machine is stopped. Later: `run.sh renew` starts the client, then the machine, points NAME at the new address and only watches. Nobody can log in: only ports 80 and 443 are open | the client gets `200` with another serial and verify 0, and `nca --json events` (read by a unit on the machine) has `certificate.issued` for NAME with `renewed: true` |
| (3) At most 5 certificates are ordered from Let's Encrypt's production server; repetitions use its staging server | production only with `VTLS004_PRODUCTION=yes`, once; every rehearsal is `staging`. Counted: certificates of the names in the public logs (crt.sh), plus the orders whose check failed (the table's `checks`, day one) | at most 5 together, so that it holds however "ordered" is read. Expected: day one 1 issued and 2 failed (OTHER, ports 80 and 443); renewal 1 issued |
| (4) Every DNS record the check made is removed at the end | `dns.py cleanup`: each ID in `dns.ids` answers 404; 75 s later the resolver 1.1.1.1 says "no such name" for every name | all |
| Negative control: a second name that points at an address outside the cluster gets no certificate | OTHER points at 8.8.8.8, a public address that is plainly not the cluster's. A handshake with that name on the machine shows no certificate for it | none |
| and the app's status says where it points | `nca --json app status elsewhere`, field `certificates[].reason` | it names OTHER and says `points at 8.8.8.8` |

`elsewhere` is removed as soon as its status was read, so its failed checks stay at the first try on port 80 and on 443.

**Why 8.8.8.8 and not a documentation address.** Let's Encrypt refuses a name that resolves to a reserved address as a
DNS error, and the product words a DNS refusal as `... refused NAME: <detail>` before it looks at where the name leads
(`daemon/src/acme/explain.rs`). The row's case is an address outside the cluster that a name can point at, such as
another server. The rehearsal also deploys a third name at 192.0.2.1, only to report what is said there.

**Exit codes.** `aws.sh` ends with 0 when the certificate was issued and is short-lived: then the machine is kept for
the renewal. The control's two lines do not end it (a failed control is a FAIL in the verdict all the same).

## Order, and the days

1. `run.sh issue production <commit> <dir>` once. It ends with the machine stopped and NAME parked on 192.0.2.1, because
   the machine's address goes back to AWS. It prints when the product will renew (`renew_at` of its table) and writes
   the earliest and latest time for the next step to `state.env`.
2. `run.sh renew <dir>` between those times. Let's Encrypt asks for the renewal of a 160 h certificate after about 80 h;
   the machine is kept 6 days (144 h) and the certificate ends after 160 h. The daemon is held at its start until NAME
   points at the machine's new address (a server with a fixed address has no such gap). `renew` refuses before
   `renew_at`.
3. Removal of the records and the machine is the last step of `renew`; `run.sh cleanup <dir>` repeats it.

## Rehearsal (staging, never counted)

`KEEP=yes run.sh issue staging <commit> <dir>`, then `run.sh renew <dir>`. One thing differs from production: at the
next start a unit sets `renew_at` to 0 and `issued_at` two hours back in the machine's table, so that the certificate
is due at once and the real renewal path runs in minutes. That unit is written only when the authority is `staging`.
The staging client trusts Let's Encrypt's staging roots, so (1) is not observed by it.

`run.sh issue none <ref> <dir>` is the dry run: internal certificates, no authority is called. On 1.2.5 (`f4a62dff`)
it showed the parts working together and the judging failing where it should: a certificate of 12 h, one served for
OTHER, no reason in its status.
