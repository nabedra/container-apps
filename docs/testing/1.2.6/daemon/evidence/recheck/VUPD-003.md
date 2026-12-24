# VUPD-003: a machine never runs a release it could not verify

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b-vupd` at `d6527d2a0`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 08:31 to 08:49 UTC. Three Docker machines and a local source.
- Two legs, as `READINGS.md` has it: machines on 1.2.5 refusing releases numbered for 1.2.6, then machines on 1.2.6
  refusing releases numbered for 1.2.7. The second leg is the product's behaviour.

For every case in both legs: the binary on the 3 machines is unchanged, no daemon restarted, a deploy succeeds
afterwards, and the status and an event give the reason in words, without `unknown`.

| Case | Result | Reason given (second leg) |
|---|---|---|
| (1) signed with another key | PASS | the signature of `release.json` did not verify against any key this nca trusts |
| (2) one byte changed after signing | PASS | the same |
| (3) no signature file | PASS | the source has no signature file (`release.json.sig`) beside `release.json` |
| (4) binary changed by one byte | PASS | the SHA-256 of `nca-linux-amd64` is not the one `release.json` names |
| (5) binary cut short | PASS | it has 20,369,976 bytes and `release.json` names 40,739,952 |
| (6) lower version, same version | PASS | 1.2.5 is not higher than nca 1.2.6; the cluster is up to date |
| (7) `updates_from` without this version | PASS | 1.2.7 can't take over from nca 1.2.6: its `updates_from` lists 1.2.5 |
| (8) redirect to another host | PASS | the source redirects `release.json` to another host, which is not followed |
| (9) `release.json` of 100 MB | PASS | larger than 65,536 bytes |
| No route, command, declaration field or SDK name takes a key, a signature or a flag to skip a check | PASS | none found: `POST /v3/update:start` takes no body, `Updates` has `automatic` and `source` only, `nca update` has no such option |
| A correctly signed release is then installed | PASS | 3 of 3 machines |
| Control: without the signature check, the release of case 1 is installed and the check reports it | PASS (it failed as it should) | installed on 3 of 3 in both legs; 6 lines not met |

- Control build: the release of the leg with `docs/testing/1.2.4/daemon/helpers/VUPD-003/final/control-no-signature.patch`.
- Timed sentences: the row has none. This run takes its stamps from bash, not from `date`.
- A trial before this run, not counted, showed a fault of the check in the second leg: the version written as a
  pattern was not renamed to 1.2.7, so case 2 changed no byte and served a valid release, which was installed. Repaired
  in `helpers/shared-older/vupd.py`; a second trial of that leg met all cases.
- Attempts: 1 of 2.
- Files: the case tables [of all four runs](assets/VUPD-003/cases.txt), the searched lines of
  [the first](assets/VUPD-003/from125-search.log) and [second leg](assets/VUPD-003/to127-search.log), and the
  [command help](assets/VUPD-003/cli-help.txt.xz) and [SDK names](assets/VUPD-003/sdk-names.txt.xz).

## Run it again

```bash
scripts/aws/check run VUPD-003 --ref <branch>
```
