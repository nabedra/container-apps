"""The package as a whole: import side effects, environment, public surface, metadata, standard library only.

Records covered: PYSEC-008 (import does nothing), PYCOR-023 (public surface), PYCMP-004 (standard library
only), PYCMP-008 (every module compiles on this interpreter), plus the metadata the plan fixes (version,
no dependencies, ``py.typed``).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import ast
import json
import os
import py_compile
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import nabedra_container_apps as nca

PACKAGE_DIR = Path(nca.__file__).resolve().parent
SRC = PACKAGE_DIR.parent
PROJECT = SRC.parent

PROBE = r"""
import atexit, json, logging, os, signal, socket, sys, threading, warnings
SRC = sys.argv[1]
events = []
def hook(name, args):
    if name.startswith(("socket.", "subprocess.", "os.exec", "os.fork", "os.posix_spawn", "os.system", "ctypes.",
                        "urllib.", "http.client.", "ssl.", "winreg.", "webbrowser.", "pty.", "os.putenv", "os.unsetenv",
                        "os.chdir", "os.remove", "os.mkdir", "os.rename", "os.rmdir", "shutil.", "tempfile.")):
        events.append(name)
    elif name == "open":
        path = str(args[0]) if args and not isinstance(args[0], int) else ""
        if path and not path.startswith((SRC, sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix)):
            mode = args[1] if len(args) > 1 else None
            events.append(f"open:{path}:{mode}")
