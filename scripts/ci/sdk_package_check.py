#!/usr/bin/env python3
"""PYCMP-008: the wheel and the sdist of the Python SDK, built, installed and imported.

What the record asks, and where this script does it:

  1. `python -m build` produces the wheel and the sdist; the wheel tag is `py3-none-any`;
     the sha256 of both artifacts is printed.                                  (step 1)
  2. for each of Python 3.11, 3.12, 3.13 and 3.14: the wheel and the sdist each go into their own
     fresh venv. The SDK's `__version__` matches the expected version and
     `importlib.metadata.version("nabedra-container-apps")`; the installed file lists of the two
     venvs are equal and hold `py.typed`; with NCA_ENDPOINT and NCA_API_KEY set,
     `Cluster(url, api_key=key).status()` succeeds in both venvs.             (step 2)
  3. the sdist builds into a wheel offline with the backend preinstalled: `pip wheel --no-index
     --no-build-isolation` in a venv that holds setuptools and wheel, with a network guard
     (see NETGUARD) that refuses every IP connection and name lookup and logs each attempt. The
     script shows that the guard works (a control lookup must be refused and logged) and that the
     build made no attempt (the build's log stays empty).                      (step 3)
  4. negative control (decision 73): the same list comparison, run against the wheel with
     `py.typed` removed, must fail; the script fails when that comparison passes. (step 4)

It runs the same way on a developer machine and in the workflow:

    python3 scripts/ci/sdk_package_check.py [--work DIR] [--keep] [--require-smoke] [--version VERSION]

Needs: a Python (3.9 or later, with venv and pip) to run it, and network access for the build
tools (`build`, `setuptools`, `wheel` from PyPI, once). The four interpreters come from
NCA_PYTHONS (paths separated by os.pathsep), else `python3.X` on PATH. The cluster smoke reads
NCA_ENDPOINT and NCA_API_KEY (the names `Cluster.from_env` reads); without them it is reported as
"not run" and `--require-smoke` makes that a failure. The key is passed to the child processes by
environment only and every line printed here is scrubbed of it.

Nothing is installed globally: every venv and every download lives under the work directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SDK = REPO / "sdk" / "python"
DIST_NAME = "nabedra-container-apps"
PACKAGE = "nabedra_container_apps"
PY_TYPED = f"{PACKAGE}/py.typed"
VERSIONS = ("3.11", "3.12", "3.13", "3.14")
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")

# Dist-info files pip writes about the installation itself: they differ by how a thing was
# installed, not by what it contains, so the list comparison leaves them out.
INSTALL_RECORDS = {"INSTALLER", "RECORD", "REQUESTED", "direct_url.json"}

# A sitecustomize that refuses every IP connection and name lookup (and logs it), put on PYTHONPATH
# of the offline build: it reaches pip and the build backend's subprocess alike.
NETGUARD = '''\
import os, socket
_log = os.environ["NCA_NETGUARD_LOG"]
def _refuse(what, target):
    with open(_log, "a") as handle:
        handle.write(f"{what} {target}\\n")
    raise OSError(f"network access refused by the offline check: {what} {target}")
_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
def connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _refuse("connect", address)
    return _connect(self, address)
def connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _refuse("connect_ex", address)
    return _connect_ex(self, address)
socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
_getaddrinfo, _gethostbyname = socket.getaddrinfo, socket.gethostbyname
socket.getaddrinfo = lambda host, *a, **k: _refuse("getaddrinfo", host)
socket.gethostbyname = lambda host: _refuse("gethostbyname", host)
'''

# Runs inside a venv (python -I): what the installed package says about itself.
PROBE = '''\
import importlib.metadata as md, json, pathlib, sys
import nabedra_container_apps as package
dist = md.distribution("nabedra-container-apps")
root = pathlib.Path(package.__file__).parent
print(json.dumps({
    "version": package.__version__,
    "dist_version": md.version("nabedra-container-apps"),
    "python": ".".join(map(str, sys.version_info[:3])),
    "record": sorted(str(f).replace("\\\\", "/") for f in (dist.files or [])),
    "disk": sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts),
}))
'''

# Runs inside a venv (python -I): the status() smoke of the record.
SMOKE = '''\
import os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as cluster:
    status = cluster.status()
print(f"status() ok: cluster {status.name!r}, {status.machine_count} machine(s), "
      f"{len(status.voter_ids)} voter(s), {status.app_count} app(s), {status.pod_count} pod(s)")
'''


class Failure(Exception):
    pass


def scrub(text: str) -> str:
    key = os.environ.get("NCA_API_KEY")
    if key:
        text = text.replace(key, "<api key>")
    return KEY_PATTERN.sub("nca_v1.<redacted>", text)


def say(message: str = "") -> None:
    print(scrub(message), flush=True)


def run(command: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None,
        timeout: int = 900) -> subprocess.CompletedProcess[str]:
    done = subprocess.run([str(c) for c in command], capture_output=True, text=True, env=env, cwd=cwd,
                          timeout=timeout)
    return done


def must(command: list[str], what: str, **kw: object) -> subprocess.CompletedProcess[str]:
    done = run(command, **kw)  # type: ignore[arg-type]
    if done.returncode:
        raise Failure(f"{what} failed (exit {done.returncode}):\n{scrub(done.stdout)}\n{scrub(done.stderr)}")
    return done


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"} and not k.startswith("PIP_")}
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env.update(extra)
    return env


def venv_python(root: Path) -> Path:
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def new_venv(python: str, root: Path) -> Path:
    must([python, "-m", "venv", "--clear", root], f"creating {root.name} with {python}")
    return venv_python(root)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── interpreters ────────────────────────────────────────────────────────────────────────────────


def interpreter_version(python: str) -> str | None:
    done = run([python, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], timeout=60)
    return done.stdout.strip() if done.returncode == 0 else None


def find_interpreters() -> dict[str, str]:
    found: dict[str, str] = {}
    for candidate in filter(None, os.environ.get("NCA_PYTHONS", "").split(os.pathsep)):
        version = interpreter_version(candidate)
        if version in VERSIONS:
            found.setdefault(version, candidate)
    for version in VERSIONS:
        if version not in found:
            path = shutil.which(f"python{version}")
            if path and interpreter_version(path) == version:
                found[version] = path
    missing = [v for v in VERSIONS if v not in found]
    if missing:
        raise Failure(f"no interpreter for Python {', '.join(missing)} (NCA_PYTHONS or python3.X on PATH)")
    return found


# ── the listings and their comparison ───────────────────────────────────────────────────────────


def listing(probe: dict) -> list[str]:
    """What the distribution installed, from its RECORD, without bytecode and the installer's own notes."""
    keep = []
    for name in probe["record"]:
        parts = name.split("/")
        if "__pycache__" in parts or name.endswith(".pyc"):
            continue
        if parts[0].endswith(".dist-info") and parts[-1] in INSTALL_RECORDS:
            continue
        keep.append(name)
    return sorted(keep)


