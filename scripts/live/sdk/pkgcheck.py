#!/usr/bin/env python3
"""pkgcheck.py: PYCMP-008 inside the client container (run by wheel-run.sh, python:VERSION-slim-trixie).

    pkgcheck.py SRC_COPY DIST_DIR WORK

Builds the wheel and the sdist from SRC_COPY with ``python -m build``, checks the wheel tag, installs each into a fresh venv,
prints ``__version__`` and the distribution version, compares the installed file lists, builds the sdist into a wheel offline
(backend preinstalled, no index), runs the negative control (a wheel without ``py.typed``) and a status smoke against the
cluster in NCA_ENDPOINT / NCA_API_KEY from each installed copy. Prints one ``KEY value`` line per result and ends with
``PKGCHECK OK`` or ``PKGCHECK FAILED``. The secret of the key is never printed.
"""

import glob
import hashlib
import os
import shutil
import subprocess
import sys
import zipfile

src, dist, work = sys.argv[1:4]
failed = []


def run(*cmd, check=True, env=None, cwd=None):
    done = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd)
    if check and done.returncode:
        print("COMMAND FAILED", " ".join(cmd)[:200], done.stderr[-600:])
        failed.append(" ".join(cmd)[:80])
    return done


def say(key, value):
    print(f"{key} {value}", flush=True)


def check(condition, what):
    say("CHECK", f"{'ok' if condition else 'FAILED'}: {what}")
    if not condition:
        failed.append(what)


say("PYTHON", sys.version.split()[0])
run(sys.executable, "-m", "pip", "install", "--quiet", "build")
shutil.rmtree(dist, ignore_errors=True)
run(sys.executable, "-m", "build", "--outdir", dist, src)
wheels, sdists = glob.glob(f"{dist}/*.whl"), glob.glob(f"{dist}/*.tar.gz")
check(len(wheels) == 1 and len(sdists) == 1, f"one wheel and one sdist built: {[os.path.basename(p) for p in wheels + sdists]}")
wheel, sdist = wheels[0], sdists[0]
for path in (wheel, sdist):
    say("SHA256", f"{hashlib.sha256(open(path, 'rb').read()).hexdigest()} {os.path.basename(path)}")
check(wheel.endswith("-py3-none-any.whl"), "the wheel is tagged py3-none-any")
check(os.path.basename(wheel).startswith("nabedra_container_apps-1.1.0-"), "distribution name and version in the wheel name")

PROBE = (
    "import importlib.metadata as m, nabedra_container_apps as n, os, sys\n"
    "d = m.distribution('nabedra-container-apps')\n"
    "root = os.path.dirname(n.__file__)\n"
    "names = sorted(str(f) for f in d.files if str(f).startswith('nabedra_container_apps/') and '__pycache__' not in str(f))\n"
    "print('VERSION', n.__version__, d.version, 'FILE', root.startswith(sys.prefix), 'FILES', ','.join(names))\n"
)


def venv(name, artifact):
    path = f"{work}/{name}"
    shutil.rmtree(path, ignore_errors=True)
    run(sys.executable, "-m", "venv", path)
    run(f"{path}/bin/pip", "install", "--quiet", artifact)
    probe = run(f"{path}/bin/python", "-c", PROBE, cwd="/tmp")
    fields = probe.stdout.strip().split(" FILES ")
    head = fields[0].split()
    files = fields[1].split(",") if len(fields) > 1 else []
    return path, head, files


results = {}
for name, artifact in (("wheel", wheel), ("sdist", sdist)):
    path, head, files = venv(f"venv-{name}", artifact)
    results[name] = (path, files)
    say("VERSION", f"{name} __version__={head[1]} metadata={head[2]} imported-from-venv={head[4]}")
    check(len(head) > 4 and head[1] == head[2] == "1.1.0" and head[4] == "True", f"{name}: __version__ equals the distribution version 1.1.0, imported from the venv")
    check("nabedra_container_apps/py.typed" in files, f"{name}: py.typed installed")
    say("FILES", f"{name} {len(files)} files")
check(results["wheel"][1] == results["sdist"][1], "the installed file lists of the wheel and the sdist are equal")

# the sdist builds into a wheel with no network when the backend is installed
offline = f"{work}/offline"
shutil.rmtree(offline, ignore_errors=True)
run(sys.executable, "-m", "venv", offline)
run(f"{offline}/bin/pip", "install", "--quiet", "setuptools>=68", "wheel")
built = run(f"{offline}/bin/pip", "wheel", "--no-index", "--no-build-isolation", "--no-deps", "-w", f"{work}/offline-wheel", sdist)
check(built.returncode == 0 and bool(glob.glob(f"{work}/offline-wheel/*.whl")), "the sdist builds into a wheel offline with the backend preinstalled")

# negative control: a wheel from which py.typed was removed fails the same comparison
stripped = f"{work}/stripped"
os.makedirs(stripped, exist_ok=True)
target = f"{stripped}/{os.path.basename(wheel)}"
with zipfile.ZipFile(wheel) as source, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
    for item in source.infolist():
        if not item.filename.endswith("py.typed") and not item.filename.endswith("RECORD"):
            out.writestr(item, source.read(item.filename))
        elif item.filename.endswith("RECORD"):
            lines = [line for line in source.read(item.filename).decode().splitlines() if "py.typed" not in line]
            out.writestr(item, "\n".join(lines) + "\n")
_, _, control_files = venv("venv-control", target)
check(control_files != results["wheel"][1], "negative control: the file list of a wheel without py.typed differs and fails the comparison")

# the smoke: a status call from each installed copy (nothing on PYTHONPATH)
smoke = "import os, nabedra_container_apps as n; c = n.Cluster(os.environ['NCA_ENDPOINT'], api_key=os.environ['NCA_API_KEY']); print('CLUSTER', c.status().id)"
env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
for name in ("wheel", "sdist"):
    done = run(f"{results[name][0]}/bin/python", "-c", smoke, check=False, env=env, cwd="/tmp")
    check(done.returncode == 0 and done.stdout.startswith("CLUSTER "), f"{name}: Cluster(url, api_key=key).status() against the live cluster ({done.stdout.strip()[:60]}{done.stderr[-200:] if done.returncode else ''})")
print("PKGCHECK OK" if not failed else "PKGCHECK FAILED: " + "; ".join(failed))
sys.exit(1 if failed else 0)
