#!/usr/bin/env python3
"""PYCMP-008: wheel and sdist install and import.

One run does, in this order:
  1. take the commit's sdk/python with `git archive` (the working tree must equal it), build both artifacts with
     `python -m build --no-isolation` (as .github/workflows/review-sdk.yml does) in a tools venv of Python 3.11;
  2. read both artifacts: names, wheel tag, metadata, the package files byte for byte against the commit's tree,
     and what they hold that they should not;
  3. for 3.11, 3.12, 3.13 and 3.14: a fresh venv for the wheel and one for the sdist, installed with the venv's own
     pip, import, versions, the installed file lists of the two venvs, py.typed, and the status() smoke;
  4. the sdist built into a wheel inside a new network namespace, compared with the first wheel file by file;
  5. the negative control: the same list comparison against a wheel without py.typed.

Rules fixed before the first run (never changed after a result):
  * "Installed file list" = every file under the venv's site-packages whose first path part is
    `nabedra_container_apps` or `nabedra_container_apps-<version>.dist-info`, as names, `__pycache__` included.
    The two lists are compared with NOTHING ignored. The whole site-packages of the two venvs is compared the same way.
  * As an additional comparison the sha256 of every file of those lists is compared, ignoring only two entries
    that pip itself writes from the artifact it installs: `direct_url.json` (it holds the artifact's path) and the
    `.pyc` files under `__pycache__` (pip compiles them at install and they embed the install-time source mtime).
  * Exit 0 only when every criterion line is TRUE and the control failed as required.

Usage: python3 check.py [--work DIR] [--out DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-pycmp008")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.238")
LIVE_WORK = Path(os.environ.get("LIVE_WORK", Path.home() / "nca123" / f"live-{PREFIX}"))
CLUSTER_IP = f"{SUBNET}.12"
ENDPOINT = f"https://{CLUSTER_IP}:7400"
INTERPRETERS = {
    "3.11": str(Path.home() / ".local/bin/python3.11"),
    "3.12": str(Path.home() / ".local/bin/python3.12"),
    "3.13": str(Path.home() / ".local/bin/python3.13"),
    "3.14": "/usr/bin/python3",
}
DIST = "nabedra-container-apps"
IMPORT = "nabedra_container_apps"

LOG: list[str] = []
RESULTS: list[tuple[str, bool]] = []


def say(line: str = "") -> None:
    print(line, flush=True)
    LOG.append(line)


def verdict(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok))
    say(f"{'TRUE ' if ok else 'FALSE'} {name}" + (f": {detail}" if detail else ""))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha(path.read_bytes())


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
        timeout: int = 600) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout + proc.stderr


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PIP_", "PYTHON", "NCA_", "VIRTUAL_ENV", "SOURCE_DATE_EPOCH"))}
    env.update(extra or {})
    return env


def api_key() -> str:
    return (LIVE_WORK / "api_key").read_text().strip()


# ── 1. source and build ────────────────────────────────────────────────────────────────────────────

def tree_sha256(src: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        digest.update(path.relative_to(src).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def prepare_source(work: Path) -> dict:
    code, head = run(["git", "-C", str(REPO), "rev-parse", "HEAD"])
    commit = head.strip()
    _, subtree = run(["git", "-C", str(REPO), "rev-parse", "HEAD:sdk/python"])
    _, dirty = run(["git", "-C", str(REPO), "status", "--porcelain", "--", "sdk/python"])
    src_root = work / "src"
    shutil.rmtree(src_root, ignore_errors=True)
    src_root.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(REPO), "archive", "HEAD", "sdk/python"], capture_output=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(src_root, filter="data")
    project = src_root / "sdk" / "python"
    meta = tomllib.loads((project / "pyproject.toml").read_text())
    return {"commit": commit, "subtree": subtree.strip(), "dirty": dirty.strip(), "project": project, "name": meta["project"]["name"],
            "version": meta["project"]["version"], "tree": tree_sha256(project / "src"),
            "requires_python": meta["project"]["requires-python"], "backend": meta["build-system"]}


def build_artifacts(work: Path, src: dict) -> tuple[Path, Path, str]:
    tools = work / "tools"
    shutil.rmtree(tools, ignore_errors=True)
    py = INTERPRETERS["3.11"]
    run([py, "-m", "venv", str(tools)])
    tpy = tools / "bin" / "python"
    code, out = run([str(tpy), "-m", "pip", "install", "--disable-pip-version-check", "build", "setuptools", "wheel"],
                    env=clean_env())
    if code:
        say(out)
        raise SystemExit("tools install failed")
    _, freeze = run([str(tpy), "-m", "pip", "list", "--format=freeze", "--disable-pip-version-check"], env=clean_env())
    dist = work / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    code, out = run([str(tpy), "-m", "build", "--no-isolation", "--outdir", str(dist), str(src["project"])],
                    env=clean_env())
    (work / "build.log").write_text(out)
    if code:
        say(out[-3000:])
        raise SystemExit("build failed")
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    assert len(wheels) == 1 and len(sdists) == 1, (wheels, sdists)
    return wheels[0], sdists[0], freeze


# ── 2. the artifacts ───────────────────────────────────────────────────────────────────────────────

def wheel_members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as z:
        return {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}


def sdist_members(path: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(path) as tar:
        for m in tar.getmembers():
            if m.isfile():
                out[m.name] = tar.extractfile(m).read()  # type: ignore[union-attr]
    return out


def rfc822(text: str) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    for line in text.split("\n\n", 1)[0].splitlines():
        if ":" in line and not line.startswith(" "):
            key, value = line.split(":", 1)
            fields.setdefault(key.strip(), []).append(value.strip())
    return fields


BAD_NAME = [
    ("tests", re.compile(r"(^|/)(tests?|testing)(/|$)|(^|/)test_[^/]*\.py$|(^|/)conftest\.py$")),
    ("caches", re.compile(r"__pycache__|\.py[co]$|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.hypothesis|\.coverage")),
    ("local files", re.compile(r"(^|/)(\.env[^/]*|\.git[^/]*|\.DS_Store|\.venv|venv|\.idea|\.vscode|[^/]*\.log|[^/]*\.swp|"
                               r"[^/]*\.orig|[^/]*\.rej|[^/]*~|\.run)(/|$)|(^|/)(build|dist)/")),
    ("credential-like names", re.compile(r"(secret|credential|passw|\.pem$|\.key$|\.crt$|id_rsa|api_key|apikey|\.p12$|"
                                         r"\.pfx$|keystore)", re.I)),
]
BAD_CONTENT = [
    ("private key block", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("certificate block", re.compile(rb"-----BEGIN CERTIFICATE-----")),
    ("nca_v1 key-shaped string", re.compile(rb"nca_v1\.[A-Za-z0-9_\-]{16,}")),
    ("home or drive path", re.compile(rb"/home/[a-z]|/mnt/[a-z]/|/Users/[A-Za-z]|[A-Z]:\\\\?Users|/root/")),
    ("ip address of a fixture", re.compile(rb"172\.31\.\d+\.\d+")),
]


def unwanted(members: dict[str, bytes], live_key: bytes) -> dict:
    """Names and (member, line) places only; never the matched text."""
    names: dict[str, list[str]] = {label: [] for label, _ in BAD_NAME}
    for member in sorted(members):
        for label, rx in BAD_NAME:
            if rx.search(member):
                names[label].append(member)
    content: dict[str, list[str]] = {label: [] for label, _ in BAD_CONTENT}
    content["the live admin key value"] = []
    for member, data in sorted(members.items()):
        for label, rx in BAD_CONTENT:
            for match in rx.finditer(data):
                line = data.count(b"\n", 0, match.start()) + 1
                content[label].append(f"{member}:{line}")
        if live_key and live_key in data:
            content["the live admin key value"].append(member)
    return {"names": names, "content": content}


def inspect_artifacts(wheel: Path, sdist: Path, src: dict, out: Path) -> tuple[dict, dict]:
    wm = wheel_members(wheel)
    sm = sdist_members(sdist)
    roots = {n.split("/")[0] for n in sm}
    assert len(roots) == 1, roots
    root = roots.pop()
    infos = {n.split("/")[0] for n in wm if n.split("/")[0].endswith(".dist-info")}
    assert len(infos) == 1, infos
    dist_info = infos.pop()

    say(f"commit {src['commit']}; tree of sdk/python {src['subtree']}")
    say(f"release version (sdk/python/pyproject.toml): {src['version']}; the record's 1.1.0 is read as this")
    say(f"source tree sha256 of src/**/*.py: {src['tree']}")
    for path in (wheel, sdist):
        say(f"artifact {path.name} sha256 {sha_file(path)} size {path.stat().st_size} members "
            f"{len(wm if path == wheel else sm)}")

    # the wheel
    wheel_info = rfc822(wm[f"{dist_info}/WHEEL"].decode())
    tags = wheel_info.get("Tag", [])
    say(f"WHEEL: Tag {tags} Root-Is-Purelib {wheel_info.get('Root-Is-Purelib')} Generator {wheel_info.get('Generator')}")
    verdict("the wheel's file name and Tag are py3-none-any",
            wheel.name == f"{IMPORT}-{src['version']}-py3-none-any.whl" and tags == ["py3-none-any"]
            and wheel_info.get("Root-Is-Purelib") == ["true"], f"{wheel.name}; Tag {tags}")
    wmeta = rfc822(wm[f"{dist_info}/METADATA"].decode())
    smeta = rfc822(sm[f"{root}/PKG-INFO"].decode())
    say(f"wheel METADATA: Name {wmeta.get('Name')} Version {wmeta.get('Version')} Requires-Python "
        f"{wmeta.get('Requires-Python')}; sdist PKG-INFO: Name {smeta.get('Name')} Version {smeta.get('Version')}")
    verdict("both artifacts carry the distribution name nabedra-container-apps and the version of pyproject.toml",
            wmeta.get("Name") == [DIST] and smeta.get("Name") == [DIST] and wmeta.get("Version") == [src["version"]]
            and smeta.get("Version") == [src["version"]] and sdist.name == f"{root}.tar.gz"
            and root == f"{IMPORT}-{src['version']}" and dist_info == f"{IMPORT}-{src['version']}.dist-info",
            f"sdist {sdist.name}, dist-info {dist_info}")
    tops = wm[f"{dist_info}/top_level.txt"].decode().split()
    verdict("the wheel installs the one import name nabedra_container_apps (top_level.txt, and no other top-level path)",
            tops == [IMPORT] and {n.split("/")[0] for n in wm} == {IMPORT, dist_info}, f"top_level {tops}")

    # same source: the package files of both against the commit's tree
    git_pkg = {p.relative_to(src["project"] / "src").as_posix(): p.read_bytes()
               for p in (src["project"] / "src" / IMPORT).rglob("*") if p.is_file()}
    wheel_pkg = {n: b for n, b in wm.items() if n.startswith(f"{IMPORT}/")}
    sdist_pkg = {n[len(f"{root}/src/"):]: b for n, b in sm.items() if n.startswith(f"{root}/src/{IMPORT}/")}
    same = (wheel_pkg == git_pkg == sdist_pkg)
    say(f"package files: commit {len(git_pkg)}, wheel {len(wheel_pkg)}, sdist {len(sdist_pkg)}; "
        f"names equal {set(wheel_pkg) == set(sdist_pkg) == set(git_pkg)}; bytes equal {same}")
    verdict("wheel and sdist hold the same package files, byte for byte, as the commit's sdk/python/src "
            "(both come from the commit named above)", same and src["dirty"] == "")
    (out / "wheel-members.txt").write_text("\n".join(f"{sha(b)}  {n}" for n, b in sorted(wm.items())) + "\n")
    (out / "sdist-members.txt").write_text("\n".join(f"{sha(b)}  {n}" for n, b in sorted(sm.items())) + "\n")

    # what they hold that they should not
    key = api_key().encode() if (LIVE_WORK / "api_key").exists() else b""
    report = {}
    for label, members in (("wheel", wm), ("sdist", sm)):
        found = unwanted(members, key)
        report[label] = found
        say(f"-- {label}: {len(members)} members")
        for kind, items in found["names"].items():
            say(f"   names, {kind}: {len(items)}" + (f" e.g. {items[:3]}" if items else ""))
        for kind, items in found["content"].items():
            say(f"   content, {kind}: {len(items)}" + (f" at {items[:6]}" if items else ""))
    egg = sorted(n for n in sm if ".egg-info/" in n)
    say(f"sdist build metadata (egg-info): {len(egg)} members: {[n.split(root + '/')[1] for n in egg]}")
    top_sdist = sorted({n[len(root) + 1:].split("/")[0] for n in sm})
    say(f"sdist top-level entries: {top_sdist}")
    return {"wm": wm, "sm": sm, "root": root, "dist_info": dist_info}, report


# ── 3. venvs ───────────────────────────────────────────────────────────────────────────────────────

def make_venv(py: str, path: Path) -> Path:
    shutil.rmtree(path, ignore_errors=True)
    code, out = run([py, "-m", "venv", str(path)])
    if code:
        raise SystemExit(f"venv failed: {out}")
    return path / "bin" / "python"


def pip_install(vpy: Path, target: Path, log: Path) -> int:
    code, out = run([str(vpy), "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", str(target)],
                    env=clean_env())
    log.write_text(out)
    return code


def probe(vpy: Path, cwd: Path) -> dict:
    code, out = run([str(vpy), "-I", "-B", str(HERE / "probe.py")], cwd=cwd, env=clean_env())
    if code:
        return {"error": out[-2000:]}
    return json.loads(out.strip().splitlines()[-1])


def smoke(vpy: Path, cwd: Path) -> tuple[bool, str]:
    env = clean_env({"NCA_ENDPOINT": ENDPOINT, "NCA_API_KEY": api_key()})
    code, out = run([str(vpy), "-I", "-B", str(HERE / "smoke.py")], cwd=cwd, env=env, timeout=120)
    if code:
        return False, out[-600:].replace(api_key(), "<key>")
    return True, out.strip().splitlines()[-1]


def dist_names(files: dict[str, str]) -> list[str]:
    return sorted(n for n in files if re.match(rf"^({IMPORT}|{IMPORT}-[^/]+\.dist-info)/", n))


IGNORED_CONTENT = re.compile(r"(^|/)direct_url\.json$|(^|/)__pycache__/[^/]*\.pyc$")


def compare_lists(a: dict, b: dict) -> dict:
    """The list comparison of the record: names of the installed distribution files, nothing ignored; the whole
    site-packages the same way; and, as an addition, the content hashes minus the two named pip-written entries."""
    na, nb = dist_names(a["files"]), dist_names(b["files"])
    wa, wb = sorted(a["files"]), sorted(b["files"])
    ca = {n: a["files"][n] for n in na if not IGNORED_CONTENT.search(n)}
    cb = {n: b["files"][n] for n in nb if not IGNORED_CONTENT.search(n)}
    return {
        "only_a": sorted(set(na) - set(nb)), "only_b": sorted(set(nb) - set(na)),
        "site_only_a": sorted(set(wa) - set(wb)), "site_only_b": sorted(set(wb) - set(wa)),
        "content_differs": sorted(n for n in ca if n in cb and ca[n] != cb[n]),
        "equal_names": na == nb, "equal_site": wa == wb, "equal_content": ca == cb,
        "count": len(na), "ignored_content_entries": sorted(n for n in na if IGNORED_CONTENT.search(n)),
    }


# ── 4. offline build ───────────────────────────────────────────────────────────────────────────────

def offline_build(work: Path, sdist: Path, wheel: Path, out: Path) -> None:
    tpy = work / "tools" / "bin" / "python"
    off = work / "offline-dist"
    shutil.rmtree(off, ignore_errors=True)
    off.mkdir(parents=True)
    code, text = run(["unshare", "-rn", str(tpy), str(HERE / "offline.py"), str(sdist), str(off), CLUSTER_IP],
                     env=clean_env(), timeout=600)
    (out / "offline-build.log").write_text(text)
    last = text.strip().splitlines()[-1] if text.strip() else "{}"
    try:
        res = json.loads(last)
    except ValueError:
        res = {"proof": {}, "returncode": -1}
    proof = res["proof"]
    say(f"offline namespace: interfaces {proof.get('interfaces')}; pypi.org lookup {proof.get('dns_pypi_org')}; "
        f"1.1.1.1:443 {proof.get('connect_1.1.1.1:443')}; cluster {CLUSTER_IP}:7400 {proof.get(f'connect_{CLUSTER_IP}:7400')}")
    really_offline = (proof.get("interfaces") == ["lo"]
                      and all(not str(v).startswith("reachable") for k, v in proof.items() if k != "interfaces")
                      and len(proof) == 4)
    verdict("inside the namespace the only interface is lo and DNS and both connections fail", really_offline)
    built = sorted(off.glob("*.whl"))
    verdict("the sdist builds into one wheel offline, backend preinstalled, --no-build-isolation",
            res["returncode"] == 0 and len(built) == 1, f"pip exit {res['returncode']}; {[b.name for b in built]}")
    if len(built) != 1:
        verdict("the offline wheel equals the first wheel file by file", False, "no wheel")
        return
    w1, w2 = wheel_members(wheel), wheel_members(built[0])
    only1, only2 = sorted(set(w1) - set(w2)), sorted(set(w2) - set(w1))
    differ = sorted(n for n in w1 if n in w2 and w1[n] != w2[n])
    with zipfile.ZipFile(wheel) as z1, zipfile.ZipFile(built[0]) as z2:
        i1 = {i.filename: (i.external_attr, i.compress_type) for i in z1.infolist()}
        i2 = {i.filename: (i.external_attr, i.compress_type) for i in z2.infolist()}
        modes_differ = sorted(n for n in i1 if n in i2 and i1[n] != i2[n])
        stamps_differ = sum(1 for n in i1 if n in i2 and z1.getinfo(n).date_time != z2.getinfo(n).date_time)
    say(f"offline wheel {built[0].name} sha256 {sha_file(built[0])} (first wheel {sha_file(wheel)}); "
        f"members {len(w2)} vs {len(w1)}; only in first {only1}; only in offline {only2}; "
        f"content differs {differ}; mode or compression differs {modes_differ}; zip timestamps differing {stamps_differ}")
    verdict("the wheel built from the sdist offline equals the first wheel file by file (names, bytes, modes)",
            not only1 and not only2 and not differ and not modes_differ)


# ── 5. the control ─────────────────────────────────────────────────────────────────────────────────

def wheel_without(wheel: Path, member: str, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / wheel.name
    with zipfile.ZipFile(wheel) as zin, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if info.filename == member:
                continue
            data = zin.read(info)
            if info.filename.endswith(".dist-info/RECORD"):
                data = b"".join(line for line in data.splitlines(keepends=True) if not line.startswith(member.encode() + b","))
            zout.writestr(info, data)
    return target


# ── main ───────────────────────────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", default=str(Path.home() / "nca123" / "work-pycmp008"))
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCMP-008"))
    args = parser.parse_args()
    work, out = Path(args.work), Path(args.out)
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    say(f"PYCMP-008 run; host {os.uname().sysname} {os.uname().release}; load {os.getloadavg()}")

    src = prepare_source(work)
    wheel, sdist, tools_freeze = build_artifacts(work, src)
    say(f"build tools (Python 3.11 venv): {tools_freeze.split()}")
    arts, unwanted_report = inspect_artifacts(wheel, sdist, src, out)
    verdict("python -m build produced one wheel and one sdist from the same source tree", True,
            f"{wheel.name}, {sdist.name}")
    (out / "unwanted.json").write_text(json.dumps(unwanted_report, indent=1, sort_keys=True))

    scratch = Path(tempfile.mkdtemp(prefix="pycmp008-cwd-", dir=work))
    venv_root = work / "venvs"
    shutil.rmtree(venv_root, ignore_errors=True)
    probes: dict[str, dict] = {}
    for ver, py in INTERPRETERS.items():
        say(f"=== Python {ver}: {py}")
        for kind, target in (("wheel", wheel), ("sdist", sdist)):
            name = f"{ver}-{kind}"
            vpy = make_venv(py, venv_root / name)
            _, pipv = run([str(vpy), "-m", "pip", "--version"], env=clean_env())
            code = pip_install(vpy, target, out / f"pip-install-{name}.log")
            res = probe(vpy, scratch)
            probes[name] = res
            verdict(f"[{name}] pip installs the {kind} into a fresh venv and it imports", code == 0 and "error" not in res,
                    f"{res.get('sys_version', '?').split()[0]}; {pipv.strip()}; pip exit {code}" + (res.get("error", "")))
            if "error" in res:
                continue
            (out / f"files-{name}.json").write_text(json.dumps(
                {"python": res["sys_version"], "pip": pipv.strip(), "files": res["files"]}, indent=0, sort_keys=True))
            from_site = res["module_file"].startswith(res["site"] + "/")
            verdict(f"[{name}] __version__ {res['module_version']} equals importlib.metadata.version "
                    f"{res['metadata_version']} equals pyproject {src['version']}; the module is the installed one",
                    res["module_version"] == res["metadata_version"] == src["version"] and from_site
                    and res["metadata_name"] == DIST and res["import_name_by_top_level"] == [IMPORT])
            verdict(f"[{name}] py.typed is in the installed package (file and importlib.resources)",
                    res["py_typed_file"] and res["py_typed_resource"]
                    and f"{IMPORT}/py.typed" in res["record_files"])
            ok, detail = smoke(vpy, scratch)
            verdict(f"[{name}] Cluster(url, api_key=key).status() against the live cluster", ok, detail)
        a, b = probes.get(f"{ver}-wheel"), probes.get(f"{ver}-sdist")
        if a and b and "error" not in a and "error" not in b:
            cmp_ = compare_lists(a, b)
            say(f"   wheel venv vs sdist venv: distribution files {cmp_['count']}; only in wheel venv {cmp_['only_a']}; "
                f"only in sdist venv {cmp_['only_b']}; whole site-packages differs {cmp_['site_only_a']} {cmp_['site_only_b']}; "
                f"content differs {cmp_['content_differs']}; content ignored (pip-written) {len(cmp_['ignored_content_entries'])} "
                f"entries: direct_url.json and *.pyc")
            verdict(f"[{ver}] the installed file lists of the wheel venv and the sdist venv are equal (names, nothing ignored; "
                    f"whole site-packages too)", cmp_["equal_names"] and cmp_["equal_site"] and cmp_["count"] > 25,
                    f"{cmp_['count']} files")
            verdict(f"[{ver}] and the sha256 of each of those files is equal (ignoring only direct_url.json and *.pyc)",
                    cmp_["equal_content"])
            (out / f"compare-{ver}.json").write_text(json.dumps(cmp_, indent=1, sort_keys=True))
        else:
            verdict(f"[{ver}] the installed file lists are equal", False, "an install failed")

    offline_build(work, sdist, wheel, out)

    # control
    say("=== negative control: the same list comparison against a wheel without py.typed")
    nowheel = wheel_without(wheel, f"{IMPORT}/py.typed", work / "mutant")
    control_ok = True
    for ver, py in INTERPRETERS.items():
        name = f"{ver}-nopytyped"
        vpy = make_venv(py, venv_root / name)
        code = pip_install(vpy, nowheel, out / f"pip-install-{name}.log")
        res = probe(vpy, scratch)
        sd = probes.get(f"{ver}-sdist")
        if code or "error" in res or not sd or "error" in sd:
            control_ok = False
            say(f"   [{ver}] control venv failed to install: exit {code}")
            continue
        cmp_ = compare_lists(sd, res)
        failed = not cmp_["equal_names"] and cmp_["only_a"] == [f"{IMPORT}/py.typed"] and not cmp_["only_b"]
        say(f"   [{ver}] sdist venv vs wheel-without-py.typed venv: equal_names {cmp_['equal_names']}; only in sdist venv "
            f"{cmp_['only_a']}; only in control venv {cmp_['only_b']}; py.typed in control venv {res['py_typed_file']}")
        (out / f"control-compare-{ver}.json").write_text(json.dumps(cmp_, indent=1, sort_keys=True))
        control_ok = control_ok and failed and not res["py_typed_file"]
    verdict("control: the list comparison against the wheel without py.typed FAILS on every version, naming only py.typed",
            control_ok)

    # summary
    bad = [n for n, ok in RESULTS if not ok]
    say(f"summary: {len(RESULTS) - len(bad)} of {len(RESULTS)} lines TRUE")
    for n in bad:
        say(f"   FALSE: {n}")
    (out / "run.log").write_text("\n".join(LOG) + "\n")
    shutil.rmtree(scratch, ignore_errors=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
