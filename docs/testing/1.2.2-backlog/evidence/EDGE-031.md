# EDGE-031: Restore from a damaged backup refused

Branch `bl/EDGE-031`. The check, its expectations and its seeds were committed in `43ae545804cbe98a0b3df3d43d294a415102bdfa` before the first run; the product run and the control ran with exactly that file. Product binary `~/nca123/rel/nca-99c364ed`, `nca 1.2.2`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`, on all four machines (`env.txt`). Product source quoted from commit `99c364ed`. Host Docker 29.1.3, machine Docker 26.1.5, kernel 6.18.58.1-microsoft-standard-WSL2, Python 3.14.4. The host was shared; `uptime` is printed under "Runs".

Reading table (README): `/v2` is `/v3`; `docs/api/v2.md` section 11.14 still applies where `v3.md` is silent; the restore needs the restore authority (`--restore-authority FILE --restore-authority-sha256 HASH`). No other row applies. Nothing in the record is left out.

## What today's file is

`daemon/src/cluster/backup_file.rs` at `99c364ed` (lines 1-27, 33-44, 120-199, 251-304) and `docs/api/v2.md` 11.14 (lines 1044-1054). A backup is the state database (an SQLite file as `VACUUM INTO` writes it, plus the backup-only key table) followed by a 64-byte trailer:

| trailer offset | size | field |
|---|---|---|
| 0 | 16 | magic `nca-backup-file\n` |
| 16 | 4 | state format of the content, big-endian (`STATE_FORMAT`, `daemon/src/state/mod.rs:588`, is **3**) |
| 20 | 4 | reserved, zero |
| 24 | 8 | length of the content, big-endian |
| 32 | 32 | SHA-256 of the content followed by trailer bytes 0 to 31 |

`verify` (called by `prepare_restore`, `cluster/mod.rs:1671`, before the staging file is created) judges in this order: empty file; the last 64 bytes must start with the magic, else `no_trailer` (a magic earlier in the file: bytes appended, or a trailer cut short; else not a SQLite file: "not an nca backup"; else the SQLite header's page count decides between "cut short", "database without the trailer" and "damaged"); the SHA-256 is computed; the format; the reserved field; the length; the checksum; the SQLite magic of the content. `copy_content` hashes again while copying. Format `3` is what B carries: the trailer of B read by the check is magic ok, format 3, reserved zero, length 851,968 = file size 852,032 minus 64, SHA-256 matching (`LAYOUT` line, `product/check.log`). The content is 208 pages of 4,096 bytes.

The document and the source disagree: `docs/api/v2.md:1047` says the format field is `2`; the source and B say `3`. The refusal of a file whose format field is 2 says it is state format 2 "written by nca 1.1". Listed under defects.

## Setup

Four systemd machine containers of the live fixture (`helpers/shared/fleet.sh up`, `FLEET_SIZE=4`), 2 CPUs and 3 GB each, prefix `nca-bl-edge031`, subnet `172.31.253`. `m1` (`nca init`), `m2` and `m3` (`nca join`, controllers) are the source cluster, three active machines. `m4` is installed and never enrolled: every case is restored on it. Two apps on the source cluster, `edge031-a` (env `EDGE031_MARK=edge031-marker-value-qqqqqqqqqqqq`, not a secret) and `edge031-b`, both ready. Backup B (`nca cluster backup`) 852,032 bytes and the restore authority A (`nca cluster restore-authority`) 2,445 bytes, both in 3.3 s. B and A stayed under `$LIVE_WORK` (mode 0600), were removed with the fleet, and are in no file here; no hash of B or A is recorded either.

Every case runs `nca --json init --name edge031-restored --advertise <m4>:7400 --restore FILE --restore-authority A --restore-authority-sha256 <pin>`, with the same A and pin each time, so that a refusal can only come from FILE (the same A and pin restore B itself at the end). A refused case is then run once more without `--json`, to see what a person sees. Before and after each case: `find /var/lib/nca -printf '%P\t%y\t%m\t%s\n'`, the SHA-256 of `/etc/nca/config.json`, and `nca --json status`. The fresh `m4` holds only `local.db`, `local.db-shm`, `local.db-wal` (sizes 151,552, 32,768, 8,272) in a directory of mode 700, config sha256 `2f40e610...`, and `nca status` says `initialised: false` ("this daemon is not initialised: run `nca init` or `nca join`").

## Expectations and seeds, written before the run

In the docstring of `check.py` (commit `43ae5458`). Every refused case must give exit 1, empty stdout, JSON error code `invalid`, the full message `the backup is refused and nothing was restored: <reason> (request req_...)` with the reason below (compared as a whole string), the plain-text line `error: invalid: ...` with the same prefix, a listing equal in path, type and mode to the fresh machine's (so no `state.db*`, no `raft.db*`, no `.restore-*`), the same config sha256, and `initialised: false`. Sizes of the listing are recorded, not asserted.

Seeds, `random.Random(seed)`, L = 852,032, C = 851,968: truncation offsets `sample(range(1, C), 20)` seed 31003; changed-byte offsets `sample(range(0, C), 20)` seed 31004, byte xor 0x01; removed-byte offset `randrange(1, C - 1)` seed 31005; PNG seed 31006 (48 x 48, 7,028 bytes).

- cut at 31003: 104001, 109906, 177446, 179227, 188071, 294748, 312372, 320731, 326403, 375239, 416152, 424597, 481318, 487357, 536439, 555172, 561942, 730796, 806357, 825376.
- changed at 31004: 77615, 158610, 171544, 196657, 239519, 292698, 293293, 319514, 327302, 454738, 491840, 574374, 578904, 606307, 618894, 674834, 716083, 780964, 820253, 825665.
- removed at 31005: 512987.

Fixed cases besides these: empty file; PNG; cuts at 1, 15, 16, 63, 64, 99, 100 and C-1; cuts inside the trailer at C+1, C+8, C+15, C+16, C+17, C+32, C+33, C+48, C+63; trailer removed (cut at C); one byte changed at each of the 64 trailer bytes; one byte appended, one prepended, one removed from the middle; format field 4 with the checksum stale, format 4 recomputed, format 2 recomputed; the marker case. 131 refusal cases in all.

Expected reason per class (all exact in `check.py`): empty "the file is empty"; PNG and cut below 16 bytes "this file is not an nca backup ..."; cut at 16 to 99 and in the first 15 bytes of the trailer, and a changed magic byte, "it is damaged: the file does not end with the backup trailer (a cut-short or altered copy)"; cut at 100 to C-1 "it is cut short: it holds k of the at least 851968 bytes of its database and no trailer"; cut at C+16 to C+63 "its trailer is missing its last 64-j bytes"; cut at C "a database without the trailer of an nca 1.2.2 backup: a backup of nca 1.0.0 (state format 1) or a copied state database ... does not migrate 1.0.0 state"; a changed content byte or a changed checksum byte "the SHA-256 checksum in its trailer does not match its content (a byte was changed)"; a changed format byte "this backup holds state format F ... Its checksum does not match its content either, so the file may also be damaged" with F computed; a changed reserved byte "a reserved field is not zero"; a changed length byte "its trailer records N bytes of content but the file holds C, so D bytes were added|lost" with N computed; appended "1 bytes follow the end of the backup"; prepended "records 851968 ... holds 851969, so 1 bytes were added"; removed "holds 851967, so 1 bytes were lost"; format 4 stale as the changed format byte; format 4 and 2 recomputed the same without the sentence about the checksum.

The marker case: the value of `EDGE031_MARK` is stored three times in B (offsets 6934, 450095, 486985: tables `resource.spec`, `app_decl.declared`, `revision_v2.spec`). The byte changed in the case is the fourth `q` of the copy in `resource.spec` (file offset 6958, `q` to `p`). SQLite does not notice it: it keeps no page checksum, and `PRAGMA quick_check` and `PRAGMA integrity_check` of the changed content both say `ok` (checked by the script on a copy, `MARKER` line). The record's wish that "SQLite itself does not notice" holds for this byte;

## Setup remark: one throwaway fleet before the expectations

Before I wrote the check I brought up one fleet of the same prefix to see what a fresh machine's `/var/lib/nca` holds, which files exist after `nca init` (`state.db*`, `raft.db*`, `snapshot.db`, `usage.db`, `overlay.key`, `tls/`), how a refusal looks (empty file, trailer removed, cut at 1000 and at C+20, with and without `--json`), and where the marker is stored. It was removed; none of its output is quoted as a result. The expectations above come from the source of `backup_file.rs` and were committed before the run.

## Runs

| run | binary | start | end | check |
|---|---|---|---|---|
| host at the start of the task | | load 10.17, 9.90, 10.47 | | |
| product (all of it) | `nca-99c364ed` | 18:19:47, load 28.00, 24.14, 16.75 | 18:26:28, load 13.99, 21.79, 18.88 | 400 s |
| control (`--skip-recomputed`) | `mut-EDGE-031`, sha256 `a27912e7b4695d75cd3f3e8b68ab53dfdd2f0cdf52cb4969e64fd3debcdf8c03` | 18:29:38, load 7.43, 14.70, 16.63 | 18:40:33, load 20.54, 17.92, 17.02 | 654 s |
| diagnosis after the control | both | 18:41:28, load 19.47 | 18:41:52, load 20.12 | |

One full run of the product, one run of the control, no reruns. A refusal takes 0.26 s on average (largest 0.96 s) for the `nca init` call; no bound depends on time.

## Sentence by sentence (product run: 168 assertions, 167 hold, 1 fails)

1. Live cluster of 3 VMs plus 1 fresh VM, backup B taken: observed true. m1, m2, m3 active, B 852,032 bytes in 3.3 s.
2. An empty file is refused, exit non-zero, the message names the reason, nothing under `/var/lib/nca`: observed true. Exit 1, "the file is empty".
3. A PNG image: observed true. A 7,028-byte PNG: exit 1, "this file is not an nca backup (it is neither a backup written by `nca cluster backup` nor a database)".
4. B truncated at 20 seeded offsets: observed true, 20 of 20 (104,001 to 825,376). Exit 1, "it is cut short: it holds k of the at least 851968 bytes of its database and no trailer (an interrupted copy or download); restore from a complete copy". Also true for the 8 boundary cuts (1 and 15 bytes: "not an nca backup"; 16, 63, 64, 99: "does not end with the backup trailer"; 100 and C-1: "cut short ... at least 851968") and for 9 cuts inside the trailer (1, 8, 15 bytes of it: "does not end with the backup trailer"; 16, 17, 32, 33, 48, 63 bytes of it: "its trailer is missing its last 48, 47, 32, 31, 16, 1 bytes"). 37 truncations in all, 37 as expected.
5. B with one byte changed at 20 seeded offsets: observed true, 20 of 20, each exit 1 "it is damaged: the SHA-256 checksum in its trailer does not match its content (a byte was changed); restore from an intact copy".
6. B with one byte changed at each of the 64 trailer bytes: observed true, 64 of 64, each the reason of its field: bytes 0 to 15 (magic) "the file does not end with the backup trailer (a cut-short or altered copy)" (16); bytes 16 to 19 (format) "this backup holds state format 16777219 | 65539 | 259 | 2 (written by a later nca | a later nca | a later nca | nca 1.1) ... Its checksum does not match its content either, so the file may also be damaged" (4); bytes 20 to 23 "its trailer is damaged (a reserved field is not zero)" (4); bytes 24 to 31 "its trailer records N bytes of content but the file holds 851968, so D bytes were lost" (8, and the check computed N and D for each); bytes 32 to 63 the checksum reason (32).
7. B with one byte appended: observed true: exit 1, "it is damaged: 1 bytes follow the end of the backup; restore from an intact copy". One byte prepended: exit 1, "its trailer records 851968 bytes of content but the file holds 851969, so 1 bytes were added". One byte removed from the middle (offset 512,987): exit 1, "... holds 851967, so 1 bytes were lost".
8. B with its trailer's format field set to a later format: observed true, 2 of 2: format 4 with the checksum left alone, "this backup holds state format 4 (written by a later nca); nca 1.2.2 reads state format 3 only and requires offline conversion: restore it with the nca version that wrote it, or create a new cluster with this version and deploy your apps again. Its checksum does not match its content either, so the file may also be damaged"; format 4 with the checksum recomputed, the same without the last sentence. Format 2 recomputed (extra): "state format 2 (written by nca 1.1)", refused the same way.
9. B with its trailer removed (a 1.0.0 backup): observed true. Exit 1, "this file is a database without the trailer of an nca 1.2.2 backup: a backup of nca 1.0.0 (state format 1) or a copied state database. nca 1.2.2 restores only backups written by `nca cluster backup` of state format 3 and does not migrate 1.0.0 state: restore it with the nca version that wrote it, or create a new cluster with this version and deploy your apps again". I had no 1.0.0 binary; the file stands for a 1.0.0 backup as the record defines it ("its trailer removed").
10. Each exits non-zero with a message naming the reason and leaves no state database or log under `/var/lib/nca`: observed true for 131 of 131. Exit code 1 every time, stdout empty, JSON code `invalid`, the plain line `error: invalid: ...` with the same prefix every time (131 of 131). In all 131 cases the listing after is equal to the listing before and to the fresh machine's, in path, type, mode and also in size (0 cases where a size moved): only `local.db`, `local.db-shm`, `local.db-wal`; no `state.db*`, no `raft.db*`, no `.restore-*` (`listings.jsonl.gz`, one entry per case with both listings). `config.json` unchanged and `nca status` uninitialised after every case.
11. A person can understand what is wrong with the file: observed in the sense that the text of each of the 15 distinct reasons names the fault (empty, not a backup, cut short with counts, trailer missing a number of bytes, bytes added or lost with counts, checksum mismatch "a byte was changed", reserved field, format and which nca wrote it, trailer removed with the 1.0.0 remedy) and tells what to do ("restore from an intact copy", "restore from a complete copy", or the remedy for a format). The list with counts is in `check.log` ("DISTINCT MESSAGES"). Wording of "1 bytes" for one byte is not grammatical (see defects).
12. Then B itself restores on the same fresh machine and the restored cluster lists the apps: observed true. After the 131 refusals, `nca init --restore` of B with the same A exited 0 in 2.1 s (load 21.41); `GET /v3/apps` lists `edge031-a` and `edge031-b`, `edge031-a` has the original env value, `nca status` says initialised, and the listing now shows `raft.db`, `snapshot.db`, `state.db`, `usage.db`, so the listing does see such files when they exist.
13. A build that restores without verifying the checksum accepts a changed-byte case and fails (control 1): observed true, see below.
14. The same changed bytes with a trailer recomputed by the test are accepted: observed true for the acceptance (21 of 21), observed false for one part of my own prediction (the value read back for the marker), see below.

## Control 1: a build that does not verify the checksum

`helpers/EDGE-031/skip-checksum.patch`, two lines of `daemon/src/cluster/backup_file.rs`: `verify` no longer compares the computed SHA-256 with the trailer's (`n == len && { let _ = ctx.finish(); true }`, so `intact` is true whenever the length matches) and `copy_content` no longer compares it either (`... && false`). Two lines, not one: with only the first, `copy_content` hashes again and still refuses. Built with `mutant` on `99c364ed` (debug build, 3 min 40 s), run through the same `check.py` with `--skip-recomputed` (that section is control 2, on the product), the machines running the mutant.

Predicted before the run (docstring): the marker case accepted; the 32 changed-checksum-byte cases accepted; the changed magic, format, reserved and length bytes still refused by other checks; empty, PNG, cuts, appended, prepended, removed still refused; the stale format 4 gets a message without "also damaged"; the 20 seeded changed bytes not predicted one by one.

Observed: 145 assertions, 87 hold, 58 fail. 53 cases were accepted (exit 0, `nca init --restore` printed a cluster id and CA fingerprint; `check.py` then reset `m4` with `nca uninstall --purge` and `nca install` after each, 53 resets, each verified equal to the fresh machine): the 20 seeded changed-content bytes, the marker case, and the checksum bytes 32 to 63 of the trailer (32). Everything else behaved as on the product: empty, PNG, 20 + 8 + 9 cuts, trailer removed, appended, prepended, removed, format 2 recomputed and format 4 recomputed passed, and the changed magic (16), reserved (4) and length (8) bytes were refused with the product's messages. Five cases were refused with another text: the 4 changed format bytes and the stale format 4 lost the sentence "Its checksum does not match its content either" (the mutant never finds a checksum mismatch), as predicted for the format 4. 53 + 5 = 58 failures. Every changed-byte case that the product refuses with the checksum message (53 of 53) is accepted by the mutant. B itself restored (rc 0, 3.0 s). The failing lines are `FAIL chg-77615 ... ` to `FAIL chg-825665`, `FAIL chg-marker`, `FAIL chg-trailer-32` to `FAIL chg-trailer-63` in `control/check.log`.

Diagnosis after the fact, not an assertion (`diag-appdecl.log`, script `helpers/EDGE-031/diag_appdecl.py`): the mutant with the stale trailer and the byte changed in the `app_decl.declared` copy was accepted and the restored cluster's `edge031-a` reads the changed value (`...qqqpqqqqqqqq`). So the changed byte reaches the restored cluster when the checksum is not verified. The marker case of the check itself changes the `resource.spec` copy; that value was not read back in the control (the check reads it only in the recomputed section).

## Control 2: the same changed bytes with a trailer recomputed, on the product

Section `recomputed` of the product run, after the good restore of B and a reset of `m4`: the 20 seeded changed-content bytes and the marker byte, each with a new trailer (same format 3, length 851,968, SHA-256 recomputed by the script), restored with the same A. Predicted: the marker accepted, edge031-a listed with the changed value; each other either accepted or refused by a check that is not the checksum message.

Observed: 21 of 21 accepted (exit 0, `edge031-a` and `edge031-b` listed, `m4` reset after each), none refused with the checksum message. Each of these 20 + 1 files is refused with that message when its trailer is left alone (items 5 and the marker case in the table above), so for these files the checksum of the whole content is what refuses them and nothing else does. The one failed assertion of the run is the third part of my prediction for the marker: `edge031-a`'s value read back from the restored cluster is the original, not the changed one (`env flipped False`). The cause is my choice of copy: B holds the value three times, and the declaration that the API returns is `app_decl.declared`, not `resource.spec` (`daemon/src/state/deploy.rs:136` reads `SELECT {DECL_COLS} FROM app_decl`). The diagnosis above, run on the product binary, shows it: with the `app_decl.declared` byte changed and the trailer recomputed, the product accepts the file (exit 0, both apps listed) and `edge031-a` reads `...qqqpqqqqqqqq`. That second restore is not part of the run's assertions and its prediction was not written beforehand.

## Not observed, and limits

- A real nca 1.0.0 backup: there is no 1.0.0 binary here. The trailer-removed file is a 1.1.0 or later backup without its trailer.
- Truncation at every byte: 37 offsets were cut (20 seeded, 8 boundary, 9 in the trailer), not all 852,031.
- The words a person sees without `--json` were checked only as `error: invalid: ` followed by the prefix, exit 1 and empty stdout, not as the whole text; the whole text is checked for the JSON form. The two forms differ only in framing in the examples I looked at.
- The second hash in `copy_content` (a file that changes between `verify` and the copy) was not exercised.
- What stays on the machine outside `/var/lib/nca` and `/etc/nca/config.json` after a refusal was not listed.
- The recomputed trailer was tried on changed content bytes only, not on changed trailer fields.
- The value of the changed byte of the marker case in the mutant (`resource.spec` copy) was not read back.
- The cases were checked on one backup; the three seeds fix the offsets, not the byte values (xor 0x01 everywhere).
- Load: the product run ran at a load of 14 to 30 on the host, a refusal call took at most 0.96 s; no result depends on time.

## Product defects and remarks

1. Documentation, `docs/api/v2.md:1047` (at `99c364ed`): the trailer's state format is described as `2`; the source (`daemon/src/state/mod.rs:588`, `STATE_FORMAT: i64 = 3`) writes `3` and B carries `3`. Reproduce: read the last 64 bytes of a backup, bytes 16 to 19. A backup with `2` there is refused as a 1.1 backup.
2. Wording, `daemon/src/cluster/backup_file.rs:268-271` and `:178-180`: "1 bytes follow the end of the backup", "so 1 bytes were added|lost". Cosmetic.
3. Not a defect: the check of the checksum comes after the format, reserved and length checks, so a file with a changed length gets the "records N bytes" message, not the checksum message.

## Rerun

```
export LIVE_PREFIX=nca-bl-edge031 LIVE_SUBNET_PREFIX=172.31.253 LIVE_CLONE=t3
NCA_BIN=~/nca123/rel/nca-99c364ed bash docs/testing/1.2.2-backlog/helpers/EDGE-031/run.sh OUT/product
~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-031/skip-checksum.patch ~/nca123/rel/mut-EDGE-031 99c364ed
NCA_BIN=~/nca123/rel/mut-EDGE-031 SKIP_RECOMPUTED=1 KEEP=1 bash docs/testing/1.2.2-backlog/helpers/EDGE-031/run.sh OUT/control
python3 docs/testing/1.2.2-backlog/helpers/EDGE-031/diag_appdecl.py ~/nca123/rel/nca-99c364ed OUT/diag.log   # after the KEEP=1 control, then run.sh's fleet clean
```

Raw data: `assets/EDGE-031/{product,control}/` (`check.log`, `cases.tsv` with one row per case, `rows.json.gz`, `results.json.gz`, `listings.jsonl.gz` with the before and after listing of every case, `numbers.json` with the seeds and offsets, `env.txt`, `up.log`) and `assets/EDGE-031/diag-appdecl.log`. No key, token, backup or authority is in any file; the accepted restores printed a key to the check, which dropped it without writing it.

Cleanup: fleet, registry, client, network and `$LIVE_WORK` of `nca-bl-edge031` removed (0 containers, networks, volumes left), `~/nca123/rel/mut-EDGE-031` deleted.

## Verdict

PASS at the first attempt, no fix needed.

- 131 of 131 damaged files are refused with exit code 1 and a message naming what is wrong: empty, an image, cut at 37 places, one byte changed at 20 places and at each of the 64 trailer bytes, one byte added or removed, another format and no trailer. Each leaves no state database and no log, and the machine stays uninitialised.
- The good backup then restores on the same machine and the cluster lists its apps.
- Both controls behave as the record says: a build without the checksum accepts 53 changed files, and the product accepts 21 of 21 changed files whose trailer the test computed again.
- One assertion failed and it was a wrong prediction of the check: it changed a copy of a value that the API does not read.
- Beside the record: `docs/api/v2.md:1047` gives 2 as the state format in the trailer, and the daemon writes 3.
