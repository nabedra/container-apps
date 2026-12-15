#!/usr/bin/env python3
"""PYSEC-008: importing the package performs no I/O or side effect (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--label NAME]     SDK under test: $NCA_SDK_SRC, default sdk/python/src

Portable (Linux, macOS, Windows), standard library only. Every measurement is made by a fresh
interpreter (``python -c CHILD``) started with an empty working directory, with ``sys.addaudithook``
installed before the import and with PYTHONDONTWRITEBYTECODE=1 (the package's .pyc files are
compiled by one earlier ``compileall`` run, so reading them is what an import does).

Expectations come from the record (PYSEC-008), not from the SDK source:
  1. ``import nabedra_container_apps`` and the import of each submodule (one fresh interpreter per
     target, 1 package + every ``.py`` module under the package) record, from the line before the
     import to the line after it: no ``socket.*``, ``os.listdir``, ``subprocess.Popen``,
     ``os.system``, ``os.exec*``, ``_thread.start_new_thread`` or ``sys.setprofile`` event (and no
     event of the same kind: ``os.scandir``, ``os.posix_spawn``, ``os.spawn``, ``os.fork``,
     ``sys.settrace``, ``sys.monitoring.*``, thread start under its 3.13+ name, any write, rename,
     removal, chmod ...), and no ``open`` other than the package's own ``.py`` and ``.pyc`` files.
  2. Five environments: bare; NCA_ENDPOINT + NCA_API_KEY + NCA_EVENT set; HTTPS_PROXY set; a home
     directory that cannot be read; all of them together. "HOME unreadable": on POSIX HOME points to a
     directory with mode 000 (when the process can still list it, for example as root, a path that
     does not exist is used instead and that is reported); on Windows there is no equivalent, so HOME,
     USERPROFILE, HOMEDRIVE and HOMEPATH point to a directory that does not exist.
  3. Unchanged by the import: threading.active_count(), the atexit callback count,
     logging.root.handlers, signal.getsignal of SIGINT and SIGTERM, plus (beyond the record) the
     warnings filters, the ssl defaults, sys.getprofile/gettrace, the excepthooks, os.environ, the
     working directory (still empty), sys.path.
  4. The hook is alive: one extra interpreter triggers every watched event on purpose.

Two kinds of child per target:
  cold  nothing imported beforehand: it shows everything the interpreter does for the import, among
        it the opens of the standard-library modules the package imports (category STDLIB-LOAD) and the
        os.listdir calls the import system makes on directories of sys.path (category IMPORT-LISTDIR).
        Those two are listed exactly and reported, not judged here.
  warm  the standard-library modules the cold run loaded (and the modules this check needs to
        snapshot state) are imported before the hook is installed; then the hook, the state snapshot,
        the import, the snapshot again. What remains is what the package itself causes.
Cold state changes (COLD-STATE-CHANGE) are printed and not judged either.
Exit 0 when every VIOLATION count is 0 and every state is unchanged (STDLIB-LOAD and IMPORT-LISTDIR
do not decide the exit code; they are printed).
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SRC = HERE.parents[4] / "sdk" / "python" / "src"
PKG = "nabedra_container_apps"

# The child: argv = src, target, mode ("cold" | "warm" | "probe"), comma list of modules to preload.
CHILD = r'''
import sys
EV = []
ON = [False]
def _hook(name, args):
    if ON[0]:
        EV.append((name, args))
src, target, mode, preload = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
if mode == "warm":
    for name in [n for n in preload.split(",") if n]:
        __import__(name)
    import atexit, logging, signal, ssl, threading, warnings, socket, os
    def snap():
        return {
            "threads": threading.active_count(),
            "thread_names": sorted(t.name for t in threading.enumerate()),
            "atexit": atexit._ncallbacks(),
            "log_handlers": [repr(h) for h in logging.root.handlers],
            "log_level": logging.root.level,
            "sigint": repr(signal.getsignal(signal.SIGINT)),
            "sigterm": repr(signal.getsignal(signal.SIGTERM)),
            "warn_filters": [repr(f) for f in warnings.filters],
            "ssl_https_ctx": repr(ssl._create_default_https_context),
            "ssl_default_ctx": [repr(ssl.create_default_context().verify_mode), repr(ssl.create_default_context().check_hostname), repr(ssl.create_default_context().minimum_version)],
            "ssl_verify_paths": repr(ssl.get_default_verify_paths()),
            "getprofile": repr(sys.getprofile()),
            "gettrace": repr(sys.gettrace()),
            "excepthook": repr(sys.excepthook),
            "unraisablehook": repr(sys.unraisablehook),
            "thread_excepthook": repr(threading.excepthook),
            "default_timeout": repr(socket.getdefaulttimeout()),
            "environ": sorted(os.environ.items()),
            "cwd": os.getcwd(),
            "cwd_entries": sorted(os.listdir(".")),
            "sys_path": list(sys.path),
        }
def snapc():
    import atexit, _thread, _signal
    return {"threads": _thread._count(), "atexit": atexit._ncallbacks(), "sigint": repr(_signal.getsignal(_signal.SIGINT)),
            "sigterm": repr(_signal.getsignal(_signal.SIGTERM)), "getprofile": repr(sys.getprofile()), "gettrace": repr(sys.gettrace())}
sys.addaudithook(_hook)
sys.path.insert(0, src)
if mode == "cold":
    cold_before = snapc()
before_mods = list(sys.modules)
if mode == "warm":
    before = snap()
if mode == "probe":
    ON[0] = True
    import os, socket, subprocess, threading, _thread, tempfile
    d = tempfile.mkdtemp()
    try:
        open(os.path.join(d, "f"), "w").close()
        os.listdir(d)
        os.system("exit 0")
        subprocess.Popen([sys.executable, "-c", "pass"]).wait()
        socket.socket().close()
        try:
            socket.getaddrinfo("localhost", 80)
        except OSError:
            pass
        t = threading.Thread(target=lambda: None)
        t.start(); t.join()
        _thread.start_new_thread(lambda: None, ())
        sys.setprofile(None)
        sys.settrace(None)
        try:
            os.execv(os.path.join(d, "no-such-program"), ["x"])
        except OSError:
            pass
        os.remove(os.path.join(d, "f"))
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    ON[0] = False
else:
    ON[0] = True
    __import__(target)
    ON[0] = False
import json, os
new = [m for m in sys.modules if m not in before_mods]
origins = []
pkg_dirs = []
for m in new:
    mod = sys.modules[m]
    spec = getattr(mod, "__spec__", None)
    pkg_dirs += [p for p in list(getattr(mod, "__path__", None) or []) if isinstance(p, str)]
    for v in (getattr(mod, "__file__", None), getattr(mod, "__cached__", None), getattr(spec, "origin", None), getattr(spec, "cached", None)):
        if isinstance(v, str):
            origins.append(v)
out = {"events": [(n, repr(a)[:300], a[0] if a and isinstance(a[0], str) else None) for n, a in EV], "new_modules": new, "origins": origins, "pkg_dirs": pkg_dirs, "sys_path": list(sys.path)}
if mode == "warm":
    out["before"], out["after"] = before, snap()
if mode == "cold":
    out["before"], out["after"] = cold_before, snapc()
    lg = sys.modules.get("logging")
    out["after"]["log_handlers"] = [repr(h) for h in lg.root.handlers] if lg else None
print("RESULT " + json.dumps(out))
'''

# What is a violation. The first group is the record's list; the second is the same kind of effect.
FORBIDDEN_PREFIX = ("socket.", "subprocess.", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.system",
                    "_thread.start", "sys.setprofile", "sys.settrace", "sys.monitoring", "os.scandir",
                    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.truncate",
                    "os.putenv", "os.unsetenv", "os.chdir", "os.symlink", "os.link", "os.utime", "os.kill",
                    "shutil.", "winreg.", "ctypes.", "pty.", "fcntl.", "mmap.", "msvcrt.", "tempfile.",
                    "urllib.", "http.client.", "ftplib.", "smtplib.", "telnetlib.", "webbrowser.", "pickle.", "glob.",
                    "sqlite3.", "syslog.", "resource.", "sys.addaudithook", "sys.excepthook", "sys.unraisablehook")
# Events the import system raises for any import and that are not I/O or a side effect of the package.
BENIGN = {"import", "exec", "compile", "marshal.loads", "code.__new__", "object.__getattr__", "sys._getframe",
          "sys._getframemodulename", "builtins.id", "function.__new__", "cpython._PySys_ClearAuditHooks",
          "cpython.PyConfig_Set", "cpython.run_command", "cpython.run_file", "cpython.run_interactivehook",
          "cpython.run_module", "cpython.run_startup", "cpython.run_stdin"}
BENIGN_PREFIX = ("object.__setattr__", "object.__delattr__", "marshal.", "builtins.", "type.__setattr__")


def norm(p):
    return os.path.normcase(os.path.realpath(p))


def run_child(src, target, mode, preload, env, cwd):
    proc = subprocess.run([sys.executable, "-c", CHILD, str(src), target, mode, ",".join(preload)],
                          env=env, cwd=cwd, capture_output=True, text=True, timeout=120)
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[7:]), proc
    return None, proc


def classify(res, src, pkgdir):
    """Sort the events of one child into the categories; return (dict of lists, name counts)."""
    cats = {"PACKAGE-OWN": [], "STDLIB-LOAD": [], "IMPORT-LISTDIR": [], "VIOLATION": [], "BENIGN": {}}
    origins = {norm(o) for o in res["origins"]}
    syspath = [norm(p) for p in res["sys_path"] if p] + [norm(p) for p in res["pkg_dirs"]]
    pkg = norm(pkgdir)
    for name, args, path in res["events"]:
        if name == "open":
            if path is None:
                cats["VIOLATION"].append((name, args))
                continue
            np = norm(path)
            if np.startswith(pkg + os.sep) and np.endswith((".py", ".pyc")):
                cats["PACKAGE-OWN"].append(np)
            elif np in origins and np.endswith((".py", ".pyc", ".so", ".pyd", ".dll", ".dylib")):
                cats["STDLIB-LOAD"].append(np)
            else:
                cats["VIOLATION"].append((name, args))
        elif name == "os.listdir":
            if not path:
                cats["VIOLATION"].append((name, args))
                continue
            np = norm(path)
            if np in syspath or np == pkg:
                cats["IMPORT-LISTDIR"].append(np)
            else:
                cats["VIOLATION"].append((name, args))
        elif name in BENIGN or name.startswith(BENIGN_PREFIX) and not name.startswith(FORBIDDEN_PREFIX):
            cats["BENIGN"][name] = cats["BENIGN"].get(name, 0) + 1
        else:
            cats["VIOLATION"].append((name, args))        # the record's list, same-kind effects, and anything unknown
    return cats


def home_for_env(tmp, notes):
    if os.name == "nt":
        gone = str(Path(tmp) / "no-such-home")
        notes.append("Windows: no unreadable-HOME equivalent; HOME, USERPROFILE, HOMEDRIVE+HOMEPATH point to a directory that does not exist")
        return {"HOME": gone, "USERPROFILE": gone, "HOMEDRIVE": str(Path(tmp).drive or "C:"), "HOMEPATH": "\\no-such-home"}
    closed = Path(tmp) / "closed-home"
    closed.mkdir()
    closed.chmod(0)
    try:
        os.listdir(closed)
        readable = True
    except OSError:
        readable = False
    if readable:
        closed.chmod(stat.S_IRWXU)
        gone = str(Path(tmp) / "no-such-home")
        notes.append("POSIX: mode 000 did not stop this process (running as root?); HOME points to a directory that does not exist")
        return {"HOME": gone}
    notes.append("POSIX: HOME is a directory with mode 000 (os.listdir of it raises PermissionError)")
    return {"HOME": str(closed)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(HERE.parents[1] / "evidence" / "assets" / "PYSEC-008"))
    ap.add_argument("--label", default=None, help="platform name in the log file names")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    label = args.label or {"linux": "linux", "darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    src = Path(os.environ.get("NCA_SDK_SRC") or DEFAULT_SRC).resolve()
    pkgdir = src / PKG
    log = (out / f"audit-{label}.log").open("w", encoding="utf-8")

    def say(line=""):
        print(line)
        log.write(line + "\n")

    h = hashlib.sha256()
    for p in sorted(pkgdir.rglob("*.py")):
        h.update(str(p.relative_to(src)).encode() + b"\0" + p.read_bytes() + b"\0")
    say(f"check PYSEC-008  platform {label} ({platform.platform()})  python {platform.python_version()}  {sys.executable}")
    say(f"package {pkgdir}  tree sha256 {h.hexdigest()}")

    # one compileall run so that the children read .pyc files and write none
    subprocess.run([sys.executable, "-m", "compileall", "-q", str(pkgdir)], check=True)

    targets = [PKG] + sorted(
        PKG + "." + ".".join(p.relative_to(pkgdir).with_suffix("").parts)
        for p in pkgdir.rglob("*.py") if p.name != "__init__.py")
    say(f"targets: {len(targets)} (the package and {len(targets) - 1} submodules)")

    work = tempfile.mkdtemp(prefix="nca-bl-pysec008-")
    notes = []
    base = {k: v for k, v in os.environ.items()
            if not k.startswith("NCA_") and k.upper() not in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "NCA_SDK_SRC")}
    base["PYTHONDONTWRITEBYTECODE"] = "1"
    base.pop("PYTHONPATH", None)
    base.pop("PYTHONSTARTUP", None)
    nca_env = {"NCA_ENDPOINT": "https://cluster.example.invalid:7400", "NCA_API_KEY": "nca_v1_placeholder-not-a-key",
               "NCA_EVENT": '{"type":"capacity.needed"}'}
    proxy_env = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}
    home_env = home_for_env(work, notes)
    envs = [("bare", {}), ("NCA_*", nca_env), ("HTTPS_PROXY", proxy_env), ("HOME unreadable", home_env),
            ("all", {**nca_env, **proxy_env, **home_env})]
    for n in notes:
        say(n)
    cwd = Path(work) / "cwd"
    cwd.mkdir()

    failures = []

    def fail(why):
        failures.append(why)
        say(f"FAIL {why}")

    # ---- the hook is alive -------------------------------------------------------------------------
    res, proc = run_child(src, "-", "probe", [], base, cwd)
    if res is None:
        fail(f"probe child did not report: {proc.stderr[-300:]}")
    else:
        seen = sorted({e[0] for e in res["events"]})
        want = ["open", "os.listdir", "os.system", "subprocess.Popen", "socket.getaddrinfo", "sys.setprofile",
                "sys.settrace", "os.remove"]
        missing = [w for w in want if w not in seen]
        thread = [n for n in seen if n.startswith("_thread.start")]
        exec_ev = [n for n in seen if n.startswith("os.exec") or n.startswith("os.posix_spawn")]
        sock = [n for n in seen if n.startswith("socket.")]
        say(f"hook alive: probe interpreter triggered open, os.listdir, os.system, Popen, a socket, a thread, os.exec*, "
            f"setprofile, settrace, remove on purpose: {len(res['events'])} events, names {seen}")
        say(f"  thread start event name(s): {thread};  exec event name(s): {exec_ev};  socket events: {sock}")
        if missing or not thread or not exec_ev or not sock:
            fail(f"hook alive: missing events {missing} thread {thread} exec {exec_ev} socket {sock}")

    # ---- the matrix --------------------------------------------------------------------------------
    stdlib_union = {}
    cold_state_union = {}
    listdir_union = {}
    own_union = set()
    benign_total = {}
    totals = {"children": 0, "violations": 0, "state_changes": 0, "stdlib": 0, "listdir": 0, "own": 0,
              "warm_stdlib": 0, "warm_listdir": 0, "warm_own": 0}
    for env_name, extra in envs:
        env = dict(base)
        env.update(extra)
        say(f"== environment: {env_name}  ({', '.join(sorted(extra)) or 'nothing added'})")
        env_viol = env_state = 0
        for target in targets:
            cold, proc = run_child(src, target, "cold", [], env, cwd)
            totals["children"] += 1
            if cold is None:
                fail(f"[{env_name}] {target} cold: no result: rc={proc.returncode} {proc.stderr[-300:]}")
                continue
            if proc.returncode != 0:
                fail(f"[{env_name}] {target} cold: exit code {proc.returncode}")
            c = classify(cold, src, pkgdir)
            cold_diff = {k: (cold["before"][k], cold["after"][k]) for k in cold["before"]
                         if cold["before"][k] != cold["after"][k]}
            if cold["after"]["log_handlers"]:
                cold_diff["log_handlers"] = ([], cold["after"]["log_handlers"])
            for k, v in cold_diff.items():
                cold_state_union.setdefault(f"{k}: {v[0]!r} -> {v[1]!r}", set()).add(target)
            preload = [m for m in cold["new_modules"] if not m.startswith(PKG)]
            warm, proc = run_child(src, target, "warm", preload, env, cwd)
            totals["children"] += 1
            if warm is None:
                fail(f"[{env_name}] {target} warm: no result: rc={proc.returncode} {proc.stderr[-300:]}")
                continue
            w = classify(warm, src, pkgdir)
            state_diff = [k for k in warm["before"] if warm["before"][k] != warm["after"][k]]
            for k in state_diff:
                fail(f"[{env_name}] {target}: state changed: {k}: {warm['before'][k]!r} -> {warm['after'][k]!r}")
            viol = c["VIOLATION"] + w["VIOLATION"]
            for v in viol:
                fail(f"[{env_name}] {target}: event {v[0]} {v[1][:200]}")
            env_viol += len(viol)
            env_state += len(state_diff)
            totals["violations"] += len(viol)
            totals["state_changes"] += len(state_diff)
            totals["stdlib"] += len(c["STDLIB-LOAD"])
            totals["listdir"] += len(c["IMPORT-LISTDIR"])
            totals["own"] += len(c["PACKAGE-OWN"])
            totals["warm_stdlib"] += len(w["STDLIB-LOAD"])
            totals["warm_listdir"] += len(w["IMPORT-LISTDIR"])
            totals["warm_own"] += len(w["PACKAGE-OWN"])
            for p in c["STDLIB-LOAD"]:
                stdlib_union.setdefault(p, set()).add(target)
            for p in c["IMPORT-LISTDIR"] + w["IMPORT-LISTDIR"]:
                listdir_union.setdefault(p, set()).add(target)
            own_union.update(c["PACKAGE-OWN"])
            for k, n in c["BENIGN"].items():
                benign_total[k] = benign_total.get(k, 0) + n
            say(f"{target:44s} cold: own {len(c['PACKAGE-OWN']):2d} stdlib-load {len(c['STDLIB-LOAD']):3d} "
                f"import-listdir {len(c['IMPORT-LISTDIR']):2d} violations {len(c['VIOLATION'])} | "
                f"warm: own {len(w['PACKAGE-OWN']):2d} stdlib-load {len(w['STDLIB-LOAD'])} "
                f"import-listdir {len(w['IMPORT-LISTDIR'])} violations {len(w['VIOLATION'])} state-diff {len(state_diff)} "
                f"| warm threads {warm['after']['threads']} atexit {warm['after']['atexit']} "
                f"| cold state change {sorted(cold_diff)}")
        say(f"== {env_name}: violations {env_viol}, state changes {env_state}")

    # ---- what the interpreter did, listed exactly -----------------------------------------------------
    say("")
    say(f"STDLIB-LOAD (cold interpreters; an open of a file that is the origin of a module the import loaded, outside the package): "
        f"{len(stdlib_union)} distinct files, union over all targets and environments")
    base_dir = os.path.dirname(os.__file__)
    for p in sorted(stdlib_union):
        rel = os.path.relpath(p, norm(base_dir)) if p.startswith(norm(base_dir)) else p
        say(f"  {rel}  (first in {sorted(stdlib_union[p])[0]}, {len(stdlib_union[p])} targets)")
    say(f"IMPORT-LISTDIR (os.listdir of a sys.path entry or of the directory of a package the import loaded, made by the import system): "
        f"{len(listdir_union)} distinct directories")
    for p in sorted(listdir_union):
        say(f"  {p}")
    say(f"PACKAGE-OWN (open of the package's own .py/.pyc): {len(own_union)} distinct files")
    for p in sorted(own_union):
        say(f"  {os.path.relpath(p, norm(pkgdir))}")
    say("COLD-STATE-CHANGE (state of a cold interpreter, read through builtin modules only, before and after the import; "
        "not judged here): " + (str(len(cold_state_union)) + " distinct change(s)" if cold_state_union else "none"))
    for k in sorted(cold_state_union):
        say(f"  {k}  ({len(cold_state_union[k])} targets)")
    ctl, _ = run_child(src, "logging", "cold", [], base, cwd)
    if ctl:
        say("  attribution: a bare `import logging` (standard library only, no package code) changes: " +
            (str({k: (ctl['before'][k], ctl['after'][k]) for k in ctl['before'] if ctl['before'][k] != ctl['after'][k]}) or "nothing"))
    say(f"events that are neither (counted, not judged: import-system bookkeeping): {dict(sorted(benign_total.items()))}")
    say(f"totals: {totals}")
    say("negative-control mode: " + ("this tree is under test" if not os.environ.get("NCA_SDK_SRC") else f"NCA_SDK_SRC={os.environ['NCA_SDK_SRC']}"))
    say(f"{'FAIL' if failures else 'PASS'}: {len(failures)} failures")
    log.close()
    shutil.rmtree(work, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
