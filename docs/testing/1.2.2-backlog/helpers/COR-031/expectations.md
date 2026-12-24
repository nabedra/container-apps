# COR-031: expectations, written before the first counted run

## What is run

A live cluster of 4 machines (controllers m1, m2, m4, worker m3). The record says "simulated cluster of 3 nodes";
the in-process harness does not run on 1.2, so its 3 nodes are the 3 controllers of the live cluster.

100 seeds (1 to 100). Each seed has three fresh apps `c31-sNNN-a`, `-b`, `-c`, deployed once before the sequence
(scale 1, portless, a busybox image that exits at once on SIGTERM), then 50 operations drawn by
`random.Random("COR-031/ops/<seed>")` with these weights, on an app drawn the same way:

| Operation | Weight | What is sent |
|---|---|---|
| deploy | 4 | `cluster.deploy` of the app with a new env value, same scale |
| unchanged | 2 | `cluster.deploy` of the app's current declaration |
| scale | 2 | `cluster.deploy` of the current declaration with another `scale` out of 0, 1, 2 |
| rollback | 3 | `apps.rollback` to a revision drawn from all revisions the app's last read listed, the current one included |
| start | 1 | `apps.start` |
| stop | 1 | `apps.stop` |
| restart | 1 | `apps.restart` |
| backup | 1 | `nca cluster backup` on a controller drawn at random; the file is removed at once |
| leader | 1 | the leader's daemon is stopped, gracefully (`systemctl stop`) or by SIGKILL (half each); the next operation waits until another controller leads; the old daemon is then started again. Before the next such change all three must answer |

After every operation `apps.history` of all three apps of the seed is read, each from a controller drawn among those
that are up. After the last operation the three apps are stopped (no revision) and read once more.

## Definitions

A read is the list of `apps.history(app_id)`, oldest first. An entry is all of `id`, `kind`, `resource_id`,
`created_at`, `spec` (canonical JSON) and `resolved_images`. Read A is a prefix of read B when `B[:len(A)] == A`.

## Required (each is one CHECK line)

1. **prefix** (the pass criterion): for every app, every read is a prefix of the next one, in every seed.
2. **ids**: every revision that appears for the first time has an id larger than every id seen before it, of any app
   of any seed, so ids are strictly increasing in commit order and none is used twice.
3. **count**: after each operation the new entries are exactly: one on the target app for a deploy, a scale change and
   a rollback to a declaration that differs from the current one; none anywhere for every other operation and for a
   rollback to a declaration equal to the current one.
4. **content**: a new entry's id equals the `revision` of the answer; its env value and scale are those sent; after a
   rollback its spec and `resolved_images` equal the target's.
5. **later**: at the end, after one more leader change, the history of all 300 apps read from each of the 3
   controllers equals, entry for entry, what was last read during the seed (nothing was rewritten later).
6. **ran**: 100 seeds, 50 operations each, no operation failed in a way these expectations do not name.
7. **leader**: every leader operation ended with another controller leading.

`restart` of a stopped app is refused (`conflict`, "stopped"): that is expected, counted, and must add nothing.

A `503` that names no leader, and a refused connection, are sent again for up to 30 s and counted.

## Negative control

The truncating build (`truncate-after-target.patch`, built from `be1fcf99`): `rollback` deletes the app's revisions
after its target before it commits. The same check with seeds 1 to 5 (their sequences are those of the product run)
must fail **prefix** in at least one seed.

## Outside the pass criteria: the cap of 100

The record says "No operation removes, renumbers or rewrites a committed revision". `docs/api/v2.md` section 10.3
says "At most the newest 100 revisions per resource are kept (decision)". No seed reaches 100 revisions of one app
(at most 51), so the check above does not touch the difference. It is observed apart, once, and judged by nobody
here: one app at scale 0, 101 deploys that each change it, then one read. Expected from v2.md: 100 entries, the id of
the first deploy not among them. Printed as an `OBSERVE` line; it changes no CHECK and not the exit status.

## Reading of "A rollback adds a revision"

`docs/api/v2.md` section 10.3: "If equal to the current state it is a no-op (`action: "unchanged"`)". A rollback whose
target declares what the app already declares is therefore expected to add nothing; both kinds are counted apart.
