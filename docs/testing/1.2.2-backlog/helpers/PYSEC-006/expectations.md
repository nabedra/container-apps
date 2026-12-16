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
