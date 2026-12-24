# VTLS-004: it works with the real Let's Encrypt

## The parts

| File | Runs on | Does |
|---|---|---|
| `run.sh` | the laptop (WSL) | starts the machine and the client, makes and removes the DNS records, judges the sentences |
| `dns.py` | the laptop | Cloudflare: only `.testing.nabedra.com` in `nabedra.com`, only its own records, "DNS only" |
| `aws.sh` | an AWS machine the internet reaches (`public: yes`, `keep: 6`) | `nca setup`, one deploy, what the machine sees |
| `client.sh` | a GitHub runner (`record.yml`), another network | asks `https://NAME/` once a second |

The token stays on the laptop and goes to Cloudflare only. The machine gets two names and the authority through the
run's folder of the bucket.

## The settings the product gets

`/etc/nca/config.json` before `nca setup`, nothing else: production `{"acme_profile": "shortlived"}`; staging adds
`acme_directory` of Let's Encrypt's staging. Both keys are decision 6 of the build (`acme_profile` asks for the
short-lived profile). The record's "nothing but the route and its DNS record" is about what a user does: the profile
is what sentence (2) itself asks for.

## The sentences

| Sentence of the pass criteria | How it is observed | True when |
|---|---|---|
| One AWS machine with a public address, `nca setup` and one deploy, the DNS record made through Cloudflare | `aws.sh` runs `nca setup` and one `nca deploy` that declares app `web` with the route NAME and app `elsewhere` with the route OTHER; `run.sh` makes both A records with `dns.py` | the log shows one setup, one deploy, and no other command before the certificate |
| (1) Within 60 s of the deploy a client on another network, with only its system's roots, gets `200` over HTTPS | `client.sh` polls from before the deploy with plain `curl`; `openssl s_client -CApath /etc/ssl/certs` then says verify code 0. Time: the client's first `200` minus the machine's `deploy answered`, both NTP clocks | at most 60 s, verify 0, production |
| (2) A certificate of Let's Encrypt's short-lived profile is replaced by a new one without a command | day one: the served certificate lasts 100 to 168 h (`shortlived` is 160 h; the default is 90 days) and names Let's Encrypt. The machine is stopped. Day five: `run.sh renew` starts it, points NAME at its new address and only watches. Nobody can log in: only ports 80 and 443 are open | the client gets `200` with another serial and verify 0, and `nca --json events` (read by a unit on the machine) has `certificate.issued` for NAME with `renewed: true` |
| (3) At most 5 certificates are ordered from Let's Encrypt's production server; repetitions use its staging server | production only with `VTLS004_PRODUCTION=yes`, once; every rehearsal is `staging`. Counted: certificates of both names in the public certificate logs (crt.sh), and the orders in the product's journal and events | at most 5. Expected: 1 issued, 1 renewal, and 2 orders for OTHER that end in a failed check |
| (4) Every DNS record the check made is removed at the end | `dns.py cleanup`: each ID in `dns.ids` answers 404; 75 s later the resolver 1.1.1.1 says "no such name" for both | both |
| Negative control: a second name that points at an address outside the cluster gets no certificate | OTHER points at 192.0.2.1. A handshake with that name on the machine shows no certificate for it | none |
| and the app's status says where it points | `nca --json app status elsewhere`, field `certificates[].reason` | it names OTHER and says `points at 192.0.2.1` |

`elsewhere` is removed as soon as its status was read, so its failed checks stay at the first try on port 80 and on 443.

## Order, and the days

1. `run.sh issue production <ref> <dir>` once. It ends with the machine stopped and NAME parked on 192.0.2.1, because
   the machine's address goes back to AWS.
2. `run.sh renew <dir>` on the **fifth day**. Let's Encrypt says to renew a 160 h certificate after 3 to 4 days; the
   machine is kept 6 days and the certificate ends after 6.7. The daemon is held at its start until NAME points at the
   machine's new address (a server with a fixed address has no such gap).
3. Removal of the records and the machine is the last step of `renew`; `run.sh cleanup <dir>` repeats it.

`run.sh issue none <ref> <dir>` is the dry run: internal certificates, no authority is called.

## Dry run on the build of 1.2.5 (2026-12-24, `f4a62dff`, no authority)

Machine, names, client, deploy and clean-up worked together. The client got no answer, as expected on a machine that
nothing reaches. The certificate on the machine lasted 12 h (would fail (2)), a certificate was served for OTHER and
its status gave no reason (the control's two sentences would fail). (4) held. **Not run:** anything with Let's
Encrypt, `public: yes`, `keep`, `wake`, and the units that act after a restart.

## What needs the harness change

`public: yes` and `keep` come with branch `harness/aws-public-machine` (`scripts/aws/setup.yaml`, `scripts/aws/check`)
and need the owner to update the stack. Until then the machine is an ordinary one that nothing from outside reaches.

## To fill in once 1.2.6 exists

- `aws.sh`, "certificates" of the app status and `certificate.issued` in events: names as in design B, sections 5 and 7.
  Check them against `docs/api/v3.md` of the shipping commit.
- Whether `acme_profile` and `acme_directory` kept these names (`daemon/src/lib.rs`, `NodeConfig`).
- `journal-certificates.log`: the lines that show an order, for the count of sentence (3).
