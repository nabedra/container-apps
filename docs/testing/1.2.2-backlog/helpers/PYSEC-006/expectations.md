# PYSEC-006: expectations, written before the first run

Record: "Secret and registry values are never retained". Python SDK 1.2.2, admin API v3, daemon `nca-99c364ed`.

## Reading (the README table, and what it does not cover)

The table maps `registries`, a registry login, to `PrivateImage(ref, credentials=Login(...))`, and SEC-022 maps `secrets.rotate`
to a second `secrets.set` with a new value. The record's sentence about `registries.set(host, username=..., password=...)`,
`registries.list`, `registries.get` and `RegistryInfo` describes a collection that 1.2.2 removed ("1.2.2 removes the registries
collection", `docs/api/v3.md`); the table names no `RegistryInfo` equivalent, so that part is left out and named in the note. In its
place: the password of a login is a `Secret`, set with `secrets.set`, and the two logins of the record are two `PrivateImage`
declarations with `Login(username=..., password=Secret(...))`. What is observed for them is what the record observes for values:
the value goes once in a request body (`secrets.set`), the declaration holds the name, and nothing keeps the value. Nothing else is
read into the record. No number changes.

## What is generated and where it lives

Every value is 40 random characters from letters, digits, `" \ / + & = %`, space, `< > # ? : ; ,` and two non-ASCII characters
(`e acute`, `euro`), checked to hold at least one `"` or `\`, one of `/ + & = %` and one non-ASCII character, so that the four forms
differ from each other. Values live in the memory of the check process only. A report line holds counts, value ids (`V01`...), form
names and places (type and attribute names). A line that would hold a needle is withheld and counted. The forms looked for, as text
and as UTF-8 bytes: plain; base64 (standard and URL-safe alphabet, no padding, the part that depends on the value alone, for the three
alignments inside a longer text); URL-encoded (`quote` with and without `safe`, `quote_plus`, upper and lower case hex); JSON-escaped
(ASCII and UTF-8, with and without `\/`, once and twice).

## The scan (scan.py)

`gc.collect()`, then a walk over `gc.get_referents` from the roots, entering no type, module, code object or built-in function, a
function only through its closure cells and defaults, a frame only through its local variables. Every `str`, `bytes`, `bytearray`
and `memoryview` met is searched. A hit has a bucket: `object`; `sdk-frame`, `stdlib-frame` or `caller-frame` (a local variable of
a frame of the SDK package, of the standard library, of the harness). The caller's frame is reported apart and is never counted as
the SDK's. Roots: the Cluster objects; every object the SDK calls returned (including each `Event`, `Watch`, `Deployment` with its
`Change` list, `Revision`, `SecretInfo`, `App`, `Webhook`); every exception kept (attributes, `args`, `__cause__`, `__context__`,
`__traceback__` with its frames); the module globals and class attributes of the SDK package and every live instance of an SDK class
whether or not the Cluster reaches it. Also: the `repr`, `str`, `to_dict()` and fields of everything returned (so every
`Revision.spec` and `Change.diff`), `str`, `repr`, `args`, attributes and `pickle.dumps` of every exception and of its chain, every
`logging` record (all attributes, formatted message, exception info) at level 0 on the root logger, every warning, every uncaught
thread error, everything written to stdout and stderr by anything but the report, the locals of every frame of every other thread
(classified by file), and every file under the assets of this record before the commit.

## Proof of the scan (Q10), before anything else

Plants, each in plain, JSON, URL, base64 and base64-embedded-at-offset-2 form: an attribute of an object reachable from the Cluster;
an attribute of a returned `SecretInfo`; the read buffer of an idle `_Conn`; a `memoryview` and a `bytes`; a `frozenset` key; a
closure cell; an exception chain (`__cause__`, `__context__`, `args`); a local of a function in a traceback. Also: logging, warning
and stdout; `exception_texts` (str, repr, pickle); a file; a module global, a class attribute and an orphan instance of an SDK
class; a harness thread frame; and the SDK's own frames of a thread inside `secrets.set` against a stalled answer. A second value
that is never planted must hit nowhere, and the clean state must hit nowhere. Expected: every plant found in its bucket, 0 missed,
0 false hits. A failure voids the run (exit 3).

## Sentences

Q1 `inspect.signature(Secret)` has exactly one parameter (`name`); the public attributes of an instance are `name`, `to_dict` and the inherited classmethod `from_dict` (the first draft of this line forgot
`from_dict`; found by the first development run, before any product run), its state is `{name}`, no slots; `Secret(name, value)` and `Secret(name=, value=)` raise `TypeError`.

Q2 `App.env`, `App.files`, `PrivateImage` credentials and `Webhook.secret` serialise as `{"secret": name}` and nothing else (4
references, one key each). A value given where a name or a reference belongs (`Secret(value)`, `Login(password=value)`,
`Webhook(secret=value)`, a literal password read by `from_dict`, a literal secret in `Cluster.resources_from_dict`) raises
`ValidationError`, and the exception holds 0 occurrences (text, repr, args, attributes, pickle, chain, object graph).

Q3 On the wire: a value is in the body of exactly the requests of its own `PUT /v3/secrets/{name}`, once per request, in JSON-escaped
form, never in a target or a header, never in another request. Per call: success 1 request; scripted `invalid` 1; each echoing
`invalid` 1; cut after the request on the first attempt only 2 (same Idempotency-Key, same body); cut on every attempt 5, plus 1
when the first attempt rode a kept-alive connection (the free resend of the retry rules); refused connection 0 at the endpoint.

Q4 `SecretInfo` has the fields `id`, `version`, `updated_at` only; `secrets.set` returns name and version 1 for a new secret and 2 for
the second `set` of the same name (the "rotate"); live: the daemon answers `GET /v3/secrets/{name}` and each item of `GET
/v3/secrets` with the keys `name`, `updated_at`, `version` only.

Q5 After every call that carried a value, success or failure (3 secrets set, 3 rotated, 2 passwords, then 1 scripted `invalid`, 5
`invalid` answers that echo the value in plain, JSON, URL and base64 form and in `path`/request id, a cut after the request on the
first attempt, a cut on every attempt, a refused connection), and after the deploys, the reads and the watch: 0 occurrences of any
value, so far minted, in the `object` bucket of the Cluster, the returned objects and the kept exceptions.

Q6 At the end, after `gc.collect()`: 0 occurrences in each place listed under "The scan": the Cluster; the returned objects; the
kept exceptions (without their frames); the texts (repr, str, to_dict, Revision.spec, Change.diff); the exception texts and chains;
the SDK state; the SDK-code frames of other threads (frames of the standard library and of the in-process endpoint threads are
reported with their counts and are not the SDK's); the logging records, warnings, thread errors and stdout/stderr.

Q7 The local variables of the SDK's and the standard library's frames that the tracebacks of the kept exceptions keep alive hold 0
occurrences. This is the strictest reading of "keeps no reference on any exception"; the record's own scan text names exception
texts, not frames. It is reported as its own sentence.

Q8 (report only) the number of places where the caller's own frame keeps the value it passed in.

Q9 Failure classes: scripted `invalid` raises exactly `ValidationError` (code `invalid`, status 400); each echoing `invalid` the
same, with the same 0 occurrences; a cut on the first attempt returns a `SecretInfo`; a cut on every attempt raises `TransportError`
(a repeatable write, PYFT-011); a refused connection raises `TransportError`.

Q10 the proof above.

Q11 (live only) 0 occurrences of any value in the journals of the 4 daemons (`journalctl -u nca` since the start of the run, bytes) and
in the data and repr of every event the watch read from cursor 0.

Q12 Control: an SDK copy whose `Transport.exchange` stores every non-empty request body in `self._last_body`. Expected: Q10 still
passes; Q1, Q2, Q3, Q4 and Q9 still pass; Q5 fails at every checkpoint that follows a call that carried a value (the hit is in the
bytes `Transport._last_body`, JSON-escaped form, value id of that call); Q6 fails for the Cluster and the returned objects (a
`Deployment` holds the transport), for the last value minted (the last request with a body before the final scan is the refused
call's); exit code not 0. The control runs the same check on the scripted endpoint and, on the same cluster, the live part.

## Commands

    python3 helpers/PYSEC-006/check.py --part proof,static,scripted --out evidence/assets/PYSEC-006        (about 1 minute)
    bash helpers/PYSEC-006/run.sh                                                                          (scripted, and its control)
    bash helpers/PYSEC-006/live.sh                                                                         (cluster, check, control, clean)

## Not covered, fixed in advance

The value in the memory of the OS (swap, core files), in the TLS library's buffers (`ssl` keeps its own, not reachable from
Python), and in the process memory outside Python objects. The scan cannot see a reference held by a C extension that does not
implement `tp_traverse`. The record's `registries.*` calls (removed). A secret set by `nca secret set` (the CLI), the daemon's vault
(it must hold the values) and the machines' files.

## Added after the development runs, before the first full run

The development runs (a scripted run and a live run against a throwaway cluster, output in /tmp, none kept) showed four faults of
the harness, all of them fixed before any run that counts, and nothing was loosened:

1. `Secret`'s public attributes include the inherited classmethod `from_dict`; Q1 lists `name`, `to_dict`, `from_dict`.
2. The first count of secret references counted the webhook's own `secret` field; a reference is a dict whose `secret` is a string.
3. The walk visited an object once, whatever the way it was reached, so a string reached first through a traceback frame was not
   reported again as an attribute of the exception. It now visits an object once per bucket, and the proof has a plant for this case
   (the same string as an exception argument and as a local of a frame of its traceback).
4. The audit lines of the daemon are `audit action="secret.set"` (with quotes).

Added sentences and checks (expected values written now):

- Two more failed calls whose exception is dropped at once (`except ...: pass`), one with the value echoed in plain form and one
  in base64 form. Expected: `ValidationError`, 1 request each, and 0 occurrences at their checkpoint and in every final scan (the
  Cluster, the returned objects, the SDK state with every live instance of an SDK class), because nothing keeps the exception.
- Constructors given a value (Q2) keep their exceptions in their own group, `ctor-exceptions`, apart from the exceptions of calls
  to the cluster, and Q7 is judged for each group.
- The scan of the other threads is made twice: before the refused call (the SDK's connection and the endpoint's threads are
  alive) and at the end.
- Q7 and the SDK-state scan: an SDK object that is alive only because a kept exception's traceback holds its frame is counted under
  Q7 and not under the SDK state.

---

# Second and last attempt: written before the second run

Why: the first attempt failed Q5, Q6 and Q7 on two defects, now fixed and merged as PR 376 (`af45d530`, merged into this branch with
`origin/backlog/1.2.2`, head `e397ce89` before these edits): the base64 echo of a value was not masked, and a kept exception held the
value in the locals of the SDK's frames of its traceback. Daemon binary: `~/nca123/rel/nca-468cc045` (sha256 starts `d64b67a9`; checked
`d64b67a984a6...b307`), built from `468cc045`. SDK under test: `sdk/python/src` of this branch (sha256 of the 26 files by the first
attempt's recipe: `1705fa30a314d4c196c560a0197ec4566d9097182b33a7d61675e93a1ec759c4`). New raw data: `evidence/assets/PYSEC-006/rerun/`.
`scan.py` is unchanged (sha256 `fdb71b55...a6fb`). No expectation, bound or count of Q1 to Q12 is changed.

## What the fix says it does (read from the code of the merged commit, `_common.py` `scrubbed`, `_key.py` `_base64`)

- `scrubbed` wraps `secrets.set`, `certificates.add`, `tokens.create`, `machines.invite`, `Cluster.deploy`, `volumes.failed`,
  `Cluster()`, `Cluster.from_env` and `webhook.verify`. An exception that leaves one of them keeps class, text, attributes, chain and
  traceback lines; the frames below the call, in the traceback of the exception and in those of its `__cause__`/`__context__` chain,
  have their local variables cleared; the wrapper keeps none of the arguments. Frames of the caller, and the exception the caller was
  already handling (and what that one chains to), are not touched.
- `mask` also masks the base64 of a value of 6 bytes of UTF-8 or more (standard and URL-safe, padded or not, alone or inside an
  encoded body starting 0, 1 or 2 bytes into a group). A value of 5 bytes or less echoed in base64 is not masked, on purpose. Every
  value of this check has 40 characters, so that case is not reached by it, and it is not tested here (stated, not hidden).
- Not wrapped: the constructors and `from_dict` calls of Q2 (`Secret(value)`, `Login(password=value)`, `Webhook(secret=value)`,
  `App.from_dict`, `Cluster.resources_from_dict`). They are not among the calls of the record that take a value.

## The rule that tells SDK frames from caller frames (fixed before the run)

A frame is classified by `co_filename` (`os.path.realpath`) in `scan.py` `Classifier.of`, with nothing else:
1. under the directory of the package under test (`nabedra_container_apps`, the clone's or, in a control, the copy's) = `sdk-frame`;
2. under `helpers/PYSEC-006/` or `helpers/shared/` (this check script, the scanner, the scripted endpoint and its threads) or a
   pseudo file name starting with `<` = `caller-frame`;
3. any other file (the standard library) = `stdlib-frame`.
Q7 counts `sdk-frame` and `stdlib-frame` hits only (a standard-library frame in a traceback is below the public call, in the part the
decorator clears). `caller-frame` hits are never counted as the SDK's and never counted against it; they are reported apart (Q8). The
scan reaches a frame only through its local variables (never `f_back`), and a hit found below a frame keeps that frame's bucket.
So a value that the check script itself holds in `put` (its local `v`) is a `caller-frame` hit by construction and is expected.

## Changes of the check script, and why (all of them before the run)

1. `Scenario.put(..., raise_after=)`: re-raises the kept exception after its checkpoint. Reason: needed for case X2 below.
2. Two more echoing `invalid` answers in F2 (7 instead of 5): the base64 URL-safe form without padding, and the base64 of the whole JSON
   request body `{"value": "<value>"}` quoted in the message. Reason: the fix names these forms (URL-safe, unpadded, inside an encoded
   body); the first attempt only had the standard padded form. Same expectations as the other echoes (Q3: 1 request; Q5, Q6: 0
   occurrences).
3. The case chosen for this attempt, `Scenario.except_cases` and `check_except_cases` (new sentence Q13), after F2b and before F3:
   - X1: the caller is handling an exception of its own, a `RuntimeError` raised by a harness helper whose frame has finished and holds
     a local `marker`; inside the `except` block it calls `secrets.set`, answered with an echoing `invalid` (plain). Expected: the call
     raises exactly `ValidationError` (code `invalid`, status 400), `__context__` is the caller's own exception, 0 occurrences of the
     call's value in the exception, its chain and the frames of both (buckets `object`, `sdk-frame`, `stdlib-frame`; `caller-frame`
     apart), and the finished frame of the caller's exception still holds `marker` afterwards (the decorator did not clear the frames
     of the exception the caller was handling).
   - X2: the caller handles the exception of a failed `secrets.set` (plain echo) and inside the `except` block calls `secrets.set`
     again (URL-encoded echo). Expected: the same class, `__context__` is the handled exception, 0 occurrences of the second value in
     the exception and its chain (buckets as above), and the handled exception holds 0 occurrences of any value outside the caller's
     frames.
   Why this case: the fix's own tests (`test_secrets_leaks.py` in #376) only add `Base64MaskTests`, a unit test of `mask`; a call made
   while an exception is being handled is the situation the last commit of the fix (`788c08c4`) is about, and nothing run before
   observed it on a failed `secrets.set` against a server.
   The 5 value-carrying calls this adds (1 more in F2 echoes x2, X1 1, X2 2 = 5) make 24 calls in all (was 19); the checkpoints are 27.
4. `run.sh` and `live.sh`: output under `evidence/assets/PYSEC-006/rerun/`; the live binary is `~/nca123/rel/nca-468cc045`; `run.sh` also runs
   the threads part (`--part proof,threads`) in the same run, as the first attempt did afterwards.

Nothing else is changed. Q7 for constructors, Q1 to Q4, Q9 to Q12 keep their text.

## Predictions for the real SDK, written before the run

- Q10 proof: 63 of 63 trials, 0 false hits (unchanged scan).
- Q1, Q2, Q3 (24 calls, 1 request for each answered call, 2 and 6 or 5 for the cuts, 0 for the refused connection), Q4, Q9, Q11: true as before; the 7 echoing calls raise `ValidationError`, and the text of each carries the mask marker.
- Q5: 0 checkpoints with a hit of 27 (the base64 echo is masked), `own value held: 0 of 24`.
- Q6: 0 in every place, including the exception texts (str, repr, args, attributes, pickle), which were the 5 hits of the first attempt.
- Q7 for the exceptions of calls to the cluster (all `secrets.set`, scrubbed): 0 in the frames of the SDK and the standard library.
- Q7 for the constructors of Q2: not scrubbed by the fix, so the 5 constructor exceptions are expected to keep SDK frames with the value
  in their locals (as in the first attempt: `__init__/name`, `__init__/password`, `__init__/secret`, `from_dict/data`, `_within/build`).
  The sentence is judged as written (0 occurrences); expected FAIL for this group only, and reported as such, with the note that the
  constructors are outside the calls the fix wraps and outside the record's three calls.
- Q13: true for X1 and X2 as written above.
- Q12 control (an SDK copy whose `Transport.exchange` stores every non-empty request body in `self._last_body`; same `mutate.py`, which
  asserts that its anchor occurs once in the merged `_transport.py`): exit not 0; Q10, Q1 to Q4, Q9, Q13 and Q7 for the calls of the
  cluster still pass; Q5 fails at every checkpoint that follows a value-carrying call (24 of 24 own values held, form `json`, place
  `... Transport._last_body`); Q6 fails for the Cluster, the returned objects and the SDK state (the value of the last request with a
  body before the scan, the refused call's). If the mutant also changes anything named above as passing, that is reported.
- Threads part: as in the first attempt (0 SDK-frame occurrences of finished calls in other threads; the value in flight only in the
  frames of its own call; 0 for all after it ended).
- Live part (daemon 468cc045 behind the forwarding proxy, 3 controllers and a worker): the same as the scripted part, plus Q11 (journals
  of the 4 daemons and the events of a watch from cursor 0: 0 occurrences).
