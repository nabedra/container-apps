# Python SDK repair rounds

The initial hosted comparison ran the baseline SDK at `d24d577` with the first protocol suite. The first SDK repair commit was `e0511b9`. The updated wheel/build scripts and additional regressions ran in the same hosted workflow. The [baseline run](https://github.com/nabedra/container-apps/actions/runs/47717959026) and [round-one run](https://github.com/nabedra/container-apps/actions/runs/47718474090) keep the original diagnostics.

| Defect | Round | Change and evidence |
|---|---:|---|
| PYCMP-001 version negotiation | 1 | Check every machine in the version list before returning a connected client. All six scripted version combinations passed in round one, including four clean major-version rejections. |
| PYCMP-002 malformed error envelope | 1 | Classify from the wire error code and preserve unknown HTTP status in the base exception. The 70 known errors, unknown code and non-JSON responses passed in round one. |
| PYCMP-003/PYEDGE-010 malformed revision | 1 | Reject a noninteger revision with TransportError. The regression passed. Individual resource and stream numeric parsers still need their own fault coverage. |
| PYCMP-005/008 unsupported wheel metadata and incomplete sdist readme | 1 | Declare Python 3.11 and package a self-contained readme, then build both artifacts. The hosted build and Python 3.10 rejection passed. |
| PYCOR-004 duplicate concurrent pagination | 1 | Synchronize pagination state separately from transport and decode a page before committing it to cache. Sixteen simultaneous consumers received the same 250 entries against three requests. |
| PYEDGE-008 pagination token cycles | 1 | Detect repeated tokens before accepting the next page. Both scripted cases passed after baseline had silently ended on the cycle. |
| PYFT-003/004/005/011 retries, stale idle sockets and error provenance | 1 | Check idle socket liveness before reusing it, retain keys across endpoint attempts and retain ambiguity above unavailable. Mixed real-wire outcome cases ran green. Broader retry, timeout and live fault matrices remain separate obligations. |
| PYFT-006/008 cut response framing | 1 | Require a declared body length to complete and detect unfinished stream lines. The bounded-body cut witnesses passed for status, apply and instance logs. |
| PYSEC-003 redirects accepted on existing routes | 1 | Treat redirects as HTTP errors and keep configured endpoints as the only targets. Twenty real-wire call combinations passed. |
| PYSEC-004/006 echoed bearer or secret value | 1 | Hide returned token text, redact secrets from structured errors and replace exception args with the sanitized message. The token string and echoed bearer regression passed. |
| PYSEC-007 plaintext registry credentials | 1 | Enforce the Secret form and serialize the blueprint before opening its output file. All 20 invalid-input entry-point cases passed. |
| SDK installed harness deleted its own virtualenv | 1 | All nine installer legs stopped before product checks. Capture the official virtualenv launcher via the post-setup hook. This is a test harness correction at `0bb9cc0`, pending [corrected matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). |
| PYCOR-007 StorageDriver is not a dataclass | 1 | Preserve the constructor, equality and repr while identifying it as a dataclass. Wire suite includes deepcopy and pickle evidence. |
| PYCOR-014 snapshot deletion | 1 | Reject snapshot attribute deletions consistently with assignment. Deep immutability and full status corpus remain separate. |
| PYCOR-018/016 implicit refresh of a versioned resource before update | 1 | Use the version already carried by a loaded handle in its conditional PUT, update the local spec on success and preserve stale conflict. The wire test checks replica-only scale and the original-version one-request update. |
| PYCOR-019 dropped empty log lines | 1 | Preserve empty lines while stripping a single line ending. Wire fixture covers 10,000 mixed lines, including invalid UTF-8 and 16 KiB lines. |
| PYCOR-002/PYFT-007 wrong timeout class | 1 | Raise the exact base error on wait expiry and stop retries on non-transient connect errors. A shortened unavailable-listener witness records the deadline. The live/paused timing grid remains. |
| PYEDGE-002 malformed profile classes and repeated reads | 1 | Validate the entire selected profile before connect, include name/path in errors, and reuse one read for endpoints and credentials. Both public loaders are checked in the damage corpus. |
| PYEDGE-003/PYSEC-005 predictable profile temp file and default parent write bits | 1 | Use exclusive randomly named temporary files, private POSIX modes and atomic replace after serialization. The damage corpus checks preserved bytes. Windows ACL and the POSIX watcher are outstanding. |

Each row counts repair attempts for an individual defect. Test harness correction and additional test execution do not reset product repair counters.
