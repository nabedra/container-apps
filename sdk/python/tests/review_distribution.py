"""Verify distribution metadata and imports from a fresh installed environment."""

import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tarfile
from venv import EnvBuilder
from zipfile import ZipFile


PACKAGE = "nabedra_container_apps"
DISTRIBUTION = "nabedra-container-apps"


class InstallEnvironment(EnvBuilder):
    def post_setup(self, context):
        self.python = context.env_exe


def verify_artifacts(artifacts):
    wheel, = artifacts.glob("*.whl")
    sdist, = artifacts.glob("*.tar.gz")
    assert wheel.name.endswith("-py3-none-any.whl"), wheel.name
    with ZipFile(wheel) as archive:
        wheel_files = set(archive.namelist())
        assert f"{PACKAGE}/py.typed" in wheel_files
        metadata, = (name for name in wheel_files if name.endswith(".dist-info/METADATA"))
        raw = archive.read(metadata).decode("utf-8").splitlines()
        assert "Requires-Python: >=3.11" in raw
        assert not any(line.startswith("Requires-Dist:") for line in raw)
        assert "Name: nabedra-container-apps" in raw
        assert "Version: 1.0.0" in raw
    with tarfile.open(sdist) as archive:
        assert any(p.endswith(f"/src/{PACKAGE}/py.typed") for p in archive.getnames())
    for path in (wheel, sdist):
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        print(f"{digest}  {path.name}", flush=True)
    return wheel, sdist


def install_distributions(artifacts, wheelhouse, workspace):
    wheel, sdist = verify_artifacts(artifacts)
    script = Path(__file__).resolve()
    env_builder = InstallEnvironment(with_pip=True, clear=True)
    installed = []
    for variant, artifact in (("wheel", wheel), ("sdist", sdist)):
        directory = workspace / variant
        env_builder.create(directory)
        executable = env_builder.python

        def run(*args, capture=False):
            try:
                return subprocess.run([executable, *args], cwd=workspace, check=True, text=True,
                                      timeout=180, capture_output=capture)
            except subprocess.CalledProcessError as error:
                if capture:
                    print(error.stdout or "", end="", flush=True)
                    print(error.stderr or "", end="", file=sys.stderr, flush=True)
                raise

        def pip(*args):
            return run("-m", "pip", *args)

        def installed_names():
            contents = run("-m", "pip", "list", "--format=json", capture=True).stdout
            return {item["name"].lower().replace("_", "-") for item in json.loads(contents)}

        # CPython 3.11 ensurepip can install setuptools alongside pip.
        pip("uninstall", "--yes", "setuptools", "wheel")
        baseline = installed_names()
        build_only = set()
        if variant == "sdist":
            # The build backend is loaded from a local wheelhouse. No package index
            # or dependency resolution is available when the sdist is built.
            pip("install", "--no-index", "--find-links", str(wheelhouse), "setuptools", "wheel")
            build_only = installed_names() - baseline
        pip("install", "--no-index", "--no-deps", "--no-build-isolation", str(artifact))
        if build_only:
            pip("uninstall", "--yes", *sorted(build_only))
        pip("check")
        pip("list")
        files = run("-I", str(script), "--inspect", capture=True).stdout
        installed.append(files)
        if variant == "wheel":
            installed_wheel_python = executable
        print(f"{variant} installed inventory:\n{files}", end="", flush=True)
    assert installed[0] == installed[1], "the wheel and sdist installed different SDK module files"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [installed_wheel_python, "-m", "unittest", "discover",
         "-s", str(script.parent), "-p", "test_review_*.py", "-v"],
        cwd=workspace, env=env, check=True, timeout=480,
    )


def inspect_install():
    distribution = importlib.metadata.distribution(DISTRIBUTION)
    prefix = Path(sysconfig.get_path("purelib")).resolve()
    before_import = set(sys.modules)
    module = __import__(PACKAGE)
    imported = set(sys.modules) - before_import
    assert module.__version__ == distribution.version == "1.0.0", (module.__version__, distribution.version)
    assert not distribution.requires, distribution.requires
    installed = {item.metadata["Name"].lower().replace("_", "-") for item in importlib.metadata.distributions()}
    assert installed == {"pip", DISTRIBUTION}, sorted(installed)
    module_path = Path(module.__file__).resolve()
    assert module_path.is_relative_to(prefix), (str(module_path), str(prefix))
    files = sorted(str(f) for f in distribution.files if str(f).startswith(PACKAGE)
                   and not str(f).endswith(".pyc"))
    assert f"{PACKAGE}/py.typed" in files, files
    unexpected = {name.split(".")[0] for name in imported} - sys.stdlib_module_names - {PACKAGE}
    assert not unexpected, unexpected
    print("\n".join(files))


if __name__ == "__main__":
    if sys.argv[1:] == ["--inspect"]:
        inspect_install()
    elif len(sys.argv) == 4:
        install_distributions(*(Path(arg).resolve() for arg in sys.argv[1:]))
    else:
        raise SystemExit("usage: review_distribution.py DIST WHEELHOUSE WORKSPACE")