sys.addaudithook(hook)
before = {
    "threads": threading.active_count(),
    "atexit": atexit._ncallbacks(),
    "handlers": len(logging.getLogger().handlers),
    "level": logging.getLogger().level,
    "sigint": signal.getsignal(signal.SIGINT),
    "sigterm": signal.getsignal(signal.SIGTERM),
    "excepthook": sys.excepthook,
    "timeout": socket.getdefaulttimeout(),
    "warnings": list(warnings.filters),
    "env": dict(os.environ),
    "cwd": os.getcwd(),
    "recursion": sys.getrecursionlimit(),
}
sys.path.insert(0, SRC)
import nabedra_container_apps
after = {
    "threads": threading.active_count(),
    "atexit": atexit._ncallbacks(),
    "handlers": len(logging.getLogger().handlers),
    "level": logging.getLogger().level,
    "sigint": signal.getsignal(signal.SIGINT),
    "sigterm": signal.getsignal(signal.SIGTERM),
    "excepthook": sys.excepthook,
    "timeout": socket.getdefaulttimeout(),
    "warnings": list(warnings.filters),
    "env": dict(os.environ),
    "cwd": os.getcwd(),
    "recursion": sys.getrecursionlimit(),
}
stdlib = sys.stdlib_module_names
foreign = sorted({m.split(".")[0] for m in sys.modules} - set(stdlib) - {"nabedra_container_apps", "__main__", "_virtualenv", "_distutils_hack", "sitecustomize", "apport_python_hook"})  # interpreter and distribution site hooks, not the package
changed = sorted(k for k in before if before[k] != after[k])
print(json.dumps({"events": events, "changed": changed, "foreign": foreign}))
"""


def probe(extra_env: dict[str, str] | None = None, *, cwd: str | None = None, drop: tuple[str, ...] = ()) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NCA_", "PYTHON")) and k not in drop}
    env.update(extra_env or {})
    done = subprocess.run([sys.executable, "-I", "-c", PROBE, str(SRC)], capture_output=True, text=True, env=env,
                          cwd=cwd, timeout=60)
    if done.returncode != 0:
        raise AssertionError(f"the probe failed ({done.returncode}): {done.stderr[-2000:]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


class ImportTests(unittest.TestCase):
    def test_pysec_008_importing_does_no_io_and_changes_nothing_in_the_process(self) -> None:
        result = probe()
        self.assertEqual(result["events"], [], "no socket, process, file or environment operation at import")
        self.assertEqual(result["changed"], [], "no thread, atexit hook, log handler, signal handler, hook or setting changed")

    def test_pysec_008_the_environment_is_not_read_into_behaviour_at_import(self) -> None:
        secret = "nca_v1.AAAA.SECRETSECRETSECRETSECRETSECRET"
        cases = {
            "nca variables": {"NCA_API_KEY": secret, "NCA_ENDPOINT": "https://127.0.0.1:1", "NCA_EVENT": "{}", "NCA_ANYTHING": "1"},
            "proxies": {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "socks5://127.0.0.1:9",
                        "https_proxy": "http://127.0.0.1:9", "NO_PROXY": ""},
            "tls variables": {"SSL_CERT_FILE": "/nonexistent/ca.pem", "SSL_CERT_DIR": "/nonexistent", "REQUESTS_CA_BUNDLE": "/nonexistent"},
            "home unreadable": {"HOME": "/nonexistent/home", "XDG_CONFIG_HOME": "/nonexistent", "USERPROFILE": "/nonexistent"},
        }
        for label, env in cases.items():
            with self.subTest(label):
                result = probe(env)
                self.assertEqual(result["events"], [])
                self.assertEqual(result["changed"], [])

    def test_pysec_008_no_home_at_all_and_an_unreadable_current_directory(self) -> None:
        self.assertEqual(probe(drop=("HOME", "USERPROFILE", "USER", "LOGNAME"))["events"], [])
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(probe(cwd=empty)["events"], [])

    def test_pysec_008_negative_control_the_probe_sees_what_it_looks_for(self) -> None:
        """The same probe, on code that does open a socket at import, must report it."""
        code = PROBE.replace("import nabedra_container_apps\n", "import socket as _s; _s.socket().close()\n", 1)
        done = subprocess.run([sys.executable, "-I", "-c", code, str(SRC)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(any(e.startswith("socket.") for e in json.loads(done.stdout.splitlines()[-1])["events"]))

    def test_pycmp_004_only_the_standard_library_is_loaded(self) -> None:
        self.assertEqual(probe()["foreign"], [])

    def test_pycmp_004_every_import_in_the_source_is_standard_library_or_the_package(self) -> None:
        names = sys.stdlib_module_names
        found: dict[str, set[str]] = {}
        for path in PACKAGE_DIR.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):  # includes imports inside functions and try blocks
                if isinstance(node, ast.Import):
                    modules = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [] if node.level else [(node.module or "").split(".")[0]]
                else:
                    continue
                for module in modules:
                    if module and module not in names and module != "nabedra_container_apps":
                        found.setdefault(path.name, set()).add(module)
        self.assertEqual(found, {})

    def test_pycmp_004_the_negative_control_would_find_a_third_party_import(self) -> None:
        tree = ast.parse("import requests\nfrom yaml import safe_load\n")
        modules = {n.names[0].name if isinstance(n, ast.Import) else n.module for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))}
        self.assertEqual({m for m in modules if m.split(".")[0] not in sys.stdlib_module_names}, {"requests", "yaml"})


class SurfaceAndMetadataTests(unittest.TestCase):
    def test_pycor_023_every_name_in_all_exists_and_nothing_private_or_duplicated(self) -> None:
        names = list(nca.__all__)
        self.assertEqual(len(names), len(set(names)), "no duplicates")
        for name in names:
            self.assertTrue(hasattr(nca, name), name)
            if name != "__version__":
                self.assertFalse(name.startswith("_"), name)

    def test_pycor_023_the_documented_names_are_public(self) -> None:
        wanted = {"Cluster", "Watch", "Event", "webhook", "App", "Handler", "PodSpec", "Route", "Secret", "Volume", "Webhook",
                  "Cron", "Autoscale", "Metric", "Connection", "Price", "PriceSheet", "ContainerAppsError", "ValidationError",
                  "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError", "UnavailableError", "TransportError",
                  "UnknownOutcomeError", "TimeoutError", "DeploymentFailedError", "SupersededError", "DeploymentStoppedError",
                  "CursorExpiredError", "AppStatus", "ClusterStatus", "Change", "CheckResult"}
        self.assertEqual(sorted(wanted - set(nca.__all__)), [])

    def test_pycor_023_star_import_exposes_exactly_all(self) -> None:
        scope: dict[str, object] = {}
        exec("from nabedra_container_apps import *", scope)  # noqa: S102
        self.assertEqual(sorted(k for k in scope if k != "__builtins__"), sorted(nca.__all__))

    def test_pycmp_003_each_error_derives_directly_from_the_base_and_nothing_else(self) -> None:
        import builtins

        names = ("ValidationError", "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError", "UnavailableError",
                 "TransportError", "UnknownOutcomeError", "TimeoutError", "DeploymentFailedError", "SupersededError",
                 "DeploymentStoppedError", "CursorExpiredError")
        for name in names:
            with self.subTest(name):
                self.assertEqual(getattr(nca, name).__mro__, (getattr(nca, name), nca.ContainerAppsError, Exception, BaseException, object))
        self.assertEqual(nca.ContainerAppsError.__mro__, (nca.ContainerAppsError, Exception, BaseException, object))
        self.assertFalse(issubclass(nca.TimeoutError, builtins.TimeoutError))
        self.assertFalse(issubclass(nca.TimeoutError, OSError))
        self.assertIsNot(nca.TimeoutError, builtins.TimeoutError)

    def test_pycor_023_public_classes_report_the_public_module_path(self) -> None:
        for name in ("Cluster", "Watch", "Event", "App", "ContainerAppsError"):
            module = getattr(nca, name).__module__
            self.assertFalse(any(part.startswith("_") for part in module.split(".")), f"{name} lives in {module}")

    def test_version_is_1_1_0_everywhere(self) -> None:
        meta = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(nca.__version__, "1.1.0")
        self.assertEqual(meta["version"], nca.__version__)
        self.assertEqual(meta["name"], "nabedra-container-apps")

    def test_pycmp_004_the_project_declares_no_dependencies_and_python_3_11(self) -> None:
        meta = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(meta["dependencies"], [])
        self.assertNotIn("optional-dependencies", meta)
        self.assertEqual(meta["requires-python"], ">=3.11")

    def test_pycmp_007_py_typed_is_shipped_and_declared_as_package_data(self) -> None:
        self.assertTrue((PACKAGE_DIR / "py.typed").is_file())
        data = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]
        self.assertIn("py.typed", data["nabedra_container_apps"])

    def test_pycmp_008_every_module_compiles_on_this_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            for index, path in enumerate(sorted(PACKAGE_DIR.glob("*.py"))):
                with self.subTest(path.name):
                    py_compile.compile(str(path), cfile=str(Path(out) / f"{index}.pyc"), doraise=True)

    def test_pycmp_008_the_compile_check_does_catch_a_syntax_error(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            bad = Path(out) / "bad.py"
            bad.write_text("def f(:\n")
            with self.assertRaises(py_compile.PyCompileError):
                py_compile.compile(str(bad), cfile=str(Path(out) / "bad.pyc"), doraise=True)


class TypingTests(unittest.TestCase):
    """PYCMP-007: the shipped annotations pass ``mypy --strict`` and are usable by a typed caller.

    Needs mypy (``NCA_MYPY`` names the executable; ``te-scripts/mypy_env.sh`` makes one). The two
    versions checked are the oldest and the newest the project supports.
    """

    MYPY = os.environ.get("NCA_MYPY")

    def run_mypy(self, version: str, *args: str, cwd: Path | str = SRC) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.MYPY or "mypy", "--strict", "--python-version", version, "--no-incremental",
                               "--cache-dir", os.devnull, *args], capture_output=True, text=True, cwd=cwd, timeout=300)

    @unittest.skipUnless(MYPY, "set NCA_MYPY to a mypy executable")
    def test_pycmp_007_the_package_is_clean_under_mypy_strict_on_3_11_and_3_14(self) -> None:
        for version in ("3.11", "3.14"):
            with self.subTest(version):
                done = self.run_mypy(version, "-p", "nabedra_container_apps")
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-1000:])

    @unittest.skipUnless(MYPY, "set NCA_MYPY to a mypy executable")
    def test_pycmp_007_a_typed_caller_sees_the_public_types_and_mistakes_are_caught(self) -> None:
        good = (
            "import nabedra_container_apps as nca\n"
            "def use(c: nca.Cluster) -> None:\n"
            "    w: nca.Watch = c.watch(events=['app.*'], cursor=3)\n"
            "    for e in w:\n"
            "        t: str = e.type\n"
            "        i: int = e.id\n"
            "    try:\n"
            "        pass\n"
            "    except nca.CursorExpiredError as x:\n"
            "        m: str = x.message\n"
            "        k: str = x.code\n"
        )
        bad = good + "    n: int = c.watch().cursor_nonexistent\n    c.watch(cursor='3')\n"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "good.py").write_text(good)
            Path(tmp, "bad.py").write_text(bad)
            env_path = str(SRC)
            ok_run = subprocess.run([self.MYPY, "--strict", "--no-incremental", "--cache-dir", os.devnull, "good.py"], capture_output=True,
                                    text=True, cwd=tmp, timeout=300, env={**os.environ, "MYPYPATH": env_path})
            bad_run = subprocess.run([self.MYPY, "--strict", "--no-incremental", "--cache-dir", os.devnull, "bad.py"], capture_output=True,
                                     text=True, cwd=tmp, timeout=300, env={**os.environ, "MYPYPATH": env_path})
        self.assertEqual(ok_run.returncode, 0, ok_run.stdout)
        self.assertEqual(bad_run.returncode, 1, "negative control: the wrong calls are reported")
        self.assertIn("cursor_nonexistent", bad_run.stdout)
        self.assertIn("cursor", bad_run.stdout.split("cursor_nonexistent", 1)[1])


if __name__ == "__main__":
    unittest.main()
