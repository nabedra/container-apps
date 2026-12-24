# VTLS-004: PENDING (2026-12-24)

Day one is done on Let's Encrypt's production server: (1) and the negative control passed. The renewal (2), the count
(3) and the removal of the last record (4) are observed on 2026-12-27 or later.

- **Product:** commit `fab6016a3` of `release/1.2.6` (`nca` 1.2.6). The commit that ran, `a75c5b85`, adds only this check.
- **Machine:** one AWS `m7i.xlarge` with a public address, `nca setup` and one deploy. DNS records through Cloudflare,
  "DNS only", below `testing.nabedra.com`.
- **Client:** a GitHub runner with only its system's roots ([run](https://github.com/nabedra/container-apps/actions/runs/51553086475)).
- **Configuration:** `acme_profile: shortlived`, nothing else.
- **Attempts:** 1 of 2.

## Sentences

| Sentence | Result | Observed |
| --- | --- | --- |
| (1) `200` over HTTPS within 60 s of the deploy | PASS | 7.8 s after the deploy's answer (8.7 s after the command began), certificate verified, issuer Let's Encrypt `YE2` |
| (2) The short-lived certificate is replaced without a command | PENDING | Day one: the certificate lasts 160 h less 1 s. The cluster renews at 2026-12-27T15:20:57Z |
| (3) At most 5 certificates ordered from production | PENDING | So far 1 certificate issued and 2 checks that failed (the control's name, port 80 then 443). The renewal adds 1 |
| (4) Every DNS record the check made is removed | PENDING | The control's record is removed. The name stays, pointed at `192.0.2.1`, until the renewal |

## Negative control

PASS. A second route's name pointed at `8.8.8.8`. No certificate for it was served, and its status said:

```
t4n-1224091309.testing.nabedra.com points at 8.8.8.8, which is not answering as this cluster. If that is your
cluster, open ports 80 and 443 in its firewall
```

The route was removed once this was read. Lines of the run: `assets/VTLS-004/day-one.txt`. The product's own table of
certificates and checks, addresses replaced by `[ip]`: `assets/VTLS-004/table-day-one.json`.

## Rehearsal, with Let's Encrypt's staging server

The whole check ran first, renewal included (`assets/VTLS-004/rehearsal.txt`): the machine was stopped and started,
got a new address, the record was moved, and a client that was already watching saw the new certificate. To make the
certificate due, the rehearsal changed the times in the machine's table. The production run changes nothing there.
All three records and the machine were removed.

## Also seen, not part of the record

For a name that points at a reserved address (`192.0.2.1`, rehearsal only) the status says `Let's Encrypt refused
NAME: no valid A records found ...`, not where the name points. The authority takes such an address for no record,
and the product repeats a DNS refusal before it looks where the name leads (`daemon/src/acme/explain.rs`).

## Run it again

[What each step judges](../../helpers/VTLS-004/EXPECTED.md). `CF_ENV_FILE` names a file with `CLOUDFLARE_API_TOKEN`,
which stays on the laptop. `CHECK` names a `scripts/aws/check` that has `wake`.

```bash
h=docs/testing/1.2.6/daemon/helpers/VTLS-004
KEEP=yes bash $h/run.sh issue staging <commit> <dir>       # rehearsal
bash $h/run.sh renew <dir>
VTLS004_PRODUCTION=yes bash $h/run.sh issue production <commit> <dir>   # once
bash $h/run.sh renew <dir>                                 # 3 to 5 days later, between the times it printed
```