def compare(left: list[str], right: list[str], left_name: str, right_name: str) -> list[str]:
    """The one list comparison: the differences (empty when the lists are equal) and a missing py.typed."""
    differences = [f"only in {left_name}: {n}" for n in sorted(set(left) - set(right))]
    differences += [f"only in {right_name}: {n}" for n in sorted(set(right) - set(left))]
    for name, files in ((left_name, left), (right_name, right)):
        if PY_TYPED not in files:
            differences.append(f"{PY_TYPED} is missing from {name}")
    return differences


def probe_venv(python: Path) -> dict:
    done = must([python, "-I", "-c", PROBE], "importing the package")
    return json.loads(done.stdout)


# ── the steps ───────────────────────────────────────────────────────────────────────────────────


def build_artifacts(driver: str, work: Path) -> tuple[Path, Path, Path, Path]:
    """Step 1. Returns (wheel, sdist, wheelhouse, tools python)."""
    say("== 1. python -m build")
    tools = new_venv(driver, work / "tools").parent.parent
    tools_python = venv_python(tools)
    must([tools_python, "-m", "pip", "install", "--quiet", "build"], "installing the build tool", env=clean_env())
    say(scrub(must([tools_python, "-m", "pip", "list", "--format=freeze"], "pip list", env=clean_env()).stdout)
        .replace("\n", " ; ").strip())
    wheelhouse = work / "wheelhouse"
    must([tools_python, "-m", "pip", "download", "--quiet", "--only-binary=:all:", "--dest", wheelhouse,
          "setuptools>=68", "wheel"], "downloading the build backend wheels", env=clean_env())
    say("wheelhouse (the build requirements of pyproject.toml): " + ", ".join(sorted(p.name for p in wheelhouse.iterdir())))
    source = work / "source"
    shutil.copytree(SDK, source, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", "*.egg-info", "build", "dist"))
    dist = work / "dist"
    dist.mkdir()
    done = must([tools_python, "-m", "build", "--outdir", dist, source], "python -m build", env=clean_env())
    say(scrub(done.stdout).strip().splitlines()[-1])
    wheels, sdists = sorted(dist.glob("*.whl")), sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise Failure(f"python -m build left {[p.name for p in dist.iterdir()]}, expected one wheel and one sdist")
    wheel, sdist = wheels[0], sdists[0]
    if not wheel.name.endswith("-py3-none-any.whl"):
        raise Failure(f"the wheel is {wheel.name}, not tagged py3-none-any")
    with zipfile.ZipFile(wheel) as archive:
        meta = next(n for n in archive.namelist() if n.endswith(".dist-info/WHEEL"))
        text = archive.read(meta).decode()
    if "Tag: py3-none-any" not in text or "Root-Is-Purelib: true" not in text:
        raise Failure(f"the wheel's WHEEL file does not say py3-none-any and pure:\n{text}")
    with tarfile.open(sdist) as archive:
        if not any(n.endswith("/src/" + PY_TYPED) for n in archive.getnames()):
            raise Failure("the sdist does not contain py.typed")
    say(f"wheel  {wheel.name}  tag py3-none-any (name and WHEEL file)  sha256 {sha256(wheel)}")
    say(f"sdist  {sdist.name}  sha256 {sha256(sdist)}")
    return wheel, sdist, wheelhouse, tools_python


def install_wheel(python: Path, wheel: Path) -> None:
    must([python, "-m", "pip", "install", "--isolated", "--no-index", "--no-deps", wheel], "installing the wheel",
         env=clean_env())


def install_sdist(python: Path, sdist: Path, wheelhouse: Path) -> None:
    # pip builds the sdist in its own isolated environment; setuptools and wheel come from the wheelhouse.
    must([python, "-m", "pip", "install", "--isolated", "--no-index", "--find-links", wheelhouse, "--no-deps", sdist],
         "installing the sdist", env=clean_env())


def smoke(python: Path, label: str) -> str:
    done = run([python, "-I", "-c", SMOKE], env=clean_env(NCA_ENDPOINT=os.environ["NCA_ENDPOINT"],
                                                          NCA_API_KEY=os.environ["NCA_API_KEY"]), timeout=120)
    if done.returncode:
        raise Failure(f"status() failed in the {label} venv:\n{scrub(done.stdout)}\n{scrub(done.stderr)}")
    return done.stdout.strip()


def strip_py_typed(wheel: Path, out_dir: Path) -> Path:
    """The wheel with py.typed removed (the member and its RECORD line), under the same file name."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / wheel.name
    with zipfile.ZipFile(wheel) as source, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as sink:
        for info in source.infolist():
            if info.filename == PY_TYPED:
                continue
            data = source.read(info.filename)
            if info.filename.endswith(".dist-info/RECORD"):
                data = b"".join(line for line in data.splitlines(keepends=True) if not line.startswith(PY_TYPED.encode() + b","))
            sink.writestr(info, data)
    with zipfile.ZipFile(target) as check:
        if PY_TYPED in check.namelist():
            raise Failure("the control wheel still holds py.typed")
    return target


def offline_build(python_name: str, interpreter: str, sdist: Path, wheel: Path, wheelhouse: Path, work: Path) -> None:
    """Step 3 for one interpreter."""
    box = work / f"offline-{python_name}"
    python = new_venv(interpreter, box / "venv")
    must([python, "-m", "pip", "install", "--isolated", "--no-index", "--find-links", wheelhouse, "setuptools", "wheel"],
         "installing the build backend", env=clean_env())  # the backend is preinstalled, before the guard starts
    guard = box / "guard"
    guard.mkdir(parents=True)
    (guard / "sitecustomize.py").write_text(NETGUARD)

    def guarded(log: Path, *command: object) -> subprocess.CompletedProcess[str]:
        return run([python, *command], env=clean_env(PYTHONPATH=str(guard), NCA_NETGUARD_LOG=str(log)), timeout=300)

    control_log = box / "control.log"
    control = guarded(control_log, "-c", "import urllib.request; urllib.request.urlopen('https://pypi.org/simple/', timeout=5)")
    if control.returncode == 0 or not control_log.exists() or not control_log.read_text().strip():
        raise Failure("the network guard did not stop a control lookup: the offline build proves nothing")
    say(f"   guard control: a lookup of pypi.org was refused and logged ({control_log.read_text().strip()})")
    with tarfile.open(sdist) as archive:
        archive.extractall(box / "sdist", **({"filter": "data"} if sys.version_info >= (3, 12) else {}))  # noqa: S202
    (root,) = (box / "sdist").iterdir()
    out = box / "wheel"
    build_log = box / "build.log"
    built = guarded(build_log, "-m", "pip", "wheel", "--isolated", "--no-index", "--no-build-isolation", "--no-deps",
                    "--wheel-dir", out, root)
    if built.returncode:
        raise Failure(f"the offline wheel build failed:\n{scrub(built.stdout)}\n{scrub(built.stderr)}")
    attempts = build_log.read_text().strip() if build_log.exists() else ""
    if attempts:
        raise Failure(f"the offline build tried to reach the network:\n{attempts}")
    (rebuilt,) = out.glob("*.whl")
    with zipfile.ZipFile(rebuilt) as a, zipfile.ZipFile(wheel) as b:
        names_a, names_b = sorted(a.namelist()), sorted(b.namelist())
    if rebuilt.name != wheel.name or names_a != names_b:
        raise Failure(f"the sdist built {rebuilt.name} with {names_a}, not the release wheel's {names_b}")
    say(f"   sdist -> wheel offline: pip wheel --no-index --no-build-isolation made {rebuilt.name} "
        f"(same name and members as the release wheel); network attempts during the build: 0")


def check_version(python_name: str, label: str, probe: dict, expected: str) -> None:
    if probe["version"] != expected or probe["dist_version"] != expected:
        raise Failure(f"{label} on {python_name}: __version__ {probe['version']!r}, "
                      f"importlib.metadata {probe['dist_version']!r}, expected {expected!r}")
    if not probe["python"].startswith(python_name + "."):
        raise Failure(f"{label}: the venv runs Python {probe['python']}, expected {python_name}")


def per_python(python_name: str, interpreter: str, wheel: Path, sdist: Path, wheelhouse: Path, work: Path,
               expected: str, have_cluster: bool) -> dict:
    say(f"== 2. Python {python_name} ({interpreter})")
    box = work / f"py{python_name}"
    wheel_python = new_venv(interpreter, box / "from-wheel")
    sdist_python = new_venv(interpreter, box / "from-sdist")
    install_wheel(wheel_python, wheel)
    install_sdist(sdist_python, sdist, wheelhouse)
    from_wheel, from_sdist = probe_venv(wheel_python), probe_venv(sdist_python)
    check_version(python_name, "wheel venv", from_wheel, expected)
    check_version(python_name, "sdist venv", from_sdist, expected)
    say(f"   wheel venv: Python {from_wheel['python']}  __version__ {from_wheel['version']} == metadata {from_wheel['dist_version']}")
    say(f"   sdist venv: Python {from_sdist['python']}  __version__ {from_sdist['version']} == metadata {from_sdist['dist_version']}")
    files_wheel, files_sdist = listing(from_wheel), listing(from_sdist)
    for label, probe, files in (("wheel", from_wheel, files_wheel), ("sdist", from_sdist, files_sdist)):
        on_disk = sorted(f"{PACKAGE}/{n}" for n in probe["disk"])
        in_record = sorted(n for n in files if n.startswith(PACKAGE + "/"))
        if on_disk != in_record:
            raise Failure(f"{label} venv: the package directory and RECORD disagree: {set(on_disk) ^ set(in_record)}")
    differences = compare(files_wheel, files_sdist, "wheel venv", "sdist venv")
    if differences:
        raise Failure("the installed file lists of the wheel and sdist venvs differ:\n  " + "\n  ".join(differences))
    say(f"   installed file lists equal ({len(files_wheel)} files, py.typed included):")
    for name in files_wheel:
        say(f"      {name}")
    result = {"python": from_wheel["python"], "files": len(files_wheel), "smoke": "not run (no cluster given)"}
    if have_cluster:
        a, b = smoke(wheel_python, "wheel"), smoke(sdist_python, "sdist")
        say(f"   wheel venv: {a}")
        say(f"   sdist venv: {b}")
        result["smoke"] = "ok in both venvs"
    else:
        say("   status() smoke: NOT RUN (NCA_ENDPOINT and NCA_API_KEY are not both set)")
    say("== 3. offline build of the sdist")
    offline_build(python_name, interpreter, sdist, wheel, wheelhouse, box)
    say("== 4. negative control: a wheel without py.typed")
    mutated = strip_py_typed(wheel, box / "control-wheel")
    control_python = new_venv(interpreter, box / "from-mutated-wheel")
    install_wheel(control_python, mutated)
    files_control = listing(probe_venv(control_python))
    differences = compare(files_control, files_sdist, "wheel without py.typed", "sdist venv")
    if not differences:
        raise Failure("NEGATIVE CONTROL FAILED: the list comparison passed for a wheel without py.typed")
    if f"only in sdist venv: {PY_TYPED}" not in differences:
        raise Failure(f"NEGATIVE CONTROL: the comparison failed, but not on py.typed: {differences}")
    say("   the list comparison failed as it must: " + "; ".join(differences))
    result["control"] = "comparison failed as required"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--work", type=Path, help="work directory (default: a new temporary one)")
    parser.add_argument("--keep", action="store_true", help="keep the work directory")
    parser.add_argument("--require-smoke", action="store_true",
                        help="fail when NCA_ENDPOINT and NCA_API_KEY are not set (the status() smoke must run)")
    parser.add_argument("--version", help="the version both artifacts must report (default: sdk/python/pyproject.toml)")
    args = parser.parse_args()

    have_cluster = bool(os.environ.get("NCA_ENDPOINT") and os.environ.get("NCA_API_KEY"))
    if args.require_smoke and not have_cluster:
        say("FAIL: --require-smoke given and NCA_ENDPOINT / NCA_API_KEY are not both set")
        return 1
    work = args.work or Path(tempfile.mkdtemp(prefix="nca-sdk-package-"))
    if args.work:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
    say(f"commit {run(['git', '-C', REPO, 'rev-parse', 'HEAD']).stdout.strip()}  work {work}  driver Python {sys.version.split()[0]}")
    failed = False
    try:
        pythons = find_interpreters()
        if args.version is None:
            # The driver may predate tomllib. Python 3.11 is already required for the install checks.
            read_version = 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])'
            args.version = must([pythons["3.11"], "-I", "-c", read_version, SDK / "pyproject.toml"],
                                "reading the SDK version").stdout.strip()
        wheel, sdist, wheelhouse, _ = build_artifacts(sys.executable, work)
        results = {name: per_python(name, pythons[name], wheel, sdist, wheelhouse, work, args.version, have_cluster)
                   for name in VERSIONS}
    except Failure as error:
        say(f"FAIL: {error}")
        failed = True
    except subprocess.TimeoutExpired as error:
        say(f"FAIL: timed out: {error.cmd}")
        failed = True
    finally:
        if not args.keep and not failed:
            shutil.rmtree(work, ignore_errors=True)
    if failed:
        say(f"work directory kept for inspection: {work}")
        return 1
    say("== result")
    for name, result in results.items():
        say(f"   Python {result['python']}: wheel and sdist import {args.version}, {result['files']} installed files equal, "
            f"offline sdist build ok, negative control: {result['control']}, status() smoke: {result['smoke']}")
    say("PASS" + ("" if have_cluster else " (status() smoke not run: no cluster given)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
