# PYBOX-001 · every sentence observed

On 2026-12-30 every Python example of sections 1 to 6 ran on product
commit `079262794`, which was built once for each of two runs. The first ran
the whole record and missed one line of section 4, because the fixture's app
did not declare its port. The second repeated section 4 with the port declared.
Another team's key got HTTP 404 on all three attempts.

[Whole record](assets/PYBOX-001/attempt-2.txt) ·
[Section 4 again](assets/PYBOX-001/attempt-3.txt) ·
[Earlier build](assets/PYBOX-001/attempt-1.txt) ·
[EC2 machines](assets/PYBOX-001/ec2.txt) ·
[Helper and commands](../../helpers/PYBOX-001/README.md)

## The three points that were open

**Both deployments work.** `MachineScale(min=1, max=20)` with the two
published EC2 types created `job` and `machine_scale`. Adding the domain and
the bucket changed `sandboxes` and nothing else. The build now holds the
digest of a helper image made from this commit's `aws-handler/`, and the
helper job resolved to exactly that image. The old 400 came from the test
build, which had no such image.

**The private and the public URL work.** Both went through the product's own
ingress with the wildcard of the domain. The private link answered 303 with
one cookie, then 200 with the page. Without the link the answer was 404.
After `public=True` everybody got 200 with the page.

**The allowed list works once the example names the host it calls.** The plan
listed `github.com`, `*.npmjs.org` and `10.0.5.20:5432` as "only these" and
expected `https://api.github.com/user` to answer. The exact-name rule is right
and stays. `api.github.com` is now in the example, as it already was in
`docs/api/v3.md` and the TypeScript README.

| Section 4, seen from the sandbox | Result |
| --- | --- |
| `echo $GITHUB_TOKEN` | a stand-in, never the value |
| The published curl to `api.github.com` | authenticated; without the token the same address says 403 |
| `github.com`, `registry.npmjs.org`, `10.0.5.20:5432` | each answered |
| The app `db` at `db.internal` | 9 of 9 answers, six of them on one connection over 5 s |
| `gist.github.com` and port 5433 of the listed address | no byte, though both answer the machine itself |
| `internet=False` and no grant: `github.com`, `10.0.5.20:5432`, `db.internal` | no byte |

The kernel sent six redirects while the sandbox spoke to `db`. Before
`0e7398e45` one such redirect cut the connection.

## The rest of the record

- Default sandboxes matched v3 for ID, name, machine 1, running, labels,
  2 CPUs, 4 GiB, 20 GiB and all timestamps. The generated one ended with its
  context. `fix-123` had `team=ml` and no removal timer.
- Timers read back as one hour and 30 days. An explicit image started with
  both timers off. A second sandbox reused the first setup.
- The failing test exited 1 with both streams in order. The build streamed and
  exited 0. The background command took input and stopped with 137. A new
  client recovered all three histories. Shell and Python kept their state, and
  Python drew a 22,920-byte PNG.
- Write, read, edit, upload, list, download and `forward` matched. Without a
  domain, `url` answered 400 and named `forward`. Playwright 1.66.1 opened the
  page. The screen took one click, text, one Enter and three wheel steps.
- Five forks ran at once. Each had the live page, the open tab and the uploaded
  file, and wrote its own marker. The guest agent used its restricted secret.
- Save, filtered list, create from the snapshot, snapshot removal, resize to
  3 CPUs, 5 GiB and 21 GiB, sleep and both removals worked. No guest remained.

## What this does not show

- **No EC2 machine was added.** `min=1` counts workers, not controllers, so
  one controller alone asks for one machine at once. The app runtime is a
  double that starts no container, and the network had no route to AWS. The
  request was seen, the helper never ran, and no machine with the helper's tag
  exists. VBOX-025 replays such a request through the helper, also without AWS.
- **The bucket was accepted, not used.** VBOX-008 and VBOX-025 use one, against
  test stores.
- **The timers were read back, not waited for.**
- `db` was a listener at the address the scheduler assigned, on the bridge.
- The build differs from a release in three ways: the helper image sits in a
  registry on the test machine, the controller is a driver around the same
  library, and a temporary key signs the runtime.

After this build, `7084118b4` added a trial start before a machine says it is
ready, and longer error texts. By reading, it changes no result above. It was
not rerun.

## Attempts

| Attempt | Product | Result |
| --- | --- | --- |
| 1 | `0aee66fcc` | Everything passed, but the check only saw the grant to `db` accepted. Nothing listened there, so this was no PASS. |
| 2 | `079262794` | Everything passed except `db`. The app declared no port, so 8080 was open and the listener was on 5432. The product [opens only the declared port](../../../../../../../daemon/src/net/mod.rs#L823) and refused rightly. |
| 3 | `079262794` | Section 4 alone, with `port=5432`. Passed. |

Two dry runs of the fixture and two starts stopped before their build reached
no observation. Attempts 1 and 2 ran on an m8i.4xlarge, attempt 3 on an
m8i.2xlarge, with Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259 and Docker
29.1.3. All of it cost $0.83. Every machine ended, with no disk or object left.

An [earlier run](assets/PYBOX-001/first-run.txt) on 2026-12-29 was a
PARTIAL_PASS. The commit it names, `e852f1af8`, is no longer in the
repository, so nothing above relies on it.
