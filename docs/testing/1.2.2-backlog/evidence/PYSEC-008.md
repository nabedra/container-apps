# PYSEC-008: import performs no I/O or side effect

Python SDK 1.2.2, `sdk/python/src` unchanged from `7c03131a` (the check and `.github/workflows/ci.yml` were added in `ceff9c08`, branch `bl/PYSEC-008`). sha256 over relative names and bytes of the package's `*.py`: `59de99b634eebf1dd67a99ab6df48c160ae1c5c2e63156fb8226c0934ee3ac93` (local Linux and Actions Linux); the Windows checkout has CRLF line ends and hashes to `12db883e...`. Python 3.14.4 (WSL Ubuntu), 3.14.10 on the Actions runners. The reading table was not needed. Expectations were taken from the record.

Rerun on Linux: `bash docs/testing/1.2.2-backlog/helpers/PYSEC-008/run.sh` (check, then the control). Other platforms: `gh workflow run ci.yml --ref bl/PYSEC-008 -f suite=sdk-import`. Logs: `assets/PYSEC-008/audit-linux.log`, `control/`, `actions-49590703740/audit-{linux,windows}.log`.
Actions run: https://github.com/nabedra/container-apps/actions/runs/49590703740 (ubuntu-latest and windows-latest succeeded; macos-latest never got a runner, see "Not observed").

## What was run

`check.py` starts a fresh interpreter (`python -c`, empty working directory, `PYTHONDONTWRITEBYTECODE=1`, package `.pyc` precompiled once) with `sys.addaudithook` installed before the import. 26 targets (the package and its 25 submodules) x 5 environments (bare; `NCA_ENDPOINT`+`NCA_API_KEY`+`NCA_EVENT`; `HTTPS_PROXY`; home unreadable; all four) x 2 interpreters (cold: nothing imported first; warm: the standard-library modules the cold run loaded are imported before the hook) = 260 interpreters per platform, plus one probe. Every submodule import runs the package `__init__`, so each target opened the same 26 package files.

## Observations (Linux, local; Actions Linux and Windows gave the same counts)

1. Hook alive: a probe interpreter that opens a file, lists a directory, calls `os.system`, `Popen`, a socket, `getaddrinfo`, a thread, `os.execv`, `sys.setprofile`, `sys.settrace` and `os.remove` produced the events `open`, `os.listdir`, `os.system`, `subprocess.Popen`, `os.posix_spawn`, `os.exec`, `socket.__new__`, `socket.getaddrinfo`, `_thread.start_new_thread`, `_thread.start_joinable_thread`, `sys.setprofile`, `sys.settrace`, `os.remove` (213 events locally, 227 Actions Linux, 214 Windows).
2. Forbidden events: 0 in all 260 interpreters, all 5 environments, cold and warm: no `socket.*`, `subprocess.Popen`, `os.system`, `os.exec*`, `os.posix_spawn`, `_thread.start_*`, `sys.setprofile`, `sys.settrace`, no write, rename, removal or any other event outside the import system's own bookkeeping. Windows: 0 as well.
3. State unchanged (warm interpreters, before and after the import, 130 per platform): `threading.active_count()` 1 and 1, atexit callbacks 1 and 1, `logging.root.handlers` [] and [], `signal.getsignal` of SIGINT and SIGTERM unchanged, and also the warnings filters, ssl default context and `_create_default_https_context`, `sys.getprofile`/`gettrace`, the excepthooks, `os.environ`, the working directory (still empty), `sys.path`: 0 differences.
4. Environments: HOME unreadable on Linux was a directory with mode 000 (`os.listdir` of it raised PermissionError). On Windows there is no equivalent, so the nearest was used: `HOME`, `USERPROFILE` and `HOMEDRIVE`+`HOMEPATH` pointing at a directory that does not exist.
5. Negative control (`control/run.log`): a copy of the package with `threading.Thread(target=Event().wait, daemon=True).start()` appended to `__init__.py` (package tree is a `cp -rL` copy in /tmp; `git diff` of `sdk`, `daemon` and `aws-handler` is empty afterwards). The same `check.py` exited 1 with 520 failures (4 per target and environment): `state changed: threads: 1 -> 2`, `state changed: thread_names: ['MainThread'] -> ['MainThread', 'Thread-1 (wait)']`, and `event _thread.start_joinable_thread (<bound method Thread._bootstrap ...>)` in the cold and the warm interpreter. The real package passes the same rows.

## What the interpreter itself did, reported and not decided

The record allows opening only the package's own `.py` and `.pyc` files. In a cold interpreter the import also causes these events, all made by the import system:

- STDLIB-LOAD: `open` of the files of the standard-library modules the package imports (`asyncio`, `concurrent.futures`, `json`, `logging`, `re`, `urllib.parse`, `ssl`, `socket`, `threading`, `subprocess` and others). Distinct files opened: 96 `.pyc` locally, 132 on Actions Linux and 135 on Windows (the runner's Python has no stdlib `.pyc`, so the `.py` is read). Complete lists are in the logs. Extension modules (`_ssl`, `_socket`, `_json`, ...) raise `import` events and no `open` event. In the warm interpreters, where those modules are loaded first, the number of non-package opens is 0 and the package's own opens are 26 `.pyc` files (the 26 modules).
- IMPORT-LISTDIR: `os.listdir` of 8 directories: the `sys.path` entry holding the package, the package directory, and the directories of the stdlib packages `asyncio`, `concurrent`, `concurrent/futures`, `json`, `re`, `urllib` (the finder's directory cache). In the warm interpreters: 2, the first two. The record lists `os.listdir` among the events that must be 0 and says 0 events other than the package's own files; this is not 0 in either mode.
- COLD-STATE-CHANGE: in a cold interpreter the atexit callback count goes 0 -> 1 on all 26 targets. A bare `import logging`, with no package code, does the same (0 -> 1), and in the warm interpreters the count is 1 before and 1 after. The package imports `logging` (the standard library registers its shutdown handler on import). Thread count, signal handlers, profile and trace were unchanged cold too.

The check's exit code ignores these three categories.

## Verdict

PARTIAL_PASS, with no defect found in the package. Two sentences of the criteria were not met as written: "0 events other than opening the package's own `.py` and `.pyc` files" (a package that imports standard-library modules cannot meet it in a fresh interpreter), and the macOS run (no runner). Everything the package itself controls was observed as the record asks.

## Not observed, and limits

- macOS: the `macos-latest` job waited for a runner for 15 minutes with no step started and was cancelled by Actions, and so did its rerun. A third try with `macos-15` ([run 49597754276](https://github.com/nabedra/container-apps/actions/runs/49597754276)) ended the same way. No macOS log exists. In that run the check step passed again on Linux and Windows; the Windows job is red because its artifact upload step failed.
- "The first network I/O happens inside a `Cluster` method" (from the SPEC, not the PASS line) was not run here; construction and first call are covered by PYEDGE-014.
- `os.exec` was probed with a missing program (the audit event fires before the call), not by replacing the process. `os.fork` was not probed.
- The unreadable home was a mode-000 directory (Linux) or a missing directory (Windows); whether the package ever reads home was not looked at in the source. Environment values were placeholders (`NCA_API_KEY` is not a real key).
- Only the check's own list of event names was watched; events outside the list that the package might add under a name this check does not know would be reported as violations, and none appeared. Python 3.14 only.
